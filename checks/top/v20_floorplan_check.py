# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check design rules and bus connectivity on the abstract floorplan GDS."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from collections import defaultdict
from dataclasses import replace
from importlib.metadata import version
import tempfile
import time
import traceback

from checks.common import BUILD, error_summary, write_json
from generators.io.frame import Frame
from generators.klayout.generate import output_rules
from generators.klayout.manifest import check_version, executable, validate_manifest
from generators.top.v20_floorplan import ANALOG, IO, TOP, default_floorplan, emit, gds_layer, write_gds
from tools import zpdk45_drc

CHECK = 'v20_floorplan'
CONTROLS = ('macro_halo_overlap', 'power_domain_short', 'insufficient_decoupling',
            'metal6_spacing', 'open_address_via')


def read_gds(path, tech):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    if layout.dbu != float(tech.dbu_nm/1000) or [c.name for c in layout.top_cells()] != [TOP]:
        raise ValueError('Unexpected floorplan GDS top cell or database unit')
    return layout


def connectivity(path, record):
    """Compare every source/sink pair and check the full partition of routed pins."""
    import klayout.db as db

    tech = Frame().inputs
    layout = read_gds(path, tech)
    top = layout.top_cell()
    # Flatten physical shapes only. Labels and GDS pin markers do not join nets.
    extractor = db.LayoutToNetlist(TOP, layout.dbu)
    layers = {}
    metals = tuple(row['layer'] for row in tech.stack if row.get('layer', '').startswith('metal'))

    def region(layer, purpose='drawing'):
        index = gds_layer(layout, tech, layer, purpose)
        return db.Region(top.begin_shapes_rec(index))

    def register(layer):
        layers[layer] = region(layer)
        extractor.register(layers[layer], layer)

    for metal in metals:
        register(metal)
        extractor.connect(layers[metal])
    for bottom, insulator, upper in zip(tech.stack, tech.stack[1:], tech.stack[2:]):
        a, b = bottom.get('layer'), upper.get('layer')
        if a in metals and b in metals:
            via = insulator['via_layer']
            register(via)
            extractor.connect(layers[a], layers[via])
            extractor.connect(layers[via], layers[b])
    extractor.extract_netlist()
    circuit = extractor.netlist().circuit_by_name(TOP)
    components = {net.cluster_id for net in circuit.each_net()} if circuit else set()

    pin_markers = {layer: region(layer, 'pin') for layer in metals}
    pin_nets = {}
    missing = []
    for pin, access in record['pins'].items():
        layer, (x, y) = access['layer'], access['point_dbu']
        point = db.Point(x, y)
        probe = extractor.probe_net(layers[layer], point)
        if probe is None or not any(polygon.inside(point) for polygon in pin_markers[layer].each()):
            missing.append(pin)
        else:
            pin_nets[pin] = probe.cluster_id

    opens = []
    seen = defaultdict(set)
    matched = total = 0
    for bus in record['buses']:
        for wire in bus['wires']:
            net = wire['name']
            src = pin_nets.get(wire['source'])
            for sink in wire['sinks']:
                total += 1
                if src is None or src != pin_nets.get(sink):
                    opens.append((net, wire['source'], sink))
                else:
                    matched += 1
            for pin in (wire['source'], *wire['sinks']):
                if pin in pin_nets:
                    seen[pin_nets[pin]].add(net)

    return dict(matched_pairs=matched, expected_pairs=total, opens=opens, missing_pins=sorted(missing),
                shorts=sorted(sorted(nets) for nets in seen.values() if len(nets) > 1),
                unclaimed_components=len(components-seen.keys()), components=len(components))


def native_drc(path, work):
    """Run the public DRC command and recheck the completeness of its report."""
    report = work/(path.stem+'.lyrdb')
    returncode = zpdk45_drc.run(path, report, executable('klayout'))
    generated, doc = zpdk45_drc.deck(work/'deck')
    counts, warnings = zpdk45_drc.report_counts(report, doc)
    zpdk45_drc.report_complete(report, generated, doc)
    if returncode != int(any(rule not in warnings for rule in counts)):
        raise AssertionError('Native DRC exit status does not match the report')
    density = {r['id'] for r in output_rules(doc) if r['kind'] in ('density_min', 'density_max')}
    return dict(non_density={r: n for r, n in counts.items() if r not in density},
                density={r: n for r, n in counts.items() if r in density})


def invalid_plans(plan):
    sram = next(macro for macro in plan.macros if macro.instance == 'sram')
    left, bottom, right, top = sram.bbox_dbu
    offset = Frame().dbu(80_000)
    shifted = replace(sram, bbox_dbu=(left-offset, bottom, right-offset, top))
    return {
        'macro_halo_overlap': (replace(plan, macros=tuple(shifted if m is sram else m for m in plan.macros)),
                               'placement halo overlap'),
        'power_domain_short': (replace(plan, power_domains=replace(plan.power_domains, ties=((ANALOG, IO),))),
                               'Power domain short'),
        'insufficient_decoupling': (replace(plan, analog_decoupling_spec=replace(
            plan.analog_decoupling_spec, cout_pf=50.0)), 'Cout >= 200 pF'),
    }


def plant_metal_spacing(clean, output):
    import klayout.db as db

    frame = Frame()
    tech = frame.inputs
    layout = read_gds(clean, tech)
    metal = 'metal6'
    width, spacing = (int(tech.value(kind, metal)) for kind in ('width', 'space'))
    x, y = frame.dbu(75_000), frame.dbu(390_000)
    shapes = layout.top_cell().shapes(gds_layer(layout, tech, metal))
    separation = spacing-int(tech.grid)
    for y1 in (y, y+width+separation):
        shapes.insert(db.Box(x, y1, x+20*width, y1+width))
    write_gds(layout, output)


def plant_open_address(clean, output, record):
    import klayout.db as db

    tech = Frame().inputs
    layout = read_gds(clean, tech)
    target = next(wire for bus in record['buses'] for wire in bus['wires'] if 'sram.A[0]' in wire['sinks'])
    branch, = record['paths'][target['name']]
    points, metals = branch['points_dbu'], branch['layers']
    bend = next(p for p, a, b in zip(points[1:-1], metals[:-1], metals[1:], strict=True)
                if {a, b} == {'metal5', 'metal6'})
    via = layout.top_cell().shapes(gds_layer(layout, tech, 'via5'))
    cut, = (shape for shape in via.each() if shape.box.contains(db.Point(*bend)))
    cut.delete()
    write_gds(layout, output)
    return target['name'], target['source'], branch['sink']


def require_clean_connectivity(result):
    if (result['opens'] or result['shorts'] or result['missing_pins'] or result['unclaimed_components']
            or not result['expected_pairs'] or result['matched_pairs'] != result['expected_pairs']):
        raise AssertionError(f'Floorplan connectivity mismatch: {result}')


def run(work):
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    klayout_version = version('klayout')
    check_version(klayout_version, validate_manifest()['tools']['klayout']['version'])
    plan = default_floorplan()
    record = emit(plan, work)
    clean = work/'floorplan.gds'
    drc = native_drc(clean, work)
    if drc['non_density']:
        raise AssertionError(f'Baseline non-density DRC violations: {drc["non_density"]}')
    topology = connectivity(clean, record)
    require_clean_connectivity(topology)

    controls = {}
    for fault, (bad, expected) in invalid_plans(plan).items():
        # Use an empty directory within the check's run directory for every
        # invalid description. A stale artifact must never count as a refusal.
        with tempfile.TemporaryDirectory(dir=work) as directory:
            rejected = Path(directory)/'refused'
            try:
                emit(bad, rejected)
            except ValueError as error:
                if expected not in str(error) or rejected.exists():
                    raise AssertionError(f'{fault}: unexpected rejection: {error}') from error
                controls[fault] = str(error)
            else:
                raise AssertionError(f'{fault}: invalid description produced a GDS')

    spacing_path = work/'metal6_spacing.gds'
    plant_metal_spacing(clean, spacing_path)
    spacing = native_drc(spacing_path, work)
    tech = Frame().inputs
    rule, = (r['id'] for r in tech.rules if r['kind'] == 'space' and r['layers'] == ['metal6'])
    if spacing['non_density'].get(rule, 0) < 1:
        raise AssertionError(f'Missing the planted metal6 spacing violation: {spacing}')
    controls['metal6_spacing'] = spacing['non_density']

    open_path = work/'open_address_via.gds'
    expected = plant_open_address(clean, open_path, record)
    broken = connectivity(open_path, record)
    if (broken['opens'] != [expected] or broken['shorts'] or broken['missing_pins']
            or broken['unclaimed_components'] or broken['matched_pairs'] != topology['matched_pairs']-1):
        raise AssertionError(f'Expected exactly the planted address open: {broken}')
    controls['open_address_via'] = list(expected)
    if tuple(controls) != CONTROLS:
        raise AssertionError('Missing a planted control')

    return dict(tool_versions={'klayout': klayout_version}, drc=drc, connectivity=topology, controls=controls,
                counts=dict(non_density_drc_violations=sum(drc['non_density'].values()),
                            matched_bus_pairs=topology['matched_pairs'], bus_pairs=topology['expected_pairs'],
                            controls_detected=len(controls)),
                die_um=[coord*record['dbu_um'] for coord in record['die_dbu']],
                cavity_utilization_pct=record['cavity_utilization_pct'],
                wire_length_um_by_layer={k: v*record['dbu_um'] for k, v in record['wire_length_dbu_by_layer'].items()},
                via_counts=record['via_counts'], gds_sha256=record['gds_sha256'])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=BUILD/CHECK/'result.json')
    args = parser.parse_args(argv)
    work = BUILD/CHECK
    start = time.monotonic()
    work.mkdir(parents=True, exist_ok=True)
    log = work/'error.log'
    log.unlink(missing_ok=True)
    try:
        result = run(work)
    except Exception as error:
        status, code = ('fail', 1) if isinstance(error, AssertionError) else ('could not run', 2)
        log.write_text(traceback.format_exc())
        reason = error_summary(str(error)) or type(error).__name__
        print(f'{CHECK}: {status} ({reason})')
        write_json(args.out, dict(name=CHECK, status=status, error=reason, counts={}, tool_versions={},
                                  wall_seconds=round(time.monotonic()-start, 3)))
        return code
    write_json(args.out, dict(name=CHECK, status='pass', wall_seconds=round(time.monotonic()-start, 3), **result))
    counts = result['counts']
    print(f"{CHECK}: pass, {counts['non_density_drc_violations']} non-density DRC violations, "
          f"{counts['matched_bus_pairs']}/{counts['bus_pairs']} connectivity pairs, "
          f"{counts['controls_detected']}/{len(CONTROLS)} planted controls caught")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
