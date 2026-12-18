# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measurements on ngspice samples, independent of the simulator."""

from bisect import bisect_left, bisect_right
from math import isfinite


def load_samples(path, axis_name, vectors, start, stop):
    """Read single-scale wrdata output and require the full sweep or transient."""
    header, *lines = path.read_text().splitlines()
    if header.split() != [axis_name, *vectors]:
        raise ValueError(f"{path.name}: unexpected ngspice columns")
    rows = [tuple(map(float, line.split())) for line in lines]
    if len(rows) < 2 or any(
        len(row) != len(vectors) + 1 or not all(map(isfinite, row)) for row in rows
    ):
        raise ValueError(f"{path.name}: incomplete or nonfinite ngspice data")
    axis, *values = zip(*rows)
    direction = 1 if start < stop else -1
    tolerance = abs(stop - start) * 1e-8
    if (any(direction * (b - a) <= 0 for a, b in zip(axis, axis[1:]))
            or abs(axis[0] - start) > tolerance or abs(axis[-1] - stop) > tolerance):
        raise ValueError(f"{path.name}: wrong sample order or incomplete analysis")
    return axis, dict(zip(vectors, values))


def interpolate(axis, values, at):
    if not axis[0] <= at <= axis[-1]:
        raise ValueError("measurement outside sampled data")
    right = bisect_left(axis, at)
    if axis[right] == at:
        return values[right]
    left = right - 1
    fraction = (at - axis[left]) / (axis[right] - axis[left])
    return values[left] + fraction * (values[right] - values[left])


def static_noise_margin(vin, left, right):
    """Return both butterfly square side lengths, in order of increasing QB-Q."""
    # The VTCs are (vin, left) and (right, vin) in the same coordinates.
    # With u=x-y and v=x+y, a square's lower-left and upper-right vertices
    # share u. Their v difference is twice its side length.
    u_left = [x - y for x, y in zip(vin, left)]
    v_left = [x + y for x, y in zip(vin, left)]
    u_right = [y - x for x, y in reversed(list(zip(vin, right)))]
    v_right = [x + y for x, y in reversed(list(zip(vin, right)))]
    for u in (u_left, u_right):
        if any(a >= b for a, b in zip(u, u[1:])):
            raise ValueError("VTC folds along the square diagonal")

    lo, hi = max(u_left[0], u_right[0]), min(u_left[-1], u_right[-1])
    knots = sorted({u for u in [*u_left, *u_right, lo, hi] if lo <= u <= hi})
    gaps = [interpolate(u_left, v_left, u) - interpolate(u_right, v_right, u)
            for u in knots]
    # Differences are linear between knots. Insert zero crossings so each
    # enclosed lobe begins and ends at a zero, including between-grid zeros.
    lobes = []
    at_boundary, peak = False, 0.0
    for index, gap in enumerate(gaps):
        previous = gaps[index - 1] if index else 0.0
        if gap == 0 or previous * gap < 0:
            if at_boundary and peak:
                lobes.append(peak / 2)
            at_boundary, peak = True, 0.0
        peak = max(peak, gap, key=abs)
    if len(lobes) == 2 and lobes[0] * lobes[1] < 0:
        return tuple(map(abs, lobes))
    return 0.0, 0.0


def write_trip(drive, to_pull_low, complement):
    """Residual driven-low voltage at the first crossing of the storage nodes."""
    separation = [a - b for a, b in zip(to_pull_low, complement)]
    if separation[0] <= 0:
        raise ValueError("write-trip sweep did not start with the selected node high")
    crossing = next((i for i, value in enumerate(separation) if value <= 0), None)
    if crossing is None or separation[-1] >= 0:
        return None
    if any(value > 0 for value in separation[crossing:]):
        raise ValueError("write-trip sweep returned to its initial state")
    before, after = separation[crossing - 1:crossing + 1]
    low, high = drive[crossing], drive[crossing - 1]
    return high - (high - low) * before / (before - after)


def window(axis, values, start, stop):
    return [interpolate(axis, values, start),
            *values[bisect_right(axis, start):bisect_left(axis, stop)],
            interpolate(axis, values, stop)]


def stored_bit(q, qb, supply):
    if q >= .8 * supply and qb <= .2 * supply:
        return 1
    if q <= .2 * supply and qb >= .8 * supply:
        return 0
    return None


def readback(time_ps, nodes, supply, write, read_pulse, sense_delay):
    q, qb, bl, blb = (nodes[f"v({node})"] for node in ("q", "qb", "bl", "blb"))
    write_start, write_stop = write
    read_start, read_stop = read_pulse
    prior = stored_bit(interpolate(time_ps, q, write_start - 5),
                       interpolate(time_ps, qb, write_start - 5), supply)
    before = read_start - 5
    after = read_stop + 100
    held = list(zip(window(time_ps, q, write_stop + 100, before),
                    window(time_ps, qb, write_stop + 100, before)))
    written = stored_bit(*held[0], supply)
    sensed = interpolate(time_ps, bl, read_start + sense_delay) - interpolate(
        time_ps, blb, read_start + sense_delay)
    read = list(zip(window(time_ps, q, before, after), window(time_ps, qb, before, after)))
    held_bit = stored_bit(*held[-1], supply)
    end_bit = stored_bit(*read[-1], supply)
    separation = None if held_bit is None else min(a - b if held_bit else b - a for a, b in read)
    return {
        "prior_bit": prior,
        "written_bit": written,
        "held_bit": held_bit,
        "hold_retained": written is not None and all(
            stored_bit(a, b, supply) == written for a, b in held),
        "sensed_bit": int(sensed > 0) if abs(sensed) >= 1e-3 else None,
        "bl_minus_blb_v": sensed,
        "post_read_bit": end_bit,
        "read_retained": separation is not None and end_bit == held_bit and separation > 0,
        "min_read_node_separation_v": separation,
    }


def functional_errors(bit, result):
    errors = []
    if result["prior_bit"] != 1 - bit:
        errors.append(f"write {bit} did not start from the opposite state")
    if result["written_bit"] != bit:
        errors.append(f"write {bit} failed")
    if result["sensed_bit"] != bit:
        errors.append(f"readback after write {bit} returned the wrong bit")
    if not result["hold_retained"]:
        errors.append(f"hold after write {bit} lost rail separation")
    if not result["read_retained"]:
        errors.append(f"read after write {bit} disturbed the stored state")
    return errors
