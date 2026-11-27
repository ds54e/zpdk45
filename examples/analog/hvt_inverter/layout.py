# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build matched standard- and high-threshold inverters on the analog router."""
import argparse
from dataclasses import replace
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from examples.analog.layout.build import build as route, write_gds
from examples.analog.sim.netlist import load
from generators.pcells import mos
from generators.pcells.contracts import load_contracts
from generators.pcells.hvt_rules import load_rules
from generators.pcells.tapvia import ROOT

FAMILIES = ('svt', 'hvt')


def marker_layers(root=ROOT):
    rules = load_rules(root)
    return {family: rules.drawings[rules.markers[family]] for family in FAMILIES}


def drawing(rectangle):
    return rectangle.layer, rectangle.datatype


def build_pair(root=ROOT):
    design = load('inv', root)
    widths = {'nfet_core': 1000, 'pfet_core': 2000}
    for device in design['devices']:
        device['parameters'] = dict(W=widths[device['device']], L=50, NF=1, M=1)
        # These single-finger diffusion landings are symmetric. Route the
        # drain on the left, which is the extractor's D terminal.
        nets = device['terminals']
        nets['S'], nets['D'] = nets['D'], nets['S']
    routed = route(design, root)
    layers = marker_layers(root)
    rectangles = list(routed.rectangles)
    indices = [i for i, r in enumerate(rectangles) if drawing(r) == layers['svt']]
    if len(indices) != len(design['devices']):
        raise ValueError('Expected one threshold marker per inverter gate')
    hvt = {c['core']: c['name'] for c in load_contracts(root).values() if c['threshold'] == 'hvt'}
    for index, device in zip(indices, design['devices']):
        core, parameters = device['device'], device['parameters']
        svt_mos = mos(core, root=root, **parameters)
        hvt_mos = mos(hvt[core], root=root, **parameters)
        left = tuple(r for r in svt_mos.rectangles if drawing(r) != layers['svt'])
        right = tuple(r for r in hvt_mos.rectangles if drawing(r) != layers['hvt'])
        if left != right or svt_mos.terminals != hvt_mos.terminals:
            raise ValueError(f'{core} and {hvt[core]} have different non-marker geometry')
        old, = (r for r in svt_mos.rectangles if drawing(r) == layers['svt'])
        marker, = (r for r in hvt_mos.rectangles if drawing(r) == layers['hvt'])
        placed = rectangles[index]
        dx, dy = placed.x1 - old.x1, placed.y1 - old.y1
        rectangles[index] = replace(marker, x1=marker.x1+dx, x2=marker.x2+dx,
                                    y1=marker.y1+dy, y2=marker.y2+dy)

    # Use the same enclosed channel box for both threshold choices.
    layer, datatype = layers['svt']
    svt = list(rectangles)
    for index in indices:
        svt[index] = replace(svt[index], layer=layer, datatype=datatype)
    return {'svt': replace(routed, name='inv_svt', rectangles=tuple(svt)),
            'hvt': replace(routed, name='inv_hvt', rectangles=tuple(rectangles))}


def swap_nmos_marker(layout, root=ROOT):
    """Change only the first (nMOS) HVT marker, keeping its complete box."""
    layers = marker_layers(root)
    shapes = list(layout.rectangles)
    indices = [i for i, r in enumerate(shapes) if drawing(r) == layers['hvt']]
    if len(indices) != 2:
        raise ValueError('Expected two HVT inverter markers before the swap')
    index = indices[0]
    layer, datatype = layers['svt']
    shapes[index] = replace(shapes[index], layer=layer, datatype=datatype)
    return replace(layout, rectangles=tuple(shapes))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    for layout in build_pair().values():
        write_gds(layout, args.out/(layout.name+'.gds'))


if __name__ == '__main__':
    main()
