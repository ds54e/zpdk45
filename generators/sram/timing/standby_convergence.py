# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare adjacent one-nanosecond standby leakage windows."""
from math import isclose, isfinite, ulp

WINDOW_PS = 1000.
RELATIVE_TOLERANCE = .01


def standby_drift(average, stop_ps):
    """Return signed drift or raise when the last two 1 ns windows disagree."""
    middle_ps = stop_ps - WINDOW_PS
    prior = average(middle_ps - WINDOW_PS, middle_ps)
    latest = average(middle_ps, stop_ps)
    if not all(isfinite(value) and value > 0 for value in (prior, latest)):
        raise ValueError('Expected positive standby leakage in both windows')
    drift = (latest - prior) / prior
    magnitude = abs(drift)
    # Account for rounding in the normalized input currents at the inclusive boundary.
    if magnitude > RELATIVE_TOLERANCE and not isclose(
            magnitude, RELATIVE_TOLERANCE, rel_tol=0., abs_tol=ulp(1.)):
        raise ValueError(f'Standby leakage window drift {drift:.3%} exceeds {RELATIVE_TOLERANCE:.3%}')
    return drift
