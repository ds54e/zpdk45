# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Extract and annotate three wire corners of the verified SRAM controller route."""

import argparse
from collections import defaultdict
from decimal import Decimal
from hashlib import sha256
import json
from math import isclose
from pathlib import Path
import re
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, command, job_budget, write_json
from checks.digital.routed_spef.check import READLINE_NOTICE, TOOL_LOCK, _annotation, _sections
from checks.digital.routed_spef.reader import equivalent_resistance, read_spef
from checks.digital.sram_ctrl import physical
from checks.digital.sram_ctrl.physical import reject_if
from generators.digital.flow import scripts
from generators.digital.flow.physical import inventory as saved_inventory
from generators.digital.flow.validate import macro_plan
from generators.digital.library import LIBERTY_PATH, read as read_libraries
from generators.digital.rcx import routed
from generators.klayout.generate import output_rules
from generators.klayout.manifest import executable
from generators.pex import extract

CORNERS = {'min': 'low', 'typ': 'typ', 'max': 'high'}
NET = physical.DRIVER_NET
DRIVER = f'{physical.DRIVER_INSTANCE}/Y'
SINK = f'{physical.INSTANCE}/CLK'
SUPPLIES = set(physical.SUPPLIES)
BINDINGS = {'routed.odb', 'routed.def', 'merged.gds', 'routed.v', 'routed.cdl',
            'intended.cdl', 'pin-map.json', 'geometry.tsv'}
FF = Decimal('1e15')
STA_FF_TOLERANCE = 0.00002  # OpenSTA float arithmetic and nine printed pF decimals.


def check_physical_pass(receipt, contract, doc, route, kit):
    drc = receipt.get('drc', {})
    markers = drc.get('markers', {})
    reject_if(drc.get('status') != 0 or drc.get('non_density') != 0 or not isinstance(markers, dict)
              or any(not rule.startswith('PRJ.DENSITY.') or type(count) is not int or count <= 0
                     for rule, count in markers.items())
              or drc.get('density') != sum(markers.values()), 'Physical SRAM controller DRC did not pass')
    if drc.get('categories') != len(output_rules(doc)):
        raise ValueError('Physical SRAM controller DRC category count differs from the selected deck')

    lvs = receipt.get('expanded_lvs', {})
    _, _, ports, _ = saved_inventory(route / 'inventory.tsv')
    physical.check_expanded_lvs(lvs.get('status', 0), lvs, route / 'intended.cdl', kit, ports)

    grid = receipt.get('physical_power_and_access', {})
    if (grid.get('supply_short') is not False or grid.get('supplies') != dict.fromkeys(SUPPLIES, True)
            or grid.get('signals') != dict.fromkeys(set(contract.terminals) - SUPPLIES, True)):
        raise ValueError('Physical SRAM controller power or signal connectivity failed')


def bind_physical(source, pdk):
    route, kit = source / 'route', source / 'pdk'
    manifest = source / 'macro-flow.json'
    raw = (source / 'result.json').read_bytes()
    receipt = json.loads(raw)
    expected = ('pass', 'physical_route_only', physical.MASTER, physical.DRIVER)
    if tuple(receipt.get(key) for key in ('status', 'provenance', 'sram', 'driver')) != expected:
        raise ValueError('Expected a passing physical SRAM controller result')
    doc, decks = physical.installed_decks(pdk)
    if receipt.get('verification_sources_sha256') != decks:
        raise ValueError('Installed verification sources differ from the physical SRAM controller result')
    contract = physical.resolve_member(physical.MASTER)

    identities = receipt['digest']
    if identities.keys() != BINDINGS or any(routed.digest(route / name) != value
                                            for name, value in identities.items()):
        raise ValueError('Physical SRAM controller artifact digest differs')
    generated_top = physical.render_top(contract, clock_driver=physical.DRIVER)
    source_digests = {path.relative_to(ROOT): routed.digest(path)
                      for path in (physical.functional.CONTROLLER, physical.functional.SDC)}
    source_digests[Path('../top.v')] = sha256(generated_top.encode()).hexdigest()
    top, inputs, flow_sha, kit_sha = routed.completed_flow(
        route, kit, macro_manifest=manifest, source_digests=source_digests)
    if top != physical.TOP or any(inputs.get(name) != sha for name, sha in identities.items()):
        raise ValueError('Physical result differs from the routed controller receipt')
    check_physical_pass(receipt, contract, doc, route, kit)
    return inputs, flow_sha, kit_sha, sha256(raw).hexdigest()


def terminal_inventory(inventory):
    exclusions = {name for name, net in inventory.nets.items() if net.kind == 'pg'}
    if exclusions != SUPPLIES:
        raise ValueError(f'Unexpected supply nets: {sorted(exclusions)}')
    return {name: {term.name: (term.direction, term.master) if term.master is not None
                             else (term.direction,) for term in net.terminals}
            for name, net in inventory.nets.items() if name not in exclusions}


def check_network(decoded, terminals):
    branch = decoded.wires.get(NET)
    if branch is None or branch.terminals != {
            DRIVER: ('O', physical.DRIVER), SINK: ('I', physical.MASTER)} or not branch.resistors:
        raise ValueError('SRAM clock branch completeness failed')
    actual = {name: wire.terminals for name, wire in decoded.wires.items()}
    if actual != terminals or any(not wire.resistors for wire in decoded.wires.values()):
        raise ValueError('SPEF signal net or terminal inventory differs from the verified route')
    ports = {pin: attrs[0] for pins in terminals.values() for pin, attrs in pins.items() if len(attrs) == 1}
    reject_if(decoded.ports != ports | dict.fromkeys(SUPPLIES, 'B'), 'SPEF top ports differ from the verified route')


def sta_version(sta, out):
    locked = next(item['components']['opensta']['version'] for item in json.loads(TOOL_LOCK.read_text())['inputs']
                  if 'opensta' in item.get('components', {}))
    version = command([sta, '-version'], out / 'version.log', timeout=60).stdout.strip()
    if version != locked or version != '3.1.0':
        raise ValueError(f'Expected pinned OpenSTA 3.1.0, found {version}')
    return version


def parse_sta(log):
    parts = _sections(log, ['INVENTORY', 'ANNOTATION', 'CLOCK_LOAD', 'CLOCK_TIMING', 'TIMING', 'END'])
    inventory = defaultdict(list)
    for row in parts['INVENTORY'].splitlines():
        net, pin = row.split('\t')
        if net not in SUPPLIES:
            inventory[net].append(pin)
    missing, partial = _annotation(parts['ANNOTATION'])
    load = parts['CLOCK_LOAD']
    if (not load.startswith(f'Net {NET}\n') or
            f'\nDriver pins\n {DRIVER} output ({physical.DRIVER})\n' not in load or
            f'\nLoad pins\n {SINK} input ({physical.MASTER}) ' not in load or
            any(f'\n Number of {label}: {number}\n' not in load
                for label, number in (('drivers', 1), ('loads', 1), ('pins', 2)))):
        raise ValueError('OpenSTA clock load report differs from the verified branch')
    caps = {}
    for label in ('Pin', 'Wire', 'Total'):
        values = re.findall(rf'^ {label} capacitance: (\d+\.\d{{9}})$', load, re.M)
        if len(values) != 1:
            raise ValueError(f'Missing OpenSTA {label.lower()} capacitance for {NET}')
        caps[label.lower()] = float(Decimal(values[0]) * 1000)
    number = r'(\d+\.\d{9})'
    window = rf'{number}:{number}'
    clock = re.fullmatch(rf'\(clk \^\) r {window} f ---:---\n\(clk v\) r ---:--- f {window}\n'
                         rf'{re.escape(SINK)} \^ {window} v {window}', parts['CLOCK_TIMING'])
    reject_if(clock is None, 'OpenSTA did not report a propagated SRAM clock arrival and slew')
    clock_timing = dict(zip(('arrival_rise_ns', 'arrival_fall_ns', 'slew_rise_ns', 'slew_fall_ns'),
                            (list(map(float, clock.groups()[index:index + 2])) for index in range(0, 8, 2)),
                            strict=True))
    timing = parts['TIMING']
    if (set(re.findall(r'^Path Type: (min|max)$', timing, re.M)) != {'min', 'max'}
            or len(re.findall(r'^Startpoint:', timing, re.M)) < 2):
        raise ValueError('OpenSTA did not report early and late controller timing paths')
    return dict(terminals={net: sorted(pins) for net, pins in inventory.items()},
                unannotated_drivers=[pin for pin in missing if pin not in SUPPLIES],
                excluded_supply_drivers=[pin for pin in missing if pin in SUPPLIES],
                partially_annotated_drivers=partial, capacitance_ff=caps, clock_timing=clock_timing)


def has_diagnostic(result):
    """True for any stderr text or warning, error or failure line other than the readline notice."""
    diagnostic = re.compile(r'^\s*(Warning|Error|Failed)\b')
    return (any(line.strip() and line != READLINE_NOTICE for line in result.stderr.splitlines())
            or any(diagnostic.match(line) and line != READLINE_NOTICE for line in result.stdout.splitlines()))


def annotate(sta, case, route, libraries, spef_path):
    case.mkdir(parents=True, exist_ok=True)
    probe = case / 'annotate.tcl'
    probe.write_text(
        ''.join(scripts.read_liberty(pair) for pair in libraries)
        + f'''read_verilog {scripts.quote(route / 'routed.v')}
link_design {physical.TOP}
source {scripts.quote(physical.functional.SDC)}
set_propagated_clock [all_clocks]
read_spef -coupling_reduction_factor 1.0 {scripts.quote(spef_path)}
puts "@INVENTORY"
set visited {{}}
foreach net [get_nets -hierarchical *] {{
    set net [sta::Net_highest_connected_net $net]
    set name [get_full_name $net]
    if {{$name in $visited}} {{continue}}
    lappend visited $name
    foreach pin [sta::net_connected_pins_sorted $net] {{
        puts "$name\t[get_full_name $pin]"
    }}
}}
puts "@ANNOTATION"
report_parasitic_annotation -report_unannotated
puts "@CLOCK_LOAD"
report_net -digits 9 {NET}
puts "@CLOCK_TIMING"
report_arrival -digits 9 {{{SINK}}}
report_slews -digits 9 {{{SINK}}}
puts "@TIMING"
report_checks -path_delay min_max -format full_clock_expanded -fields {{cap slew input net}} -digits 9
puts "@END"
''')
    log = case / 'opensta.log'
    result = command([sta, '-threads', '1', '-exit', probe], log, cwd=case, stdin=subprocess.DEVNULL, timeout=60)
    if has_diagnostic(result):
        raise ValueError(f'OpenSTA emitted a diagnostic in {log.name}')
    return parse_sta(result.stdout)


def check_annotation(annotation, expected):
    if annotation['terminals'] != expected:
        raise ValueError('OpenSTA signal net or terminal inventory differs from the verified route')
    missing = annotation['unannotated_drivers']
    partial = annotation['partially_annotated_drivers']
    if missing or partial:
        raise ValueError(f'OpenSTA annotation incomplete: unannotated {missing}, partially annotated {partial}')


def check_load(wire_ff, native):
    pin_ff = physical.MACRO_CLK_FF
    load_ff = pin_ff + wire_ff
    for kind, value in (('pin', pin_ff), ('wire', wire_ff), ('total', load_ff)):
        if not isclose(native[kind], value, rel_tol=0, abs_tol=STA_FF_TOLERANCE):
            raise ValueError(f'OpenSTA {kind} capacitance differs from SPEF and Liberty on {NET}')
    if max(load_ff, native['total']) > physical.DRIVER_RATING_FF:
        raise ValueError(f'Rated CLKBUF_X4 load bound exceeded: {load_ff:.6f} fF > {physical.DRIVER_RATING_FF} fF')
    if not 0 < wire_ff <= physical.WIRE_LIMIT_FF:
        raise ValueError(f'SRAM clock wire capacitance outside the {physical.WIRE_LIMIT_FF} fF budget')
    return dict(wire_ff=wire_ff, pin_ff=pin_ff, total_ff=load_ff,
                wire_budget_ff=physical.WIRE_LIMIT_FF, rating_ff=physical.DRIVER_RATING_FF)


def clock_fault(text, *, overload):
    """Change only the branch and, on removal, its reciprocal mutuals."""
    header, *sections = re.split(r'(?=^\*D_NET )', text, flags=re.M)
    result = [header]
    branch_nodes = {pin.replace('/', ':') for pin in (DRIVER, SINK)}
    saw_branch = False
    for section in sections:
        net_header, rest = section.split('\n', 1)
        net = net_header.split()[1]
        if net == NET:
            saw_branch = True
            if not overload:
                continue
        elif overload:
            result.append(section)
            continue
        connections, elements = rest.split('*CAP\n', 1)
        caps, resistors = elements.split('*RES\n', 1)
        rows = [row.split()[1:] for row in caps.splitlines()]
        if overload:
            ground = next(row for row in rows if len(row) == 2)
            ground[-1] = format(Decimal(ground[-1]) + physical.DRIVER_RATING_FF, 'f')
        else:
            kept = [row for row in rows if len(row) == 2 or
                    (row[1] not in branch_nodes and not row[1].startswith(f'{NET}:'))]
            if len(kept) == len(rows):
                result.append(section)
                continue
            rows = kept
        total = sum((Decimal(row[-1]) for row in rows), Decimal(0))
        updated = ''.join(f'{index} {" ".join(row)}\n' for index, row in enumerate(rows, 1))
        result.append(f'*D_NET {net} {total:f}\n{connections}*CAP\n{updated}*RES\n{resistors}')
    reject_if(not saw_branch, 'Cannot inject a fault without a baseline SRAM clock branch')
    return ''.join(result)


def control_file(folder, text, receipt):
    folder.mkdir(parents=True)
    path = folder / 'routed.spef'
    path.write_text(text, encoding='ascii')
    write_json(folder / 'extraction.json', dict(receipt, spef_sha256=routed.digest(path), diagnostic=True))
    return path


def negative_controls(out, sta, route, libraries, text, receipt, inventory, flow_sha, wrong_sha, terminals):
    directory = out / 'faults'
    wrong = control_file(directory / 'wrong-route', text.replace(f'"route":"{flow_sha}"', f'"route":"{wrong_sha}"', 1),
                         receipt)
    wrong_route = physical.require_rejection(
        lambda: routed.validate_output(wrong.parent, inventory, flow_sha, CORNERS['typ']),
        'Routed SPEF provenance differs from route and corner')

    missing = control_file(directory / 'missing-clock', clock_fault(text, overload=False), receipt)
    routed.validate_output(missing.parent, inventory, flow_sha, CORNERS['typ'])
    missing_spef = physical.require_rejection(lambda: check_network(read_spef(missing.read_text()), terminals),
                                              'SRAM clock branch completeness failed')
    annotation = annotate(sta, missing.parent, route, libraries, missing)
    if annotation['unannotated_drivers'] != [DRIVER] or annotation['partially_annotated_drivers']:
        raise ValueError('Missing-clock control did not isolate the unannotated branch driver')
    expected = {net: sorted(pins) for net, pins in terminals.items()}
    missing_sta = physical.require_rejection(lambda: check_annotation(annotation, expected),
                                             'OpenSTA annotation incomplete')

    overloaded = control_file(directory / 'overloaded-clock', clock_fault(text, overload=True), receipt)
    routed.validate_output(overloaded.parent, inventory, flow_sha, CORNERS['typ'])
    decoded = read_spef(overloaded.read_text())
    check_network(decoded, terminals)
    annotation = annotate(sta, overloaded.parent, route, libraries, overloaded)
    check_annotation(annotation, expected)
    wire_ff = float(decoded.wires[NET].total * FF)
    rating = physical.require_rejection(lambda: check_load(wire_ff, annotation['capacitance_ff']),
                                       'Rated CLKBUF_X4 load bound exceeded')
    return dict(wrong_route=wrong_route, missing_clock=dict(spef=missing_spef, opensta=missing_sta),
                overloaded_clock=dict(reason=rating, opensta=annotation['capacitance_ff']))


def run(pdk, out, clock_driver, physical_dir=None, *, export_handoff_dir=None):
    from checks.digital.sram_ctrl import spef_handoff

    for path in (pdk, out, physical_dir, export_handoff_dir):
        if path is not None:
            spef_handoff.reject_symlink_path(path)

    pdk, out, clock_driver = (path.resolve() for path in (pdk, out, clock_driver))
    sources = [pdk, clock_driver]
    if physical_dir is not None:
        physical_dir = physical_dir.resolve()
        sources.append(physical_dir)
    if any(out == path or out in path.parents or path in out.parents for path in sources):
        raise ValueError('Output and input directories must be separate')
    reject_if(out.exists() and any(out.iterdir()), 'Output directory must be empty')

    import klayout.db as db
    from checks.digital.routed_rc.check import counter

    out.mkdir(parents=True, exist_ok=True)
    source = out / 'physical'
    if physical_dir is None:
        physical.run(pdk, source, clock_driver)
        binding = bind_physical(source, pdk)
    else:
        binding = spef_handoff.stage_physical(physical_dir, source, pdk)
    route, kit, declaration = source / 'route', source / 'pdk', source / 'macro-flow.json'
    inputs, flow_sha, kit_sha, report_sha = binding
    base = {path.relative_to(pdk): routed.digest(path) for path in sorted(pdk.rglob('*')) if path.is_file()}
    if any(routed.digest(kit / name) != value for name, value in base.items()):
        raise ValueError('The physical overlay differs from the selected installed kit')

    sta = Path(executable('sta'))
    version = sta_version(sta, out)
    macro = macro_plan(declaration, kit)
    geometry_dir = out / 'readback'
    geometry_dir.mkdir()
    tech = extract.technology()
    _, inventory, _, _, _, _ = routed.get_geometry(kit, route, geometry_dir, physical.TOP, tech, db, macro=macro)
    terminals = terminal_inventory(inventory)
    expected = {net: sorted(pins) for net, pins in terminals.items()}
    libraries = [read_libraries(kit / LIBERTY_PATH).timing('tt'),
                 *zip(macro['liberty_min'], macro['liberty_max'], strict=True)]
    timings, net_caps, receipts = {}, {}, {}
    for name, selector in CORNERS.items():
        case = out / name
        routed.run(kit, route, selector, case, macro_manifest=declaration)
        receipt = routed.validate_output(case, inventory, flow_sha, selector)
        if (receipt['route_inputs'] != inputs or receipt['selected_kit_files'] != kit_sha
                or {net: sorted(pins) for net, pins in receipt['electrical_pin_locations'].items()} != expected):
            raise ValueError(f'Extraction inputs or pin locations differ at {name}')
        spef_path = case / 'routed.spef'
        decoded = read_spef(spef_path.read_text('ascii'))
        check_network(decoded, terminals)
        sta_case = out / 'opensta' / name
        annotation = annotate(sta, sta_case, route, libraries, spef_path)
        check_annotation(annotation, expected)
        net_caps[name] = {net: float(wire.total * FF) for net, wire in decoded.wires.items()}
        clock = check_load(net_caps[name][NET], annotation['capacitance_ff'])
        clock['resistance_ohm'] = float(equivalent_resistance(decoded.wires[NET], DRIVER, SINK))
        timings[name] = dict(selector=selector, spef_sha256=receipt['spef_sha256'],
                             extraction_receipt_sha256=routed.digest(case / 'extraction.json'),
                             opensta_log_sha256=routed.digest(sta_case / 'opensta.log'),
                             clock=clock, annotation=annotation)
        receipts[name] = receipt
        print(f'{name} wire corner: {len(expected)} annotated nets, clock wire {clock["wire_ff"]:.6f} fF', flush=True)

    for name in CORNERS:
        scale = receipts[name]['interconnect_c_factor']
        if any(not isclose(value, net_caps['typ'][net] * scale, rel_tol=1e-9)
               for net, value in net_caps[name].items()):
            raise ValueError(f'SPEF capacitance corner scaling differs at {name}')
    for key in ('wire_ff', 'resistance_ohm'):
        low, typ, high = (corner['clock'][key] for corner in timings.values())
        if not 0 < low < typ < high:
            raise ValueError(f'SRAM clock branch {key} did not increase across corners')

    typ = out / 'typ' / 'routed.spef'
    controls = negative_controls(out, sta, route, libraries, typ.read_text('ascii'), receipts['typ'],
                                 inventory, flow_sha, inputs['routed.def'], terminals)
    routed.validate_output(typ.parent, inventory, flow_sha, CORNERS['typ'])
    counter_out = out / 'counter-regression'
    counter_out.mkdir()
    counter_corners, counter_controls = counter(counter_out, tech, kit=pdk)
    if bind_physical(source, pdk) != binding or any(routed.digest(pdk / name) != value for name, value in base.items()):
        raise ValueError('Verified route or selected kit changed during the check')
    report = json.loads((source / 'result.json').read_text())
    write_json(out / 'result.json', dict(
        status='pass', provenance='physical_route_only', tool_versions=dict(opensta=version),
        timing_scope='Controller path reports at typical cell timing with three routed wire corners. '
                     'SRAM setup, hold and power require characterized SRAM Liberty views.',
        counts=dict(signal_nets=len(expected), signal_terminals=sum(map(len, expected.values())),
                    unannotated_nets=0, unannotated_pins=0),
        sha256=dict(physical_result=report_sha, flow_receipt=flow_sha, route=report['digest'],
                    opensta=routed.digest(sta), opensta_binary=routed.digest(sta.resolve().with_suffix('.bin')),
                    tool_lock=routed.digest(TOOL_LOCK),
                    constraints=routed.digest(physical.functional.SDC),
                    liberty={str(path.relative_to(kit)): routed.digest(path) for pair in libraries for path in pair}),
        physical=dict(drc=report['drc'], expanded_lvs=report['expanded_lvs'], controls=report['controls']),
        corners=timings, controls=controls,
        counter_regression=dict(corners=counter_corners, controls=counter_controls)))
    if export_handoff_dir is not None:
        spef_handoff.export_handoff(out, export_handoff_dir, pdk)
    print('SRAM controller routed SPEF checks passed', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--pdk', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--clock-driver', type=Path, default=ROOT / 'build/clock-driver',
                        help='qualified clock driver handoff for the physical rerun')
    parser.add_argument('--physical-dir', type=Path, help='reuse a passing physical run with all bound files')
    parser.add_argument('--export-handoff', type=Path, help='export a sealed routed SPEF handoff')
    args = parser.parse_args(argv)
    job_budget()
    run(args.pdk, args.out, args.clock_driver, args.physical_dir, export_handoff_dir=args.export_handoff)


if __name__ == '__main__':
    main()
