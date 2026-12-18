#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify installed SRAM timing views with OpenSTA and OpenROAD."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import json
from math import isclose, isfinite
from pathlib import Path
import re
from shutil import copytree
import subprocess
import sys
from tempfile import mkdtemp

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, job_budget, main, write_json
from checks.digital.tools.check import clean
from checks.mixed.execution import InvocationTimeout, timed_command as command
from checks.sram.timing.inputs import resolve_release
from checks.sram.timing.samples import _require, neighbor_read_timing
from generators.digital.flow.scripts import quote, read_liberty
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.record import digest
from generators.klayout.manifest import executable
from generators.sram.contract import CONTRACT_PATH, load_contract, resolve_member
from generators.sram.install import (
    _generation_alias, _install_views, read_fixture_pairs, verify_views, write_fixture_record,
)
from generators.sram.liberty_release import (
    MEASURED, SYNTHETIC, _unique_fields, read_release_pairs, regenerate_release, release_record,
)
from generators.sram.timing.liberty import (
    Arc, Measurements, arc_tables, check_pair_bounds, emit_pair, library_name, read_library,
)
from generators.sram.timing.view_guard import POWER_MARKER, REFUSAL


# Synthetic project values for exercising the timing queries.
_CLOCK_LIMITS = {'min_pulse_width_high': 0.24, 'min_pulse_width_low': 0.29, 'minimum_period': 0.61}
_LOAD_TRACE = 'LIBERTY_LOAD'
_LEF_TRACE = 'LEF_LOAD'
_VIEWS = ('min', 'max')
_TOOL_CORNERS = tuple((tool, corner) for tool in ('sta', 'openroad') for corner in CORNERS)
# The installed timing and loader queries completed within 0.14 s.
TIMING_HANG_GUARD_S = 60
LOADER_HANG_GUARD_S = 60
VERSION_HANG_GUARD_S = 60
# Allow additional headroom for OpenROAD cold startup under concurrent load.
OPENROAD_HANG_GUARD_S = 60
_PROBE_SETUP = '''set_clock_transition 0.02 [get_clocks probe_clk]
set_input_delay -clock probe_clk 0.1 [all_inputs -no_clocks]
set_input_transition 0.02 [all_inputs -no_clocks]
'''


def fixture(contract, corner, view):
    """Make distinguishable table points and bounds from synthetic project values."""
    corner_index = tuple(CORNERS).index(corner)
    late = view == 'max'
    grid = GRIDS['final']
    tables = {}
    for i, (arc, kinds) in enumerate(arc_tables(contract).items()):
        tables[arc] = {}
        for j, kind in enumerate(kinds):
            columns = grid.slews_ps if kind.endswith('_constraint') else grid.loads_ff
            base = 0.03 + i * 0.001 + j * 0.0001 + corner_index * 0.005
            if arc.timing_type.startswith('hold_'):
                base -= 0.075
            if kind.endswith('_constraint'):
                tables[arc][kind] = ((round(base, 9),) * len(columns),) * len(grid.slews_ps)
            else:
                if late:
                    base += 0.04
                tables[arc][kind] = tuple(
                    tuple(round(base + x * 0.00002 + y * 0.00001, 9) for y in columns)
                    for x in grid.slews_ps)
    limits = {name: round(value + 0.01 * corner_index, 9) for name, value in _CLOCK_LIMITS.items()}
    return Measurements(corner, tables, limits)


def output_arc_faults(text, bit, read_when, write_when):
    """Edit a single output's timing group in a serialized fixture."""
    pattern = rf'^      pin \("{re.escape(bit)}"\) \{{\n.*?^(        timing \(\) \{{\n.*?^        \}}\n)'
    match = re.search(pattern, text, flags=re.M | re.S)
    _require(match is not None, lambda: f'Cannot locate {bit} timing group')
    arc = match[1]
    predicate = rf'(\bwhen\s*:\s*"){re.escape(read_when)}("\s*;)'
    write_arc, count = re.subn(predicate, lambda m: f'{m[1]}{write_when}{m[2]}', arc)
    _require(count == 1, lambda: f'Expected one read predicate on {bit}, found {count}')
    start, end = match.span(1)
    return {
        'missing-read': text[:start] + text[end:],
        'write-output': text[:end] + write_arc + text[end:],
    }


@dataclass(frozen=True)
class Probe:
    source: str
    captures: dict[str, str]
    launches: dict[str, str]


def probe_netlist(contract):
    """Put every data and address bus bit next to a standard flop."""
    ports, nets, logic, connections = [], [], [], []
    captures, launches = {}, {}
    clock = contract.data['sample']['pin']
    for port in contract.data['ports_in_order']:
        name = port['name']
        if port['direction'] == 'inout':
            continue
        connections.append(f'.{name}({name})')
        if 'range' not in port:
            ports.append(f'input {name}')
            continue
        left, right = port['range']
        nets.append(f'  wire [{left}:{right}] {name};')
        for i, bit in zip(range(left, right - 1, -1), contract.port_bits[name], strict=True):
            if port['direction'] == 'output':
                instance = f'capture_{name}_{i}'
                ports.append(f'output observe_{name}_{i}')
                logic.append(f'  DFF_X1 {instance}(.CLK({clock}), .D({name}[{i}]), .Q(observe_{name}_{i}));')
                captures[bit] = instance
            else:
                instance = f'launch_{name}_{i}'
                ports.append(f'input drive_{name}_{i}')
                logic.append(f'  DFF_X1 {instance}(.CLK({clock}), .D(drive_{name}_{i}), .Q({name}[{i}]));')
                launches[bit] = instance
    macro = f'  {contract.data["master"]} dut({", ".join(connections)});'
    source = '\n'.join([f'module probe({", ".join(ports)});', *nets, *logic, macro, 'endmodule', ''])
    return Probe(source, captures, launches)


def _sta_pin(name):
    return f'[get_pins {quote(name)}]'


def _queries(contract, probe, *, report_margins=False):
    """Query read, write, both idle cases and free transitions of CS and WE."""
    roles = {p['role']: p for p in contract.data['ports_in_order']}
    select, write_enable = roles['select'], roles['write_enable']
    cs, we = select['name'], write_enable['name']
    cs_on, we_on = select['active'], write_enable['active']
    address = contract.port_bits[roles['word_address']['name']]
    data = contract.port_bits[roles['write_data']['name']]
    clock_edge = 'rise' if contract.data['sample']['edge'] == 'rising' else 'fall'
    other_edge = 'fall' if clock_edge == 'rise' else 'rise'
    predicates = {mode['name']: mode['when'] for mode in contract.data['modes']}
    clock = contract.data['sample']['pin']
    lines, expected, checks = [], {}, {}

    def case(**values):
        return [f'set_case_analysis {level} [get_ports {pin}]' for pin, level in values.items()]

    def query(label, options, expected_path, check=None):
        expected[label] = expected_path
        lines.append(f'set paths [find_timing_paths {options}]')
        lines.append(f'puts [format {{PATH %s %d}} {{{label}}} [llength $paths]]')
        if report_margins and expected_path and check:
            checks[label] = check
            lines.append(f'report_margin {{{label}}} $paths')

    def check_identity(pin, when, bound, edge):
        role = 'hold' if bound == 'min' else 'setup'
        timing_type = f'{role}_{contract.data["sample"]["edge"]}'
        return bound, Arc(pin, clock, timing_type, when), f'{edge}_constraint'

    for mode, selected, writing in (('read', True, False), ('write', True, True),
                                    ('idle-read', False, False), ('idle-write', False, True)):
        lines.extend(case(**{cs: cs_on if selected else 1 - cs_on,
                             we: we_on if writing else 1 - we_on}))
        for bit, ff in probe.captures.items():
            for bound in ('min', 'max'):
                for edge in ('rise', 'fall'):
                    for launch_edge in (clock_edge, other_edge):
                        query(f'{mode} output {bit} {bound}_{edge} {launch_edge}',
                              f'-{launch_edge}_from [get_clocks probe_clk] -{edge}_through {_sta_pin(f"dut/{bit}")} '
                              f'-to [get_pins {ff}/D] -path_delay {bound}',
                              mode == 'read' and launch_edge == clock_edge)
        for bit in (*address, *data):
            for bound in ('min', 'max'):
                for edge in ('rise', 'fall'):
                    launch = probe.launches[bit]
                    query(f'{mode} input {bit} {bound}_{edge}',
                          f'-from [get_cells {launch}] -{edge}_to {_sta_pin(f"dut/{bit}")} -path_delay {bound}',
                          selected and (bit in address or writing),
                          check_identity(bit, predicates[mode] if selected else '', bound, edge))
    lines.append(f'unset_case_analysis [get_ports {{{cs} {we}}}]')
    for pin, side, levels in ((cs, we, (1 - we_on, we_on)), (we, cs, (1 - cs_on, cs_on))):
        for level in levels:
            lines.extend(case(**{side: level}))
            for bound in ('min', 'max'):
                for edge in ('rise', 'fall'):
                    query(f'{pin} input with {side}={level} {bound}_{edge}',
                          f'-from [get_ports {pin}] -{edge}_to [get_pins dut/{pin}] -path_delay {bound}',
                          pin == cs or level == cs_on, check_identity(pin, '' if pin == cs else cs, bound, edge))
        lines.append(f'unset_case_analysis [get_ports {side}]')
    return lines, expected, checks


_MARGIN_REPORT = '''proc report_margin {label paths} {
    if {[llength $paths] != 1} {return}
    set path [lindex $paths 0]
    if {![$path is_check]} {return}
    puts [join [list MARGIN $label [get_full_name [$path pin]] [$path check_role] \
        [sta::time_sta_ui [$path margin]]] "\\t"]
}
'''


def _compare_reported_time(label, actual, expected, error_type):
    # OpenSTA evaluates delays as binary32 seconds. Clock reports print in ns.
    if not isclose(actual, expected, rel_tol=2**-22, abs_tol=1e-9):
        raise error_type(f'{label}: expected {expected} ns, got {actual} ns')


def _check_margins(stdout, checks, constraints, *, error_type=AssertionError):
    actual = {}
    for label, pin, role, value in re.findall(r'^MARGIN\t([^\t\n]+)\t([^\t\n]+)\t([^\t\n]+)\t(\S+)$',
                                                stdout, flags=re.M):
        _require(label not in actual, lambda: f'{label}: duplicate OpenSTA constraint report', error_type)
        actual[label] = pin, role, float(value)
    if actual.keys() != checks.keys():
        raise error_type(f'OpenSTA constraint reports differ. Missing {sorted(checks.keys() - actual.keys())}, '
                         f'unexpected {sorted(actual.keys() - checks.keys())}')
    for label, (bound, arc, kind) in checks.items():
        pin, role, value = actual[label]
        if (pin, role) != (f'dut/{arc.pin}', arc.timing_type.split('_')[0]):
            raise error_type(f'{label}: OpenSTA reported {pin} {role}')
        _compare_reported_time(label, value, constraints[bound][arc, kind], error_type)


def _check_clock_limits(stdout, clock, expected, *, error_type=AssertionError):
    limits = {}
    checks = re.split(r'^Pin: (\S+)\s*\n', stdout, flags=re.M)
    for pin, report in zip(checks[1::2], checks[2::2], strict=True):
        if pin != f'dut/{clock}':
            continue
        for value, edge in re.findall(r'^\s+(\S+)\s+required pulse width \((high|low)\)$', report, flags=re.M):
            limit = f'min_pulse_width_{edge}'
            _require(limit not in limits, lambda: f'{pin}: duplicate {limit} report', error_type)
            limits[limit] = float(value)
        for value in re.findall(r'^\s+(\S+)\s+min period$', report, flags=re.M):
            _require('minimum_period' not in limits, lambda: f'{pin}: duplicate minimum period report', error_type)
            limits['minimum_period'] = -float(value)
    _require(limits.keys() == expected.keys(), lambda: f'{clock}: OpenSTA clock limits differ: {limits}', error_type)
    for limit, value in limits.items():
        _compare_reported_time(f'dut/{clock} {limit}', value, expected[limit], error_type)


def _run_sta(work, label, std_pair, macro_pair, contract, probe):
    loading = read_liberty(std_pair) + read_liberty(macro_pair)
    differences, count, _ = _probe_timing(work, label, loading, contract, probe, tool='sta')
    return differences, count


def _probe_timing(work, label, loading, contract, probe, *, tool, constraints=None, limits=None, cwd=None):
    script = work / f'{label}.tcl'
    lines, expected, checks = _queries(contract, probe, report_margins=constraints is not None)
    clock = contract.data['sample']['pin']
    link = f'read_verilog {quote(work.resolve() / "probe.v")}\nlink_design probe\n'
    if tool == 'openroad':
        link += ('set dut [[ord::get_db_block] findInst dut]\n'
                 'set master [$dut getMaster]\n'
                 'puts "MACRO_LINK [$master getName] [$master isBlock]"\n')
    clock_report = 'report_check_types -min_period -min_pulse_width -max_count 20 -verbose -digits 9\n'
    create_clock = f'create_clock -name probe_clk -period 1 -waveform {{0 0.4}} [get_ports {clock}]\n'
    script.write_text(loading + link + create_clock + _PROBE_SETUP + clock_report
                      + _MARGIN_REPORT + '\n'.join([*lines, 'exit', '']), encoding='ascii')
    log = work / f'{label}.log'
    result = command([executable(tool), '-exit', script.resolve()], log,
                     mode='timing-query', cwd=cwd or work,
                     timeout=OPENROAD_HANG_GUARD_S if tool == 'openroad' else TIMING_HANG_GUARD_S)
    error_type = AssertionError if contract.data['version'] == 1 else ValueError
    _require(clean(result, allow_readline=tool == 'sta'), lambda: f'{tool} diagnostic in {log.name}', error_type)
    if tool == 'openroad':
        linked = re.findall(r'^MACRO_LINK (.+)$', result.stdout, flags=re.M)
        assert linked == [f'{contract.data["master"]} 1'], f'{label}: SRAM block link differs: {linked}'
    if limits is not None:
        _check_clock_limits(result.stdout, clock, limits, error_type=error_type)
    if constraints is not None:
        _check_margins(result.stdout, checks, constraints, error_type=error_type)
    rows = re.findall(r'^PATH (.+) (\d+)$', result.stdout, flags=re.M)
    if len(rows) != len(expected) or {name for name, _ in rows} != expected.keys():
        raise error_type(f'{label}: incomplete or duplicate OpenSTA path reports')
    differences = {name: f'{"unexpected" if int(count) else "missing"} path: {name}'
                   for name, count in rows if bool(int(count)) != expected[name]}
    return differences, len(rows), result.stdout


def _write_fixtures(work, contract):
    work.mkdir()
    measurements = {}
    for corner in CORNERS:
        records = tuple(fixture(contract, corner, view) for view in ('min', 'max'))
        files = emit_pair(*records, contract=contract)
        for name, text in files.items():
            (work / name).write_text(text, encoding='ascii')
        measurements[corner] = records
    write_fixture_record(work, contract)
    return measurements


def _write_synthetic_release(destination, fixture_directory, measurements, contract):
    record = release_record(measurements, contract=contract,
                            freeze_sha256=digest(b'synthetic freeze'),
                            collection_sha256=digest(b'synthetic collection'))
    record['provenance'] = SYNTHETIC
    destination.mkdir()
    write_json(destination / 'record.json', record)
    record = json.loads((destination / 'record.json').read_bytes(), object_pairs_hook=_unique_fields)
    for name, raw in regenerate_release(record, contract=contract).items():
        assert raw == (fixture_directory / name).read_bytes(), f'{name}: regeneration differs from fixture'
        (destination / name).write_bytes(raw)
    return record


def _release_kit(kit):
    from generators.digital.stdcells.lef import generate as cells_lef
    from generators.digital.techlef.generate import generate as tech_lef
    from generators.klayout.pdk import install_inputs

    install_inputs(kit)
    copytree(ROOT / 'liberty', kit / LIBERTY_PATH)
    for name, generate in (
        ('libs.tech/lef/zpdk45.tech.lef', tech_lef),
        ('libs.ref/zpdk45_std/lef/zpdk45_std.lef', cells_lef),
    ):
        path = kit / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(generate(), encoding='ascii')


def _load_trace(corner, tool):
    # Report the completion code even when the loader catches a read error.
    start = f'''
proc report_load {{tag corner command code result operation}} {{
    puts [join [concat [list $tag $corner] [lrange $command 1 end] [list $code]] "\\t"]
}}
'''
    commands = {'read_liberty': _LOAD_TRACE}
    if tool == 'openroad':
        commands['read_lef'] = _LEF_TRACE
    stop = ''
    for name, tag in commands.items():
        action = f'execution ::{name} leave [list report_load {tag} {corner}]\n'
        start += 'trace add ' + action
        stop += 'trace remove ' + action
    return start, stop


def _traced_calls(stdout, tag):
    return [tuple(line.split('\t')[1:]) for line in stdout.splitlines() if line.startswith(f'{tag}\t')]


def _probe_release_loader(work, label, loader, corner, contract, probe, *, tool, constraints=None, limits=None):
    start, stop = _load_trace(corner, tool)
    loading = start + f'source {quote(loader)}\nzpdk45::load_sram {corner}\n' + stop
    return _probe_timing(work, label, loading, contract, probe, tool=tool,
                         constraints=constraints, limits=limits, cwd=ROOT.parent)


def _check_load_calls(label, expected, actual):
    missing = sorted((expected - actual).elements())
    unexpected = sorted((actual - expected).elements())
    if missing or unexpected:
        raise AssertionError(f'{label}: Liberty loads differ. Missing {_relative_calls(missing)}, '
                             f'unexpected {_relative_calls(unexpected)}')


def _relative_calls(calls):
    def relative(arg):
        path = Path(arg)
        if path.is_relative_to(ROOT):
            return path.relative_to(ROOT).as_posix()
        return path.name if path.is_absolute() else arg

    return [tuple(relative(arg) for arg in call) for call in calls]


def _loader_faults(loader, macro_pair):
    text = loader.read_text(encoding='ascii')
    early, late = macro_pair
    bindings = [line for line in text.splitlines(keepends=True)
                if line.startswith('  dict set sram_macros ') and f'/{early.name}}}' in line]
    if bindings:
        line, = bindings
        prefix, _, pair = line.partition(' {')
        minimum, maximum = re.findall(r'\{[^}]+\} [0-9a-f]{64}', pair)
        assert f'/{early.name}}}' in minimum and f'/{late.name}}}' in maximum
        return {
            'swapped-pair': text.replace(line, f'{prefix} {{{maximum} {minimum}}}\n', 1),
            'missing-view': text.replace(line, '', 1),
        }

    early_line, = (line for line in text.splitlines(keepends=True)
                   if 'read_liberty -min ' in line and early.name in line)
    late_line, = (line for line in text.splitlines(keepends=True)
                  if 'read_liberty -max ' in line and late.name in line)
    return {
        'swapped-pair': text.replace(early_line, early_line.replace(' -min ', ' -max ', 1), 1)
                            .replace(late_line, late_line.replace(' -max ', ' -min ', 1), 1),
        'missing-view': text.replace(early_line, '', 1),
    }


def _macro_load_path(path):
    path = Path(path)
    library = path.parent.parent
    if not library.is_symlink():
        return path
    kit = library.parent.parent.resolve(strict=True)
    target = kit / _generation_alias(library)
    expected = target / path.relative_to(library)
    if library.resolve(strict=True) != target or path.resolve(strict=True) != expected:
        raise ValueError(f'{path.name}: SRAM view does not resolve to its generation path')
    return expected


def _liberty_calls(standard, macro):
    calls = {}
    for corner in CORNERS:
        pair = standard.timing(corner)
        macro_paths = tuple(map(_macro_load_path, macro[corner]))
        views = (macro_paths,) if len(pair) == 1 else (pair, macro_paths)
        calls[corner] = Counter((corner, f'-{view}', str(path), '0')
                                for paths in views for view, path in zip(_VIEWS, paths, strict=True))
        if len(pair) == 1:
            calls[corner][corner, str(pair[0]), '0'] += 1
    return calls


def _lef_calls(kit, corner, contract):
    tech = kit / 'libs.tech/lef/zpdk45.tech.lef'
    std = kit / 'libs.ref/zpdk45_std/lef/zpdk45_std.lef'
    macro = kit / contract.data['library'] / 'lef' / (contract.data['master'] + '.lef')
    return [(corner, str(path), '0') for path in (tech, std, _macro_load_path(macro))]


def _check_installed_probes(work, kit, standard, macro, contract, probe, constraints, limits, *, opensta_only=False):
    loader = kit / 'libs.tech/openroad/zpdk45_sram.tcl'
    expected_calls = None if opensta_only else _liberty_calls(standard, macro)

    def query(pair):
        tool, corner = pair
        label = f'release-{tool}-{corner}'
        options = dict(tool=tool, constraints=constraints[corner], limits=limits[corner])
        if opensta_only:
            loading = read_liberty(standard.timing(corner)) + read_liberty(macro[corner])
            differences, count, _ = _probe_timing(work, label, loading, contract, probe, **options)
            if differences:
                raise ValueError(f'{label}: ' + ', '.join(differences.values()))
            return count
        differences, count, stdout = _probe_release_loader(work, label, loader, corner, contract, probe, **options)
        _check_load_calls(label, expected_calls[corner], Counter(_traced_calls(stdout, _LOAD_TRACE)))
        if tool == 'openroad':
            lefs = _traced_calls(stdout, _LEF_TRACE)
            assert lefs == _lef_calls(kit, corner, contract), (
                f'{label}: ordered LEF loads differ: {_relative_calls(lefs)}')
        assert not differences, f'{label}: ' + ', '.join(differences.values())
        return count

    if opensta_only:
        return sum(query(('sta', corner)) for corner in macro)
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        return sum(pool.map(query, _TOOL_CORNERS))


def _check_loader_controls(work, loader, expected_calls, macro, contract, probe):
    refusals = {}
    kit = loader.parents[2]
    family = (kit / contract.data['library']).is_symlink()

    def reject_loads(fault, script, corner):
        label = f'release-{fault}'
        control = loader.with_name(f'{label}.tcl')
        control.write_text(script, encoding='ascii')
        _, _, stdout = _probe_release_loader(work, label, control, corner, contract, probe, tool='sta')
        calls = Counter(_traced_calls(stdout, _LOAD_TRACE))
        try:
            _check_load_calls(label, expected_calls[corner], calls)
        except AssertionError as exc:
            return str(exc)
        else:
            raise AssertionError(f'{label}: expected refusal for incorrect Liberty loads')

    def refuse_before_load(fault, script_loader, corner, expected):
        control = work / f'release-{fault}.tcl'
        start, stop = _load_trace(corner, 'sta')
        control.write_text(start + f'source {quote(script_loader)}\n'
                           f'if {{[catch {{zpdk45::load_sram {corner}}} reason]}} {{puts $reason}}\n'
                           + stop + 'exit\n', encoding='ascii')
        result = command([executable('sta'), '-exit', control.name],
                         control.with_suffix('.log'), mode='loader-refusal', cwd=work,
                         timeout=LOADER_HANG_GUARD_S)
        assert clean(result, allow_readline=True) and expected in result.stdout.splitlines(), (
            f'{fault}: SRAM loader did not give the expected diagnostic')
        assert not _traced_calls(result.stdout, _LOAD_TRACE), f'{fault}: Liberty was loaded before refusal'
        refusals[fault] = expected

    for fault, script in _loader_faults(loader, macro['tt']).items():
        if family and fault == 'missing-view':
            control = loader.with_name('release-missing-view.tcl')
            control.write_text(script, encoding='ascii')
            master = contract.data['master']
            refuse_before_load(fault, control, 'tt', f'Missing SRAM Liberty corner: {master} tt')
        else:
            refusals[fault] = reject_loads(fault, script, 'tt')

    early, _ = macro['ff']
    script = loader.read_text(encoding='ascii')
    missing = _macro_load_path(early).with_suffix('.missing.lib')
    failed_read = f'catch {{read_liberty -min {quote(missing)}}}'
    if family:
        load = 'read_liberty -$side $path'
        replacement = (f'if {{[file tail $path] eq {quote(early.name)}}} {{ {failed_read} }}'
                       f' else {{ {load} }}')
    else:
        load, = (line for line in script.splitlines() if 'read_liberty -min ' in line and early.name in line)
        replacement = f'      {failed_read}'
    caught = script.replace(load, replacement, 1)
    reason = reject_loads('failed-read', caught, 'ff')
    failed = ('ff', '-min', str(missing), '1')
    assert repr(_relative_calls([failed])[0]) in reason, f'Expected failed FF minimum read, got {reason}'
    refusals['failed-read'] = reason

    refuse_before_load('unknown-corner', loader, 'invalid', 'Unknown SRAM Liberty corner: invalid')
    faults = Path(mkdtemp(prefix='loader-controls-', dir=work))
    damaged = copytree(kit, faults / 'damaged kit', symlinks=True)
    damaged_loader = damaged / loader.relative_to(kit)
    early, late = (damaged / _macro_load_path(path).relative_to(kit) for path in macro['tt'])
    reported_path = early.relative_to(damaged) if family else early
    binding = 'installed binding' if family else 'record.json'
    early_bytes, late_bytes = early.read_bytes(), late.read_bytes()
    early.unlink()
    refuse_before_load('missing-file', damaged_loader, 'tt', f'{reported_path}: missing Liberty view')
    early.write_bytes(late_bytes)
    late.write_bytes(early_bytes)
    refuse_before_load('swapped-files', damaged_loader, 'tt', f'{reported_path}: SHA-256 differs from {binding}')
    if family:
        power_only = f'/* {POWER_MARKER}: analysis only */\n'.encode('ascii')
        early.write_bytes(power_only)
        text = damaged_loader.read_text(encoding='ascii')
        damaged_loader.write_text(text.replace(digest(early_bytes), digest(power_only), 1), encoding='ascii')
        refuse_before_load('power-only', damaged_loader, 'tt', f'{early}: {REFUSAL}')
    return refusals


def _guide_blocks(guide):
    source = guide.read_text(encoding='utf-8')
    section = re.search(r'^## Use an explicit SRAM instance\n(.*?)(?=^## |\Z)', source, re.M | re.S)
    assert section, f'{guide.name}: missing explicit SRAM example'
    blocks = {}
    for language in ('verilog', 'tcl'):
        matches = re.findall(rf'^```{language}\n(.*?)^```$', section[1], re.M | re.S)
        assert len(matches) == 1, f'{guide.name}: expected one SRAM {language} block'
        blocks[language] = matches[0]
    return blocks['verilog'], blocks['tcl']


def _check_guide(work, kit, guide, standard, macro, contract):
    verilog, tcl = _guide_blocks(guide)
    (work / 'sram_example.v').write_text(verilog, encoding='ascii')
    expected_calls = _liberty_calls(standard, macro)

    # Stop before launching another guide query if a command times out or fails.
    for tool, corner in _TOOL_CORNERS:
        label = f'guide-{tool}-{corner}'
        start, stop = _load_trace(corner, tool)
        example, replaced = re.subn(r'^(zpdk45::load_sram )tt$', rf'\g<1>{corner}', tcl, flags=re.M)
        assert replaced == 1, f'{guide.name}: expected one documented tt loader call'
        script = work / f'{label}.tcl'
        script.write_text(f'set env(ZPDK45_KIT) {quote(kit)}\n' + start + example + stop + 'exit\n',
                          encoding='ascii')
        result = command([executable(tool), '-exit', script.resolve()], work / f'{label}.log',
                         mode='loader-guide', cwd=ROOT.parent,
                         timeout=OPENROAD_HANG_GUARD_S if tool == 'openroad' else LOADER_HANG_GUARD_S)
        assert clean(result, allow_readline=tool == 'sta'), f'{label}: tool diagnostic'
        _check_load_calls(label, expected_calls[corner], Counter(_traced_calls(result.stdout, _LOAD_TRACE)))
        if tool == 'openroad':
            assert _traced_calls(result.stdout, _LEF_TRACE) == _lef_calls(kit, corner, contract), (
                f'{label}: guide LEF loads differ')
        reports = re.split(r'^Path Type: (min|max)\s*$', result.stdout, flags=re.M)
        read_paths = {bound for bound, report in zip(reports[1::2], reports[2::2], strict=True)
                      if f'({contract.data["master"]})' in report}
        assert read_paths == set(_VIEWS), f'{label}: guide did not report both SRAM read paths'


def _fixture_constraints(measurements):
    return {corner: {view: {(arc, kind): table[0][0]
                            for arc, kinds in record.tables.items()
                            for kind, table in kinds.items() if kind.endswith('_constraint')}
                     for view, record in zip(_VIEWS, pair, strict=True)}
            for corner, pair in measurements.items()}


def _check_release_loader(work, fixtures, source, measurements, contract, probe):
    release = fixtures / 'synthetic-release'
    _write_synthetic_release(release, source, measurements, contract)
    kit = fixtures / 'kit'
    _release_kit(kit)
    _install_views(kit, release, provenance=SYNTHETIC)
    moved = kit.rename(fixtures / 'relocated kit')
    standard = read(moved / LIBERTY_PATH)
    macro = read_release_pairs(moved / contract.data['library'] / 'liberty', contract, provenance=SYNTHETIC)
    _compare_measurements(macro, measurements, contract)
    total = _check_installed_probes(work, moved, standard, macro, contract, probe,
                                    _fixture_constraints(measurements),
                                    {corner: pair[0].clock_limits for corner, pair in measurements.items()})
    refusals = _check_loader_controls(work, moved / 'libs.tech/openroad/zpdk45_sram.tcl',
                                       _liberty_calls(standard, macro), macro, contract, probe)
    return total, refusals


def _compare_measurements(pairs, measurements, contract):
    for corner, pair in pairs.items():
        for view, path, record in zip(_VIEWS, pair, measurements[corner], strict=True):
            parsed = read_library(path.read_text(encoding='ascii'), corner, view, contract=contract)
            assert parsed == record, f'{path.name}: persisted measurements differ'


@dataclass(frozen=True)
class SampleValues:
    propagation: dict[tuple[Arc, str, float, float], float]
    constraints: dict[tuple[Arc, str], float]
    clock_limits: dict[str, float]
    capacitances: dict[tuple[str, str], float]
    leakage_uw: float


def _reduce_samples(rows, contract, *, propagation_bounds=()):
    """Derive installed values directly from case receipts, in ns, pF and µW."""
    reads, constraints, clocks, caps, leakage = (defaultdict(list) for _ in range(5))
    clock = contract.data['sample']['pin']
    edge = contract.data['sample']['edge']
    modes = {mode['name']: mode['when'] for mode in contract.data['modes']}
    roles = {port['role']: port['name'] for port in contract.data['ports_in_order']}
    cs, we = roles['select'], roles['write_enable']
    inventory = arc_tables(contract)
    following = contract.data['version'] != 1

    def observation(value, label, *, signed=False):
        assert type(value) in (float, int) and isfinite(value) and (signed or value > 0), (
            f'{label}: invalid sample value {value!r}')
        return value

    for row in rows:
        case = row['case']
        corner, kind = case['corner'], case['kind']
        assert corner in CORNERS, f'Unknown sample corner {corner!r}'
        if kind == 'read':
            for pin, timing in row['evidence']['timing'].items():
                arc = Arc(pin, clock, f'{edge}_edge', modes['read'])
                direction = timing['edge']
                for quantity, table in (('delay_ps', f'cell_{direction}'),
                                        ('transition_ps', f'{direction}_transition')):
                    key = (arc, table, case['clock_ps'], case['load_ff'])
                    _require(table in inventory.get(arc, ()), lambda: f'{corner}: unexpected read sample {key}')
                    reads[corner, key].append(observation(timing[quantity], (corner, key, quantity)))
                if following:
                    neighbor = neighbor_read_timing(timing)
                    if neighbor is not None:
                        direction, delay, transition = neighbor
                        for table, value in ((f'cell_{direction}', delay), (f'{direction}_transition', transition)):
                            key = (arc, table, case['clock_ps'], case['load_ff'])
                            _require(table in inventory.get(arc, ()), lambda: f'{corner}: unexpected read sample {key}')
                            reads[corner, key].append(observation(value, (corner, key)))
        elif kind in ('setup', 'hold'):
            pin, mode = case['pin'], case['mode']
            if pin == cs and mode in ('read', 'write'):
                when = ''
            elif pin == we and mode == 'selected':
                when = cs
            else:
                when = modes[mode]
            arc = Arc(pin, clock, f'{kind}_{edge}', when)
            table = f'{case["direction"]}_constraint'
            key = arc, table
            assert table in inventory.get(arc, ()), f'{corner}: unexpected constraint sample {case}'
            constraints[corner, key].append(observation(row['pass_ps'], (corner, key), signed=True))
        elif kind == 'clock':
            limit = case['pin']
            assert limit in contract.data['timing']['clock_limits'], f'{corner}: unknown clock limit {limit}'
            if limit != 'minimum_period' or 'read' in case['mode'].split('/'):
                clocks[corner, limit].append(observation(row['pass_ps'], (corner, limit)))
        elif kind == 'capacitance':
            key = case['pin'], case['direction']
            caps[corner, key].append(observation(row['evidence']['capacitance_ff'], (corner, key)))
        elif kind == 'standby':
            leakage[corner].append(observation(row['evidence']['leakage_uw'], (corner, kind)))
        else:
            assert kind == 'replay', f'{corner}: unknown sample kind {kind!r}'

    for entry in propagation_bounds:
        corner, pin, direction, slew, load, quantity = entry['point']
        arc = Arc(pin, clock, f'{edge}_edge', modes['read'])
        table = {'delay_ps': f'cell_{direction}', 'transition_ps': f'{direction}_transition'}[quantity]
        key = arc, table, slew, load
        reads[corner, key] = [observation(entry[side]['value'], (corner, key)) for side in ('earliest', 'latest')]

    def converted(groups, corner, select):
        return {key: select(values) / 1000 for (c, key), values in groups.items() if c == corner}

    result = {}
    for corner in CORNERS:
        edges = converted(caps, corner, max)
        pin_caps = {(pin, f'{edge}_capacitance'): value for (pin, edge), value in edges.items()}
        for pin in {pin for pin, _ in edges}:
            pin_caps[pin, 'capacitance'] = max(edges[pin, 'rise'], edges[pin, 'fall'])
        checks, limits = converted(constraints, corner, max), converted(clocks, corner, max)
        maximum_leakage = max(leakage[corner])
        result[corner] = {view: SampleValues(converted(reads, corner, select), checks, limits,
                                            pin_caps, maximum_leakage)
                          for view, select in (('min', min), ('max', max))}
    return result


def _installed_values(measurements):
    """Index the parsed Liberty numbers with the same identities as the case receipts."""
    grid = GRIDS['final']
    propagation, constraints, caps = {}, {}, {}
    for arc, tables in measurements.tables.items():
        for kind, rows in tables.items():
            if kind.endswith('_constraint'):
                (value,), = rows
                constraints[arc, kind] = value
            else:
                for slew, row in zip(grid.slews_ps, rows, strict=True):
                    for load, value in zip(grid.loads_ff, row, strict=True):
                        propagation[arc, kind, slew, load] = value
    for pin, (rise, fall) in measurements.input_capacitance.items():
        caps[pin, 'rise_capacitance'] = rise
        caps[pin, 'fall_capacitance'] = fall
        caps[pin, 'capacitance'] = max(rise, fall)
    return SampleValues(propagation, constraints, measurements.clock_limits, caps, measurements.leakage_power)


def _compare_sample_values(label, actual, expected):
    def compare(quantity, value, measured):
        _require(value == measured, lambda: f'{label}: {quantity}: expected {measured}, got {value}', AssertionError)

    for field in ('propagation', 'constraints', 'clock_limits', 'capacitances'):
        installed, measured = getattr(actual, field), getattr(expected, field)
        if installed.keys() != measured.keys():
            raise AssertionError(
                f'{label}: {field} inventory differs. Missing {sorted(measured.keys() - installed.keys(), key=str)}, '
                f'unexpected {sorted(installed.keys() - measured.keys(), key=str)}')
        for key, value in installed.items():
            compare(f'{field} {key}', value, measured[key])
    compare('leakage_uw', actual.leakage_uw, expected.leakage_uw)


def _record_faults(work, source, pairs, contract):
    early, late = (path.name for path in pairs['tt'])
    slow = pairs['ss'][0]

    def copy(label):
        return copytree(source, work / label)

    missing = copy('missing-file')
    (missing / early).unlink()
    yield missing, f'{early}: missing or not a regular file'

    alternate = work / 'alternate-contract.json'
    alternate.write_bytes(CONTRACT_PATH.read_bytes() + b'\n')
    stale = work / 'stale-contract'
    _write_fixtures(stale, load_contract(alternate))
    yield stale, 'record.json: stale SRAM fixture contract_sha256'

    for label in ('duplicate-binding', 'stale-grid', 'swapped-bindings', 'unsafe-filename', 'wrong-corner'):
        folder = copy(label)
        receipt = folder / 'record.json'
        record = json.loads(receipt.read_text(encoding='utf-8'), object_pairs_hook=_unique_fields)
        entries = {entry['filename']: entry for entry in record['files']}
        entry = entries[early]
        if label == 'duplicate-binding':
            record['files'].append(entry.copy())
            expected = f'record.json: duplicate tt/min binding for {early!r}'
        elif label == 'stale-grid':
            record['grid']['slews_ps'].reverse()
            expected = 'record.json: stale SRAM fixture grid'
        elif label == 'swapped-bindings':
            entry['view'], entries[late]['view'] = entries[late]['view'], entry['view']
            expected = f'record.json: tt/max binding expects {late}, got {early}'
        elif label == 'unsafe-filename':
            entry['filename'] = f'../{early}'
            expected = f'record.json: unsafe filename {entry["filename"]!r} for tt/min'
        else:
            wrong = slow.read_bytes()
            (folder / early).write_bytes(wrong)
            entry['sha256'] = digest(wrong)
            expected = f'{early}: tt/min: Expected SRAM library {Path(early).stem}, got {(slow.stem,)}'
        write_json(receipt, record)
        yield folder, expected

    swapped = copy('swapped-views')
    early_bytes, late_bytes = ((swapped / name).read_bytes() for name in (early, late))
    (swapped / early).write_bytes(late_bytes)
    (swapped / late).write_bytes(early_bytes)
    write_fixture_record(swapped, contract)
    yield swapped, f'{early}: tt/min: Expected SRAM library {Path(early).stem}, got {(Path(late).stem,)}'

    mixed = copy('mixed-pair')
    measurement = fixture(contract, 'tt', 'min')
    kind = 'cell_rise'
    arc = next(arc for arc, tables in measurement.tables.items() if kind in tables)
    row, *remaining = measurement.tables[arc][kind]
    delay = round(row[0] - 0.01, 9)  # Project value for a second synthetic emission.
    tables = {**measurement.tables[arc], kind: ((delay, *row[1:]), *remaining)}
    faster = replace(measurement, tables={**measurement.tables, arc: tables})
    (mixed / late).write_text(emit_pair(faster, faster, contract=contract)[late], encoding='ascii')
    write_fixture_record(mixed, contract)
    yield mixed, f'tt: {early} and {late}: {arc} {kind}[0,0]: min delay exceeds max delay'

    changed = copy('changed-timing')
    path = changed / early
    before = path.read_text(encoding='ascii')
    period = _CLOCK_LIMITS['minimum_period']
    changed_period = period + 0.01  # Project value for a valid timing edit.
    after = before.replace(f'values ("{period:g}");', f'values ("{changed_period:g}");', 1)
    parsed = read_library(after, 'tt', 'min', contract=contract)
    assert parsed.clock_limits['minimum_period'] == changed_period, f'{early}: timing edit did not apply'
    path.write_text(after, encoding='ascii')
    yield changed, f'{early}: SHA-256 differs from record.json'


def _check_record_controls(work, source, pairs, contract):
    refusals = {}
    for folder, expected in _record_faults(work, source, pairs, contract):
        try:
            read_fixture_pairs(folder)
        except ValueError as exc:
            assert str(exc) == expected, f'{folder.name}: expected {expected!r}, got {str(exc)!r}'
            refusals[folder.name] = str(exc)
        else:
            raise AssertionError(f'{folder.name}: expected refusal {expected!r}')
    return refusals


def _check_controls(work, standard, macro, contract, probe):
    modes = {mode['name']: mode['when'] for mode in contract.data['modes']}
    bit = next(iter(probe.captures))
    fault_pairs = {'missing-read': [], 'write-output': []}
    for path in macro:
        faults = output_arc_faults(path.read_text(encoding='ascii'), bit, modes['read'], modes['write'])
        for label, text in faults.items():
            fault = work / f'{label}-{path.name}'
            fault.write_text(text, encoding='ascii')
            fault_pairs[label].append(fault)

    edge = 'rise' if contract.data['sample']['edge'] == 'rising' else 'fall'
    controls = {}
    for label, (mode, outcome) in {'missing-read': ('read', 'missing'),
                                   'write-output': ('write', 'unexpected')}.items():
        differences, _ = _run_sta(work, label, standard, tuple(fault_pairs[label]), contract, probe)
        expected = {f'{mode} output {bit} {bound}_{transition} {edge}'
                    for bound in ('min', 'max') for transition in ('rise', 'fall')}
        if differences != {name: f'{outcome} path: {name}' for name in expected}:
            if contract.data['version'] == 1:
                raise AssertionError(f'{label}: expected only {outcome} {mode} paths at {bit}, got {differences}')
            raise ValueError(f'{label}: expected four {outcome} {mode} paths at {bit}, got {differences}')
        controls[label] = list(differences.values())
    return controls


def run(work):
    """Retain the frame's synthetic check and its fixture receipt controls."""
    contract = load_contract()
    standard = read(ROOT / 'liberty')
    fixtures = Path(mkdtemp(prefix='fixtures-', dir=work))
    source = fixtures / 'emitted'
    measurements = _write_fixtures(source, contract)
    macro = read_fixture_pairs(copytree(source, fixtures / 'relocated'))
    _compare_measurements(macro, measurements, contract)
    refusals = _check_record_controls(fixtures, source, macro, contract)
    probe = probe_netlist(contract)
    (work / 'probe.v').write_text(probe.source, encoding='ascii')
    total = 0
    for corner, pair in macro.items():
        differences, count = _run_sta(work, corner, standard.timing(corner), pair, contract, probe)
        assert not differences, f'{corner}: ' + ', '.join(differences.values())
        total += count
    controls = _check_controls(work, standard.timing('tt'), macro['tt'], contract, probe)
    loader_paths, loader_refusals = _check_release_loader(work, fixtures, source, measurements, contract, probe)
    write_json(work / 'observations.json', dict(contract_sha256=contract.sha256, controls=controls,
                                               record_refusals=refusals, loader_refusals=loader_refusals))
    version = command([executable('sta'), '-version'], work/'version.log',
                      mode='version', timeout=VERSION_HANG_GUARD_S).stdout.strip()
    return dict(counts=dict(liberty_views=2 * len(macro), path_queries=total,
                            release_loader_path_queries=loader_paths,
                            clock_limits=len(_CLOCK_LIMITS) * len(macro),
                            negative_controls=len(controls) + len(refusals) + len(loader_refusals)),
                tool_versions=dict(opensta=version))


def qualify_installed(work, kit, freeze, collection, guide):
    """Qualify one installed measured kit against the exact accepted handoff."""
    work, kit = _relocate(work, kit)
    contract, _ = verify_views(kit)
    directory = kit / contract.data['library'] / 'liberty'
    macro = read_release_pairs(directory, contract)
    record = json.loads((directory / 'record.json').read_bytes(), object_pairs_hook=_unique_fields)
    freeze_sha256 = digest(freeze.read_bytes())
    collection_bytes = collection.read_bytes()
    collection_sha256 = digest(collection_bytes)
    for name, sha256 in (('freeze', freeze_sha256), ('collection', collection_sha256)):
        assert sha256 == record[name + '_sha256'], f'Installed {name} SHA-256 differs from the handoff'
    data = json.loads(collection_bytes, object_pairs_hook=_unique_fields)
    assert (data['complete'] is True and not data['missing'] and not data['refused']
            and data['completed_cases'] == data['expected_cases'] == len(data['samples']) == 4680), (
        'Incomplete SRAM timing collection')

    expected = _reduce_samples(data['samples'], contract)
    counts = _installed_queries(work, kit, guide, macro, contract, expected, freeze_sha256, collection_sha256)
    from checks.sram.timing.replay import qualify_replay

    return _timing_result(work, counts, qualify_replay(work, kit, freeze, collection))


def _relocate(work, kit):
    work = Path(mkdtemp(prefix='installed-', dir=work))
    staging = copytree(kit, work / 'kit', symlinks=True)
    return work, staging.rename(work / 'relocated kit')


def _installed_queries(work, kit, guide, macro, contract, expected, freeze_sha256, collection_sha256):
    for corner, pair in macro.items():
        for view, path in zip(_VIEWS, pair, strict=True):
            parsed = read_library(path.read_text(encoding='ascii'), corner, view, contract=contract, measured=True)
            _compare_sample_values(path.name, _installed_values(parsed), expected[corner][view])

    standard = read(kit / LIBERTY_PATH)
    probe = probe_netlist(contract)
    (work / 'probe.v').write_text(probe.source, encoding='ascii')
    constraints = {corner: {view: values.constraints for view, values in pair.items()}
                   for corner, pair in expected.items()}
    limits = {corner: pair['max'].clock_limits for corner, pair in expected.items()}
    path_count = _check_installed_probes(work, kit, standard, macro, contract, probe, constraints, limits)
    _check_guide(work, kit, guide, standard, macro, contract)
    controls = _check_controls(work, standard.timing('tt'), macro['tt'], contract, probe)
    loader_refusals = _check_loader_controls(work, kit / 'libs.tech/openroad/zpdk45_sram.tcl',
                                             _liberty_calls(standard, macro), macro, contract, probe)
    write_json(work / 'observations.json', dict(freeze_sha256=freeze_sha256, collection_sha256=collection_sha256,
                                               controls=controls, loader_refusals=loader_refusals))

    return dict(liberty_views=2 * len(macro), path_queries=path_count,
                negative_controls=len(controls) + len(loader_refusals))


def _timing_result(work, counts, replay, *, expected_replays=30):
    if replay['counts']['replay_decks'] != expected_replays:
        raise ValueError(f'Expected {expected_replays} fresh SRAM replay decks')
    versions = {name: command([executable(tool), '-version'], work/f'{tool}-version.log',
                             mode='version',
                             timeout=(OPENROAD_HANG_GUARD_S if tool == 'openroad'
                                      else VERSION_HANG_GUARD_S)).stdout.strip()
                for name, tool in (('opensta', 'sta'), ('openroad', 'openroad'))}
    return dict(counts=counts | replay['counts'], tool_versions=versions | replay['tool_versions'],
                worst_abs_differences_ps=replay['worst_abs_differences_ps'],
                replay_process_budget=replay['replay_process_budget'],
                replay_wall_seconds=replay['replay_wall_seconds'])


def _reduce_release_bounds(bounds, contract):
    rows = [dict(case=winner['case'], pass_ps=winner['value'])
            for entry in bounds['constraints'] for winner in (entry['most_restrictive'],)]
    return _reduce_samples(rows + bounds['power'], contract, propagation_bounds=bounds['propagation'])


def qualify_member_timing(work, kit, master, release_dir):
    """Probe an SRAM member's six measured-format views with the installed standard cells."""
    kit = Path(kit)
    contract = resolve_member(master)
    _require(contract.data['version'] != 1,
             lambda: f'{master}: member timing qualification requires a version 2 contract')

    directory = Path(release_dir).absolute()
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f'{directory.name}: expected a regular SRAM Liberty directory')
    record_path = directory / 'record.json'
    expected = None
    if record_path.exists() or record_path.is_symlink():
        if record_path.is_symlink() or not record_path.is_file():
            raise ValueError('record.json: expected a regular SRAM Liberty release record')
        record = json.loads(record_path.read_bytes(), object_pairs_hook=_unique_fields)
        provenance = SYNTHETIC if isinstance(record, dict) and record.get('provenance') == SYNTHETIC else MEASURED
        macro = read_release_pairs(directory, contract, provenance=provenance)
        _require('bounds' in record, 'record.json: member timing qualification requires measured evidence')
        expected = _reduce_release_bounds(record['bounds'], contract)
    else:
        macro = {corner: tuple(directory / (library_name(contract, corner, view) + '.lib') for view in _VIEWS)
                 for corner in CORNERS}
        if {path for pair in macro.values() for path in pair} != set(directory.iterdir()):
            raise ValueError('Expected exactly six SRAM member Liberty views')

    parsed_pairs = {}
    for corner, pair in macro.items():
        parsed = []
        for view, path in zip(_VIEWS, pair, strict=True):
            if path.is_symlink() or not path.is_file():
                raise ValueError(f'{path.name}: expected a regular SRAM Liberty view')
            view_data = read_library(path.read_text(encoding='ascii'), corner, view, contract=contract, measured=True)
            if expected is not None:
                _compare_sample_values(path.name, _installed_values(view_data), expected[corner][view])
            parsed.append(view_data)
        check_pair_bounds(*parsed)
        parsed_pairs[corner] = tuple(parsed)

    standard = read(kit.absolute() / LIBERTY_PATH)
    probe = probe_netlist(contract)
    work = Path(work).absolute()
    work.mkdir(parents=True, exist_ok=True)
    (work / 'probe.v').write_text(probe.source, encoding='ascii')
    path_count = _check_installed_probes(
        work, kit, standard, macro, contract, probe, _fixture_constraints(parsed_pairs),
        {corner: pair[1].clock_limits for corner, pair in parsed_pairs.items()}, opensta_only=True)
    controls = _check_controls(work, standard.timing('tt'), macro['tt'], contract, probe)
    version = command([executable('sta'), '-version'], work/'version.log',
                      mode='version', timeout=VERSION_HANG_GUARD_S).stdout.strip()
    return dict(master=master, liberty_views=2 * len(macro), path_queries=path_count,
                negative_controls=len(controls), opensta_version=version)


def qualify_release(work, kit, guide):
    from checks.sram.timing.replay import prepare_release_replay, replay_release

    work, kit = _relocate(work, kit)
    contract, _ = verify_views(kit)
    record, macro, shards = resolve_release(ROOT, kit, contract)
    trials, controls = prepare_release_replay(contract, record, macro, shards)
    expected = _reduce_release_bounds(record['bounds'], contract)
    counts = _installed_queries(work, kit, guide, macro, contract, expected,
                                record['freeze_sha256'], record['collection_sha256'])
    return _timing_result(work, counts, replay_release(work, contract, record, shards, trials, controls))


def run_measured(work):
    try:
        return qualify_release(work, ROOT / 'build/pdk', ROOT / 'docs/guide/digital-flow.md')
    except InvocationTimeout:
        raise
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f'{Path(exc.cmd[0]).name}: timed out after {exc.timeout:g} s') from exc
    except OSError as exc:
        if exc.filename is None:
            raise
        path = Path(exc.filename)
        name = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path.name
        raise OSError(f'{name}: {exc.strerror}') from exc


if __name__ == '__main__':
    sys.exit(main('sram/timing', run_measured))
