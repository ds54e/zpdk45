# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compatibility imports for characterization and qualification."""
from .generate import GROUPED_GATES as LOGIC_X1, SCALED_DRIVES as DRIVE_CELLS
from .generate import drive_unit_cell
from .scan import SCAN_CELL, scan_selection

CANDIDATES = LOGIC_X1 + DRIVE_CELLS + (SCAN_CELL,)
