# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""KLayout batch macro for spiral resistance at the GDS pin planes."""
import json
from pathlib import Path
import runpy
import sys

import pya

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from generators.pcells import zpdk45_pcells as api
from generators.pex import extract


def measure(out, row, contract, layers, tech):
    layout = pya.Layout()
    layout.dbu = tech['dbu_nm'] / 1000
    variant = api.create(layout, contract['name'], row['parameters'])
    top = layout.create_cell(row['name'])
    top.insert(pya.CellInstArray(variant.cell_index(), pya.Trans()))
    path = out / (row['name'] + '.gds')
    layout.write(str(path))

    drawing = pya.Layout()
    drawing.read(str(path))
    assert len(drawing.top_cells()) == 1 and drawing.dbu == layout.dbu
    cell = drawing.top_cell()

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
    values = {row['name']: measure(out, row, contract, layers, tech) for row in rows}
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
