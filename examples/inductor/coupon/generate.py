# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Draw fixed upper-metal DC coupons using centreline coordinates in nm."""

import math

from generators.pex.rules import number

UPPER = 'metal10'
LOWER = 'metal9'
VIA = 'via9'
WIDTH = 1200  # Project value, also the width of each square via landing.
GAP = 1600  # Project value.
PITCH = WIDTH + GAP
STRAIGHT_LENGTH = 50 * WIDTH  # 50 squares between port centres.
VIA_LEAD = 5 * WIDTH  # Project value, length of each via-control lead.
B = (2 * PITCH, -4000)  # Project location for the outside underpass port.
ELBOW_TRANSFER_ABS_OHM = 5e-7  # Half the last place in the six-decimal coupon table.


def square(point, width):
    x, y = point
    half = width / 2
    return x - half, y - half, x + half, y + half


def trace(points):
    """Extend each segment by half a width to give square bends and ends."""
    boxes = []
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        if (x1 == x2) == (y1 == y2):
            raise ValueError('expected a nonzero Manhattan segment')
        boxes.append((min(x1, x2) - WIDTH // 2, min(y1, y2) - WIDTH // 2,
                      max(x1, x2) + WIDTH // 2, max(y1, y2) + WIDTH // 2))
    return tuple(boxes)


def fixture(paths, cut_size=None):
    layers = {layer: trace(points) for layer, points in paths}
    a_layer, a_path = paths[0]
    b_layer, b_path = paths[-1]
    if cut_size is not None:
        if len(paths) != 2 or a_path[-1] != b_path[0] or cut_size > WIDTH:
            raise ValueError('via9 must fit the coincident landing squares')
        layers[VIA] = (square(a_path[-1], cut_size),)
    return {'layers': layers, 'ports': ((a_layer, square(a_path[0], WIDTH)),
                                        (b_layer, square(b_path[-1], WIDTH)))}


def nominal_coupons(cut_size):
    """Return geometry and series paths for each intact coupon."""
    p = PITCH
    side = 5 * p  # Project value, span of the outer winding centreline.
    winding = ((0, 0), (0, side), (side, side), (side, 0), (p, 0),
               (p, side - p), (side - p, side - p), (side - p, p), (2 * p, p))
    line = ((0, 0), (STRAIGHT_LENGTH, 0))
    half = STRAIGHT_LENGTH // 2
    bend = ((0, 0), (half, 0), (half, half))
    paths = {
        'spiral': ((UPPER, winding), (LOWER, (winding[-1], B))),
        'straight_metal9': ((LOWER, line),),
        'straight_metal10': ((UPPER, line),),
        'bend': ((UPPER, bend),),
        'via9': ((UPPER, ((VIA_LEAD, 0), (0, 0))), (LOWER, ((0, 0), (0, -VIA_LEAD)))),
    }
    return {name: (fixture(path, cut_size if len(path) == 2 else None), path)
            for name, path in paths.items()}


def fault_coupons(spiral):
    layers = spiral['layers']
    x = 5 * PITCH // 2  # Midway along the outer top run.
    bridge = trace(((x, 4 * PITCH), (x, 5 * PITCH)))
    return {'open': {**spiral, 'layers': {k: v for k, v in layers.items() if k != VIA}},
            'bridge': {**spiral, 'layers': {**layers, UPPER: layers[UPPER] + bridge}}}


def squares_count(paths, cut_count, stack):
    """Count one square per elbow and include each landing up to its centre."""
    metals = {row['layer']: row for row in stack['rows'] if row['type'] == 'conductor'}
    conductors = {}
    for layer, points in paths:
        length = sum(abs(x2 - x1) + abs(y2 - y1)
                     for (x1, y1), (x2, y2) in zip(points, points[1:]))
        corners = len(points) - 2
        straight_squares = length / WIDTH - corners
        squares = straight_squares + corners
        sheet = number(metals[layer]['sheet_res_ohm_sq'], layer)
        conductors[layer] = dict(centreline_nm=length, corners=corners, straight_squares=straight_squares,
                                 squares=squares, ohm=squares * sheet)
    via = next(row for row in stack['rows'] if row.get('via_layer') == VIA)
    via_ohm = number(via['via_res_ohm'], VIA) / cut_count if cut_count else 0.0
    return dict(conductors=conductors, cuts=cut_count, via_ohm=via_ohm,
                total_ohm=sum(row['ohm'] for row in conductors.values()) + via_ohm)


def elbow_transfer_mismatch(elbows, total, measured, predicted):
    if abs(measured - predicted) <= ELBOW_TRANSFER_ABS_OHM:
        return None
    return (f'spiral resistance disagreement: {elbows} {UPPER} elbows, '
            f'squares count {total:.6f} Ω, measured {measured:.6f} Ω, '
            f'predicted {predicted:.6f} Ω, absolute bound {ELBOW_TRANSFER_ABS_OHM:.7f} Ω')


def compare_elbow_transfer(bend, spiral):
    """Return the fixed coupons' transfer measurement and any resistance disagreement."""
    for name, row, expected in (('bend', bend, 1), ('spiral', spiral, 7)):
        count = row['squares_count']
        elbows = count['conductors'][UPPER]['corners']
        if type(elbows) is not int or elbows != expected:
            raise ValueError(f'{name}: expected {expected} {UPPER} elbows, counted {elbows}')
        for label, ohm in (('measured', row['native_ohm']), ('counted', count['total_ohm'])):
            if not math.isfinite(ohm) or ohm <= 0:
                raise ValueError(f'{name}: expected positive finite {label} resistance, got {ohm}')

    excess = bend['native_ohm'] - bend['squares_count']['total_ohm']
    if excess <= 0:
        raise ValueError(f'bend: expected positive resistance excess, got {excess} Ω')

    total = spiral['squares_count']['total_ohm']
    measured = spiral['native_ohm']
    predicted = total + elbows * excess
    if not math.isfinite(predicted):
        raise ValueError(f'spiral: expected finite predicted resistance, got {predicted}')

    measurement = dict(elbows=elbows, total_ohm=total, native_ohm=measured,
                       predicted_ohm=predicted, bend_excess_ohm=excess)
    return measurement, elbow_transfer_mismatch(elbows, total, measured, predicted)


def check_elbow_transfer(rows, errors):
    bend, spiral = rows['bend'], rows['spiral']
    clean, disagreement = compare_elbow_transfer(bend, spiral)
    if disagreement:
        errors.append(disagreement)
        return clean

    probe_spiral = {**spiral, 'native_ohm': spiral['native_ohm'] - clean['bend_excess_ohm']}
    probe, diagnostic = compare_elbow_transfer(bend, probe_spiral)
    restored, disagreement = compare_elbow_transfer(bend, spiral)
    expected = elbow_transfer_mismatch(probe['elbows'], probe['total_ohm'],
                                       probe['native_ohm'], probe['predicted_ohm'])
    detected = (expected is not None and diagnostic == expected
                and probe['predicted_ohm'] == clean['predicted_ohm']
                and disagreement is None)
    clean['missing_elbow_control'] = dict(probe, detected=detected, diagnostic=diagnostic,
                                         restored_native_ohm=restored['native_ohm'])
    if disagreement:
        errors.append(disagreement)
    if not detected:
        errors.append('Spiral resistance comparison missed the missing elbow contribution')
    return clean
