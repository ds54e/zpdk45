# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Uniform-current filament reference for straight Manhattan segments.

For unit series current, the Neumann integral gives the partial inductance
as mu0/(4*pi) times the sum of the ordered integrals dℓ_i · dℓ_j / |r_i-r_j|.
Divide each rectangular cross-section into n by m equal cells. Each cell
carries 1/(n*m) of the total current, so each ordered filament pair has
weight 1/(n*m)**2. Use the cell centres for separated filaments and retain
the area average for coincident centres. A zero-radius filament with
longitudinal overlap would otherwise give a divergent integral.

The reference describes only the supplied straight pieces in a nonmagnetic
medium. It omits bend and via fields, external leads, the return path,
frequency dependence and the substrate.
"""

from functools import lru_cache
from itertools import combinations_with_replacement
import math

import numpy as np


def _panels(first, second, axis):
    """Give the linear pieces of the overlap length as x-y varies.

    Put x in [a, b], y in [c, d] and substitute u=x-y at fixed y, with
    Jacobian one. The remaining integral over y measures the overlap of
    [a-u,b-u] and [c,d]. It rises at unit slope from zero at a-d to the
    shorter length, stays there, and falls at unit slope to zero at b-c.
    The middle breakpoints are b-d and a-c in ascending order.
    """
    a, b = sorted((first.start_m[axis], first.end_m[axis]))
    c, d = sorted((second.start_m[axis], second.end_m[axis]))
    left, right = sorted((b - d, a - c))
    peak = min(b - a, d - c)
    return ((a - d, left, 0.0, 1), (left, right, peak, 0),
            (right, b - c, peak, -1))


def _line_integral(panels, radius):
    """Integrate the overlap length against 1/hypot(u, radius) exactly.

    On [lo, hi] the overlap is h + slope*(u-lo). Substituting
    u = radius*sinh(q) makes du/hypot(u, radius) = dq. The constant
    contributes h*Δq and the ramp contributes slope times the change in
    radius*cosh(q) minus lo*Δq. Rationalize the difference of the two
    hypotenuses to retain precision at large transverse separation.
    """
    integral = np.zeros_like(radius)
    for lo, hi, height, slope in panels:
        if lo == hi:
            continue
        delta_q = np.arcsinh(hi / radius) - np.arcsinh(lo / radius)
        delta_hypot = (hi - lo) * (hi + lo) / (np.hypot(hi, radius) + np.hypot(lo, radius))
        integral += height * delta_q + slope * (delta_hypot - lo * delta_q)
    return integral


def _offsets(delta, first_size, second_size, count):
    """Return centre differences and weights along one transverse axis."""
    if first_size == second_size:
        # Index difference k occurs count - abs(k) times among ordered pairs.
        indices = np.arange(1 - count, count)
        return delta + indices * (first_size / count), (count - abs(indices)) / count**2
    centres = (np.arange(count) + 0.5) / count - 0.5
    differences = delta + np.subtract.outer(first_size * centres, second_size * centres)
    return differences.ravel(), np.full(count**2, 1 / count**2)


@lru_cache(maxsize=16)
def _unit_gauss(order):
    nodes, weights = np.polynomial.legendre.leggauss(order)
    return ((nodes + 1) / 2, weights / 2)


def _coincident_average(panels, widths, thicknesses, order):
    """Average the line integral over two co-centred finite cells.

    In either transverse coordinate the difference density is the overlap
    of the two cell intervals, divided by the product of their sizes. For
    a positive difference x and sizes p and q it is
    min(min(p,q), (p+q)/2-x)/(p*q) on [0,(p+q)/2]. The density and kernel
    are even in both coordinates, so integrate the positive quadrant.

    Split the unit square into (r,r*s) and (r*s,r). Scale the coordinates
    by the two half-supports. The Jacobian contributes r, so the transformed
    logarithmic singularity tends to zero at the origin. Gauss–Legendre
    nodes lie strictly inside the panels.
    """
    half_width = sum(widths) / 2
    half_thickness = sum(thicknesses) / 2
    nodes, weights = _unit_gauss(order)
    radial = nodes[:, None]
    product = radial * nodes
    weights_2d = np.multiply.outer(weights, weights) * radial
    total = 0.0
    for x, z in ((half_width * radial, half_thickness * product),
                 (half_width * product, half_thickness * radial)):
        width_density = np.minimum(min(widths), half_width - x) / math.prod(widths)
        thickness_density = (np.minimum(min(thicknesses), half_thickness - z)
                             / math.prod(thicknesses))
        total += np.sum(weights_2d * width_density * thickness_density
                        * _line_integral(panels, np.hypot(x, z)))
    return 4 * half_width * half_thickness * total


def _pair(first, second, axis, n, m, order):
    transverse = 1 - axis
    widths = first.width_m, second.width_m
    thicknesses = first.thickness_m, second.thickness_m
    lateral, lateral_weights = _offsets(first.start_m[transverse] - second.start_m[transverse],
                                        *widths, n)
    vertical, vertical_weights = _offsets(first.z_m - second.z_m, *thicknesses, m)
    radius = np.hypot(lateral[:, None], vertical)
    weights = np.multiply.outer(lateral_weights, vertical_weights)
    panels = _panels(first, second, axis)
    separated = radius > 0
    total = np.sum(weights[separated] * _line_integral(panels, radius[separated]))
    if not separated.all():
        average = _coincident_average(panels, tuple(w / n for w in widths),
                                      tuple(t / m for t in thicknesses), order)
        total += weights[~separated].sum() * average
    # Each longitudinal differential is directed. Orthogonal pairs are
    # removed by the caller since their Neumann dot product is zero.
    forward_first = first.start_m[axis] < first.end_m[axis]
    forward_second = second.start_m[axis] < second.end_m[axis]
    return total if forward_first == forward_second else -total


def filament_inductance_h(segments, *, n=16, m=16, order=16):
    """Return the partial series inductance in H using metre-valued segments.

    n and m are the lateral and vertical cell counts. order is the
    quadrature order per dimension for the coincident-cell average. The
    longitudinal integration is exact at each transverse sample. Pass each
    segment in the direction of current. A segment supplies start_m, end_m,
    z_m, width_m and thickness_m, as in the spiral geometry.
    """
    if any(type(count) is not int or count < 1 for count in (n, m, order)):
        raise ValueError("cell counts and quadrature order must be positive integers")
    segments = tuple(segments)
    if not segments:
        raise ValueError("supply at least one segment")
    terms = []
    for axis in (0, 1):
        parallel = [(index, segment) for index, segment in enumerate(segments)
                    if segment.start_m[axis] != segment.end_m[axis]]
        for (i, first), (j, second) in combinations_with_replacement(parallel, 2):
            integral = _pair(first, second, axis, n, m, order)
            terms.append(integral if i == j else 2 * integral)
    # mu0/(4*pi) in H/m. Reciprocity counts off-diagonal terms twice.
    return 1e-7 * math.fsum(terms)
