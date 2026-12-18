# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Convert measured pair differences and wafer gradients to instance parameters."""
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import math

from models.corner.generate import render as render_corner
from models.fit.assume import decode_json

V60_ABETA_DIVISOR = 10
LEGACY_VARIATION_SHA256 = 'cbe3753af2e71a8fde3621ad488cb502e5ca9c092f22b870aa4f2e127778b3c5'


def project_variation(record, version):
    """Apply the release 6.0 current-factor calibration to a legacy record."""
    if version < (6, 0):
        return record
    projected = deepcopy(record)
    for family in projected['local']['mos'].values():
        rows = family['by_drawn_length_nm'].values() if 'by_drawn_length_nm' in family else (family,)
        for row in rows:
            row['A_beta_pct_um'] = float(Decimal(str(row['A_beta_pct_um'])) / V60_ABETA_DIVISOR)
    return projected


def sensitivity(corner, root):
    """Return the shipped MC library's diagonal gains and signed mixing ratios."""
    from models.mc import generate

    try:
        data = decode_json((root/'models/mc/sensitivity.json').read_bytes())
        cards = root/'models/lib'
        base = (cards/'zpdk45.lib').read_bytes()
        wrapper = (cards/'zpdk45_corner.lib').read_bytes()
        if (sha256(base).hexdigest() != data['base_card_sha256'] or
                sha256(wrapper).hexdigest() != data['corner_card_sha256']):
            # The shipped receipt predates the junction geometry update. Verify
            # that exact transition, the native measurements and today's bytes.
            generate.verify_source(data, root)
            if wrapper != render_corner(root).encode('ascii'):
                raise ValueError('Corner card differs from its calibrated generation')
        gains = {}
        for p in 'np':
            cross = data['cross'][corner][p]
            if any(type(cross[str(nm)][key]) not in (int, float)
                   for nm in generate.LENGTHS for key in generate.S_NAMES):
                raise ValueError('Expected numeric MC sensitivities')
            c, r = generate.ratios(data, p, corner)
            diagonal = data['diagonal'][corner][p]
            gains[p] = {}
            for nm in (50, 120, 400):
                gains[p][str(nm)] = tuple(generate.interpolate(terms, nm)
                                          for terms in (diagonal['vt'], diagonal['beta'], c, r))
        return gains
    except (OSError, KeyError, TypeError, ArithmeticError) as error:
        raise ValueError('Invalid MC response calibration') from error


def coefficients(family, gains):
    """Return pair scales for delvto and log mobility, and their mixing coefficient."""
    result = {}
    for nm, row in family['by_drawn_length_nm'].items():
        for key in ('A_VT_mv_um', 'A_beta_pct_um'):
            value = row[key]
            if type(value) not in (int, float) or not 0 <= value < math.inf:
                raise ValueError(f'Invalid Pelgrom coefficient {key}')
        kv, kb, c, r = gains[nm]
        result[int(nm)] = (row['A_VT_mv_um'] * 1e-3 / kv, r * row['A_beta_pct_um'] * 1e-2 / kb, c)
    return result


def wafer_shift(gradient, wafer_origin_mm, xy_mm):
    """Return signed threshold-magnitude shifts in volts at local die positions."""
    try:
        if gradient['origin'] != 'wafer_center':
            raise ValueError('Expected wafer coordinates relative to the wafer center')
        gx, gy = (gradient[f'vt_magnitude_{axis}_mv_per_mm'] for axis in 'xy')
        if not all(type(v) in (float, int) and math.isfinite(v) for v in (gx, gy)):
            raise ValueError('Expected two finite wafer gradient components')
    except (TypeError, KeyError) as error:
        raise ValueError('Invalid wafer gradient') from error
    if wafer_origin_mm is None:
        if gx or gy:
            raise ValueError('Nonzero wafer gradient requires wafer_origin_mm coordinates')
        return 0.
    if (not isinstance(wafer_origin_mm, (list, tuple)) or len(wafer_origin_mm) != 2 or
            not all(type(v) in (float, int) and math.isfinite(v) for v in wafer_origin_mm)):
        raise ValueError('Expected two finite wafer_origin_mm coordinates')
    x, y = wafer_origin_mm
    return ((x + xy_mm[:, 0]) * gx + (y + xy_mm[:, 1]) * gy) * 1e-3
