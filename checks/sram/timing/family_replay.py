# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay installed SRAM family Liberty through the pinned OpenSTA loader."""
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
import fcntl
from itertools import product, zip_longest
import json
from math import isclose
from pathlib import Path
import re
import subprocess
from tempfile import mkdtemp

from checks.common import ROOT, write_json
from checks.digital.tools.check import clean
from checks.sram.timing.check import _load_trace, _traced_calls
from env.lock import load_lock
from generators.digital.flow.scripts import quote
from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.record import digest
from generators.digital.library import LIBERTY_PATH, read
from generators.klayout.manifest import executable
from generators.sram.contract import resolve_member
from generators.sram.family import FAMILY
from generators.sram.install import _LOADER, _library_lock, verify_family
from generators.sram.liberty_release import _RELEASE_SCHEMA
from generators.sram.timing.liberty import Arc, capacitance_pf, library_name, read_library, time_ns
from generators.sram.timing.stimulus import Point, ports_by_role


_BUILD = ROOT / 'build'
_GRID = GRIDS['final']
_SIDES = ('min', 'max')
_EDGES = ('rise', 'fall')
_CHECK_ROLES = {'min': 'hold', 'max': 'setup'}
_STA_UNITS = {'time': '1ns', 'capacitance': '1pF', 'voltage': '1v'}
_DEFAULT = Point(load_ff=min(member.output_load_ff for member in FAMILY))
_REPORT = r'''
proc observe {args} {
    puts [join [linsert $args 0 FAMILY_REPLAY] "\t"]
}
proc observe_library {name master} {
    set library [lindex [get_libs $name] 0]
    set cell [$library find_liberty_cell $master]
    set condition [$library default_operating_conditions]
    observe LIBRARY [$library name] [$cell name] voltage [$condition voltage]
    observe LIBRARY [$library name] [$cell name] temperature [$condition temperature]
    foreach port [get_lib_pins -of_objects $cell] {
        observe LIB_PIN [$library name] [$cell name] [$port name] \
            [$port is_bus] [$port is_bus_bit] [get_property $port direction]
    }
    foreach arcset [$cell timing_arc_sets] {
        foreach arc [$arcset timing_arcs] {
            observe ARC [$library name] [$cell name] [[$arc from] name] [[$arc to] name] \
                [$arc role] [$arc from_edge_name] [$arc to_edge_name] [$arcset when] present
        }
    }
}
proc observe_instance {name} {
    set instance [lindex [get_cells $name] 0]
    set cell [$instance liberty_cell]
    observe INSTANCE $name [$cell name] [[$cell liberty_library] name]
    foreach pin [get_pins -of_objects $instance] {
        observe PIN $name [$pin port_name] [get_property $pin direction]
    }
}
proc observe_path {label side edge target role args} {
    set paths [find_timing_paths {*}$args -${edge}_to $target -path_delay $side]
    if {[llength $paths] == 0} {
        observe PATH {*}$label $side $edge absent
        return
    }
    if {[llength $paths] != 1} {error "Ambiguous replay path $label $side $edge"}
    set path [lindex $paths 0]
    if {[$path min_max] ne $side || [get_full_name [$path pin]] ne [get_full_name $target]} {
        error "Wrong replay path endpoint or side for $label $side $edge"
    }
    if {$role eq "output"} {
        if {![$path is_output_delay]} {error "Expected an output delay for $label"}
        set value [$path data_arrival_time]
    } else {
        if {![$path is_check] || [$path check_role] ne $role} {
            error "Expected a $role timing check for $label"
        }
        set value [$path margin]
    }
    observe PATH {*}$label $side $edge [sta::time_sta_ui $value]
}
proc observe_slew {pin side edge} {
    set vertex [lindex [$pin vertices] 0]
    observe SLEW [get_full_name $pin] $side $edge [sta::time_sta_ui [$vertex slew $edge $side]]
}
proc observe_load {pin side} {
    set net [$pin net]
    observe LOAD [get_full_name $pin] $side [sta::capacitance_sta_ui \
        [$net capacitance [sta::cmd_scene] $side]]
}
'''


class FamilyReplayRefusal(ValueError):
    """A named refusal with the relevant installed file, pin, or replay case."""

    def __init__(self, code, detail):
        self.code = code
        super().__init__(f'{code}: {detail}')


@dataclass(frozen=True)
class _ControlSlew:
    requested_ns: float


def _check_point(point, contracts):
    for name, value, axis, unit, code in (
        ('clock driver slew', point.clock_slew_ps, _GRID.slews_ps, 'ps', 'slew-out-of-grid'),
        ('data driver slew', point.data_slew_ps, _GRID.slews_ps, 'ps', 'slew-out-of-grid'),
        ('receiver load', point.load_ff, _GRID.loads_ff, 'fF', 'load-out-of-grid'),
    ):
        if type(value) not in (int, float) or not axis[0] <= value <= axis[-1]:
            raise FamilyReplayRefusal(code, f'{name} {value!r} {unit} outside [{axis[0]}, {axis[-1]}] {unit}')
    for master, contract in contracts.items():
        port = ports_by_role(contract)['read_data']
        maximum = port['max_capacitance_ff']
        if point.load_ff > maximum:
            raise FamilyReplayRefusal('load-over-rating',
                                      f'{master}/{port["name"]}: {point.load_ff} fF exceeds {maximum} fF')


def _installed_family(kit, provenance):
    for member in FAMILY:
        contract = resolve_member(member.master)
        for corner, side in product(CORNERS, _SIDES):
            path = Path(member.library) / 'liberty' / (library_name(contract, corner, side) + '.lib')
            if not (kit / path).exists() and not (kit / path).is_symlink():
                raise FamilyReplayRefusal('missing-corner-side', f'{member.master} {corner}/{side}: {path}')
    try:
        verified = verify_family(kit, provenance=provenance)
    except ValueError as exc:
        raise FamilyReplayRefusal('installed-integrity', str(exc)) from exc
    if set(verified) != {member.master for member in FAMILY}:
        raise FamilyReplayRefusal('installed-integrity', 'expected all catalog SRAM masters')
    return verified


def _sample(axis, value):
    index = bisect_left(axis, value)
    if axis[index] == value:
        return ((index, 1.),)
    fraction = (value - axis[index - 1]) / (axis[index] - axis[index - 1])
    return (index - 1, 1. - fraction), (index, fraction)


def _lookup(rows, x, y, x_axis, y_axis):
    if len(rows) == 1:  # Measured setup and hold are conservative scalar constraints.
        return rows[0][0]
    return sum(rows[i][j] * a * b for (i, a), (j, b) in product(_sample(x_axis, x), _sample(y_axis, y)))


def _signal_ports(contract):
    return [port for port in contract.data['ports_in_order'] if port['direction'] != 'inout']


def _probe_verilog(contracts):
    ports, instances = [], []
    for name, contract in contracts.items():
        connections = []
        for port in _signal_ports(contract):
            pin = port['name']
            bus = '[{}:{}] '.format(*port['range']) if 'range' in port else ''
            ports.append(f'{port["direction"]} {bus}{name}_{pin}')
            connections.append(f'.{pin}({name}_{pin})')
        instances.append(f'  {contract.data["master"]} {name} ({", ".join(connections)});')
    return '\n'.join([f'module probe({", ".join(ports)});', *instances, 'endmodule', ''])


def _liberty_observations(contract, library, corner, timing):
    master = contract.data['master']
    voltage, temperature, _ = CORNERS[corner]
    expected = {('LIBRARY', library, master, 'voltage'): float(voltage),
                ('LIBRARY', library, master, 'temperature'): float(temperature)}
    for port in _signal_ports(contract):
        pin, direction = port['name'], port['direction']
        bus = 'range' in port
        expected['LIB_PIN', library, master, pin, str(int(bus)), '0'] = direction
        if bus:
            for bit in contract.port_bits[pin]:
                expected['LIB_PIN', library, master, bit, '0', '1'] = direction
    roles = {'rising_edge': 'Reg Clk to Q', 'falling_edge': 'Reg Clk to Q',
             **{f'{role}_{edge}': role for role, edge in product(('setup', 'hold'), ('rising', 'falling'))}}
    for arc in timing.tables:
        role = roles[arc.timing_type]
        clock_edge = 'rise' if 'rising' in arc.timing_type else 'fall'
        # OpenSTA prints conjunction as multiplication.
        when = arc.when.replace(' ', '').replace('&', '*')
        for edge in _EDGES:
            expected['ARC', library, master, arc.related_pin, arc.pin, role,
                     clock_edge, edge, when] = 'present'
    clock = contract.data['sample']['pin']
    for limit in timing.clock_limits:
        role = 'period' if limit == 'minimum_period' else 'width'
        edge = 'fall' if limit.endswith('_low') else 'rise'
        other = 'rise' if edge == 'fall' else 'fall'
        expected['ARC', library, master, clock, clock, role, edge, other, ''] = 'present'
    return expected


def _collection(command, port):
    return f'[{command} {quote(port)}]'


def _path_probes(name, contract, timings, point):
    roles = ports_by_role(contract)
    cs, we = roles['select'], roles['write_enable']
    clk = contract.data['sample']['pin']
    clk_edge = 'rise' if contract.data['sample']['edge'] == 'rising' else 'fall'
    outputs = contract.port_bits[roles['read_data']['name']]
    inputs = [bit for role in ('word_address', 'write_data')
              for bit in contract.port_bits[roles[role]['name']]]
    predicates = {mode['name']: mode['when'] for mode in contract.data['modes']}
    cs_on, we_on = cs['active'], we['active']
    cs_pin, we_pin = cs['name'], we['name']
    def get_port(bit):
        return _collection('get_ports', f'{name}_{bit}')

    def get_pin(bit):
        return _collection('get_pins', f'{name}/{bit}')

    clock = _collection('get_clocks', name)
    input_ports = ' '.join(f'{name}_{port["name"]}*' for port in _signal_ports(contract)
                           if port['direction'] == 'input' and port['name'] != clk)
    output_ports = _collection('get_ports', f'{name}_{roles["read_data"]["name"]}*')
    setup = [
        f'create_clock -name {name} -period 2 {get_port(clk)}',
        f'set_input_transition {time_ns(point.clock_slew_ps)} {get_port(clk)}',
        f'set_propagated_clock {clock}',
        f'set_input_transition {time_ns(point.data_slew_ps)} {_collection("get_ports", input_ports)}',
        f'set_input_delay -clock {clock} 0.1 {_collection("get_ports", input_ports)}',
        f'set_output_delay -clock {clock} 0.1 {output_ports}',
        f'set_load {capacitance_pf(point.load_ff)} {output_ports}',
    ]
    lines = []
    expected = {}

    def mode(select, write):
        for bit, value in ((cs_pin, select), (we_pin, write)):
            command = ('unset_case_analysis' if value is None else f'set_case_analysis {value}')
            lines.append(f'{command} {get_port(bit)}')

    def query(scenario, bit, side, edge, target, role, value, options=''):
        label = f'{name} {scenario} {bit}'
        lines.append(f'observe_path {quote(label)} {side} {edge} {target} {role} {options}')
        expected['PATH', name, scenario, bit, side, edge] = value

    def constraints(scenario, pins, when):
        for bit, side, edge in product(pins, _SIDES, _EDGES):
            role = _CHECK_ROLES[side]
            arc = Arc(bit, clk, f'{role}_{contract.data["sample"]["edge"]}', when)
            tables = timings[side].tables.get(arc)
            margin = 'absent' if tables is None else _lookup(
                tables[f'{edge}_constraint'], point.data_slew_ps, point.clock_slew_ps,
                _GRID.slews_ps, _GRID.slews_ps)
            query(scenario, bit, side, edge, get_pin(bit), role, margin)

    def observe_slew(bit, side, edge, value):
        lines.append(f'observe_slew {get_pin(bit)} {side} {edge}')
        expected['SLEW', f'{name}/{bit}', side, edge] = value

    for scenario, select, write in (('read', cs_on, 1 - we_on), ('write', cs_on, we_on),
                                    ('idle-read', 1 - cs_on, 1 - we_on), ('idle-write', 1 - cs_on, we_on)):
        mode(select, write)
        for bit, side, edge in product(outputs, _SIDES, _EDGES):
            arrival = 'absent'
            if scenario == 'read':
                arc = Arc(bit, clk, f'{contract.data["sample"]["edge"]}_edge', predicates['read'])
                tables = timings[side].tables[arc]
                arrival, slew = (_lookup(tables[kind], point.clock_slew_ps, point.load_ff,
                                         _GRID.slews_ps, _GRID.loads_ff)
                                 for kind in (f'cell_{edge}', f'{edge}_transition'))
                observe_slew(bit, side, edge, slew)
            query(scenario, bit, side, edge, get_port(bit), 'output', arrival,
                  f'-{clk_edge}_from {clock}')
        constraints(scenario, inputs, predicates.get(scenario, ''))
        if scenario == 'read':
            for bit, side in product(outputs, _SIDES):
                lines.append(f'observe_load {get_pin(bit)} {side}')
                expected['LOAD', f'{name}/{bit}', side] = capacitance_pf(point.load_ff)
            for bit, side, edge in product((clk, *inputs), _SIDES, _EDGES):
                slew = point.clock_slew_ps if bit == clk else point.data_slew_ps
                observe_slew(bit, side, edge, time_ns(slew))
    for scenario, select, write, pin, when in (
        ('cs-read', None, 1 - we_on, cs_pin, ''), ('cs-write', None, we_on, cs_pin, ''),
        ('we-selected', cs_on, None, we_pin, cs_pin), ('we-idle', 1 - cs_on, None, we_pin, ''),
    ):
        mode(select, write)
        constraints(scenario, (pin,), when)
        # Sample each control once, after timing has been evaluated with that pin unconstrained.
        if scenario in ('cs-read', 'we-selected'):
            for side, edge in product(_SIDES, _EDGES):
                observe_slew(pin, side, edge, _ControlSlew(time_ns(point.data_slew_ps)))
    return setup, lines, expected


def _run_sta(binary, args, log):
    try:
        result = subprocess.run([binary, *args], cwd=log.parent, capture_output=True,
                                text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FamilyReplayRefusal('opensta-execution', str(exc)) from exc
    log.write_text(result.stdout + '\n' + result.stderr, encoding='utf-8')
    if not clean(result, allow_readline=True):
        raise FamilyReplayRefusal('opensta-diagnostic', f'see {log.relative_to(ROOT)}')
    return result.stdout


def _sta_close(actual, expected):
    # The pinned STA calculates in binary32 SI units.
    return isclose(actual, expected, rel_tol=2**-22, abs_tol=1e-9)


def _compare_observations(stdout, expected, label):
    actual = {}
    rows = [line.split('\t')[1:] for line in stdout.splitlines() if line.startswith('FAMILY_REPLAY\t')]
    clock_reports = re.split(r'^Pin: (\S+)\s*\n', stdout, flags=re.M)
    for pin, report in zip(clock_reports[1::2], clock_reports[2::2], strict=True):
        for value, level in re.findall(r'^\s+(\S+)\s+required pulse width \((high|low)\)$', report, flags=re.M):
            rows.append(('CLOCK', pin, f'min_pulse_width_{level}', value))
        for value in re.findall(r'^\s+-(\S+)\s+min period$', report, flags=re.M):
            rows.append(('CLOCK', pin, 'minimum_period', value))
    for *fields, value in rows:
        key = tuple(fields)
        if key in actual:
            raise FamilyReplayRefusal('opensta-observations', f'{label}: duplicate {key}')
        actual[key] = value
    if actual.keys() != expected.keys():
        missing = sorted(expected.keys() - actual.keys())
        unexpected = sorted(actual.keys() - expected.keys())
        raise FamilyReplayRefusal('opensta-observations',
                                  f'{label}: {len(missing)} missing {missing[:2]}, '
                                  f'{len(unexpected)} unexpected {unexpected[:2]}')
    for key, expected_value in expected.items():
        value = actual[key]
        control = isinstance(expected_value, _ControlSlew)
        if control:
            expected_value = expected_value.requested_ns
        if isinstance(expected_value, float):
            try:
                observed = float(value)
            except ValueError:
                matches = False
            else:
                if control:
                    lower, upper = map(time_ns, (_GRID.slews_ps[0], _GRID.slews_ps[-1]))
                    if not (lower <= observed <= upper or _sta_close(observed, lower) or
                            _sta_close(observed, upper)):
                        _, pin, side, edge = key
                        raise FamilyReplayRefusal('slew-out-of-grid',
                                                  f'{label} {pin} {side} {edge}: measured {value} ns '
                                                  f'outside [{lower}, {upper}] ns')
                matches = _sta_close(observed, expected_value)
        else:
            matches = value == expected_value
        if not matches:
            raise FamilyReplayRefusal('opensta-value',
                                      f'{label} {key}: expected {expected_value!r}, got {value!r}')
    return dict(Counter(key[0].lower() for key in actual))


def _probe(binary, run, kit, corner, masters, verified, views, standard, point):
    instances = {f'mem{n}': verified[master][0] for n, master in enumerate(masters)}
    label = f'{corner}-' + ('mixed' if len(masters) > 1 else masters[0])
    verilog = run / f'{label}.v'
    verilog.write_text(_probe_verilog(instances), encoding='ascii')
    start, stop = _load_trace(corner, 'sta')
    script = [
        start, f'source {quote(kit / _LOADER)}', f'zpdk45::load_sram {corner} {quote(" ".join(masters))}', stop,
        *(f'read_verilog {quote(verified[master][1][-1])}' for master in masters),
        f'read_verilog {quote(verilog)}', 'link_design probe', _REPORT,
        'foreach unit {time capacitance voltage} {observe UNIT $unit [sta::unit_scale_suffix $unit]}',
    ]
    expected = {('UNIT', quantity): unit for quantity, unit in _STA_UNITS.items()}
    libraries = [tuple(standard.timing(corner))]
    all_queries = []
    for name, contract in instances.items():
        master = contract.data['master']
        pair = views[master][corner]
        libraries.append(tuple(path for path, _ in pair.values()))
        for side, (path, timing) in pair.items():
            script.append(f'observe_library {path.stem} {master}')
            expected.update(_liberty_observations(contract, path.stem, corner, timing))
        script.append(f'observe_instance {name}')
        expected['INSTANCE', name, master] = pair['min'][0].stem
        expected.update({('PIN', name, bit): port['direction'] for port in _signal_ports(contract)
                         for bit in contract.port_bits[port['name']]})
        setup, queries, values = _path_probes(name, contract, {side: pair[side][1] for side in _SIDES}, point)
        script.extend(setup)
        all_queries.extend(queries)
        expected.update(values)
        clock = f'{name}/{contract.data["sample"]["pin"]}'
        expected.update({('CLOCK', clock, limit): value for limit, value in pair['max'][1].clock_limits.items()})

    path = run / f'{label}.tcl'
    clock_checks = 'report_check_types -min_period -min_pulse_width -max_count 20 -verbose -digits 9'
    path.write_text('\n'.join([*script, *all_queries, clock_checks, 'exit', '']), encoding='utf-8')
    loads = [(side, liberty) for pair in libraries for side, liberty in zip(_SIDES, pair, strict=True)]
    # The family loader opens the generation files behind the public library paths.
    expected_loads = [(corner, f'-{side}', str(liberty.resolve(strict=True)), '0')
                      for side, liberty in loads]
    stdout = _run_sta(binary, ['-threads', '1', '-exit', str(path)], path.with_suffix('.log'))
    actual_loads = _traced_calls(stdout, 'LIBERTY_LOAD')
    for wanted, actual in zip_longest(expected_loads, actual_loads):
        if wanted != actual:
            raise FamilyReplayRefusal('early-late-selection',
                                      f'{label}: OpenSTA loaded different Liberty pairs. '
                                      f'Expected {wanted}, got {actual}')
    counts = _compare_observations(stdout, expected, label)
    return dict(corner=corner, instances=dict(zip(instances, masters, strict=True)), checks=counts,
                liberty_loads=[dict(side=side, file=liberty.relative_to(kit).as_posix())
                               for side, liberty in loads], log=path.with_suffix('.log').name)


def _timing_views(kit, verified):
    views, attestations = {}, {}
    for master, (contract, physical) in verified.items():
        library = kit / contract.data['library']
        directory = library / 'liberty'
        record_bytes = (directory / 'record.json').read_bytes()
        record = json.loads(record_bytes)
        measured = record['schema'] == _RELEASE_SCHEMA
        manifest = library / 'views.json'
        views[master] = {}
        bindings = {}
        for corner in CORNERS:
            sides = {}
            for side in _SIDES:
                path = directory / (library_name(contract, corner, side) + '.lib')
                raw = path.read_bytes()
                sides[side] = path, read_library(raw.decode('ascii'), corner, side, contract=contract,
                                                 measured=measured)
                bindings[path.relative_to(kit).as_posix()] = digest(raw)
            views[master][corner] = sides
        attestations[master] = dict(
            provenance=record['provenance'], contract_sha256=contract.sha256,
            manifest_sha256=digest(manifest.read_bytes()),
            liberty_record_sha256=digest(record_bytes), liberty_sha256=bindings,
            view_sha256={path.relative_to(kit).as_posix(): digest(path.read_bytes()) for path in physical},
            output_rating_ff=ports_by_role(contract)['read_data']['max_capacitance_ff'],
        )
    return views, attestations


def qualify_family(work, kit, *, point=_DEFAULT, provenance=None):
    """Replay a relocated three-master install with port drivers and lumped loads.

    The Point supplies clock slew, data slew and load in ps and fF. Timing
    records require measured provenance unless explicitly allowed per master.
    The returned success receipt and OpenSTA transcripts live under build/.
    """
    work, kit = Path(work).resolve(), Path(kit).resolve()
    if not work.is_relative_to(_BUILD) or work.is_relative_to(kit):
        raise FamilyReplayRefusal('unsafe-output', 'expected a work directory under build/ outside the kit')
    # Hold the installer's shared lock through the last STA process so an
    # installer cannot publish another family between preflight and replay.
    parent = kit / 'libs.ref'
    if not parent.is_dir() or parent.is_symlink():
        raise FamilyReplayRefusal('installed-integrity', 'expected a regular libs.ref directory')
    with _library_lock(parent, fcntl.LOCK_SH):
        verified = _installed_family(kit, provenance)
        _check_point(point, {master: data[0] for master, data in verified.items()})
        views, attestations = _timing_views(kit, verified)
        standard = read(kit / LIBERTY_PATH)
        work.mkdir(parents=True, exist_ok=True)
        run = Path(mkdtemp(prefix='replay-', dir=work))
        binary = executable('sta')
        pin, = (item['components']['opensta'] for item in load_lock()
                if 'opensta' in item.get('components', {}))
        version = _run_sta(binary, ['-version'], run / 'version.log').strip()
        if version != pin['version']:
            raise FamilyReplayRefusal('opensta-version', f'expected {pin["version"]}, got {version}')
        masters = tuple(verified)
        designs = [*((master,) for master in masters), masters]
        probes = [_probe(binary, run, kit, corner, design, verified, views, standard, point)
                  for corner, design in product(CORNERS, designs)]
        loader_sha256 = digest((kit / _LOADER).read_bytes())
    pending = run / 'receipt.pending'
    write_json(pending, dict(schema='zpdk45-sram-family-replay-v1', opensta=version, opensta_units=_STA_UNITS,
                             loader_sha256=loader_sha256, masters=attestations, probes=probes,
                             envelope=dict(slew_ps=list(_GRID.slews_ps), load_ff=list(_GRID.loads_ff)),
                             point=dict(clock_slew_ps=point.clock_slew_ps, data_slew_ps=point.data_slew_ps,
                                        load_ff=point.load_ff)))
    return pending.rename(run / 'receipt.json')
