# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""KLayout batch macro for spiral resistance at the GDS pin planes."""
import json
from math import isclose
from pathlib import Path
import runpy
import sys

import pya

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from checks.models.inductor.static_gds import LiveSpiralCellError, read_static_gds, write_static_gds
from generators.pcells import zpdk45_pcells as api
from generators.pex import corners, extract, rules


def extraction_corners():
    kit = ROOT/'build/pdk'
    stack = rules.load_stack(kit/'tech/stack.json')
    tech = extract.technology(rules.build_rule_table(stack))
    result = {}
    for name in ('low', 'typ', 'high'):
        corner = corners.load_corner(name, kit_root=kit)
        layers = tech['layers'].copy()
        factors = {'metal10': corner.metal_sheet_r_multiplier, 'metal9': corner.metal_sheet_r_multiplier,
                   'via9': corner.via_r_per_cut_multiplier}
        for layer, factor in factors.items():
            item = layers[layer]
            layers[layer] = dict(item, resistance=item['resistance'] * float(factor))
        result[name] = dict(tech, layers=layers)
    return result


def centreline(boxes, start, width):
    """Recover one ordered path by trimming the square ends of the drawn runs."""
    half = width / 2
    runs = []
    for box in boxes:
        assert min(box.width(), box.height()) == width < max(box.width(), box.height()), box
        runs.append(((box.left + half, box.bottom + half), (box.right - half, box.top - half)))
    points = [start]
    axes = []
    while runs:
        (index,) = [i for i, run in enumerate(runs) if points[-1] in run]
        a, b = runs.pop(index)
        endpoint = b if a == points[-1] else a
        assert endpoint not in points, (start, endpoint)
        axes.append(int(a[0] == b[0]))
        points.append(endpoint)
    return points, sum(a != b for a, b in zip(axes, axes[1:]))


def measure(out, row, contract, layers, tech, wire_tech, *, context_control=False):
    layout = pya.Layout()
    layout.dbu = tech['dbu_nm'] / 1000
    variant = api.create(layout, contract['name'], row['parameters'])
    top = layout.create_cell(row['name'])
    top.insert(pya.CellInstArray(variant.cell_index(), pya.Trans()))
    path = out / (row['name'] + '.gds')
    write_static_gds(pya, layout, path)
    measured = read_masks(path, row, contract, layers, tech, wire_tech)

    if context_control:
        context_path = path.with_name(path.stem + '_with_context.gds')
        options = pya.SaveLayoutOptions()
        options.write_context_info = True
        layout.write(str(context_path), options)
        try:
            read_masks(context_path, row, contract, layers, tech, wire_tech)
        except LiveSpiralCellError as exc:
            if exc.cell_name != variant.name:
                raise
            print(exc)
        else:
            raise AssertionError(f'{context_path.name}: live-cell control escaped detection')
        restored = read_masks(path, row, contract, layers, tech, wire_tech)
        assert restored['mask'] == measured['mask'], path.name
        assert isclose(restored['native_ohm'], measured['native_ohm'], rel_tol=1e-12), path.name
        print(f'{path.name} resistance after reopening is {restored["native_ohm"]} ohm')
    return measured


def read_masks(path, row, contract, layers, tech, wire_tech):
    drawing = read_static_gds(pya, path)
    assert len(drawing.top_cells()) == 1 and drawing.dbu == tech['dbu_nm'] / 1000, path.name
    cell = drawing.top_cell()
    assert cell.name == row['name'], path.name

    def region(layer, purpose):
        entry = layers[layer]
        index = drawing.find_layer(entry['gds_layer'], entry['purposes'][purpose])
        assert index is not None, (path.name, layer, purpose)
        return pya.Region(cell.begin_shapes_rec(index))

    drawings = {name: region(name, 'drawing') for name in contract['layers'] if name in tech['layers']}
    assert drawings.keys() == {'metal10', 'metal9', 'via9'}, path.name
    boxes = {}
    for layer, shapes in drawings.items():
        polygons = list(shapes.each())
        assert polygons and all(poly.is_box() for poly in polygons), (path.name, layer)
        boxes[layer] = [poly.bbox() for poly in polygons]
    assert len(boxes['metal10']) == 4 * row['parameters']['N'] and len(boxes['metal9']) == 1, path.name
    ports, pins = [], {}
    first = boxes['metal10'][0]
    width = min(first.width(), first.height())
    assert width * tech['dbu_nm'] == row['parameters']['W'], path.name
    for terminal in contract['terminals']:
        layer = terminal['layer']
        pin, = region(layer, 'pin').each()
        box = pin.bbox()
        assert pin.is_box() and box.center().x == 0
        assert box.width() == box.height() == width and (pya.Region(pin) - drawings[layer]).is_empty()
        pins[terminal['name']] = box.center().x, box.center().y
        ports.append((layer, pin))
    assert set(pins) == {'A', 'B'}, path.name
    winding, elbows = centreline(boxes['metal10'], pins['A'], width)
    underpass, underpass_elbows = centreline(boxes['metal9'], pins['B'], width)
    assert elbows == len(winding) - 2 and underpass_elbows == 0 and winding[-1] == underpass[-1], path.name
    x, y = winding[-1]
    half = width / 2
    cut_width = tech['layers']['via9']['cut_size_nm'] / tech['dbu_nm']
    for cut in boxes['via9']:
        assert cut.width() == cut.height() == cut_width, path.name
        assert x - half <= cut.left < cut.right <= x + half, path.name
        assert y - half <= cut.bottom < cut.top <= y + half, path.name
    cuts = len(boxes['via9'])
    assert drawings['via9'].merged().area() == cuts * cut_width**2, path.name

    def nm(points):
        return [[x * tech['dbu_nm'], y * tech['dbu_nm']] for x, y in points]

    result = dict(mask=dict(width_nm=width * tech['dbu_nm'], winding_nm=nm(winding),
                            underpass_nm=nm(underpass[::-1]), elbows=elbows, cuts=cuts))
    if row['extract']:
        metals = {name: shapes.merged() for name, shapes in drawings.items()}
        result['native_ohm'] = extract.net_resistance(metals, ports, tech)
        if wire_tech:
            result['corner_ohm'] = {name: extract.net_resistance(metals, ports, selected)
                                    for name, selected in wire_tech.items()}
    return result


def coupon_resistances(directory, report, wire_tech, tech):
    fixtures = {}
    for name, expected_layers, port_layers in (
            ('bend', {'metal10'}, ['metal10', 'metal10']),
            ('spiral', {'metal10', 'metal9', 'via9'}, ['metal10', 'metal9'])):
        drawings = extract.read_gds(directory/f'{name}.gds', tech)
        pins = report['coupons'][name]['ports']
        assert drawings.keys() == expected_layers and pins.keys() == {'A', 'B'}, name
        ports = [(pins[pin]['layer'], extract.polygon(pins[pin]['box_nm'], tech)) for pin in ('A', 'B')]
        assert [layer for layer, _ in ports] == port_layers, name
        fixtures[name] = {section: extract.net_resistance(drawings, ports, selected)
                          for section, selected in wire_tech.items()}
    return fixtures


def run(out, *, wire_rc):
    application = extract.application_version(pya.Application.instance().version())
    api.register(pya, ROOT)
    contract = api.contracts(ROOT)['ind_spiral']
    layers = {r['name']: r for r in json.loads((ROOT / 'tech/layers.json').read_text())['layers']}
    tech = extract.technology()
    wire_tech = extraction_corners() if wire_rc else {}
    rows = json.loads((out / 'layout-input.json').read_text())
    context_name = next(row['name'] for row in rows if row['extract'])
    values = {row['name']: measure(out, row, contract, layers, tech, wire_tech,
                                  context_control=(row['name'] == context_name))
              for row in rows}
    # Exercise the published missing-cut and turn-bridge GDS controls on the
    # same native extractor, including its port polygon and GDS readback checks.
    coupons = out / 'coupon'
    runpy.run_path(str(ROOT / 'examples/inductor/coupon/measure.py'),
                   init_globals={'coupon_output': str(coupons)})
    nominal = json.loads((coupons / 'resistance.json').read_text())
    fixtures = coupon_resistances(coupons, nominal, wire_tech, tech) if wire_rc else {}
    controls = nominal['controls']
    assert controls['open']['detected'] and controls['bridge']['detected']
    (out / 'layout.json').write_text(json.dumps(dict(klayout=application, coils=values, fixtures=fixtures,
                                                      controls=controls), allow_nan=False))


run(Path(globals()['spiral_output']), wire_rc={'0': False, '1': True}[globals()['spiral_wire_rc']])
