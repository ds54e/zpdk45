# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify routed SRAM controller and clock-driver power with scored VCD activity."""

import argparse
from collections import defaultdict
from hashlib import sha256
import json
from math import fsum, isclose, isfinite
from pathlib import Path
import re
import shutil
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python

require_python()

from checks.common import ROOT, command, job_budget, write_json
from checks.digital.routed_power.inputs import POWER_GROUPS, file, timing_only, verify_power_record
from checks.digital.routed_spef.check import READLINE_NOTICE, _annotation, _sections
from checks.digital.routed_spef.reader import read_spef
from checks.digital.sram_ctrl import functional, physical, routed_spef
from generators.digital.flow.scripts import quote, tap_master
from generators.digital.flow.validate import macro_plan
from generators.digital.liberty.config import CORNERS, FINAL_CELLS
from generators.digital.liberty.parse import parse
from generators.digital.library import LIBERTY_PATH
from generators.digital.rcx import routed
from generators.klayout.manifest import executable
from generators.pex import extract

WIRE_CORNER = {'tt': 'typ', 'ss': 'max', 'ff': 'min'}
COMPONENTS = ('internal', 'switching', 'leakage', 'total')
MACRO = physical.INSTANCE
DRIVER = physical.DRIVER_INSTANCE
# Single-precision OpenSTA sums and printed values. The switching comparison
# uses the 1% band of the independent routed digital switching check.
SUM_TOL = 3e-6
SWITCH_TOL = 0.01
MIN_WIRE_DELTA_W = 1e-9


def power_payload(cell):
    return (cell.attrs.get('cell_leakage_power'), cell.children('leakage_power'),
            [(pin.args, pin.children('internal_power')) for pin in cell.children('pin')])


def check_shell(path):
    def has_power(group):
        return (group.name in POWER_GROUPS
                or bool({'cell_leakage_power', 'default_cell_leakage_power'} & group.attrs.keys())
                or any(has_power(child) for child in group.groups))

    lib = parse(path.read_text('ascii'))
    cell, = lib.children('cell')
    if cell.args != (physical.MASTER,):
        raise ValueError('Unexpected master in SRAM timing shell')
    if has_power(lib):
        raise ValueError('Expected the bound SRAM timing shell without power tables')
    voltage = float(lib.attrs['nom_voltage'])
    if lib.attrs['voltage_unit'] != '1V' or not isfinite(voltage) or voltage <= 0:
        raise ValueError('Expected a positive SRAM timing shell nominal voltage in volts')
    return dict(instance=MACRO, master=physical.MASTER, characterized=False,
                status='uncharacterized timing shell', included_in_characterized_total=False,
                power_w=dict.fromkeys(COMPONENTS, 0.0), nom_voltage_v=voltage,
                liberty_sha256=routed.digest(path))


def load_libraries(directory, parent, names, prefix, instances, *, qualification_sha256=None, record_sha256=None):
    source = file(directory / 'power-record.json')
    if record_sha256 is not None:
        verify_power_record(source, record_sha256)
    receipt = json.loads(source.text)
    if receipt.get('schema') != 1:
        raise ValueError('Expected a schema 1 Liberty power receipt')
    if prefix == 'zpdk45_std':
        if (tuple(receipt.get('cells', ())) != names or receipt.get('scope') != 'production'
                or receipt.get('timing_record_sha256') != routed.digest(parent / 'record.json')):
            raise ValueError('Production power receipt differs from the selected timing release')
    else:
        if receipt.get('master') != physical.DRIVER:
            raise ValueError('Expected CLKBUF_X4 power receipt')
        if not qualification_sha256 or receipt.get('qualification_sha256') != qualification_sha256:
            raise ValueError('CLKBUF_X4 power receipt differs from the routed handoff qualification digest')
    expected = {f'{prefix}__{tag}__{view}.lib' for _, _, tag in CORNERS.values()
                for view in ('min', 'max')}
    if receipt.get('files', {}).keys() != expected:
        raise ValueError('Expected all six Liberty power views')
    result = {}
    for corner, (voltage, temperature, tag) in CORNERS.items():
        payloads = []
        for view in ('min', 'max'):
            name = f'{prefix}__{tag}__{view}.lib'
            path = directory / name
            row = receipt['files'][name]
            parent_path = parent / name
            if (row.get('candidate_sha256') != routed.digest(path)
                    or row.get('timing_sha256') != routed.digest(parent_path)):
                raise ValueError(f'Power candidate or timing-parent digest differs for {name}')
            lib = parse(path.read_text('ascii'))
            attrs = lib.attrs
            if (float(attrs['nom_voltage']), float(attrs['nom_temperature']), attrs['time_unit'],
                attrs['capacitive_load_unit'], attrs['voltage_unit'], attrs['leakage_power_unit']) != (
                    voltage, temperature, '1ns', ('1', 'pf'), '1V', '1nW'):
                raise ValueError(f'Incorrect Liberty corner or units in {name}')
            cells = {cell.args[0]: cell for cell in lib.children('cell')}
            if tuple(cells) != names or len(lib.children('cell')) != len(cells):
                raise ValueError(f'Incorrect Liberty cell inventory in {name}')
            power = {master: power_payload(cell) for master, cell in cells.items()}
            for master in set(instances) & cells.keys():
                scalar, leakage, pins = power[master]
                # Physical-only tap cells have no signal pins or power model.
                if pins and not leakage and scalar is None:
                    raise ValueError(f'Missing leakage model for {master} in {name}')
                if (any(pin.children('timing') for pin in cells[master].children('pin'))
                        and not any(groups for _, groups in pins)):
                    raise ValueError(f'Missing internal power model for {master} in {name}')
            payloads.append((lib.children('power_lut_template'), power))
            if timing_only(lib) != timing_only(parse(parent_path.read_text('ascii'))):
                raise ValueError(f'Power candidate timing differs from the parent for {name}')
        if payloads[0] != payloads[1]:
            raise ValueError(f'Minimum and maximum Liberty power payloads differ at {corner}')
        # A single late timing view defines slew and load; both views have
        # identical power payloads and were validated above.
        result[corner] = path
    return result


def load_driver_libraries(directory, qualification, instances, *, record_sha256=None):
    def reject_constant(value):
        raise ValueError(f'Invalid JSON constant {value}')

    raw = qualification.read_bytes()
    try:
        text = raw.decode('utf-8')
        receipt = json.loads(text, parse_constant=reject_constant)
    except ValueError as exc:
        raise ValueError(f'Invalid JSON in the CLKBUF_X4 handoff {qualification.name}: {exc}') from exc
    if not isinstance(receipt, dict):
        raise ValueError(f'Expected a JSON object in the CLKBUF_X4 handoff {qualification.name}')
    digest = sha256(raw).hexdigest()
    libraries = load_libraries(directory, qualification.parent / 'liberty', (physical.DRIVER,),
                               'zpdk45_clock_driver', instances, qualification_sha256=digest,
                               record_sha256=record_sha256)
    return libraries, digest


def load_spef(folder, inventory, binding, label, summary):
    route_inputs, flow_sha, kit_sha, _ = binding
    selector = routed_spef.CORNERS[label]
    receipt = routed.validate_output(folder, inventory, flow_sha, selector)
    path = folder / 'routed.spef'
    if (receipt['route_inputs'] != route_inputs or receipt['selected_kit_files'] != kit_sha
            or summary.get('selector') != selector or summary.get('spef_sha256') != receipt['spef_sha256']
            or summary.get('extraction_receipt_sha256') != routed.digest(folder / 'extraction.json')):
        raise ValueError('SPEF digest or inputs differ from the routed SPEF result')
    return path, read_spef(path.read_text('ascii'))


def zero_spef(text):
    """Remove ground and mutual capacitors while preserving all resistive networks."""
    text, nets = re.subn(r'^(\*D_NET \S+) \S+$', r'\1 0', text, flags=re.M)
    text, caps = re.subn(r'^\*CAP\n.*?^\*RES$', '*CAP\n*RES', text, flags=re.M | re.S)
    if nets == 0 or caps != nets:
        raise ValueError('Cannot zero an incomplete SPEF')
    return text


def simulate(out, route, kit, macro, expected_pins):
    contract = physical.resolve_member(physical.MASTER)
    cycles, _ = functional.stimulus(contract)
    window_cycles = contract.data['words']
    data_mask = (1 << contract.data['bits_per_word']) - 1
    idle = functional.Cycle(False, functional.Access(False, False, 0, 0))
    windows = {}
    for mode in ('write', 'read', 'idle'):
        # The controller presents a queued command at the next rising edge.
        # Continue the pattern at both boundaries of the measurement window.
        windows[mode] = functional.Window(len(cycles) + 3, window_cycles)
        cycles.extend(functional.Cycle(False, functional.Access(
            mode != 'idle', mode == 'write', address if mode != 'idle' else 0,
            address & data_mask if mode == 'write' else 0))
            for address in (window_cycles - 1, *range(window_cycles), 0))
        cycles.extend([idle, idle])
    period = functional.clock_period_ps()
    bench = out / 'stimulus.v'
    bench.write_text(functional.bench_source(contract, cycles), encoding='ascii')
    behavior = kit / contract.data['library'] / 'verilog' / f'{physical.MASTER}.v'
    std = kit / 'libs.ref/zpdk45_std/verilog/zpdk45_std.v'
    _, driver_model = macro['blackbox']
    vcd = functional.simulate(out, contract, behavior, (route / 'routed.v', std, driver_model),
                              bench, (MACRO,), period, len(cycles), power_pins=True)
    trace = functional.read_vcd(vcd)
    macro_scope = (*functional.DUT, MACRO)
    rows = functional.score_trace(trace, contract, functional.expected_history(contract, cycles),
                                  period, macro_scope)
    result = {}
    for mode, window in windows.items():
        path = out / f'{mode}.vcd'
        activity = functional.export_window(trace, rows, period, window, path, macro_scope)
        wanted = {key: window_cycles if key == mode else 0 for key in functional.MODES}
        if activity['operations'] != wanted:
            raise ValueError(f'Routed simulation did not exercise a pure {mode} window')
        counts = vcd_transitions(path, expected_pins)
        if counts['clk'] != 2 * window_cycles or counts[routed_spef.DRIVER] != counts['clk']:
            raise ValueError('Both routed clock drivers must toggle throughout the VCD window')
        write_json(out / f'{mode}-activity.json',
                   {**activity, 'signal_pin_transitions': counts, 'vcd_sha256': routed.digest(path)})
        result[mode] = (path, activity, counts)
    return result


def vcd_transitions(path, expected_pins):
    trace = functional.read_vcd(path)
    prefix = '/'.join(functional.DUT) + '/'
    pins = {name[len(prefix):]: (signal.code, offset)
            for signal in trace.signals.values() for offset, name in enumerate(signal.bit_names())
            if name.startswith(prefix) and name[len(prefix):] in expected_pins}
    if set(pins) != expected_pins:
        raise ValueError(f'Missing VCD pin declarations: {sorted(expected_pins - pins.keys())}')
    events = defaultdict(list)
    for changes in trace.events.values():
        for code, value in changes.items():
            events[code].append(value)
    result = {}
    for pin, (code, offset) in pins.items():
        values = [value[offset] for value in events[code]]
        if any(bit not in '01' for bit in values):
            raise ValueError(f'Unknown VCD activity at {pin}')
        result[pin] = sum(a != b for a, b in zip(values, values[1:]))
    return result


def drop_vcd_pin(source, target, scope, pin):
    trace = functional.read_vcd(source)
    signal = functional.signal_at(trace, (*scope, pin), 1)
    header, current, removed = [], [], 0
    for line in trace.header:
        fields = line.split()
        if fields[0] == '$scope':
            current.append(fields[2])
        elif fields[0] == '$upscope':
            current.pop()
        elif fields[0] == '$var' and tuple(current) == scope and fields[4] == pin:
            removed += 1
            continue
        header.append(line)
    if removed != 1:
        raise ValueError('Missing-activity control did not remove exactly one VCD pin')
    aliases = sum(item.code == signal.code for item in trace.signals.values())
    events = trace.events if aliases > 1 else {
        tick: {code: value for code, value in changes.items() if code != signal.code}
        for tick, changes in trace.events.items()}
    functional.write_vcd(target, header, events)


def check_activity(report, expected):
    match = re.fullmatch(
        r'Annotated (\d+) pin activities\.\n\s*vcd\s+(\d+)\n\s*unannotated\s+(\d+)'
        r'\nAnnotated pins:\n(.*?)^Unannotated pins:\s*\n?(.*)', report, re.M | re.S)
    if not match:
        raise ValueError('Missing OpenSTA VCD annotation report')
    declared, vcd, absent = map(int, match.groups()[:3])
    pins = [row.strip().removeprefix('vcd ') for row in match[4].splitlines()
            if row.strip().startswith('vcd ')]
    missing = match[5].split()
    if (declared != vcd or vcd != len(pins) or len(pins) != len(set(pins))
            or len(match[4].splitlines()) != vcd or absent != len(missing) or absent != len(set(missing))
            or set(pins) & set(missing)):
        raise ValueError('OpenSTA VCD counts, origins or pin lists disagree')
    supplies = set(physical.SUPPLIES)
    if set(pins) - supplies != expected or set(missing) - supplies:
        raise ValueError(f'Incomplete OpenSTA VCD activity. Missing {sorted(expected - set(pins))}, '
                         f'unexpected {sorted(set(pins) - expected - supplies)}')
    return len(expected)


def read_power(report):
    if report.count('Power (Watts)') != 1:
        raise ValueError('Expected OpenSTA instance power in watts')
    rows = {}
    numeric = r'[+-]?\d\.\d+e[+-]\d+'
    for line in report.splitlines():
        match = re.fullmatch(rf'\s*({numeric})\s+({numeric})\s+({numeric})\s+({numeric})\s+(\S+)', line)
        if not match:
            if line.strip() and not re.fullmatch(
                    r'\s*(?:Internal\s+Switching\s+Leakage\s+Total|(?:Power\s+){4}\(Watts\)|-+)\s*',
                    line):
                raise ValueError(f'Malformed OpenSTA instance power row {line!r}')
            continue
        *numbers, name = match.groups()
        values = list(map(float, numbers))
        if (name in rows or not all(isfinite(value) and value >= 0 for value in values)
                or not isclose(fsum(values[:3]), values[3], rel_tol=SUM_TOL)):
            raise ValueError(f'Invalid OpenSTA power components on {name}')
        rows[name] = dict(zip(COMPONENTS, values, strict=True))
    if not rows:
        raise ValueError('Missing OpenSTA instance power')
    return rows


def sta_vcd(text):
    """Mark initial values so OpenSTA counts the first real transition."""
    header, start, body = text.partition('\n#0\n')
    initial, separator, events = body.partition('\n#')
    if not (start and initial and separator):
        raise ValueError('Expected a complete VCD with initial values at tick zero')
    return f'{header}{start}$dumpvars\n{initial}\n$end{separator}{events}'


def characterize(sta, out, netlist, libs, vcd, spef, terminals, instances):
    out.mkdir()
    script = out / 'power.tcl'
    native_vcd = out / 'activity.vcd'
    native_vcd.write_text(sta_vcd(vcd.read_text('ascii')), encoding='ascii')
    parasitics = f'read_spef -coupling_reduction_factor 1.0 {quote(spef)}' if spef else ''
    script.write_text(''.join(f'read_liberty {quote(lib)}\n' for lib in libs) + f'''read_verilog {quote(netlist)}
if {{![link_design {physical.TOP}]}} {{ error "Cannot link routed controller" }}
read_sdc {quote(functional.SDC)}
set_propagated_clock [all_clocks]
{parasitics}
puts "@PARASITICS"
report_parasitic_annotation -report_unannotated
puts "@ACTIVITY"
read_vcd -scope {quote('/'.join(functional.DUT))} {quote(native_vcd)}
report_activity_annotation -report_unannotated -report_annotated
puts "@INSTANCES"
set leaves [sta::network_leaf_instances]
foreach inst $leaves {{
    puts "[get_full_name $inst]\t[get_property $inst ref_name]"
}}
puts "@POWER"
report_power -digits 12 -instances $leaves
puts "@END"
''', encoding='ascii')
    result = command([sta, '-threads', '1', '-exit', script], out / 'opensta.log',
                     cwd=out, stdin=subprocess.DEVNULL, timeout=60)
    diagnostics = re.compile(r'^\s*(Warning|Error|Failed)\b')
    if (any(line.strip() and line != READLINE_NOTICE for line in result.stderr.splitlines())
            or any(diagnostics.match(line) and line != READLINE_NOTICE for line in result.stdout.splitlines())):
        raise ValueError(f'OpenSTA diagnostic in {out.name}/opensta.log')
    reports = _sections(result.stdout, ['PARASITICS', 'ACTIVITY', 'INSTANCES', 'POWER', 'END'])
    if spef:
        missing, partial = _annotation(reports['PARASITICS'])
        if set(missing) - set(physical.SUPPLIES) or partial:
            raise ValueError('Incomplete OpenSTA SPEF annotation')
    pins = {pin for net in terminals.values() for pin in net}
    count = check_activity(reports['ACTIVITY'], pins)
    masters = dict(line.split('\t') for line in reports['INSTANCES'].splitlines())
    if (masters != instances or len(masters) != len(reports['INSTANCES'].splitlines())):
        raise ValueError('OpenSTA leaf instance inventory differs from the verified route')
    rows = read_power(reports['POWER'])
    if rows.keys() != masters.keys():
        raise ValueError('OpenSTA omitted an instance power row')
    if rows[MACRO]['internal'] or rows[MACRO]['leakage']:
        raise ValueError('OpenSTA assigned internal or leakage power to the SRAM timing shell')
    return rows, count


def switching_delta(loaded, wire_free, decoded, transitions, seconds, voltage):
    """Compare each characterized driver's delta with SPEF C and VCD toggles."""
    expected = defaultdict(float)
    for net, wire in decoded.wires.items():
        drivers = [pin for pin, attrs in wire.terminals.items()
                   if attrs[0] == ('I' if len(attrs) == 1 else 'O')]
        if len(drivers) != 1:
            raise ValueError(f'Expected a single routed driver at {net}')
        driver, = drivers
        instance, sep, _ = driver.rpartition('/')
        if sep and instance != MACRO:
            expected[instance] += 0.5 * float(wire.total) * voltage**2 * transitions[driver] / seconds
    result = {}
    for name, row in loaded.items():
        if name == MACRO:
            continue
        observed = row['switching'] - wire_free[name]['switching']
        estimate = expected[name]
        if not isclose(observed, estimate, rel_tol=SWITCH_TOL, abs_tol=1e-12):
            raise ValueError(f'{name} SPEF switching delta differs: OpenSTA {observed:.9g} W, '
                             f'VCD and SPEF {estimate:.9g} W')
        result[name] = dict(opensta_w=observed, independent_w=estimate)
    if result[DRIVER]['opensta_w'] <= MIN_WIRE_DELTA_W:
        raise ValueError('Clock driver SPEF switching change is too small to measure')
    return result


def clock_switching(rows, delta, transitions, seconds, voltage):
    pin_capacitance_f = physical.MACRO_CLK_FF * 1e-15
    pin_power_w = 0.5 * pin_capacitance_f * voltage**2 * transitions[routed_spef.DRIVER] / seconds
    estimate = pin_power_w + delta[DRIVER]['independent_w']
    if not isclose(rows[DRIVER]['switching'], estimate, rel_tol=SWITCH_TOL):
        raise ValueError('Clock driver switching differs from VCD and the SRAM pin plus extracted wire load')
    return estimate


def macro_output_loads(decoded, libs):
    """Read wire and Liberty input capacitance for each routed SRAM output."""
    cells = {cell.args[0]: {pin.args[0]: pin.attrs for pin in cell.children('pin')}
             for path in libs for cell in parse(path.read_text('ascii')).children('cell')}
    loads = {}
    for wire in decoded.wires.values():
        for driver, attrs in wire.terminals.items():
            if attrs != ('O', physical.MASTER) or not driver.startswith(f'{MACRO}/'):
                continue
            # The validated power views express pin capacitance in pF.
            sink_pf = fsum(float(cells[terminal[1]][pin.rsplit('/', 1)[1]]['capacitance'])
                           for pin, terminal in wire.terminals.items()
                           if len(terminal) == 2 and terminal[0] == 'I')
            loads[driver] = float(wire.total) + sink_pf * 1e-12
    if not loads:
        raise ValueError('Missing routed SRAM output loads')
    return loads


def macro_output_switching(loads, transitions, seconds, voltage, shell_voltage, opensta_w):
    estimate = fsum(0.5 * cap * voltage**2 * transitions[pin] / seconds for pin, cap in loads.items())
    scaled = opensta_w * (voltage / shell_voltage)**2
    if not isclose(estimate, scaled, rel_tol=SWITCH_TOL):
        raise ValueError(f'Excluded SRAM output-load switching differs: corner-scaled OpenSTA {scaled:.9g} W, '
                         f'VCD, SPEF and Liberty {estimate:.9g} W')
    return estimate, scaled


def power_totals(rows):
    logic = {key: fsum(row[key] for name, row in rows.items() if name not in (MACRO, DRIVER))
             for key in COMPONENTS}
    return dict(controller_logic_w=logic, clock_driver_w=rows[DRIVER],
                characterized_w={key: logic[key] + rows[DRIVER][key] for key in COMPONENTS})


def corner_sanity(corners):
    for mode in functional.MODES:
        for group in ('controller_logic_w', 'clock_driver_w'):
            for component, order in (('internal', ('ss', 'tt', 'ff')),
                                     ('switching', ('ss', 'tt', 'ff')),
                                     ('leakage', ('ff', 'tt', 'ss'))):
                low, mid, high = (corners[corner]['modes'][mode][group][component] for corner in order)
                if not 0 < low < mid < high:
                    expected = 'SS > TT > FF' if component == 'leakage' else 'SS < TT < FF'
                    raise ValueError(f'Expected {expected} {group} {component} power in {mode}')


def run(pdk, candidate_dir, driver_dir, spef_dir, out, *, power_record_sha256=None, driver_record_sha256=None):
    if not out.is_relative_to(ROOT / 'build'):
        raise ValueError('Output directory must be inside build/')
    for source in (pdk, candidate_dir, driver_dir, spef_dir):
        if out.is_relative_to(source) or source.is_relative_to(out):
            raise ValueError('Output and input directories must be separate')
    if out.exists() and any(out.iterdir()):
        raise ValueError('Output directory must be empty')

    digests = {}
    for directory, expected in ((candidate_dir, power_record_sha256), (driver_dir, driver_record_sha256)):
        path = directory / 'power-record.json'
        record = file(path, f'{directory.name}/{path.name}')
        if expected is not None:
            verify_power_record(record, expected)
        digests[path] = record.sha
    candidate_record_sha = digests[candidate_dir / 'power-record.json']
    driver_record_sha = digests[driver_dir / 'power-record.json']

    import klayout.db as db

    out.mkdir(parents=True, exist_ok=True)
    source = spef_dir / 'physical'
    route, kit = source / 'route', source / 'pdk'
    netlist = route / 'routed.v'
    binding = routed_spef.bind_physical(source, pdk)
    receipt_path = spef_dir / 'result.json'
    receipt = json.loads(receipt_path.read_text())
    if (receipt.get('status') != 'pass' or receipt.get('provenance') != 'physical_route_only'
            or receipt['sha256']['flow_receipt'] != binding[1]
            or receipt['sha256']['physical_result'] != binding[3]
            or receipt['sha256']['constraints'] != routed.digest(functional.SDC)
            or receipt['corners'].keys() != routed_spef.CORNERS.keys()):
        raise ValueError('Expected a passing three-corner routed controller SPEF result')

    macro = macro_plan(source / 'macro-flow.json', kit)
    qualification = kit / 'libs.ref/zpdk45_sram_clock/qualification.json'
    shell = macro['liberty_max'][0]
    shell_report = check_shell(shell)
    geometry = out / 'readback'
    geometry.mkdir()
    _, inventory, _, _, _, _ = routed.get_geometry(
        kit, route, geometry, physical.TOP, extract.technology(), db, macro=macro)
    terminals = routed_spef.terminal_inventory(inventory)
    instances, _, _, _ = physical.inventory(route / 'inventory.tsv')
    tap = tap_master(kit / 'libs.tech/openroad')
    instances = {name: master for name, master in instances.items() if master != tap}
    if (instances.get(MACRO) != physical.MASTER or instances.get(DRIVER) != physical.DRIVER
            or list(instances.values()).count(physical.MASTER) != 1
            or list(instances.values()).count(physical.DRIVER) != 1
            or set(instances.values()) - {*FINAL_CELLS, physical.MASTER, physical.DRIVER}):
        raise ValueError('Unexpected standard-cell, clock driver or SRAM route inventory')
    inputs = [receipt_path, netlist, functional.SDC, shell,
              *(path for directory in (candidate_dir, driver_dir)
                for path in sorted(directory.glob('*.lib')))]
    digests.update({path: routed.digest(path) for path in inputs})
    std = load_libraries(candidate_dir, pdk / LIBERTY_PATH, FINAL_CELLS, 'zpdk45_std', instances.values(),
                         record_sha256=candidate_record_sha)
    driver, digests[qualification] = load_driver_libraries(driver_dir, qualification, instances.values(),
                                                          record_sha256=driver_record_sha)

    wires = {}
    for label in routed_spef.CORNERS:
        folder = spef_dir / label
        path, decoded = load_spef(folder, inventory, binding, label, receipt['corners'][label])
        routed_spef.check_network(decoded, terminals)
        digests.update({item: routed.digest(item) for item in (path, folder / 'extraction.json')})
        wires[label] = (path, decoded)
    caps = {label: float(decoded.wires[physical.DRIVER_NET].total) for label, (_, decoded) in wires.items()}
    if not 0 < caps['min'] < caps['typ'] < caps['max']:
        raise ValueError('Expected min < typ < max extracted clock wire capacitance')

    sta = Path(executable('sta'))
    version = routed_spef.sta_version(sta, out)
    sta_identity = {'opensta': routed.digest(sta),
                    'opensta_binary': routed.digest(sta.resolve().with_suffix('.bin')),
                    'tool_lock': routed.digest(routed_spef.TOOL_LOCK)}
    if any(receipt['sha256'].get(name) != sha for name, sha in sta_identity.items()):
        raise ValueError('Pinned OpenSTA identity differs from the routed SPEF result')
    trace_dir = out / 'simulation'
    trace_dir.mkdir()
    vcds = simulate(trace_dir, route, kit, macro, {pin for net in terminals.values() for pin in net})
    digests.update({path: routed.digest(path) for path, _, _ in vcds.values()})
    corners = {}
    baseline_rows = {}
    for corner, (voltage, temperature, _) in CORNERS.items():
        label = WIRE_CORNER[corner]
        path, decoded = wires[label]
        libs = (std[corner], driver[corner], shell)
        loads = macro_output_loads(decoded, libs[:2])
        modes = {}
        for mode, (vcd, activity, transitions) in vcds.items():
            name = f'{corner}-{mode}'
            measured, count = characterize(sta, out / name, netlist, libs, vcd, path, terminals, instances)
            no_wire, _ = characterize(sta, out / f'{name}-no-spef', netlist, libs, vcd, None,
                                      terminals, instances)
            seconds = activity['duration_ticks'] * 1e-12
            delta = switching_delta(measured, no_wire, decoded, transitions, seconds, voltage)
            clock_estimate = clock_switching(measured, delta, transitions, seconds, voltage)
            macro_estimate, macro_scaled = macro_output_switching(
                loads, transitions, seconds, voltage, shell_report['nom_voltage_v'], measured[MACRO]['switching'])
            totals = power_totals(measured)
            for group in ('controller_logic_w', 'clock_driver_w'):
                if any(value <= 0 for value in totals[group].values()):
                    raise ValueError(f'Expected positive power components for {name} {group}')
            modes[mode] = dict(**totals, annotated_signal_pins=count, operations=activity['operations'],
                               duration_ps=activity['duration_ticks'], vcd_sha256=digests[vcd],
                               no_spef_switching_w=power_totals(no_wire)['characterized_w']['switching'],
                               excluded_macro_output_load_switching_w=macro_estimate,
                               opensta_excluded_macro_switching_scaled_to_corner_w=macro_scaled,
                               switching_delta_w=fsum(row['opensta_w'] for row in delta.values()),
                               independent_delta_w=fsum(row['independent_w'] for row in delta.values()),
                               independent_clock_driver_switching_w=clock_estimate,
                               instance_switching_delta_w=delta)
            if (corner, mode) == ('tt', 'write'):
                baseline_rows = measured, no_wire
        corners[corner] = dict(voltage_v=voltage, temperature_c=temperature, spef_corner=label,
                               spef_sha256=digests[path], clock_wire_capacitance_f=caps[label], modes=modes)
        print(f'{corner.upper()}: write, read and idle power verified with {label} SPEF', flush=True)
    corner_sanity(corners)

    faults = out / 'controls'
    faults.mkdir()
    typ_path, typ_spef = wires['typ']
    vcd, _, _ = vcds['write']
    libs = (std['tt'], driver['tt'], shell)
    incomplete = faults / 'missing-activity.vcd'
    drop_vcd_pin(vcd, incomplete, (*functional.DUT, DRIVER), 'Y')
    missing = physical.require_rejection(
        lambda: characterize(sta, faults / 'missing-activity', netlist, libs, incomplete, typ_path,
                             terminals, instances),
        'Incomplete OpenSTA VCD activity. Missing [\'sram_clock/Y\']')

    stale = faults / 'stale-spef'
    stale.mkdir()
    shutil.copyfile(typ_path.parent / 'extraction.json', stale / 'extraction.json')
    (stale / 'routed.spef').write_bytes(typ_path.read_bytes() + b'\n')
    refused = physical.require_rejection(
        lambda: load_spef(stale, inventory, binding, 'typ', receipt['corners']['typ']),
        'SPEF output digest')

    zero = faults / 'zero-cap.spef'
    zero.write_text(zero_spef(typ_path.read_text('ascii')), encoding='ascii')
    decoded_zero = read_spef(zero.read_text('ascii'))
    routed_spef.check_network(decoded_zero, terminals)
    if any(wire.total or wire.ground or wire.mutual or wire.resistors != typ_spef.wires[net].resistors
           for net, wire in decoded_zero.wires.items()):
        raise ValueError('Zero-capacitance control must preserve the extracted resistive networks')
    zero_rows, _ = characterize(sta, faults / 'zero-cap', netlist, libs, vcd, zero, terminals, instances)
    measured, no_wire = baseline_rows
    zero_total = power_totals(zero_rows)['characterized_w']['switching']
    change = power_totals(measured)['characterized_w']['switching'] - zero_total
    if (change <= MIN_WIRE_DELTA_W
            or any(not isclose(row['switching'], no_wire[name]['switching'], rel_tol=SUM_TOL)
                   for name, row in zero_rows.items())):
        raise ValueError('Zero capacitance did not reproduce no-SPEF switching and change routed switching')
    powered_shell = faults / 'powered-shell.lib'
    powered_text, injected = re.subn(rf'(\bcell\s*\(\s*{physical.MASTER}\s*\)\s*\{{)',
                                    r'\1\n    leakage_power () { value : 5000; }', shell.read_text('ascii'))
    if injected != 1:
        raise ValueError('Expected one SRAM cell for the powered-shell control')
    powered_shell.write_text(powered_text, encoding='ascii')
    shell_rejection = physical.require_rejection(lambda: check_shell(powered_shell),
                                                  'timing shell without power tables')
    opensta_rejection = physical.require_rejection(
        lambda: characterize(sta, faults / 'powered-shell', netlist, (*libs[:2], powered_shell), vcd, typ_path,
                             terminals, instances),
        'OpenSTA assigned internal or leakage power to the SRAM timing shell')
    if (routed_spef.bind_physical(source, pdk) != binding
            or any(routed.digest(path) != sha for path, sha in digests.items())):
        raise ValueError('Power-check inputs changed during analysis')
    write_json(out / 'result.json', dict(
        status='pass', tool_versions={'opensta': version}, macro=shell_report, corners=corners,
        power_record_sha256=candidate_record_sha, driver_record_sha256=driver_record_sha,
        counts=dict(signal_nets=len(terminals), signal_pins=sum(map(len, terminals.values())),
                    controller_logic_instances=len(instances) - 2, clock_driver_instances=1,
                    standard_cell_masters=len(FINAL_CELLS)),
        sha256=dict(route=binding[1], routed_verilog=digests[netlist], constraints=digests[functional.SDC],
                    routed_spef_result=digests[receipt_path], **sta_identity,
                    clock_driver_qualification=digests[qualification],
                    standard_power={p.name: s for p, s in digests.items() if p.parent == candidate_dir},
                    clock_driver_power={p.name: s for p, s in digests.items() if p.parent == driver_dir}),
        controls=dict(missing_vcd_activity=missing, stale_spef_digest=refused,
                      zeroed_spef=dict(characterized_switching_w=zero_total, delta_w=change,
                                       matches_no_spef=True),
                      timing_shell_power_claim=dict(check_shell=shell_rejection, characterize=opensta_rejection))))
    print(f'Routed SRAM controller power passed ({out.relative_to(ROOT)}/result.json)', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate-dir', type=Path, required=True,
                        help='six standard-cell power views and their receipt')
    parser.add_argument('--power-record-sha256', metavar='SHA256',
                        help='expected SHA-256 of the candidate power-record.json')
    parser.add_argument('--driver-dir', type=Path, default=ROOT / 'build/clkbuf-power',
                        help='qualified clock-driver power views and their receipt')
    parser.add_argument('--driver-record-sha256', metavar='SHA256',
                        help='expected SHA-256 of the clock driver power-record.json')
    parser.add_argument('--spef-dir', type=Path, default=ROOT / 'build/ctrl-spef-exit',
                        help='passing routed_spef.py handoff including its physical run')
    parser.add_argument('--pdk', type=Path, default=ROOT / 'build/pdk')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    job_budget()
    run(*(path.resolve() for path in (args.pdk, args.candidate_dir, args.driver_dir, args.spef_dir, args.out)),
        power_record_sha256=args.power_record_sha256, driver_record_sha256=args.driver_record_sha256)


if __name__ == '__main__':
    main()
