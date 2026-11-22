# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Grids and project values for piece-based characterization."""
from ..config import ALL_NAMES, FINAL_CELLS, PILOT_CELLS, GRIDS as LEGACY_GRIDS

GRIDS = {**LEGACY_GRIDS, 'final': LEGACY_GRIDS['pilot']}
CELL_SETS = {'shipped': ALL_NAMES, 'pilot': PILOT_CELLS, 'final': FINAL_CELLS}


COMPLETE_SELECTION_GRIDS = ('final',)
HISTORY_THRESHOLD_PS = 0.2
HISTORY_PROBE_POINTS = ((2, 0.25), (2, 16), (160, 0.25), (160, 16), (20, 2))
HISTORY_REPORT_THRESHOLDS_PS = (0.1, 0.2, 0.5, 1.0)
