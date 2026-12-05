# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Translate the comparator package's DEF location to assembler coordinates."""
from generators.top.description import ROTATIONS


def placement(manifest, points, location, orientation, *, directory='package'):
    """Return an assembler block and the placed GDS label anchors for its ports."""
    if orientation != 'N' or orientation not in manifest['orientations']:
        raise ValueError(f'Comparator orientation {orientation} is unsupported')
    if set(points) != set(manifest['ports']):
        raise ValueError('Comparator GDS anchors differ from the package ports')
    grid = manifest['manufacturing_grid_dbu']
    left, bottom, _, _ = manifest['outline_gds_dbu']
    if any(type(coord) is not int or coord % grid for coord in (*location, left, bottom)):
        raise ValueError('Comparator placement must use integer manufacturing-grid coordinates')
    x, y = location[0] - left, location[1] - bottom
    views = manifest['views']
    block = dict(instance='comparator', cell=manifest['master'], orientation=ROTATIONS[0],
                 origin=[x, y], gds=f"{directory}/{views['gds']['path']}",
                 netlist=f"{directory}/{views['cdl']['path']}")
    return block, {pin: (x + px, y + py) for pin, (px, py) in points.items()}
