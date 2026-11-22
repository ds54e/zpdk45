# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Field problems for finite parallel wires above the substrate. Lengths are nm."""
from dataclasses import dataclass
from itertools import combinations

from generators.pex.field_solver import Rectangle, graded_axis


def canonical(wires):
    """Centre the drawn span and retain the map from solver to physical terminals."""
    centre = (min(a for _, a, _ in wires) + max(b for _, _, b in wires)) / 2
    forward = [(layer, a-centre, b-centre) for layer, a, b in wires]
    reverse = [(layer, -b, -a) for layer, a, b in forward]
    return min(tuple(sorted((wire, i) for i, wire in enumerate(direction)))
               for direction in (forward, reverse))


@dataclass
class Grid:
    mesh: tuple
    resolution: int
    physical: bool

    @property
    def cells(self):
        x, y = self.mesh[:2]
        return (len(x)-1) * (len(y)-1)

    @property
    def unknowns(self):
        x, y, rectangles = self.mesh[:3]
        return self.cells - sum(int(x.searchsorted(r.right)-x.searchsorted(r.left))
                                * int(y.searchsorted(r.top)-y.searchsorted(r.bottom))
                                for r in rectangles)


def grid(wires, environments, resolution, physical=False):
    rectangles = []
    features = []
    for i, (layer, a, b) in enumerate(wires):
        env = environments[layer]
        rectangles.append(Rectangle(f'w{i}', a, env.height, b, env.height+env.thickness))
        features.extend((b-a, env.height, env.thickness))
    physical_features = features.copy()
    for a, b in combinations(rectangles, 2):
        horizontal = max(a.left-b.right, b.left-a.right)
        vertical = max(a.bottom-b.top, b.bottom-a.top)
        features.extend(v for v in (horizontal, vertical) if v > 0)
        physical_features.append(vertical if vertical > 0 else horizontal)
    distance = 32*max(features)
    highest = max(
        (environments[layer] for layer, _, _ in wires), key=lambda env: env.height)
    ceiling = highest.height + highest.thickness + distance
    bands = list(highest.bands)
    bands[-1] = (bands[-1][0], ceiling, bands[-1][2])
    step = min((physical_features if physical else features) + [b-a for a,b,_ in bands])/resolution
    lateral = [v for r in rectangles for v in (r.left, r.right)]
    x = graded_axis([min(lateral)-distance, *lateral, max(lateral)+distance], step, 1+2/resolution)
    y = graded_axis([0, ceiling, *(v for r in rectangles for v in (r.bottom, r.top)),
                     *(v for a,b,_ in bands for v in (a,b))], step, 1+2/resolution)
    return Grid((x, y, rectangles, bands, {'bottom':'substrate'}), resolution, physical)


def chosen_grid(wires, environments):
    return min((grid(wires, environments, 16), grid(wires, environments, 24, physical=True)),
               key=lambda choice: choice.cells)

