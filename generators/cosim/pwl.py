# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Synthesize charge-conserving switching currents for the local supply."""

from collections import defaultdict
from dataclasses import dataclass
import math

CHARGE_TOLERANCE = 1e-6


@dataclass(frozen=True)
class ChargePacket:
    """One cell transition, with time in seconds and charge in coulombs."""

    cell: str
    start_s: float
    rise_s: float
    fall_s: float
    charge_c: float


def integral(points):
    """Integrate a piecewise-linear current in amperes over time in seconds."""
    return math.fsum((b - a) * (ia + ib) / 2 for (a, ia), (b, ib) in zip(points, points[1:]))


def synthesize(packets):
    """Sum triangular per-cell packets into one PWL, including coincident edges."""
    changes = defaultdict(list)
    charges = []
    for packet in packets:
        start, rise, fall, charge = packet.start_s, packet.rise_s, packet.fall_s, packet.charge_c
        if (not packet.cell or not all(map(math.isfinite, (start, rise, fall, charge)))
                or start < 0 or rise <= 0 or fall <= 0 or charge < 0):
            raise ValueError("invalid switching-current packet")
        peak, end = start + rise, start + rise + fall
        if not start < peak < end or not math.isfinite(end):
            raise ValueError("switching-current packet times are indistinguishable")
        if charge == 0:
            continue
        height = charge / ((end - start) / 2)
        up, down = height / (peak - start), height / (end - peak)
        if not all(map(math.isfinite, (height, up, down))):
            raise ValueError("switching-current packet exceeds the numerical range")
        changes[start].append((up, 1))
        changes[peak].append((-up - down, 0))
        changes[end].append((down, -1))
        charges.append(charge)

    points = [(0., 0.)]
    previous = current = slope = 0.
    active = 0
    for time, events in sorted(changes.items()):
        current += slope * (time - previous)
        active += sum(count for _, count in events)
        if active:
            slope = math.fsum([slope, *(delta for delta, _ in events)])
        else:
            current = slope = 0.
        if time:
            point = (time, max(0., current))
            # Decimal readback in ngspice can collapse times a few binary64
            # steps apart. Keep the last knot unless it would erase the start of a ramp.
            if (len(points) > 1 and time - points[-1][0] <= 8 * math.ulp(time)
                    and (points[-1][1] != 0. or point[1] == 0.)):
                points[-1] = point
            else:
                points.append(point)
        previous = time
    target = math.fsum(charges)
    actual = integral(points)
    if not math.isclose(actual, target, rel_tol=CHARGE_TOLERANCE):
        raise ValueError(f"PWL charge {actual:.17g} C differs from requested {target:.17g} C")
    return tuple(points)


def current_source(packets, stop_s, *, supply="vdd_local"):
    """Emit the aggregate source in the sink direction and return its knots."""
    points = synthesize(packets)
    if points[-1][0] > stop_s:
        raise ValueError("switching-current packet extends beyond the transient")
    if len(points) == 1:
        return "Icosim_aggressor " + supply + " 0 0", points
    lines = [f"Icosim_aggressor {supply} 0 PWL("]
    lines.extend(f"+ {time:.17g} {current:.17g}" for time, current in points)
    return "\n".join([*lines, "+ )"]), points
