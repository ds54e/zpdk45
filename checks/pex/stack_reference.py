# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent stack geometry for extraction checks."""
from itertools import product


def conductor_rows(stack):
    return {row['name']: row for row in stack['rows'] if row['type'] == 'conductor'}


def named_environments(stack):
    layers = list(conductor_rows(stack))
    for index, layer in enumerate(layers):
        for lower, upper in product(['substrate', *layers[:index]], ['open', *layers[index+1:]]):
            yield layer, lower, upper


def dimensions(stack, layer, lower, upper):
    """Return thickness, plane gaps and dielectric bands relative to the lower plane."""
    rows = conductor_rows(stack)
    wire = rows[layer]
    bottom, top = wire['bottom_nm']['value'], wire['top_nm']['value']
    oxide = stack['field_oxide_reference']
    floor = -oxide['depth_nm']['value'] if lower == 'substrate' else rows[lower]['top_nm']['value']
    ceiling = top if upper == 'open' else rows[upper]['bottom_nm']['value']
    materials = [(row['bottom_nm']['value'], row['top_nm']['value'], row['eps_r']['value'])
                 for row in stack['rows']]
    materials.append((-oxide['depth_nm']['value'], 0, oxide['eps_r']['value']))
    # Sample each interval between material boundaries, then merge equal
    # neighbours. A conductor row's permittivity describes the space beside it.
    cuts = sorted({floor, ceiling} | {z for a, b, _ in materials for z in (a, b) if floor < z < ceiling})
    bands = []
    for low, high in zip(cuts, cuts[1:]):
        mid = (low + high) / 2
        epsilon, = (value for a, b, value in materials if a < mid < b)
        if bands and bands[-1][2] == epsilon:
            previous, _, _ = bands.pop()
            low = previous + floor
        bands.append((low - floor, high - floor, epsilon))
    return (wire['thickness_nm']['value'], bottom-floor,
            None if upper == 'open' else ceiling-top, tuple(bands))


def cutoff(stack, layer, lower, upper, grid):
    thickness, below, above, _ = dimensions(stack, layer, lower, upper)
    gap = below if above is None else min(below, above)
    # The project cutoff is 32 H, rounded up to a layout grid point.
    return -(-32 * max(thickness, gap) // grid) * grid
