# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native checks for the private fixed-cell views and their prescribed faults."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
import re
from tempfile import mkdtemp

from checks.common import CheckFailure, job_budget, write_json
from checks.io.active_electrical import check_logic, check_symbols, pad_dc
from checks.io.active_placement import check_ring
from checks.io.fixtures import oriented
from checks.io.segmented import check_filler_tracks
from checks.io.segmented_fixture import Slot
from checks.io.shifters import replace_once
from checks.io.views import (compare_geometry, compare_obstructions, expected_geometry,
                             gds_geometry, openroad_geometry)
from checks.schematic.check import Native
from generators.digital.stdcells.junction import decimal
from generators.io.active import CIRCUITS, DIMENSIONS, LIBRARY, PADS, PHYSICAL, SPECS, USES, install
from generators.io.active_layout import pad_layout
from generators.io.catalog import BANKS, Kind
from generators.io.cells import shift
from generators.io.frame import CORE_METAL, RAIL_METAL, Frame
from generators.io.views import write_gds
from generators.klayout.netlist_ref import parse, subcircuits
from generators.pcells import via_stack

REFERENCE = Path(__file__).with_name('active_reference.cdl')


def reference_cards():
    circuits, ignored = subcircuits(REFERENCE.read_text())
    assert not ignored
    return {name: '\n'.join(('.subckt ' + ' '.join((name, *pins)),
                             *(' '.join(fields) for fields in body), '.ends '+name, ''))
            for name, pins, body in circuits.values()}


def logical_signature(text, name, *, exclude_clamps=False):
    reference, ignored = parse(text, name)
    assert not ignored, f'{name}: ignored CDL lines'
    return Counter((d['device'], tuple(d['terminals'].items()), tuple(sorted(d['parameters'].items())))
                   for d in reference['devices'] if not (exclude_clamps and d['device'].startswith('dio_')))


def misplaced_lef_pin(text, frame):
    pattern = (r'(?ms)(^MACRO IO_BIDIR_IO\n.*?^  PIN OE\n.*?^      LAYER metal1 ;\n'
               r'      RECT )([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+) ;')
    def move(match):
        prefix, x1, y1, x2, y2 = match.groups()
        step = frame.inputs.grid*frame.inputs.dbu_nm/1000
        return f'{prefix}{decimal(Fraction(x1)+step)} {y1} {decimal(Fraction(x2)+step)} {y2} ;'

    altered, count = re.subn(pattern, move, text)
    assert count == 1, 'Expected one bidirectional OE access'
    return altered


def check_views(out, library, tech, cells, frame, reference):
    geometry, blocked = {}, {}
    combined, ignored = subcircuits((library/'cdl'/f'{LIBRARY}.cdl').read_text())
    assert not ignored and combined.keys() == {n.lower() for n in cells}
    for name, cell in cells.items():
        spec = SPECS[name]
        nodes = (PADS | CIRCUITS)[name].nodes if name in reference else ()
        # These legacy drivers also carry internal metal labels.
        internal = {net for net, _ in nodes} if nodes else {
            row[2] for row in cell.labels if row[2] not in spec.pin_order}
        gds = library/'gds'/f'{name}.gds'
        size, pins, obstructions = gds_geometry(gds, name, frame, internal_labels=internal)
        assert size == (cell.width, cell.height) and pins.keys() == set(spec.pin_order), name
        for pin in spec.terminals:
            assert {box[0] for box in pins[pin.name]} == set(pin.contacts), (name, pin.name)
        if spec.kind == Kind.FILLER:
            rails = BANKS[spec.banks[0]].rails
            check_filler_tracks(gds, Slot(name, name, rails, rails, None, 'NORTH', 0, cell.width, 0, 0),
                                frame, pins)
        text = (library/'cdl'/f'{name}.cdl').read_text()
        one, ignored = subcircuits(text)
        assert not ignored and one == {name.lower(): combined[name.lower()]}, f'{name}: different CDL views'
        _, order, body = one[name.lower()]
        assert tuple(order) == spec.pin_order, f'{name}: CDL pin order'
        if spec.kind in PHYSICAL:
            assert not body, f'{name}: unexpected circuit in physical cell'
        if name in reference:
            assert logical_signature(text, name) == logical_signature(reference[name], name), name
            spice = (library/'spice'/f'{name}.spice').read_text()
            assert logical_signature(spice, name) == logical_signature(text, name, exclude_clamps=True), name
        geometry[name] = size, pins
        blocked.update(obstructions)

    def compare(path, masters):
        actual, obs = openroad_geometry(path, out, tech)
        wanted = expected_geometry(masters, frame, specs=DIMENSIONS, uses=USES)
        compare_geometry(actual, wanted)
        compare_obstructions(obs, {k: r for k, r in blocked.items() if k[0] in masters}, lef_text=path.read_text())

    for name in cells:
        compare(library/'lef'/f'{name}.lef', {name: geometry[name]})
    combined_lef = library/'lef'/f'{LIBRARY}.lef'
    compare(combined_lef, geometry)
    fault = out/'moved-oe.lef'
    fault.write_text(misplaced_lef_pin(combined_lef.read_text(), frame))
    actual, _ = openroad_geometry(fault, out, tech)
    wanted = expected_geometry(geometry, frame, specs=DIMENSIONS, uses=USES)
    assert actual != wanted, 'Displaced LEF contact escaped readback'
    delta = list((actual-wanted).elements()) + list((wanted-actual).elements())
    assert len(delta) == 2 and all(row.startswith('RECT IO_BIDIR_IO OE metal1 ') for row in delta), delta
    compare(combined_lef, geometry)
    return len(cells)


def extracted(report):
    import klayout.db as db

    def records(circuit):
        items = Counter()
        for device in circuit.each_device():
            kind = device.device_class()
            nets = [device.net_for_terminal(t.id()).name for t in kind.terminal_definitions()]
            if kind.name.endswith('_core'):
                nets[0], nets[2] = sorted((nets[0], nets[2]))
            if kind.name == 'res_poly':
                nets.sort()
            dims = tuple(device.parameter(p.id()) for p in kind.parameter_definitions())
            items[(kind.name, *dims, *nets)] += 1
        return items

    dbs = db.LayoutVsSchematic()
    dbs.read(str(report))
    return records(dbs.netlist().top_circuit()), records(dbs.reference.top_circuit())


def clamp_coupon(cell, frame, *, wrong=False):
    # The separate VDDC terminal runs below the metal4 VDDIO trunk.
    # At the upper diode, replace only the path from the contacted well to its rail.
    name = 'CLAMP_RAIL_COUPON'
    u = frame.dbu
    shapes = list(cell.rectangles)
    core = frame.inputs.layers[CORE_METAL]['gds_layer']
    y = frame.stack_y
    tie, = (r for r in shapes if r.layer == core and r.y1 == y and r.x2 > frame.core_x['VDD']
            and r.x1 < frame.core_x['VDD'])
    rail = frame.inputs.rectangle(RAIL_METAL, (u(37_000), y-u(150), u(38_000), y+u(150)))
    shapes.append(rail)
    if wrong:
        shapes.remove(tie)
        bottom, *stack = via_stack(bottom=CORE_METAL, top=3, rows=1, columns=1)
        dx, dy = tie.x1-bottom.x1, y-(bottom.y1+bottom.y2)//2
        upper = next(r for r in stack if r.layer == rail.layer)
        shapes.extend(shift(r, dx, dy) for r in (bottom, *stack))
        shapes.append(replace(upper, x1=upper.x1+dx, x2=rail.x2, y1=upper.y1+dy, y2=upper.y2+dy))
    info = frame.inputs.layers[RAIL_METAL]
    labels = (*cell.labels, (rail.layer, info['purposes']['label'], 'VDDC', u(37_500), y))
    return replace(cell, name=name, rectangles=tuple(shapes), labels=labels)


def check_layouts(out, library, cells, ring, frame, reference, deck, rules, Case, execute):
    def write(label, cell):
        path = out/f'{label}.gds'
        write_gds(cell, path, library=LIBRARY)
        return path

    def lvs_case(label, layout, top, ref, *, fault=False):
        file = out/f'{label}.cdl'
        file.write_text(ref)
        return Case(label, layout, netlist=file, top=top, mismatch=fault, mixed=True)

    cases = [Case('banked-ring', ring)]
    for name, cell in cells.items():
        gds = library/'gds'/f'{name}.gds'
        for turn in range(4):
            label = f'{name}-R{turn*90}'
            cases.append(Case(label, write(label, oriented(cell, turn)) if turn else gds))
        if name in reference:
            cases.extend(lvs_case(f'{name}-mixed-R{turn*90}', write(f'{name}-R{turn*90}', oriented(cell, turn))
                                  if turn else gds, name, reference[name]) for turn in range(4))
        elif SPECS[name].kind not in PHYSICAL:
            cdl = (library/'cdl'/f'{name}.cdl').read_text()
            cases.append(lvs_case(name, gds, name, cdl))

    name = 'IO_OUT_IO'
    good = library/'gds'/f'{name}.gds'
    cell, circuit = cells[name], PADS[name]
    marker_layer = frame.inputs.layers['thkox']['gds_layer']
    marker = next(r for r in cell.rectangles if r.layer == marker_layer)
    missing = replace(cell, rectangles=tuple(r for r in cell.rectangles if r != marker))
    cases.append(Case('removed-oxide-marker', write('removed-oxide-marker', missing), {'PRJ.VT.1': 1}))
    swapped = replace_once(reference[name], 'M3 PAD DRIVE_BAR VSSIO VSSIO ', 'M3 VSSIO DRIVE_BAR PAD VSSIO ')
    cases.append(lvs_case('reversed-source-drain', good, name, swapped, fault=True))
    omitted = replace(circuit, devices=tuple(d for d in circuit.devices if d.name != 'MDriveN2'))
    dropped = write('missing-output-unit', pad_layout(omitted))
    cases.append(lvs_case('missing-output-unit', dropped, name, reference[name], fault=True))
    coupon = clamp_coupon(cell, frame)
    coupon_ref = reference[name].replace('IO_OUT_IO', coupon.name).replace('PAD A\n', 'PAD A VDDC\n', 1)
    cases.append(lvs_case('local-clamp', write('local-clamp', coupon), coupon.name, coupon_ref))
    wrong_rail = write('opposite-clamp-rail', clamp_coupon(cell, frame, wrong=True))
    cases.append(lvs_case('opposite-clamp-rail', wrong_rail, coupon.name, coupon_ref, fault=True))

    def attempt(case):
        try:
            return execute(out, case, deck, rules)
        except (AssertionError, RuntimeError, OSError, ValueError) as exc:
            return dict(name=case.name, error=str(exc))

    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        records = list(pool.map(attempt, cases))
    write_json(out/'layout-cases.json', records)
    errors = [r['error'] for r in records if 'error' in r]
    counts = dict(banked_drc=sum(r.get('kind') == 'drc' and not r['control'] for r in records),
                  banked_mixed_lvs=sum(r.get('kind') == 'lvs' and not r['control'] for r in records),
                  banked_layout_controls=sum(r.get('control', False) for r in records))
    if errors:
        raise CheckFailure(errors, counts, {})

    drive = ('nfet_thkox', 2500, 360, 1, 1, 'PAD', 'DRIVE_BAR', 'VSSIO', 'VSSIO')
    clamp = ('dio_pn', 2000, 4000, 'PAD', 'VDDIO')
    for label, removed, added in (
        ('reversed-source-drain', drive, (*drive[:-4], 'VSSIO', 'DRIVE_BAR', 'PAD', 'VSSIO')),
        ('missing-output-unit', None, drive),
        ('opposite-clamp-rail', (*clamp[:-1], 'VDDC'), clamp),
    ):
        actual, expected = extracted(out/f'{label}.lvsdb')
        assert actual-expected == (Counter({removed: 1}) if removed else Counter()), label
        assert expected-actual == Counter({added: 1}), label
    return counts


def run(out, pdk, deck, rules, Case, execute):
    work = Path(mkdtemp(prefix='banked-', dir=out))
    native = Native(work/'schematic')
    versions = native.preflight()
    cells = install(native.pdk)
    library = native.pdk/'libs.ref'/LIBRARY
    frame = Frame()
    tech = pdk/'libs.tech/lef/zpdk45.tech.lef'
    reference = reference_cards()
    counts = {'banked_views': check_views(work, library, tech, cells, frame, reference),
              'banked_symbols': check_symbols(native), 'banked_logic_samples': check_logic(work/'logic', library)}
    dc = pad_dc(native, library)
    counts['banked_pad_dc'] = sum(map(len, dc.values()))
    seams, access, ring = check_ring(work, cells, library, tech, frame)
    counts.update(banked_seams=seams, banked_shifter_access=access)
    counts.update(check_layouts(work, library, cells, ring, frame, reference, deck, rules, Case, execute))
    counts['banked_view_controls'] = 3
    write_json(out/'banked-cases.json', dict(counts=counts, dc=dc))
    return versions, counts
