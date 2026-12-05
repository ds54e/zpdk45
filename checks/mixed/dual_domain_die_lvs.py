# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the four-rail converter and exercise its planted layout faults."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, write_json
from examples.mixed.converter import dual_domain_die as die
from generators.io import active, segmented
from generators.io.frame import Frame, RAIL_METAL
from generators.klayout.manifest import executable, validate_manifest
from generators.klayout.netlist_ref import dumps, hierarchy_name
from generators.top.description import ROTATIONS
from tools import zpdk45_drc, zpdk45_lvs

REFERENCE = ROOT/'examples/mixed/converter/dual_domain_reference.cdl'
SUPPLY_COUNTS = dict.fromkeys(('IO_VDDC', 'IO_VSSC', 'IO_VDDIO', 'IO_VSSIO'), 1)
PAD_COUNTS = dict(SUPPLY_COUNTS, IO_ANA_IO=3, IO_IN_IO=3, IO_OUT_IO=6)
SHIFTER_COUNTS = {'IO_DOWN': 3, 'IO_UP': 6}
MACRO_COUNTS = {'COMPARATOR': 1, 'ramp_ctrl': 1}
DEVICE_COUNTS = {
    'ramp_ctrl': dict(nfet_core=337, pfet_core=337),
    'COMPARATOR': dict(nfet_core=6, pfet_core=4),
    'IO_DOWN': dict(nfet_core=1, pfet_core=1, nfet_thkox=1, res_poly=1),
    'IO_UP': dict(nfet_core=2, pfet_core=2, nfet_thkox=4, pfet_thkox=2),
    'IO_IN_IO': dict(nfet_thkox=2, pfet_thkox=2, dio_np=1, dio_pn=1),
    'IO_OUT_IO': dict(nfet_thkox=3, pfet_thkox=3, dio_np=1, dio_pn=1),
    'IO_ANA_IO': dict(dio_np=1, dio_pn=1),
}
RAIL_ACCESS_COUNTS = dict(VDDC=27, VSSC=27, VDDIO=39, VSSIO=39)


def reference_cdl(work, library):
    """Resolve leaf definitions for the hand-written top without using self CDL."""
    leaves = [work/'comparator.cdl', work/'flow/routed.cdl']
    for lib, cells in (
        (segmented.LIBRARY, (*SUPPLY_COUNTS, 'IO_ANA_IO')),
        (active.LIBRARY, ('IO_IN_IO', 'IO_OUT_IO', 'IO_DOWN', 'IO_UP')),
    ):
        leaves.extend(library/'libs.ref'/lib/'cdl'/f'{cell}.cdl' for cell in cells)
    path = work/'reference.cdl'
    path.write_text('\n'.join([REFERENCE.read_text(), *(leaf.read_text() for leaf in leaves)]))
    return path


def prepare(work, pdk):
    library = die.build_leaves(work, pdk)
    spec = die.description(work, library)
    write_json(work/'die.json', spec)
    output = work/die.GDS.removesuffix('.gds')
    record = die.assemble(spec, work, library, output)
    return library, output, record, reference_cdl(work, library)


def native(tool, work, label, args):
    log = work/f'{label}.log'
    result = subprocess.run([sys.executable, ROOT/'tools'/f'zpdk45_{tool}.py', *map(str, args)],
                            capture_output=True, text=True, timeout=420,
                            env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'})
    log.write_text(result.stdout+result.stderr)
    if result.returncode not in (0, 1):
        raise RuntimeError(f'KLayout {tool.upper()} failed, see {log}')
    return result


def run_drc(work, label, gds, deck, rules):
    report = work/f'{label}.lyrdb'
    result = native('drc', work, label, ['--layout', gds, '--report', report])
    zpdk45_drc.report_complete(report, deck, rules)
    counts, warnings = zpdk45_drc.report_counts(report, rules)
    density = {rule: n for rule, n in counts.items() if rule in warnings and 'DENSITY' in rule}
    violations = {rule: n for rule, n in counts.items() if rule not in density}
    if result.returncode != bool(set(counts)-warnings):
        raise RuntimeError(f'DRC exit disagrees with its native report for {label}')
    return dict(non_density=sum(violations.values()), violations_by_rule=violations,
                density_warnings=sum(density.values()), density_by_rule=density)


def run_lvs(work, label, gds, cdl, *, match=True):
    import klayout.db as db

    report = work/f'{label}.lvsdb'
    result = native('lvs', work, label, ['--layout', gds, '--mixed-netlist', cdl,
                                        '--cell', die.TOP, '--report', report])
    verdict = 'match' if match else 'mismatch'
    if result.returncode != int(not match) or not result.stdout.startswith(f'LVS: {verdict} '):
        raise AssertionError(f'Expected {label} LVS {verdict}, see {work}/{label}.log')
    database = db.LayoutVsSchematic()
    database.read(str(report))
    actual = database.netlist().top_circuit()
    expected = database.reference.top_circuit()
    if actual.name != die.TOP or expected.name != die.TOP:
        raise RuntimeError(f'Unexpected circuit in {report}')
    devices = dict(sorted(Counter(d.device_class().name for d in actual.each_device()).items()))
    return dict(verdict=verdict, devices=sum(devices.values()), devices_by_class=devices), database


def port_clusters(database):
    circuit = database.netlist().top_circuit()
    return {pin.name(): circuit.net_for_pin(pin.id()).cluster_id for pin in circuit.each_pin()}


def device_inventory(database, record, expected_counts=DEVICE_COUNTS):
    """Count extracted devices by the instance paths of their LVS matches."""
    circuit = database.netlist().top_circuit()
    instances = {p['instance']: p['cell'] for p in record['placements']}
    scopes = {hierarchy_name((), 'X'+name): name for name in instances}
    counts = {name: Counter() for name in instances}
    matched = 0
    xref = database.xref()
    for pair in xref.each_device_pair(circuit):
        physical, reference = pair.first(), pair.second()
        if physical is None or reference is None or pair.status() != xref.Match:
            raise AssertionError('Every extracted device must have an LVS match')
        # Flattening encodes the instance path. The parser keeps the card
        # prefix on M devices and strips it on X devices.
        scope = reference.name.removeprefix('M').split('_', 1)[0]
        if scope not in scopes:
            raise AssertionError(f'Unrecognized extracted device instance for {reference.name}')
        counts[scopes[scope]][physical.device_class().name] += 1
        matched += 1
    if matched != sum(1 for _ in circuit.each_device()):
        raise AssertionError('LVS device matches do not cover the full extraction')
    for name, cell in instances.items():
        expected = expected_counts.get(cell, {})
        if counts[name] != expected:
            raise AssertionError(f'{name} ({cell}): extracted devices {dict(counts[name])}, '
                                 f'expected {expected}')
    return {name: dict(sorted(counts[name].items())) for name in sorted(counts) if counts[name]}


def rail_continuity(database, record):
    """Probe every placed rail pin on the conductor extracted for its supply pad."""
    import klayout.db as db

    pins = port_clusters(database)
    supply = {rail: pins.get(rail) for rail in die.SUPPLY_PADS}
    if None in supply.values() or len(set(supply.values())) != len(supply):
        raise AssertionError('The four supply ports must have distinct physical conductors')
    counts = Counter()
    for placement in record['placements']:
        instance = placement['instance']
        for pin, anchors in placement['pins'].items():
            rail = record['nets'].get(f'{instance}.{pin}')
            if rail not in supply:
                continue
            for metal, x, y in anchors:
                conductor = database.probe_net(database.layer_by_name(metal), db.Point(x, y))
                if conductor is None or conductor.cluster_id != supply[rail]:
                    raise AssertionError(f'{instance}.{pin}: {metal} access at ({x}, {y}) '
                                         f'is disconnected from the {rail} supply pad')
                counts[rail] += 1
    if counts != RAIL_ACCESS_COUNTS:
        raise AssertionError(f'Unexpected rail access counts: {dict(counts)}')
    return dict(sorted(counts.items()))


def read_layout(gds):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(gds))
    return layout, layout.top_cell()


def inventory(output, record):
    """Corroborate the placement counts and dimensions against the emitted GDS."""
    layout, top = read_layout(output/die.GDS)
    counts = Counter(inst.cell.name for inst in top.each_inst())
    for key, expected in (('pad_counts', PAD_COUNTS), ('macro_counts', MACRO_COUNTS),
                          ('shifter_counts', SHIFTER_COUNTS)):
        actual = {cell: counts[cell] for cell in expected}
        if actual != expected or record[key] != expected:
            raise AssertionError(f'Unexpected {key}: GDS {actual}, placement {record[key]}')
    if any(counts[master] != 1 for master in ('IO_BREAK_CORE_IO', 'IO_BREAK_IO_CORE')):
        raise AssertionError('Expected one breaker in each direction')
    if counts != Counter(entry['cell'] for entry in record['placements']):
        raise AssertionError('GDS and placement hierarchy counts differ')
    box = top.bbox()
    if (top.name != die.TOP or box.left or box.bottom
            or [box.width(), box.height()] != record['die_dbu'] or layout.dbu != record['dbu_um']):
        raise AssertionError('GDS and placement die dimensions differ')


def verify(work, output, record, reference):
    inventory(output, record)
    gds, cdl = output/die.GDS, output/die.CDL
    self_lvs, self_database = run_lvs(work, 'self-lvs', gds, cdl)
    by_instance = device_inventory(self_database, record)
    rail_accesses = rail_continuity(self_database, record)
    independent, reference_database = run_lvs(work, 'reference-lvs', gds, reference)
    rail_continuity(reference_database, record)
    if self_lvs['devices_by_class'] != independent['devices_by_class']:
        raise AssertionError('The two LVS extractions must have the same device inventory')
    drc = run_drc(work, 'die-drc', gds, *zpdk45_drc.deck(work))
    if drc['non_density']:
        raise AssertionError(f"Non-density DRC violations: {drc['violations_by_rule']}")
    return dict(drc=drc, self_lvs=self_lvs, reference_lvs=independent,
                devices_by_instance=by_instance, rail_access_points=rail_accesses)


def insert_bar(source, target, layer, box):
    import klayout.db as db

    layout, top = read_layout(source)
    spec = Frame().inputs.layers[layer]
    drawing = layout.layer(spec['gds_layer'], spec['purposes']['drawing'])
    top.shapes(drawing).insert(box)
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(target), options)


def bridge_port_clusters(work, gds, cdl):
    """Run the mixed LVS deck and persist its layout-side extraction."""
    import klayout.db as db

    log = work/'cross-rail-bridge.log'
    log.write_text('')

    def invoke(command, timeout):
        # The CLI wrapper translates tool errors before the caller can save their output.
        with log.open('a') as diagnostics:
            try:
                result = zpdk45_drc.run_tool(command, timeout=timeout, stdout=subprocess.PIPE,
                                             stderr=diagnostics, text=True,
                                             env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'})
            except (OSError, subprocess.SubprocessError) as error:
                print(error, file=diagnostics)
                raise RuntimeError(f'KLayout bridge check failed, see {log}') from error
            diagnostics.write(result.stdout)
            if result.returncode:
                print(f'Tool exited with status {result.returncode}', file=diagnostics)
                raise RuntimeError(f'KLayout bridge check failed, see {log}')
        return result.stdout

    tools = validate_manifest()['tools']
    application = executable('klayout')
    version = invoke([application, '-b', '-v'], 30)
    if version.strip() != f"KLayout {tools['klayout']['application']['version']}":
        raise RuntimeError('Unexpected KLayout version for the breaker bridge check')
    kit = zpdk45_lvs.selected_kit()
    spec, public, _ = zpdk45_lvs.mixed_reference(cdl.read_text(), die.TOP, kit=kit)
    with TemporaryDirectory(dir=work, prefix='bridge-lvs-') as directory:
        scratch = Path(directory)
        names, normalized = scratch/'public.json', scratch/'layout.gds'
        names.write_text(json.dumps(public))
        identity = json.dumps(dict(python=tools['python']['version'], klayout=tools['klayout']['version']))
        invoke([executable('python'), '-I', '-c', zpdk45_lvs.ROUTED_NORMALIZER,
                str(gds), str(normalized), identity, str(names)], 300)
        script = zpdk45_lvs.deck(scratch, kit/'tech') if kit is not None else zpdk45_lvs.deck(scratch)
        source, reference = scratch/'reference.json', scratch/'reference.native'
        source.write_text(dumps(spec))
        zpdk45_lvs.prepare_reference(script.with_name('zpdk45_reference.py'), source, reference, tools, names)
        # KLayout 0.30.7 can crash while sorting the cross-reference for this short.
        # Compare the extracted and reference netlists directly and save the layout side.
        deck = script.read_text()
        start = '\n# reference= transfers ownership; never destroy borrowed circuits or this netlist separately.\n'
        writer = '\nowner.write($report)\n'
        extraction, _, comparison = deck.partition(start)
        _, _, cleanup = comparison.partition(writer)
        if deck.count(start) != 1 or deck.count(writer) != 1 or not cleanup:
            raise RuntimeError('Unexpected mixed LVS comparison or report writer')
        script.write_text(extraction + '\ncomparer = RBA::NetlistComparer.new\n'
                          'matched = comparer.compare(owner.netlist, reference)\n'
                          'owner.write_l2n($report)\n' + cleanup)
        report = scratch/'cross-rail-bridge.l2n'
        stdout = invoke([
            application, '-b', '-r', str(script), '-rd', f'input={normalized}',
            '-rd', f'reference_native={reference}', '-rd', f'report={report}', '-rd', 'mixed=true',
        ], 300)
        if zpdk45_lvs.outcome(stdout) != 1:
            raise AssertionError(f'Expected breaker bridge LVS mismatch, see {log}')
        database = db.LayoutToNetlist()
        database.read(str(report))
        if database.netlist().top_circuit().name != die.TOP:
            raise RuntimeError(f'Unexpected circuit in {report}')
        return port_clusters(database)


def cross_rail_bridge(work, output, record):
    import klayout.db as db

    frame = Frame()
    breaker, = [p for p in record['placements'] if p['cell'] == 'IO_BREAK_CORE_IO']
    grid = int(frame.inputs.grid)
    gap = segmented.breaker_gap(frame)
    left = (frame.pitch-gap)//(2*grid)*grid
    y = frame.rail_y['VDD']
    transform = db.Trans(ROTATIONS.index(breaker['orientation']), False, *breaker['origin'])
    bridge = db.Box(left-grid, y, left+gap+grid, y+frame.rail_width)
    altered = work/'cross-rail-bridge.gds'
    insert_bar(output/die.GDS, altered, RAIL_METAL, bridge.transformed(transform))
    pins = bridge_port_clusters(work, altered, output/die.CDL)
    clusters = defaultdict(list)
    for port, cluster in pins.items():
        clusters[cluster].append(port)
    shorted = sorted(sorted(ports) for ports in clusters.values() if len(ports) > 1)
    if shorted != [['VDDC', 'VDDIO']]:
        raise AssertionError(f'The breaker bridge must join only VDDC and VDDIO, found {shorted}')
    return dict(lvs='mismatch', shorted_ports=shorted[0])


def unshifted_done(work, library):
    wires = die.connections()
    del wires['io_done']
    wires['core_done'] = ['controller.done', 'pad_done.A']
    for rail in die.SUPPLY_PADS:
        wires[rail].remove(f'up_done.{rail}')
    spec = die.description(work, library, wires=wires)
    spec['shifters'] = [shifter for shifter in spec['shifters'] if shifter['instance'] != 'up_done']
    done = next(net for net in spec['nets'] if net['name'] == 'core_done')
    done['pins'][-1] = done['paths'][0]['to'] = 'pad_done.DATA_IO'
    out = work/'unshifted-done'
    try:
        die.assemble(spec, work, library, out)
    except ValueError as error:
        expected = 'core_done: unshifted CORE to IO signal tie'
        if str(error) != expected or out.exists():
            raise
        return dict(assembler='rejected', diagnostic=expected)
    raise AssertionError('Assembler accepted a direct IO connection from controller.done')


def swapped_outputs(work, library, reference):
    wires = die.connections()
    wires['io_data0'][-1], wires['io_data1'][-1] = wires['io_data1'][-1], wires['io_data0'][-1]
    spec = die.description(work, library, wires=wires)
    out = work/'swapped-data-outputs'
    die.assemble(spec, work, library, out)
    gds = out/die.GDS
    own, _ = run_lvs(work, 'swapped-self', gds, out/die.CDL)
    independent, _ = run_lvs(work, 'swapped-reference', gds, reference, match=False)
    return dict(self_lvs=own['verdict'], reference_lvs=independent['verdict'])


def top_route_spacing(work, output, record):
    import klayout.db as db

    frame = Frame()
    layer = 'metal6'
    left, bottom, right, top = max(
        (box for metal, box in record['routes']['vin'] if metal == layer),
        key=lambda box: box[3]-box[1],
    )
    grid = int(frame.inputs.grid)
    gap = frame.rule_dbu('space', layer)-grid
    start = (3*bottom+top)//(4*grid)*grid
    end = (bottom+3*top)//(4*grid)*grid
    bar = db.Box(right+gap, start, right+gap+right-left, end)
    altered = work/'top-route-spacing.gds'
    insert_bar(output/die.GDS, altered, layer, bar)
    result = run_drc(work, 'top-route-spacing', altered, *zpdk45_drc.deck(work))
    if not result['violations_by_rule'].get('METAL6.2'):
        raise AssertionError(f'Missing planted metal6 spacing violation: {result}')
    return result


def run(work, pdk):
    library, output, record, reference = prepare(work, pdk)
    positive = verify(work, output, record, reference)
    controls = dict(
        cross_rail_bridge=cross_rail_bridge(work, output, record),
        unshifted_done=unshifted_done(work, library),
        swapped_data_outputs=swapped_outputs(work, library, reference),
        top_route_spacing=top_route_spacing(work, output, record),
    )
    return dict(status='pass', cell=die.TOP, die_dbu=record['die_dbu'], die_um=record['die_um'],
                macro_counts=record['macro_counts'], shifter_counts=record['shifter_counts'],
                pad_counts=record['pad_counts'], supply_pad_counts=SUPPLY_COUNTS,
                sha256=dict(record['sha256'], reference=sha256(REFERENCE.read_bytes()).hexdigest()),
                klayout=validate_manifest()['tools']['klayout']['application']['version'],
                **positive, controls=controls)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--pdk', type=Path, default=die.DEFAULT_PDK)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(mkdtemp(dir=args.out.parent.resolve(), prefix='dual-domain-check-'))
    receipt = run(work, args.pdk.resolve())
    write_json(args.out, receipt)
    print(json.dumps(receipt, indent=2))


if __name__ == '__main__':
    main()
