# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Write the converter's substrate isolation floorplan and check it, with a missing-dnwell control.

The core comparator and the controller sit in one pwell tub inside a deep n-well (dnwell_iso, 34/0) and an
nwell ring. Their body taps carry the core ground VSSC, as in dual_domain_die.py. The IO ring
stays on the common substrate with the IO ground VSSIO. Positions, sizes and the taps are project
values for this floorplan, not the routed die. The control repeats the check without the dnwell
and must fail with VSSC and VSSIO shorted on the common substrate.
"""
import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.mixed import substrate_erc
from examples.mixed.converter.layout import DIE

sys.path.pop(0)

ROOT = Path(__file__).resolve().parents[3]
TUB = (90000, 190000, 270000, 340000)  # Core tub outline, nm.
RING = 1200                            # Width of the nwell ring inside the dnwell_iso edge, nm.
TAPS = (('VSSC', 180000, 265000), ('VSSC', 180000, 215000), ('VSSIO', 480000, 40000))  # comparator, controller, IO


def build(path, *, dnwell=True, cut=None, add=(), drop=(), tubs=(TUB,), taps=None, labels=(), dbu=0.001):
    """Write the GDS at the given database unit. cut is a (x1, y1, x2, y2) window removed from the
    nwell ring; add and drop hold (layer, box) shapes put in and taken out after the floorplan, tubs the
    tub outlines, taps (ground, x, y) body taps (TAPS by default) and labels (name, x, y) metal1 labels, all in nm."""
    import klayout.db as db  # Native geometry only; existing pinned package.
    number = {row['name']: row['gds_layer'] for name in ('layers', 'dnwell_erc')
              for row in json.loads((ROOT/f'tech/{name}.json').read_text())['layers']}
    layout = db.Layout()
    layout.dbu = 0.001
    top = layout.create_cell('CONVERTER_ISOLATION')
    tub = db.Region([db.Box(*box) for box in tubs]).merged()
    inner = tub.sized(-RING)
    ring = tub - inner
    if cut:
        ring -= db.Region(db.Box(*cut))
    shapes = {'pwell': db.Region(db.Box(0, 0, *DIE)) - tub + inner, 'nwell': ring}
    if dnwell:
        shapes['dnwell_iso'] = tub
    for name, x, y in TAPS if taps is None else taps:
        for layer, half in (('active', 500), ('pimplant', 700), ('contact', 100), ('metal1', 300)):
            add += ((layer, (x - half, y - half, x + half, y + half)),)
        labels += ((name, x, y),)
    for layer, box in add:
        shapes[layer] = shapes.get(layer, db.Region()) + db.Region(db.Box(*box))
    for layer, box in drop:
        shapes[layer] = shapes[layer] - db.Region(db.Box(*box))
    for name, x, y in labels:
        top.shapes(layout.layer(number['metal1'], 1)).insert(db.Text(name, x, y))
    for name, region in shapes.items():
        top.shapes(layout.layer(number[name], 0)).insert(region)
    options = db.SaveLayoutOptions()
    options.dbu = dbu  # Same geometry; 0.0005 is the kit's native unit.
    layout.write(str(path), options)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True, help='existing directory for the GDS files and receipts')
    parser.add_argument('--gds', type=Path, help='check this layout instead; receipt.json goes to --out')
    args = parser.parse_args(argv)
    if args.gds:
        return int(substrate_erc.write_receipt(args.gds, args.out/'receipt.json')['verdict'] != 'PASS')
    receipts = {}
    for name, options in (('nominal', {}), ('missing_dnwell', {'dnwell': False})):
        build(args.out/f'{name}.gds', **options)
        receipts[name] = substrate_erc.write_receipt(args.out/f'{name}.gds', args.out/f'{name}.json')
    shorts = [f['nets'] for f in receipts['missing_dnwell']['findings'] if f['kind'] == 'substrate_short']
    print({name: receipt['verdict'] for name, receipt in receipts.items()}, shorts)
    return int(receipts['nominal']['verdict'] != 'PASS' or shorts != [['VSSC', 'VSSIO']])


if __name__ == '__main__':
    raise SystemExit(main())
