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
from generators.pex import extract


def measure(out, row, contract, layers, tech, *, context_control=False):
    layout = pya.Layout()
    layout.dbu = tech['dbu_nm'] / 1000
    variant = api.create(layout, contract['name'], row['parameters'])
    top = layout.create_cell(row['name'])
    top.insert(pya.CellInstArray(variant.cell_index(), pya.Trans()))
    path = out / (row['name'] + '.gds')
    write_static_gds(pya, layout, path)
    measured = resistance_from_gds(path, row, contract, layers, tech)

    if context_control:
        context_path = path.with_name(path.stem + '_with_context.gds')
        options = pya.SaveLayoutOptions()
        options.write_context_info = True
        layout.write(str(context_path), options)
        try:
            resistance_from_gds(context_path, row, contract, layers, tech)
        except LiveSpiralCellError as exc:
            if exc.cell_name != variant.name:
                raise
            print(exc)
        else:
            raise AssertionError(f'{context_path.name}: live-cell control escaped detection')
        restored = resistance_from_gds(path, row, contract, layers, tech)
        assert isclose(restored, measured, rel_tol=1e-12), (
            f'{path.name} resistance changed after reopening from {measured} to {restored} ohm')
        print(f'{path.name} resistance after reopening is {restored} ohm')
    return measured


def resistance_from_gds(path, row, contract, layers, tech):
    drawing = read_static_gds(pya, path)
    assert len(drawing.top_cells()) == 1 and drawing.dbu == tech['dbu_nm'] / 1000, path.name
    cell = drawing.top_cell()
    assert cell.name == row['name'], path.name

    def region(layer, purpose):
        entry = layers[layer]
        index = drawing.find_layer(entry['gds_layer'], entry['purposes'][purpose])
        assert index is not None, (path.name, layer, purpose)
        return pya.Region(cell.begin_shapes_rec(index)).merged()

    metals = {name: region(name, 'drawing') for name in contract['layers'] if name in tech['layers']}
    ports = []
    for terminal in contract['terminals']:
        layer = terminal['layer']
        pin, = region(layer, 'pin').each()
        box = pin.bbox()
        assert pin.is_box() and box.center().x == 0
        assert box.width() == box.height() == row['parameters']['W'] / tech['dbu_nm']
        ports.append((layer, pin))
    return extract.net_resistance(metals, ports, tech)


def run(out):
    application = extract.application_version(pya.Application.instance().version())
    api.register(pya, ROOT)
    contract = api.contracts(ROOT)['ind_spiral']
    layers = {r['name']: r for r in json.loads((ROOT / 'tech/layers.json').read_text())['layers']}
    tech = extract.technology()
    rows = json.loads((out / 'layout-input.json').read_text())
    values = {row['name']: measure(out, row, contract, layers, tech, context_control=(index == 0))
              for index, row in enumerate(rows)}
    # Exercise the published missing-cut and turn-bridge GDS controls on the
    # same native extractor, including its port polygon and GDS readback checks.
    coupons = out / 'coupon'
    runpy.run_path(str(ROOT / 'examples/inductor/coupon/measure.py'),
                   init_globals={'coupon_output': str(coupons)})
    controls = json.loads((coupons / 'resistance.json').read_text())['controls']
    assert controls['open']['detected'] and controls['bridge']['detected']
    (out / 'layout.json').write_text(json.dumps(dict(klayout=application, ohms=values,
                                                      controls=controls), allow_nan=False))


run(Path(globals()['spiral_output']))
