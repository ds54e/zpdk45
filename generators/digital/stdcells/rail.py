# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Follow-pin width from the emitted metal1-to-metal4 fixed VIA rectangles."""
from fractions import Fraction
from pathlib import Path
import re

from generators.digital.techlef.generate import generate
from generators.pcells.tapvia import Inputs, ROOT

RAIL_PROFILES = ('full_140nm', 'mirrored_70nm')
DEFAULT_RAIL_PROFILE = 'full_140nm'


def via_rectangles(lef):
    """Read one centred RECT per conductor or cut layer of each stack VIA."""
    result = []
    names = set()
    for name, body in re.findall(r'^VIA (VIA[1-3]_[HV])\n(.*?)^END \1$', lef, re.M | re.S):
        if name in names:
            raise ValueError('Duplicate stack VIA')
        names.add(name)
        k = int(name[3])
        layers = {}
        layer = None
        for line in body.splitlines():
            words = line.split()
            if not words:
                continue
            if words[0] == 'LAYER' and len(words) == 3 and words[-1] == ';':
                layer = words[1]
                if layer in layers:
                    raise ValueError(f'Duplicate stack VIA layer {name}/{layer}')
                layers[layer] = None
                continue
            if layer is None or words[0] != 'RECT' or len(words) != 6 or words[-1] != ';':
                location = name if layer is None else f'{name}/{layer}'
                raise ValueError(f'Invalid stack VIA statement in {location}: {line.strip()}')
            if layers[layer] is not None:
                raise ValueError(f'Duplicate stack VIA RECT for {name}/{layer}')
            box = tuple(Fraction(v) for v in words[1:-1])
            if (box[0] >= box[2] or box[1] >= box[3]
                    or box[0] != -box[2] or box[1] != -box[3]):
                raise ValueError('Invalid centred stack VIA RECT')
            layers[layer] = box
        if layers.keys() != {f'metal{k}', f'via{k}', f'metal{k+1}'} or None in layers.values():
            raise ValueError('Incomplete stack VIA layers')
        result.extend((name, layer, box) for layer, box in layers.items())
    if any(not any(n.startswith(f'VIA{k}_') for n in names) for k in range(1, 4)):
        raise ValueError('Missing stack VIA')
    return tuple(result)


def rail_width(*, root=ROOT, lef=None):
    """Return width in integer dbu, rounded up to GRID.1, from LEF bytes."""
    i = Inputs(root)
    lef = generate(Path(root)/'tech') if lef is None else lef
    rects = via_rectangles(lef)
    if any(v * 1000 / i.dbu_nm % i.grid for _, _, box in rects for v in box):
        raise ValueError('Stack VIA RECT off GRID.1')
    extent = max((box[3]-box[1])*1000/i.dbu_nm for _, _, box in rects)
    return int(-(-extent // i.grid)*i.grid)


def profile_rail_width(profile=DEFAULT_RAIL_PROFILE, *, root=ROOT, lef=None):
    """Return the full follow-pin rail or one grid-aligned half of it."""
    if not isinstance(profile, str) or profile not in RAIL_PROFILES:
        raise ValueError(f'Unknown rail profile: {profile!r}')
    width = rail_width(root=root, lef=lef)
    if profile == 'full_140nm':
        return width
    if width % (2 * Inputs(root).grid):
        raise ValueError('Half rail is off GRID.1')
    return width // 2


def check_rail(width, *, root=ROOT, lef=None):
    """Generator's own refusal, also used for deliberately undersized rails."""
    i = Inputs(root)
    if isinstance(width, bool) or width % i.grid or width < rail_width(root=root, lef=lef):
        raise ValueError('Rail does not contain generated stack VIA RECTs on GRID.1')
    return width


def check_crossing(width, strap_width, lef, *, root=ROOT):
    """Both centred axes of every emitted RECT fit the transverse crossing."""
    check_rail(width, root=root, lef=lef)
    i = Inputs(root)
    for name, layer, box in via_rectangles(lef):
        if ((box[2]-box[0])*1000/i.dbu_nm > strap_width
                or (box[3]-box[1])*1000/i.dbu_nm > width):
            raise ValueError('Crossing does not contain '+name+'/'+layer)
