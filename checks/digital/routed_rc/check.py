# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure saved route geometry and compare its wire RC with native oracles."""

from collections import defaultdict
from dataclasses import asdict, replace
from itertools import combinations
from math import fsum
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import mkdtemp

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from klayout import db

from checks.common import ROOT, command, job_budget, main
from checks.digital.routed_rc import fixtures
from checks.digital.routed_spef.check import _annotation
from checks.digital.routed_spef.reader import equivalent_resistance, read_spef
from checks.pex import netlist_oracle
from checks.pex.layout_ports import fixtures as analog_fixtures
from checks.pex.layout_rc import check as analog
from generators.digital.flow import scripts
from generators.digital.flow.run import run as digital_flow
from generators.digital.library import LIBERTY_PATH, read as read_libraries
from generators.digital.platform.choices import ROUTE_VIA_PREFIX
from generators.digital.rcx import geometry, routed, spef, wire
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from generators.pex import corners, extract, layout_ports, spice_writer
from generators.pex.rules import EPSILON_0_F_PER_M

KIT = ROOT / 'build/pdk'
CORNERS = ('low', 'typ', 'high')


def refusal(operation, message):
    try:
        operation()
    except ValueError as exc:
        assert message in str(exc), f'Wrong refusal: {exc}'
        return str(exc)
    raise AssertionError(f'Fault was accepted, expected {message}')


def compare(observed, expected, tolerance=1e-9):
    try:
        analog.compare_ratio(float(observed), float(expected), tolerance)
    except ValueError as exc:
        raise AssertionError(str(exc)) from exc


def native(work, flat, coupons):
    request, result = work / 'native-request.json', work / 'native-result.json'
    request.write_text(routed.json_text(dict(
        kit=str(KIT), result=str(result), flat=flat,
        coupons=[dict(path=str(c.path), ports=c.ports, vertices=c.vertices) for c in coupons])))
    command([executable('klayout'), '-b', '-r', ROOT / 'checks/digital/routed_rc/application.py',
             '-rd', f'request={request}'], work / 'native.log', cwd=work)
    return json.loads(result.read_text())


def pin_label(key):
    return key.removeprefix('pin.') if key.startswith('pin.') else key.replace('.', '/')


def flat_network(case, request, field, graph, selector, tech):
    logical = {}
    for name, pins in graph.items():
        terms = []
        kind = 'pg' if name in ('VSS', 'VDD') else 'signal'
        for key in pins['landings']:
            pin = pin_label(key)
            if key.startswith('pin.'):
                terms.append(spef.Terminal(pin, 'I' if pin == 'IN' else 'O'))
            else:
                device, _ = key.split('.')
                terms.append(spef.Terminal(pin, 'B', case.devices[device][0]))
        logical[name] = spef.LogicalNet(kind, tuple(terms))
    graph = {n: dict(nodes, landings={pin_label(k): v for k, v in nodes['landings'].items()})
             for n, nodes in graph.items()}
    inventory = spef.Inventory(case.cell, logical)
    corner = corners.load_corner(selector, kit_root=KIT)
    nets, mutual, ledger = wire.assemble(inventory, graph, request, field, corner, tech['dbu_nm'])
    provenance = spef.Provenance('extracted', routed.EXTRACTOR, selector, routed.digest(case.gds))
    network = spef.Network(spef.SCHEMA, case.cell, int(1000 / tech['dbu_nm']), provenance, nets, mutual)
    return spef.serialize(network, inventory, release=True), ledger


def caps_by_net(decoded):
    ownership = {node: name for name, wire in decoded.wires.items() for node in wire.nodes}
    mutual = defaultdict(list)
    for (a, b), value in decoded.mutual.items():
        mutual[tuple(sorted((ownership[a], ownership[b])))].append(float(value))
    return ({n: fsum(float(c) for c in wire.ground.values()) for n, wire in decoded.wires.items()},
            {pair: fsum(values) for pair, values in mutual.items()})


def compare_flat_caps(decoded, deck, ledger):
    ground, mutual = caps_by_net(decoded)
    expected_ground = defaultdict(list)
    expected_mutual = {}
    for (a, b), value in deck.capacitors.items():
        signal = set((a, b)) & decoded.wires.keys()
        if len(signal) == 1:
            expected_ground[signal.pop()].append(value)
        if len(signal) == 2:
            expected_mutual[a, b] = value
    for name, value in ground.items():
        compare(value, fsum(expected_ground[name]))
    assert mutual.keys() == expected_mutual.keys(), 'Physical signal mutual inventory differs from CLI'
    for pair, value in expected_mutual.items():
        compare(mutual[pair], value)
    pairs = {(row['a'], row['b']): row['farads'] for row in ledger}
    assert pairs.keys() == deck.capacitors.keys(), 'Physical reference and mutual inventory differs from CLI'
    for pair, expected in deck.capacitors.items():
        compare(pairs[pair], expected)
    return dict(ground_F=ground, mutual_F={' '.join(pair): value for pair, value in mutual.items()})


def compare_flat_resistance(decoded, deck, case):
    terminal_names = {pin: pin for pin in case.labels}
    for device, (_, _, _, terminals) in case.devices.items():
        for terminal, actual in zip(terminals, deck.terminals[device], strict=True):
            # Device terminals are ordered by the original D G S B declarations.
            assert tuple(terminals) == ('D', 'G', 'S', 'B')
            terminal_names[f'{device}/{terminal}'] = actual
    readings = {}
    for name, wire in decoded.wires.items():
        for first, second in combinations(wire.terminals, 2):
            observed = float(equivalent_resistance(wire, first, second))
            expected = netlist_oracle.resistance(deck.text, terminal_names[first], terminal_names[second])
            compare(observed, expected)
            readings[f'{name} {first} {second}'] = dict(spef_ohm=observed, cli_ohm=expected)
    return readings


def overlap(work, case, native, tech):
    request = native['field_request']
    field = routed.solve_field(request, work / 'sections')
    results, decks = {}, {}
    for selector in CORNERS:
        path = work / f'overlap-{selector}.spice'
        result = analog.invoke(case, path, selector, KIT, work)
        deck, _ = analog.verify_extraction(result, path, case, selector, KIT, Inputs(KIT))
        decks[selector] = deck
        text, ledger = flat_network(case, request, field, native['corners'][selector], selector, tech)
        (work / f'overlap-{selector}.spef').write_text(text)
        decoded = read_spef(text)
        results[selector] = dict(capacitance=compare_flat_caps(decoded, deck, ledger),
                                 pin_pair_ohm=compare_flat_resistance(decoded, deck, case))
    wrong_r, _ = flat_network(case, request, field, native['double_cut'], 'high', tech)
    try:
        compare_flat_resistance(read_spef(wrong_r), decks['high'], case)
    except AssertionError as exc:
        bad_cut = str(exc)
    else:
        raise AssertionError('Double application of the cut factor escaped the native deck comparison')
    target = ('IN', 'OUT')
    assert any((cap['a'], cap['b']) == target for cap in field['caps']), 'Control needs a real mutual'
    truncated = dict(field, caps=[cap for cap in field['caps'] if (cap['a'], cap['b']) != target])
    wrong_c, ledger = flat_network(case, request, truncated, native['corners']['typ'], 'typ', tech)
    try:
        compare_flat_caps(read_spef(wrong_c), decks['typ'], ledger)
    except AssertionError as exc:
        bad_cap = str(exc)
    else:
        raise AssertionError('Suppressed mutual escaped the CLI comparison')
    return results, dict(double_cut_factor=bad_cut, suppressed_mutual=bad_cap)


def field_coupon(coupon, work, tech):
    masks = fixtures.reopen(coupon, tech)
    request = spice_writer.region_request(masks, db.Region(), 0, tech, 'VSS', KIT)
    return request, routed.solve_field(request, work / 'sections')


def _cup_mutual(field, a='A', b='B'):
    return fsum(c['farads'] for c in field['caps'] if (c['a'], c['b']) == (a, b))


def plate_oracle(stack, upper, lower, area):
    rows = {row['name']: row for row in stack['rows']}
    lo, hi = rows[lower]['top_nm']['value'], rows[upper]['bottom_nm']['value']
    distance = fsum(max(0, min(hi, row['top_nm']['value']) - max(lo, row['bottom_nm']['value']))
                    / row['eps_r']['value'] for row in stack['rows']) * 1e-9
    return area * EPSILON_0_F_PER_M / distance


def graph_ohms(graph, top='COUPON'):
    pins = tuple(spef.Terminal(pin, 'I') for pin in graph['landings'])
    inventory = spef.Inventory(top, {'A': spef.LogicalNet('signal', pins)})
    nets = wire.network_elements(inventory, {'A': graph})
    network = spef.Network(spef.SCHEMA, top, 2000,
                           spef.Provenance('extracted', routed.EXTRACTOR, 'typ', 'coupon'), nets)
    decoded = read_spef(spef.serialize(network, inventory, release=True)).wires['A']
    return float(equivalent_resistance(decoded, *(pin.name for pin in pins)))


def resistance_coupons(native, table, tech):
    per_layer, per_cut, transitions = {}, {}, {}
    rows = {row['layer']: row for row in table['rows']}
    for selector in CORNERS:
        corner = corners.load_corner(selector, kit_root=KIT)
        for layer in fixtures.LAYERS:
            short = native[f'{layer}_lead_40000'][selector]['A']
            long = native[f'{layer}_lead_140000'][selector]['A']
            delta = graph_ohms(long['adapter']) - graph_ohms(short['adapter'])
            native_delta = long['native_two_port_ohm'] - short['native_two_port_ohm']
            expected = (rows[layer]['sheet_res_ohm_sq']['value'] * float(corner.metal_sheet_r_multiplier)
                        * 100_000 / tech['layers'][layer]['min_width_nm'])
            compare(delta, native_delta)
            compare(delta, expected, fixtures.RESISTANCE_DELTA_BAND)
            per_layer.setdefault(layer, {})[selector] = dict(delta_ohm=delta, expected_ohm=expected,
                                                             native_delta_ohm=native_delta)
        for via in fixtures.CUTS:
            measured = {}
            for count in (1, 2):
                graph = native[f'{via}_{count}_cut'][selector]['A']
                expected = rows[via]['res_per_cut_ohm']['value'] * float(corner.via_r_per_cut_multiplier) / count
                delta = graph_ohms(graph['adapter'])
                compare(delta, graph['native_two_port_ohm'])
                compare(graph['cut_only_ohm'], expected)
                measured[count] = dict(cut_only_ohm=graph['cut_only_ohm'], full_ohm=delta)
            assert all(measured[2][term] < measured[1][term] for term in measured[1])
            per_cut.setdefault(via, {})[selector] = measured
        for upper in ('metal3', 'metal4'):
            graph = native[f'longest_transition_{upper}'][selector]['A']
            ohms = graph_ohms(graph['adapter'])
            compare(ohms, graph['native_two_port_ohm'])
            via_only = fsum(rows[via]['res_per_cut_ohm']['value'] * float(corner.via_r_per_cut_multiplier)
                            for via in fixtures.CUTS[:fixtures.LAYERS.index(upper)])
            assert ohms >= via_only * (1 - 1e-9), f'{upper} stack lost a required cut'
            transitions.setdefault(upper, {})[selector] = dict(ohm=ohms, via_only_ohm=via_only)
    return dict(straight=per_layer, cut_arrays=per_cut, longest_transition=transitions)


def capacitance_coupons(work, plates, two_spans, side, native, stack, tech):
    readings = {}
    for upper, lower, coupon, square_metres in plates:
        _, field = field_coupon(coupon, work, tech)
        area = fsum(r['farads'] for r in field['report']['components']
                    if (r['a'], r['b'], r['kind']) == ('A', 'B', 'area'))
        total = _cup_mutual(field)
        expected = plate_oracle(stack, upper, lower, square_metres)
        compare(area, expected, fixtures.PLATE_AREA_BAND)
        compare(total, expected, fixtures.BROAD_PLATE_TOTAL_BAND)
        readings[upper] = dict(plate_oracle_F=expected, model_area_F=area, model_total_F=total)

    unshielded, shielded = side
    _, open_field = field_coupon(unshielded, work, tech)
    _, shield_field = field_coupon(shielded, work, tech)
    direct, blocked = _cup_mutual(open_field), _cup_mutual(shield_field)
    assert direct > 0 and 0 <= blocked < direct, 'Full shield did not reduce positive neighbour mutual'
    readings['shield'] = dict(unshielded_F=direct, shielded_F=blocked)

    request, field = field_coupon(two_spans, work, tech)
    inventory = spef.Inventory('TWO_SPANS', {
        name: spef.LogicalNet('signal', tuple(spef.Terminal(pin, 'I') for pin in pins))
        for name, pins in two_spans.ports.items()})
    corner = corners.load_corner('typ', kit_root=KIT)
    graph = {n: row['adapter'] for n, row in native[two_spans.path.stem]['typ'].items()}
    nets, mutual, _ = wire.assemble(inventory, graph, request, field, corner, tech['dbu_nm'])
    network = spef.Network(spef.SCHEMA, inventory.top, int(1000 / tech['dbu_nm']),
                           spef.Provenance('extracted', routed.EXTRACTOR, 'typ', routed.digest(two_spans.path)),
                           nets, mutual)
    text = spef.serialize(network, inventory, release=True)
    (work / 'two-spans.spef').write_text(text)
    decoded = read_spef(text)
    observed = sorted((float(c), pair) for pair, c in decoded.mutual.items())
    assert len(observed) == 2, f'Expected two separate mutual edges, got {observed}'
    compare(observed[1][0] / observed[0][0], 3.0)
    compare(fsum(value for value, _ in observed), _cup_mutual(field))
    for row, x in zip(reversed(observed), (15_000, 65_000), strict=True):
        for node in row[1]:
            name, index = node.split(':')
            assert graph[name]['points'][index][0] * tech['dbu_nm'] == x, 'Mutual landed off the span midpoint'
    readings['two_spans'] = dict(short_F=observed[0][0], long_F=observed[1][0],
                                 nodes=[list(pair) for _, pair in observed])
    return readings


def connectivity_controls(work, tech):
    route, baseline = fixtures.fault_fixture(work, tech)
    original = fixtures.saved(work, tech, 'bus_contacts', baseline)

    def verify(coupon, current=route):
        return geometry.contacts(current, fixtures.reopen(coupon, tech), tech, db)

    assert len(verify(original)) == 2
    first, second = tuple(baseline)
    broken = {**baseline, first: [shape for shape in baseline[first] if shape[0] != 'via1']}
    open_cut = fixtures.saved(work, tech, 'bus_open_cut', broken)
    _, x0, y0, x1, y1 = baseline[first][0]
    bridge = ('metal2', x0, y1, (x0+x1)//2, baseline[second][0][2])
    shorted = fixtures.saved(work, tech, 'bus_bridge', {**baseline, first: [*baseline[first], bridge]})
    changed = {name: replace(net, pins=dict(net.pins)) for name, net in route.nets.items()}
    a, b = 'macro/D[0]', 'macro/D[1]'
    changed[first].pins[a], changed[second].pins[b] = changed[second].pins[b], changed[first].pins[a]
    controls = dict(
        deleted_via=refusal(lambda: verify(open_cut), 'Disconnected terminal component'),
        bridged_routes=refusal(lambda: verify(shorted), 'Short between'),
        swapped_bus_landing=refusal(lambda: verify(original, replace(route, nets=changed)), 'Wrong net'))
    assert len(verify(original)) == 2
    return controls


def with_mask(route, name, layer, box):
    net = route.nets[name]
    record = (layer, box.left, box.bottom, box.right, box.top)
    return replace(route, nets={**route.nets, name: replace(net, masks=[*net.masks, record])})


def abutting_box(layout, cells, route, top_metal, tech):
    layer = layout.find_layer(*tech['layers']['metal1']['gds'])
    width = int(tech['layers']['metal1']['min_width_nm'] / tech['dbu_nm'])
    for instance, (master, orient, x, y) in sorted(route.instances.items()):
        transform = geometry.cell_transform(db, orient, x, y)
        drawing = db.Region(cells[master].shapes(layer)).transformed(transform).merged()
        accesses = geometry.mask_regions(
            (box for net in route.nets.values() for pin, (_, boxes) in net.pins.items()
             if pin.rpartition('/')[0] == instance for box in boxes), db)
        foreign = drawing - accesses['metal1']
        for polygon in foreign.each():
            bounds = polygon.bbox()
            box = db.Box(bounds.left, bounds.top, bounds.right, bounds.top + width)
            patch = db.Region(box)
            if ((patch & drawing).is_empty() and (patch.edges() & foreign.edges()).length() > 0
                    and patch.interacting(top_metal).is_empty()):
                return instance, box
    raise AssertionError('No exposed internal cell metal edge for the short control')


def counter_gds_controls(work, flow, route, regions, tech, extra, kit):
    library = kit / 'libs.ref/zpdk45_std'
    layers = {row['name']: row for row in json.loads((kit / 'tech/layers.json').read_text())['layers']}
    original = flow / 'merged.gds'
    grid = int(tech['grid_nm'] / tech['dbu_nm'])

    def read(path=original, current=route):
        return geometry.read_gds(path, current, layers, library, db)

    layout, top, _, _ = read()
    top.shapes(layout.find_layer(*tech['layers']['metal2']['gds'])).insert(extra)
    stray = work / 'counter-stray-metal.gds'
    layout.write(str(stray))
    controls = dict(stray_gds_metal=refusal(lambda: geometry.verify_masks(read(stray)[3], regions, db),
                                           'merged GDS masks differ on metal2'))

    layout, top, _, _ = read()
    cut_layer = layout.find_layer(*tech['layers']['via1']['gds'])
    via = next(inst for inst in top.each_inst() if inst.cell.name.startswith(ROUTE_VIA_PREFIX)
               and not inst.cell.shapes(cut_layer).is_empty())
    via.delete()
    missing = work / 'counter-missing-gds-via.gds'
    layout.write(str(missing))
    layout, top, _, _ = read(missing)
    controls['deleted_gds_via'] = refusal(lambda: geometry.verify_cuts(layout, top, route, tech),
                                         'merged GDS cuts differ on via1')

    layout, top, _, _ = read()
    instance = min(route.instances)
    master, orient, x, y = route.instances[instance]
    transform = geometry.cell_transform(db, orient, x, y)
    cell = next(inst for inst in top.each_inst() if inst.cell.name == master and inst.trans == transform)
    cell.transform(db.Trans(grid, 0))
    moved = work / 'counter-moved-cell.gds'
    layout.write(str(moved))
    controls['moved_gds_cell'] = refusal(lambda: read(moved), 'GDS master placements differ from OpenDB')
    # Match the new placement while retaining the original saved terminal accesses.
    moved_route = replace(route, instances={**route.instances, instance: (master, orient, x + grid, y)})
    layout, top, cells, _ = read(moved, moved_route)
    controls['moved_cell_access'] = refusal(
        lambda: geometry.verify_accesses(layout, top, cells, layers, moved_route, regions, db),
        'Transformed LEF and GDS access differ: ' + instance + '/')

    layout, top, cells, masks = read()
    instance, edge = abutting_box(layout, cells, route, masks['metal1'], tech)
    top.shapes(layout.find_layer(*tech['layers']['metal1']['gds'])).insert(edge)
    abutting = work / 'counter-abutting-metal.gds'
    layout.write(str(abutting))
    changed = with_mask(route, 'clk', 'metal1', edge)
    changed_regions = {name: masks for name, masks, _ in geometry.route_regions(changed, tech, db)}
    layout, top, cells, masks = read(abutting, changed)
    geometry.verify_masks(masks, changed_regions, db)
    geometry.verify_cuts(layout, top, changed, tech)
    controls['edge_abutting_master_metal'] = refusal(
        lambda: geometry.verify_accesses(layout, top, cells, layers, changed, changed_regions, db),
        'Route clk contacts unowned master metal on ' + instance)
    return controls


def counter_input_controls(work, flow, route, regions, masks, tech, kit):
    work.mkdir()
    net = route.nets['clk']
    layer = 'metal2'
    minimum = int(tech['layers'][layer]['min_width_nm'] / tech['dbu_nm'])
    grid = int(tech['grid_nm'] / tech['dbu_nm'])
    x = max(mask.bbox().right for mask in masks.values()) + grid
    extra = db.Box(x, 0, x + 2 * minimum, minimum)
    controls = counter_gds_controls(work, flow, route, regions, tech, extra, kit)

    def read_regions(current):
        return {name: masks for name, masks, _ in geometry.route_regions(current, tech, db)}

    direction, boxes = net.pins['clk']
    pin_layer, x0, y0, x1, y1 = boxes[0]
    island = (pin_layer, x, y0, x + x1 - x0, y1)
    split = replace(net, pins={**net.pins, 'clk': (direction, [*boxes, island])})
    split_route = replace(route, nets={**route.nets, 'clk': split})
    split_regions = read_regions(split_route)
    controls['split_top_port'] = refusal(
        lambda: geometry.contacts(split_route, split_regions, tech, db), 'Split port clk')

    unsupported = with_mask(route, 'clk', 'metal4', extra)
    controls['unqualified_signal_layer'] = refusal(lambda: read_regions(unsupported),
                                                    'Unqualified layer or off-grid mask on clk: metal4')
    for label, width, message in (
        ('narrow_metal', minimum - grid, 'metal2: width below minimum'),
        ('overwide_metal', 513 * minimum, 'metal2 width beyond verified extrapolation range'),
    ):
        box = db.Box(x, 0, x + 2 * width, width)
        changed = with_mask(route, 'clk', layer, box)
        changed_regions = read_regions(changed)
        controls[label] = refusal(lambda: routed.width_limits(changed, changed_regions, tech), message)

    changed_flow = work / 'counter-changed-flow'
    changed_flow.mkdir()
    for name in ('flow.json', 'merge.json', *routed.FLOW_FILES):
        shutil.copyfile(flow / name, changed_flow / name)
    with (changed_flow / 'routed.def').open('ab') as stream:
        stream.write(b'\n')
    controls['changed_flow_digest'] = refusal(lambda: routed.completed_flow(changed_flow, kit),
                                               'Routed input digest differs: routed.def')
    routed.completed_flow(flow, kit)
    routed.width_limits(route, regions, tech)
    return controls


def sta_probe(work, flow, spef_path, kit):
    library = read_libraries(kit / LIBERTY_PATH).path('tt')
    path = work / 'annotate.tcl'
    path.write_text(f'''read_liberty {scripts.quote(library)}
read_verilog {scripts.quote(flow/'routed.v')}
link_design counter4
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
puts "@END"
''')
    result = command([executable('sta'), '-threads', '1', '-exit', path],
                     spef_path.parent / 'annotation.log', cwd=work)
    assert not any(line.startswith(('Error:', 'Warning:')) for line in result.stdout.splitlines())
    _, payload = result.stdout.split('@INVENTORY\n', 1)
    inventory, annotation = payload.split('@ANNOTATION\n', 1)
    report, _ = annotation.split('@END', 1)
    missing, partial = _annotation(report.strip('\n'))
    assert not missing and not partial, f'OpenSTA annotation missing {missing}, partial {partial}'
    ports = defaultdict(list)
    for row in inventory.splitlines():
        net, pin = row.split('\t')
        ports[net].append(pin)
    return {net: sorted(pins) for net, pins in ports.items()}


def counter(work, tech, *, kit=KIT):
    design = ROOT / 'examples/digital/counter4'
    flow = work / 'counter'
    digital_flow('counter4', [design/'counter4.v'], design/'counter4.sdc', flow, kit, job_budget())
    masks = work / 'counter-readback'
    masks.mkdir()
    top, _, flow_sha, _ = routed.completed_flow(flow, kit)
    route, inventory, regions, contacts, top_masks, _ = routed.get_geometry(kit, flow, masks, top, tech, db)
    input_controls = counter_input_controls(work / 'counter-controls', flow, route, regions, top_masks, tech, kit)
    selections, caps, outputs = {}, {}, {}
    for selector in CORNERS:
        out = work / f'counter-{selector}'
        argv = [sys.executable, '-m', 'generators.digital.rcx.routed', '--pdk', kit,
                '--flow-dir', flow, '--rc-corner', selector, '--out', out]
        command(argv, work / f'counter-{selector}.log', cwd=ROOT)
        receipt = routed.validate_output(out, inventory, flow_sha, selector)
        decoded = read_spef((out/'routed.spef').read_text())
        annotation = sta_probe(work, flow, out/'routed.spef', kit)
        expected = receipt['annotations']
        actual = {name: sorted(wire.terminals) for name, wire in decoded.wires.items()}
        assert annotation == expected == actual, f'Exact annotation inventory differs at {selector}'
        assert {name: sorted(pins) for name, pins in receipt['electrical_pin_locations'].items()} == actual
        assert all(wire.resistors for wire in decoded.wires.values())
        assert any(count > 1 for pins in contacts.values() for count in map(len, pins.values()))
        caps[selector] = caps_by_net(decoded)
        selections[selector] = dict(exact_annotation=annotation, exclusions=receipt['exclusions'],
                                    spef_sha256=receipt['spef_sha256'], field=receipt['field_solver'],
                                    physical_mask=receipt['physical_mask'], cut_counts=receipt['cut_counts'],
                                    physical_mutual_nodes=len(decoded.mutual),
                                    totals=receipt['net_totals'])
        outputs[selector] = out
    nominal = caps['typ']
    for selector in CORNERS:
        factor = float(corners.load_corner(selector, kit_root=kit).interconnect_c_multiplier)
        for values, typical in zip(caps[selector], nominal, strict=True):
            assert values.keys() == typical.keys()
            for key, value in values.items():
                compare(value, typical[key] * factor)

    typ = outputs['typ']
    spef_path = typ / 'routed.spef'
    good = spef_path.read_bytes()
    spef_path.write_bytes((flow / 'nominal.spef').read_bytes())
    try:
        nominal_error = refusal(lambda: routed.validate_output(typ, inventory, flow_sha, 'typ'),
                                'Expected exactly one routed SPEF identity')
    finally:
        spef_path.write_bytes(good)
    routed.validate_output(typ, inventory, flow_sha, 'typ')

    relocated = work / 'relocated kit'
    shutil.copytree(kit, relocated)
    (relocated / corners.INSTALLED).unlink()
    stale = work / 'missing-policy'
    stale.mkdir()
    for name in routed.OUTPUTS:
        shutil.copy2(typ / name, stale / name)
    failed = subprocess.run([sys.executable, '-m', 'generators.digital.rcx.routed', '--pdk', relocated,
                             '--flow-dir', flow, '--rc-corner', 'typ', '--out', stale],
                            capture_output=True, text=True, cwd=ROOT)
    assert failed.returncode == 2 and 'missing extraction input' in failed.stderr and not stale.exists()
    return selections, dict(input_controls, nominal_spef=nominal_error,
                            missing_relocated_policy='exit 2, missing extraction input, no successful output')


def run(work):
    folder = Path(mkdtemp(prefix='run-', dir=work))
    inputs, (table, stack), tech = Inputs(KIT), extract.load_inputs(), extract.technology()
    guide = analog_fixtures.guide(folder / 'guide', KIT)
    case = analog.add_signal_via(db, guide, folder, inputs)
    bindings = layout_ports.read_layout_ports(case.gds, case.schematic, case.placements,
                                               report=folder/'overlap.lvsdb', root=KIT,
                                               application=Path(executable('klayout')))
    flat = asdict(bindings)
    flat['dbu_nm'] = float(bindings.dbu_nm)

    coupons = [fixtures.straight(folder, tech, layer, length) for layer in fixtures.LAYERS
               for length in (40_000, 140_000)]
    coupons.extend(fixtures.cut_array(folder, tech, layer, count)
                   for layer in fixtures.CUTS for count in (1, 2))
    coupons.extend(fixtures.stack(folder, tech, layer) for layer in ('metal3', 'metal4'))
    two_spans = fixtures.two_spans(folder, tech)
    coupons.append(two_spans)
    plates = [(upper, lower, *fixtures.plates(folder, tech, upper, lower))
              for lower, upper in zip(fixtures.LAYERS, fixtures.LAYERS[1:])]
    side = [fixtures.parallel(folder, tech, shield) for shield in (False, True)]
    measured = native(folder, {'overlap': dict(gds=str(case.gds), bindings=flat)}, coupons)

    r_coupons = resistance_coupons(measured['coupons'], table, tech)
    c_coupons = capacitance_coupons(folder, plates, two_spans, side, measured['coupons'], stack, tech)
    comparisons, electrical_controls = overlap(folder, case, measured['flat']['overlap'], tech)
    geometry_controls = connectivity_controls(folder, tech)

    lead = []
    for length in (0, analog.LEAD_LENGTH_UM):
        drawing = analog.add_lead(db, guide, folder, inputs, length)
        decks = {}
        for selector in CORNERS:
            path = folder / f'isolated-{length}-{selector}.spice'
            result = analog.invoke(drawing, path, selector, KIT, folder)
            decks[selector], _ = analog.verify_extraction(result, path, drawing, selector, KIT, inputs)
        lead.append(decks)
    c_coupons['metal1_isolated'] = analog.compare_lead(*lead, KIT, inputs)
    route, route_controls = counter(folder, tech)
    controls = {**electrical_controls, **geometry_controls, **route_controls}
    return dict(counts=dict(corners=len(CORNERS), annotated_nets=len(route['typ']['exact_annotation']),
                            annotated_terminals=sum(map(len, route['typ']['exact_annotation'].values())),
                            negative_controls=len(controls), saved_coupons=len(list(folder.glob('*.gds')))),
                measurements=dict(native_analog_overlap=comparisons, resistance_coupons=r_coupons,
                                  capacitance_coupons=c_coupons, counter=route, controls=controls),
                tool_versions={'klayout': db.__version__})


if __name__ == '__main__':
    raise SystemExit(main('digital/routed_rc', run))
