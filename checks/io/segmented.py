# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read back the passive ring's emitted views and check the drawn connections."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import re

from checks.common import CheckFailure, job_budget, write_json
from checks.io.fixtures import drawn, oriented, short_core_to_ground, supply_measurements, transform
from checks.io.openroad.geometry import lef_field
from checks.io.segmented_fixture import (CORE, IO, NETS, REFERENCE, TOP, end_strip, layout, placed,
                                         plan, seams, terminal_probes)
from checks.io.views import (compare_geometry, compare_obstructions, expected_geometry, gds_geometry,
                             metal_components, openroad_geometry, read_gds, shapes)
from generators.digital.stdcells.lef import box
from generators.io.cells import Cell, Pin, Port
from generators.io.frame import CORE_METAL, PAD_METAL, RAIL_METAL, SUPPLIES, Frame
from generators.io.resistance import SUPPLY_PATH_LIMIT_OHM
from generators.io.segmented import LIBRARY, catalog, emit, pin_uses
from generators.io.views import wide_spacing_tiers, write_gds
from generators.klayout import release
from generators.klayout.netlist_ref import subcircuits
from generators.pcells.tapvia import Rectangle

CDL_CLAMPS = [
    ['XCLAMP_VSSIO', 'VSSIO', 'ANA', 'dio_np', 'W=1000', 'L=2000'],
    ['XCLAMP_VDDIO', 'ANA', 'VDDIO', 'dio_pn', 'W=1000', 'L=2000'],
]


def read_masters(library, frame):
    cells, pins, blocked = {}, {}, {}
    selected = release.kit_version(frame.inputs.root / 'tech')
    for name in catalog():
        path = library/'gds'/f'{name}.gds'
        size, pin_boxes, obstructions = gds_geometry(path, name, frame, selected=selected)
        # Reconstruct physical terminals from pin-purpose shapes before LEF promotion.
        raw = gds_geometry(path, name, frame, selected=(5, 5))[1] if selected >= (6, 0) else pin_boxes
        source, top = read_gds(path, name, frame)
        geometry = []
        for layer in frame.inputs.layers:
            info = frame.inputs.layers[layer]
            if 'drawing' not in info['purposes']:
                continue
            for shape in shapes(source, top, frame, layer):
                assert shape.is_box(), f'{name}: expected a drawn rectangle on {layer}'
                r = shape.box
                geometry.append(Rectangle(info['gds_layer'], info['purposes']['drawing'],
                                          r.left, r.bottom, r.right, r.top))
        def port(layer, bounds):
            info = frame.inputs.layers[layer]
            return Port(layer, Rectangle(info['gds_layer'], info['purposes']['pin'], *bounds))

        terminals = tuple(Pin(pin, tuple(port(layer, bounds) for layer, *bounds in rectangles.elements()))
                          for pin, rectangles in raw.items())
        labels = tuple((info['gds_layer'], info['purposes']['label'], s.text.string, s.text.x, s.text.y)
                       for layer, info in frame.inputs.layers.items() if 'label' in info['purposes']
                       for s in shapes(source, top, frame, layer, 'label'))
        cells[name] = Cell(name, *size, tuple(geometry), labels, terminals)
        pins[name] = size, pin_boxes
        blocked.update(obstructions)
    return cells, pins, blocked


def check_core_access(cell, net, boxes, frame, tiers):
    """Compare core access with the raw pin and any containing strap requiring wider spacing."""
    def spacing(bounds):
        x1, y1, x2, y2 = bounds
        width, run = sorted((x2-x1, y2-y1))
        return max((gap for w, length, gap in tiers if width > w and run > length), default=0)

    raw = [box(p.shape) for pin in cell.terminals if pin.name == net
           for p in pin.ports if p.layer == CORE_METAL]
    assert raw and all((b[1], b[3]) == (0, frame.pin_depth) for b in raw), (
        f'{cell.name}/{net}: raw metal1 access')
    expected = set()
    for pin in raw:
        straps = {box(r) for r in drawn(cell, CORE_METAL, frame)
                  if r.x1 <= pin[0] and r.y1 <= pin[1] and r.x2 >= pin[2] and r.y2 >= pin[3]
                  and spacing(box(r)) > spacing(pin)}
        expected.update(straps or [pin])
    access = Counter(bounds[1:] for bounds in boxes.elements() if bounds[0] == CORE_METAL)
    assert access == Counter(expected) and all(b[1] == 0 and b[3] >= frame.pin_depth for b in access), (
        f'{cell.name}/{net}: metal1 access')


def check_views(out, library, frame, cells, geometry, blocked, tech):
    _, slots = plan(frame.pitch)
    selected = release.kit_version(frame.inputs.root / 'tech')
    tiers = wide_spacing_tiers(frame.inputs).get(CORE_METAL, ()) if selected >= (6, 0) else ()
    combined, ignored = subcircuits((library/'cdl'/f'{LIBRARY}.cdl').read_text())
    assert not ignored and combined.keys() == {n.lower() for n in cells}, 'CDL inventory mismatch'
    specs = catalog()
    dimensions = {name: spec.dimensions for name, spec in specs.items()}
    # The unused five-pitch IO-bank filler has the same local pin contract.
    examples = {s.master: s for s in slots}
    examples['IO_FILL_5_IO'] = replace(examples['IO_FILL_5_CORE'], incoming=IO, outgoing=IO)
    for name, cell in cells.items():
        slot = examples[name]
        cdl, ignored = subcircuits((library/'cdl'/f'{name}.cdl').read_text())
        expected_pins = list(dict.fromkeys((*slot.incoming, *slot.outgoing)))
        if slot.plate and slot.plate not in expected_pins:
            expected_pins.append(slot.plate)
        expected_body = CDL_CLAMPS if slot.plate == 'ANA' else []
        assert not ignored and cdl == {name.lower(): (name, expected_pins, expected_body)}, (
            f'{name}: unexpected CDL pins or devices')
        assert cdl[name.lower()] == combined[name.lower()], f'{name}: CDL views disagree'
        size, pins = geometry[name]
        assert size == (slot.width, frame.pitch) and pins.keys() == set(expected_pins), f'{name}: GDS outline or pins'
        for net, boxes in pins.items():
            layers = {rect[0] for rect in boxes}
            want = {RAIL_METAL} if net in (*slot.incoming, *slot.outgoing) else set()
            if net in (*CORE, *IO) and slot.plate in (*CORE, *IO, 'ANA'):
                want.add(CORE_METAL)
            if net == slot.plate:
                want.update((CORE_METAL, PAD_METAL))
            assert layers == want, f'{name}/{net}: unexpected GDS pin layers {layers}'
            if CORE_METAL in layers:
                check_core_access(cell, net, boxes, frame, tiers)
            for layer, *bounds in boxes:
                if layer == PAD_METAL:
                    assert tuple(bounds) == frame.plate_box, f'{name}/{net}: plate bounds'
        openings = drawn(cell, 'pad', frame)
        expected_openings = (frame.inputs.rectangle('pad', frame.opening_box),) if slot.plate else ()
        assert openings == expected_openings, f'{name}: pad opening mismatch'
        if specs[name].base in ('IO_FILL_1', 'IO_FILL_5'):
            local = replace(slot, name=name, turn=0, x=0, y=0)
            check_filler_tracks(library/'gds'/f'{name}.gds', local, frame, pins)
            if name == 'IO_FILL_5_IO':
                check_short_filler(out, cell, local, frame)

    def compare(path, expected):
        lef_text = path.read_text()
        for _, macro in re.findall(r'(?ms)^MACRO (\w+)\n(.*?)^END \1[ \t]*$', lef_text):
            assert lef_field(macro, 'ORIGIN') == '0 0', f'{path.name}: wrong LEF origin'
        records, obstructions = openroad_geometry(path, out, tech)
        compare_geometry(records, expected_geometry(expected, frame, specs=dimensions, uses=pin_uses()))
        compare_obstructions(obstructions, {key: value for key, value in blocked.items() if key[0] in expected},
                             lef_text=lef_text)

    for name in cells:
        compare(library/'lef'/f'{name}.lef', {name: geometry[name]})
    compare(library/'lef'/f'{LIBRARY}.lef', geometry)


def check_filler_tracks(path, slot, frame, pins):
    """Require the drawn tracks and named pins to reach both filler edges."""
    import klayout.db as db

    source, top = read_gds(path, slot.name, frame)
    drawing = db.Region([shape.box for shape in shapes(source, top, frame, RAIL_METAL)])
    for track, net in zip(SUPPLIES, slot.incoming, strict=True):
        pin = db.Region([db.Box(*bounds) for layer, *bounds in pins[net] if layer == RAIL_METAL])
        for incoming, end in ((True, 'left'), (False, 'right')):
            strip = db.Region(db.Box(*end_strip(slot, frame, track, incoming)))
            assert (strip-drawing).is_empty(), f'{slot.name}: incomplete {net} drawing at {end} edge'
            assert (strip-pin).is_empty(), f'{slot.name}: incomplete {net} pin at {end} edge'
    check_local_tracks(drawing, slot, frame)


def check_short_filler(out, cell, slot, frame):
    rail, = (r for r in drawn(cell, RAIL_METAL, frame) if r.y1 == frame.rail_y['VDD'])
    end = rail.x2-frame.dbu(1000)
    net = slot.outgoing[1]
    terminals = tuple(replace(pin, ports=tuple(replace(p, shape=replace(p.shape, x2=end)) for p in pin.ports))
                      if pin.name == net else pin for pin in cell.terminals)
    short = replace(cell, terminals=terminals,
                    rectangles=tuple(replace(r, x2=end) if r == rail else r for r in cell.rectangles))
    path = out/'short-filler.gds'
    write_gds(short, path, library=LIBRARY)
    _, pins, _ = gds_geometry(path, cell.name, frame)
    try:
        check_filler_tracks(path, slot, frame, pins)
    except AssertionError as exc:
        assert str(exc) == f'{slot.name}: incomplete {net} drawing at right edge', str(exc)
    else:
        raise AssertionError('Shortened filler escaped the master track check')


def check_local_tracks(region, slot, frame):
    import klayout.db as db

    outline = slot.box((0, 0, slot.width, frame.pitch), frame.pitch)
    # KLayout minimum coherence separates polygons that meet only at a vertex.
    local = list((region & db.Region(db.Box(*outline))).merged(True, 0).each())
    component_nets = defaultdict(set)
    net_components = defaultdict(set)
    for _, net, point in terminal_probes(slot, frame):
        found = [i for i, shape in enumerate(local) if shape.inside(db.Point(*point))]
        assert len(found) == 1, f'{slot.name}: missing {net} endpoint'
        node, = found
        component_nets[node].add(net)
        net_components[net].add(node)
    for nets in component_nets.values():
        assert len(nets) == 1, f'{slot.name}: joined ' + ' and '.join(sorted(nets))
    for net, components in net_components.items():
        assert len(components) == 1, f'{slot.name}: open {net} track'


def check_tracks(region, slots, frame):
    """Prove both track runs within each tile and the full edge at each seam."""
    import klayout.db as db

    for slot in slots:
        check_local_tracks(region, slot, frame)

    checked = 0
    for first, second in seams(slots):
        assert first.outgoing == second.incoming, f'{first.name}/{second.name}: invalid bank plan'
        for track in SUPPLIES:
            a = db.Box(*end_strip(first, frame, track, False))
            b = db.Box(*end_strip(second, frame, track, True))
            joined = db.Region([a, b]).merged(True, 0)
            assert joined.count() == 1 and joined.area() == a.area()+b.area(), (
                f'{first.name}/{second.name}: {track} ends are misaligned')
            assert (joined-region).is_empty(), f'{first.name}/{second.name}: incomplete {track} seam'
            checked += 1
    return checked


def inspect_ring(path, frame):
    import klayout.db as db

    source, top = read_gds(path, TOP, frame)
    size, slots = plan(frame.pitch)
    assert (top.bbox().width(), top.bbox().height()) == size, 'Wrong ring outline'
    drawing, regions, component, root = metal_components(source, top, frame)
    seam_count = check_tracks(drawing[RAIL_METAL], slots, frame)
    center = db.Region(db.Box(frame.pitch, frame.pitch, size[0]-frame.pitch, size[1]-frame.pitch))
    assert all((region & center).is_empty() for region in drawing.values()), 'Metal in the ring center'

    wanted = dict((f'{s.name}_{end}', net) for s in slots for end, net, _ in terminal_probes(s, frame))
    wanted.update((f'{s.name}_{layer}', s.plate) for s in slots if s.plate for layer in (CORE_METAL, PAD_METAL))
    wanted.update((net, net) for net in NETS)
    seen = set()
    components = defaultdict(set)
    for layer in drawing:
        for label in shapes(source, top, frame, layer, 'label'):
            name = label.text.string
            assert name in wanted and name not in seen, f'Unexpected top label {name}'
            seen.add(name)
            node = root(component(layer, db.Point(label.text.x, label.text.y)))
            components[node].add(wanted[name])
    assert seen == wanted.keys(), 'Missing top observations'
    for nets in components.values():
        assert len(nets) == 1, 'Joined metal nets ' + ' and '.join(sorted(nets))
    assert len(components) == len(NETS), 'Open observed metal net'
    assert set(components) == {root((layer, i)) for layer, polygons in regions.items()
                               for i in range(len(polygons))}, 'Unobserved metal component'
    return seam_count


def supply_paths(cells, frame):
    measured = {}
    for bank in (CORE, IO):
        for net, role in zip(bank, SUPPLIES, strict=True):
            cell = cells[f'IO_{net}']
            pin, = (p for p in cell.terminals if p.name == net)
            probe = replace(cell, name=f'IO_{role}', terminals=(replace(pin, name=role),))
            paths = supply_measurements(probe)
            assert all(0 < value <= SUPPLY_PATH_LIMIT_OHM for value in paths.values()), (net, paths)
            measured[net] = paths
    aux = cells['IO_AUX_CORE']
    names = dict(zip((*CORE, 'AUX'), (*SUPPLIES, 'CVDD'), strict=True))
    probe = replace(aux, name='IO_CVDD', terminals=tuple(replace(p, name=names[p.name]) for p in aux.terminals))
    paths = supply_measurements(probe)
    assert all(paths[rail] == float('inf') for rail in SUPPLIES), 'Auxiliary plate has a passing rail path'
    assert 0 < paths['core'] <= SUPPLY_PATH_LIMIT_OHM, paths
    shorted = supply_measurements(short_core_to_ground(probe, frame))
    assert 0 < shorted['VSS'] < float('inf') and shorted['VDD'] == float('inf'), shorted
    measured['AUX'] = {'core': paths['core']}
    return measured


def run_cases(out, cases, deck, rules, execute):
    """Run the layout cases in parallel and keep each case's own error."""
    def attempt(case):
        try:
            return execute(out, case, deck, rules)
        except Exception as exc:
            return dict(name=case.name, kind=case.kind, error=str(exc) or type(exc).__name__)

    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        records = list(pool.map(attempt, cases))
    write_json(out/'cases.json', records)
    return records, [record['error'] for record in records if 'error' in record]


def run(out, pdk, deck, rules, Case, execute):
    out.mkdir(parents=True, exist_ok=True)
    frame = Frame()
    library = out/'library'
    emit(library)
    cells, pins, blocked = read_masters(library, frame)
    check_views(out, library, frame, cells, pins, blocked, pdk/'libs.tech/lef/zpdk45.tech.lef')

    def write(name, cell):
        path = out/f'{name}.gds'
        write_gds(cell, path, library=LIBRARY)
        return path

    cases = [Case(f'{name}-R{turn*90}', write(f'{name}-R{turn*90}', oriented(cell, turn)))
             for name, cell in cells.items() for turn in range(4)]
    _, slots = plan(frame.pitch)
    # Ring DRC covers every seam. Separate pair coupons also put each
    # track-to-breaker and corner join through all four absolute rotations.
    examples = [('straight', 'n1', 'n2'), ('corner', 'nw', 'core_supply'),
                ('corner-in', 'w1', 'nw'), ('breaker-in', 'e1', 'break_e'),
                ('breaker-out', 'break_e', 'e2')]
    by_name = {slot.name: slot for slot in slots}
    for name, first, second in examples:
        pair = [placed(cells[by_name[tag].master], by_name[tag]) for tag in (first, second)]
        rectangles = tuple(r for cell in pair for r in cell.rectangles)
        x, y = min(r.x1 for r in rectangles), min(r.y1 for r in rectangles)
        width, height = max(r.x2 for r in rectangles)-x, max(r.y2 for r in rectangles)-y
        coupon = transform(Cell(TOP, width, height, rectangles, (), ()), 0, -x, -y)
        for turn in range(4):
            identity = f'{name}-pair-R{turn*90}'
            cases.append(Case(identity, write(identity, oriented(coupon, turn))))

    ring_cell = layout(cells, frame)
    ring = write('ring', ring_cell)
    seam_count = inspect_ring(ring, frame)
    reference = out/'ring.cdl'
    reference.write_text(REFERENCE)
    cases += [Case('ring', ring), Case('ring', ring, netlist=reference, top=TOP, mixed=True)]
    for turn in (1, 2, 3):
        identity = f'ring-R{turn*90}'
        cases.append(Case(identity, write(identity, oriented(ring_cell, turn))))
    controls = {
        'positive-bridge': 'break_e: joined VDDC and VDDIO',
        'return-bridge': 'break_e: joined VSSC and VSSIO',
        'filler-open': 'w1: open VDDC track',
        'filler-vertex': 'w1: open VDDC track',
        'corner-rotated': 'nw: joined VDDC and VSSC',
        'plate-short': 'Joined metal nets AUX and VSSC',
    }
    for fault, reason in controls.items():
        gds = write(fault, layout(cells, frame, fault=fault))
        try:
            inspect_ring(gds, frame)
        except AssertionError as exc:
            assert str(exc) == reason, f'{fault}: {exc}'
        else:
            raise AssertionError(f'{fault} escaped the metal check')
        if fault in ('positive-bridge', 'return-bridge'):
            cases.append(Case(fault, gds))
        if fault in ('positive-bridge', 'return-bridge', 'plate-short'):
            cases.append(Case(fault, gds, netlist=reference, top=TOP, mismatch=True, mixed=True))
    reverse = write('diode-reversed', layout(cells, frame, fault='diode-reversed'))
    assert inspect_ring(reverse, frame) == seam_count, 'Diode control changed drawn metal'
    cases.append(Case('diode-reversed', reverse, netlist=reference, top=TOP, mismatch=True, mixed=True))
    reverse_reference = out/'reversed-reference.cdl'
    reverse_reference.write_text(REFERENCE.replace('ANA VDDIO dio_pn', 'VDDIO ANA dio_np'))
    cases.append(Case('diode-reversed-confirmation', reverse, netlist=reverse_reference, top=TOP, mixed=True))

    records, errors = run_cases(out, cases, deck, rules, execute)
    complete = [case for case in records if 'error' not in case]
    diode_detected = sum(case['name'] in ('diode-reversed', 'diode-reversed-confirmation')
                         for case in complete) == 2
    counts = dict(segmented_masters=len(cells), segmented_ring_cells=len(slots), segmented_track_seams=seam_count,
                  segmented_positive_components=2, segmented_return_components=2,
                  segmented_drc_cases=sum(case['kind'] == 'drc' for case in complete),
                  segmented_lvs_matches=sum(case['kind'] == 'lvs' and not case['control'] for case in complete),
                  segmented_controls=len(controls)+1+diode_detected,
                  segmented_density_min_warnings=sum(case.get('density_min_warnings', 0) for case in complete),
                  segmented_density_max_warnings=sum(case.get('density_max_warnings', 0) for case in complete))
    if errors:
        raise CheckFailure(errors, counts, {})
    return counts, supply_paths(cells, frame)
