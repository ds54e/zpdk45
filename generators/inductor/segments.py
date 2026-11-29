# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""DC partial inductance of a square spiral in SI units.

In a nonmagnetic medium the Neumann kernel for two current elements is
``mu0/(4*pi) * dℓ_i · dℓ_j / |r_i - r_j|``. Each segment carries the same
current with uniform density across its rectangular cross-section. The
self and parallel mutual terms average the kernel over both sections.
The model omits bend and via fields, external leads, the circuit return
path, and frequency-dependent current redistribution and substrate effects.
"""

from fractions import Fraction
from functools import lru_cache
from itertools import chain, combinations
import math

import numpy as np
from scipy.special import erf, erfc

from generators.inductor.geometry import NM_TO_M, Segment, _finite, _positive
from generators.pex.rules import load_stack, number


# Vacuum permeability divided by 4*pi, in H/m.
MU0_OVER_4PI = 1e-7

# Positive nodes and their weights for the eight-point Gauss–Legendre rule.
_GAUSS8 = (
    (0.1834346424956498, 0.3626837833783620),
    (0.5255324099163290, 0.3137066458778873),
    (0.7966664774136267, 0.2223810344533745),
    (0.9602898564975363, 0.1012285362903763),
)


def _self_sector(normal, side_u, side_v):
    """Integrate one sector after the radial integration in the self term."""
    u_scale = side_u / normal
    q_max = math.asinh(u_scale)

    def integrand(q):
        u = math.sinh(q) / u_scale
        distance = math.hypot(normal, side_u * u)
        ratio = side_v / distance
        constant = 1 / 6 - u / 12
        linear = -1 / 12 + u / 20
        return (constant * math.asinh(ratio) / ratio
                + linear / (math.hypot(1, ratio) + 1))

    # Keep the quadrature panels at most one unit wide in q.
    panels = math.ceil(q_max)
    half = q_max / (2 * panels)
    samples = []
    for panel in range(panels):
        center = (2 * panel + 1) * half
        for node, weight in _GAUSS8:
            offset = half * node
            samples.append(weight * (integrand(center - offset) + integrand(center + offset)))
    return (half / side_u) * math.fsum(samples)


def self_inductance_h(segment):
    """Return the uniform-current self term for a straight rectangular prism.

    Average the Neumann kernel over each of the two cross-sections of area
    ``w*t`` and integrate along both lengths ``l``. For one dimension of
    size ``d``, the double integral of an even function of the coordinate
    difference reduces to ``2*d**2 * ∫_0^1 (1-x) f(d*x) dx``. Applying this
    in all three dimensions cancels the section area squared and leaves

        ``mu0/(4*pi) * 8*l**2 * ∫_[0,1]^3
          (1-x)(1-y)(1-z) / hypot(l*x, w*y, t*z) dx dy dz``.

    Split the cube into three sectors according to the largest coordinate.
    In each sector use the differences ``(r, r*u, r*v)`` in that order,
    with dimensions ``(d, a, b)``. The Jacobian ``r**2`` cancels the radial
    singularity. Integrating ``r*(1-r)*(1-r*u)*(1-r*v)`` from 0 to 1 leaves
    ``A + B*v``, where ``A = 1/6-u/12`` and ``B = -1/12+u/20``. With
    ``D = hypot(d, a*u)``, integrating over ``v`` from 0 to 1 gives
    ``A*asinh(b/D)/b + B/(hypot(D, b)+D)``. Substitute
    ``q = asinh(a*u/d)`` so that ``du/D = dq/a`` and integrate in q by
    quadrature. Normalizing dimensions during integration preserves SI
    scaling without requiring an empirical self-inductance correction.
    """
    length = segment.length_m
    scale = max(length, segment.width_m, segment.thickness_m)
    if not math.isfinite(scale / min(length, segment.width_m, segment.thickness_m)):
        raise ValueError("segment aspect ratio is outside floating-point range")
    l, w, t = (dimension / scale for dimension in
               (length, segment.width_m, segment.thickness_m))
    integral = math.fsum((_self_sector(l, w, t), _self_sector(w, t, l),
                          _self_sector(t, l, w)))
    return 8 * MU0_OVER_4PI * length * l * integral


# Unit-interval nodes for a smooth, short Gaussian panel.
_NODES, _WEIGHTS = np.array([((1 + sign * node) / 2, weight / 2)
                             for node, weight in _GAUSS8 for sign in (-1, 1)]).T
_SQRT_PI = math.sqrt(math.pi)


def _transverse_offsets(delta, p, r):
    """Breakpoints of the difference of intervals centred a distance delta apart."""
    wide, narrow = max(p, r) / 2, min(p, r) / 2
    return tuple(math.fsum((abs(delta), a, b)) for a, b in
                 ((-wide, -narrow), (-wide, narrow), (wide, -narrow), (wide, narrow)))


@lru_cache(maxsize=128)
def _scales(last_octave):
    """Logarithmically spaced inverse lengths in units of the geometry scale."""
    # The panel formulas square q times normalized offsets (at most 2).
    # Extend the exponent range for exceptionally thin, overlapping bars.
    dtype = np.longdouble if last_octave > 510 else np.float64
    return np.exp2(np.arange(-58 * 8, last_octave * 8 + 1, dtype=dtype) / 8)


def _gaussian_panel(q, lo, hi, width, ramp):
    """Integrate exp(-(q*x)^2) with constant or rising weight on one panel.

    Put x = lo + width*t, t in [0,1], and write a=q*lo, b=q*hi, d=q*width.
    The constant-weight mean is C = sqrt(pi)*(erf(b)-erf(a))/(2*d).
    Integrating t times the Gaussian gives
    (exp(-a^2)-exp(-b^2))/(2*d^2) - (a/d)*C. Use direct Gauss integration
    for d < 1/2, where the endpoint differences would lose digits. The
    interval sizes supply width directly even when hi and lo round alike.
    """
    d = q * width
    cut = d.searchsorted(0.5)
    result = np.empty_like(q)
    samples = q[:cut, None] * (lo + width * _NODES)
    weights = _NODES * _WEIGHTS if ramp else _WEIGHTS
    result[:cut] = np.sum(weights * np.exp(-samples * samples), axis=1)

    a, b, d = q[cut:] * lo, q[cut:] * hi, d[cut:]
    a_erf, b_erf = a, b
    if a.dtype == np.longdouble:
        # erf/erfc take doubles. Beyond 27 the erfc tail is subnormal.
        a_erf = np.clip(a, -27, 27).astype(float)
        b_erf = np.clip(b, -27, 27).astype(float)
    if lo >= 0:
        change = erfc(a_erf) - erfc(b_erf)
    elif hi <= 0:
        change = erfc(-b_erf) - erfc(-a_erf)
    else:
        change = erf(b_erf) - erf(a_erf)
    mean = (_SQRT_PI / 2) * change / d
    if ramp:
        mean = ((np.exp(-a * a) - np.exp(-b * b)) / (2 * d) - a * mean) / d
    result[cut:] = mean
    return result


@lru_cache(maxsize=256)
def _interval_average(offsets, narrow, wide, last_octave):
    """Average a Gaussian over the difference of two uniform coordinates.

    The density of x-y at u equals the overlap of the x interval with
    the y interval shifted by u, divided by narrow*wide. From left to
    right it rises to 1/wide over length narrow, stays flat for wide-narrow
    and falls to zero over narrow. Reflect the falling ramp using evenness.
    Each panel mean is multiplied by its width times the peak density.
    """
    q = _scales(last_octave)
    lo, left, right, hi = offsets
    ramps = (_gaussian_panel(q, lo, left, narrow, True)
             + _gaussian_panel(q, -hi, -right, narrow, True))
    average = (narrow / wide) * ramps
    plateau = wide - narrow
    if plateau:
        average += (plateau / wide) * _gaussian_panel(q, left, right, plateau, False)
    return average


def mutual_inductance_h(first, second):
    """Return the signed DC mutual inductance of two uniform rectangular bars.

    The Neumann dot product vanishes for perpendicular bars. Otherwise it
    supplies a direction sign and leaves mu0/(4*pi) times both lengths
    times the mean of 1/R over independent uniform points in both bars.
    By the substitution v=q*R in the Gaussian integral,
    1/R = 2/sqrt(pi) * integral_0^infinity exp(-q^2*R^2) dq. Cartesian
    coordinates are independent, so the mean of that exponential is the
    product of three one-dimensional interval averages. This holds also
    for overlapping bars because their point singularity is integrable.

    Scale lengths by a common power of two. On the log grid s=log(q),
    dq=q*ds. For any fixed R the transformed kernel q*exp(-(q*R)^2)
    is a translated copy of the same smooth peak times 1/R, so the log
    trapezoidal rule resolves short and long distances with the same step,
    log(2)/8 here (eight samples per doubling of the inverse length).
    Below q=2^-58 the omitted integral is at most 2^-58. Above Q, for
    separated bars the omitted fraction is bounded by erfc(Q*nearest).
    Independently, integrating each Gaussian over the longer interval
    gives a mean <= sqrt(pi)/(q*wide). The product tail is bounded by
    pi^(3/2)/(2*Q^2*product(wide)). Both bounds apply before averaging
    the signed contributions from different pairs.
    """
    axis = first.axis
    if axis != second.axis:
        return 0.0

    a, b = sorted((first.start_m[axis], first.end_m[axis]))
    c, d = sorted((second.start_m[axis], second.end_m[axis]))
    left, right = sorted((a - c, b - d))
    offsets = ((a - d, left, right, b - c),
               _transverse_offsets(first.start_m[1 - axis] - second.start_m[1 - axis],
                                   first.width_m, second.width_m),
               _transverse_offsets(first.z_m - second.z_m, first.thickness_m, second.thickness_m))
    sizes = ((b - a, d - c), (first.width_m, second.width_m),
             (first.thickness_m, second.thickness_m))
    extent = max(max(abs(row[0]), abs(row[-1])) for row in offsets)
    exponent = math.frexp(extent)[1] - 1
    scale = math.ldexp(1.0, exponent)
    if min(map(min, sizes)) / scale < np.finfo(float).tiny:
        scale = np.longdouble(scale)  # Retain interval widths even at extreme separations.

    # In scaled units R <= 2*sqrt(3). Set Q = 2^last using the two tail bounds.
    log_volume = sum(math.log2(max(pair)) - exponent for pair in sizes)
    last = math.ceil(31 - log_volume / 2)
    nearest = max(max(row[0], -row[-1]) for row in offsets)
    if nearest > 0:
        last = min(last, 3 + exponent - math.floor(math.log2(nearest)))
    kernel = _scales(last).copy()
    for row, pair in zip(offsets, sizes):
        scaled = tuple(x / scale for x in row)
        kernel *= _interval_average(scaled, min(pair) / scale, max(pair) / scale, last)
    mean = (2 / _SQRT_PI) * (math.log(2) / 8) * float(np.sum(kernel))
    same_direction = (first.start_m[axis] == a) == (second.start_m[axis] == c)
    sign = 1 if same_direction else -1
    shorter, longer = sorted(sizes[0])
    return float(sign * MU0_OVER_4PI * shorter * (longer / scale) * mean)


def inductance_h(segments):
    """Sum partial inductances for a directed series path, in henries.

    Each segment carries the same current I. The magnetic energy is
    ``I**2/2`` times the sum over all ordered pairs, including the diagonal
    self terms. Reciprocity gives two copies of each signed mutual term.
    Supply every segment in the direction of current along the path.
    """
    segments = tuple(segments)
    if not segments:
        raise ValueError("supply at least one segment")
    own = (self_inductance_h(segment) for segment in segments)
    pairs = (2 * mutual_inductance_h(first, second)
             for first, second in combinations(segments, 2))
    return math.fsum(chain(own, pairs))


def square_spiral_segments(outer_span_m, width_m, gap_m, turns, *, stack_path=None):
    """Build an ordered metal10 winding and a metal9 underpass, in metres.

    The square's outer metal edges are at zero and outer_span_m. The path
    starts at the lower left and travels right, up, left and down per turn.
    Each down run ends one pitch above that turn's bottom centreline. The
    next turn starts there and moves right along its new bottom centreline.
    After the last down run, an ideal via joins a same-width underpass
    that runs left to the x=0 reference plane at the metal9 midplane.
    This is analytic geometry. Port landings and layout rules are outside
    the estimate.
    """
    outer_span_m = _positive(outer_span_m, "outer_span_m")
    width_m = _positive(width_m, "width_m")
    gap_m = _positive(gap_m, "gap_m")
    if type(turns) is not int or turns < 1:
        raise ValueError("turns must be a positive integer")
    pitch = width_m + gap_m
    half_width = width_m / 2
    if turns > outer_span_m / pitch:
        raise ValueError("winding has no room for its final inward step")
    # Rounded endpoints can leave a spurious run when exact clearance is nonpositive.
    exact_width = Fraction(width_m)
    exact_pitch = exact_width + Fraction(gap_m)
    if Fraction(outer_span_m) - exact_width <= (2 * turns - 1) * exact_pitch:
        raise ValueError("winding has no room for its final inward step")
    # The final endpoints must also form a downward run in float coordinates.
    if outer_span_m - (half_width + (turns - 1) * pitch) <= half_width + turns * pitch:
        raise ValueError("winding has no room for its final inward step")

    rows = {row["layer"]: row for row in load_stack(stack_path)["rows"]
            if row["type"] == "conductor"}

    def dimensions(layer):
        row = rows[layer]
        thickness = number(row["thickness_nm"], f"{layer}.thickness_nm")
        bottom = number(row["bottom_nm"], f"{layer}.bottom_nm")
        return (bottom + thickness / 2) * NM_TO_M, thickness * NM_TO_M

    winding_z, winding_thickness = dimensions("metal10")
    underpass_z, underpass_thickness = dimensions("metal9")
    points = [(half_width, half_width)]
    for turn in range(turns):
        low = half_width + turn * pitch
        high = outer_span_m - low
        next_low = half_width + (turn + 1) * pitch
        points.extend(((high, low), (high, high), (low, high), (low, next_low)))

    segments = [Segment(start, end, winding_z, width_m, winding_thickness)
                for start, end in zip(points, points[1:])]
    underpass_end = (0.0, points[-1][1])
    segments.append(Segment(points[-1], underpass_end, underpass_z, width_m,
                            underpass_thickness))
    return tuple(segments)
