# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Project choices, expressed as multiples of kit dimensions (not rule values)."""

from generators.digital.stdcells import scan

# Scan flops are available for explicit instantiation.
SYNTH_DONT_USE = (scan.SCAN_CELL,)

CORE_SITES = 200
CORE_ROWS = 18
MARGIN_SITES = 20
MARGIN_ROWS = 3
STRAP_WIDTHS = 2
STRAP_PITCH_ROWS = 4
STRAP_SPACING_ROWS = 1
STRAP_OFFSET_ROWS = (0.5, 1)
STRAP_METAL_INDICES = (2, 3)
# Any on-grid offset routes; one step keeps tracks off the cell boundary.
TRACK_OFFSET_GRID_STEPS = 1
SIGNAL_METAL_INDICES = (1, 9)
# Separated, unmirrored rows avoid abutting unlike supply rails.
# A tap abuts every logic cell, so each separate well island has body contacts.
TAP_MASTER = 'TAPCELL_X1'
CRITICAL_NETS_PERCENTAGE = 0
ROUTE_VIA_PREFIX = 'ZPDK45_ROUTE_VIA_'


def usable_rows():
    """initialize_floorplan alternates mirrored and unmirrored rows."""
    return CORE_ROWS // 2
