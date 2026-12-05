# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Project power conventions and pilot acceptance bands, all in SI."""
CENTER_PS = 6000
START_PS = CENTER_PS - 500
END_PS = CENTER_PS + 3500
BASELINE_PS = 500
STOP_PS = END_PS + BASELINE_PS
SETTLE_V_FRACTION = .02
SETTLE_DRIFT_V_FRACTION = .002
REPLAY = (0.02e-15, .03)
INTERPOLATION = (0.10e-15, .15)
FIXTURE = {
    'internal': (5e-9, .15),
    'switching': (.1e-9, .01),
    'leakage': (1e-9, .10),
    'total': (5e-9, .15),
}
READER = (1e-18, 2e-6)


def agreement(actual, expected, band):
    absolute, relative = band
    return abs(actual-expected) <= max(absolute, relative*abs(expected))
