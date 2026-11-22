# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Shared declared-range geometry samples for model and layout checks."""
import itertools
import random

from models.passive import varactor as v


def samples():
    bounds=v.geometry_bounds()
    axes=[[b['min'],(b['min']+b['max'])//(2*b['grid'])*b['grid'],b['max']] for b in bounds.values()]
    values=[dict(zip(bounds,point)) for point in itertools.product(*axes)]
    rng=random.Random(4531)  # Project seed.
    values += [{k:rng.randint(int(b['min']/b['grid']),int(b['max']/b['grid']))*b['grid'] for k,b in bounds.items()} for _ in range(12)]
    return [{k:float(x) for k,x in row.items()} for row in values]


