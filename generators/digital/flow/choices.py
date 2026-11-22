# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Flow and qualification project values. Physical dimensions come from the platform."""
from generators.digital.platform.choices import CRITICAL_NETS_PERCENTAGE

CLOCK_BUFFERS = ('CLKBUF_X1', 'CLKBUF_X2')
CLOCK_ROOT = CLOCK_BUFFERS[-1]
# Bound register clusters so clock branches have room for wire load.
CTS_OPTIONS = ('-sink_clustering_enable', '-sink_clustering_size', '6',
               '-sink_clustering_max_diameter', '30', '-dont_use_dummy_load')
# Electrical repair can drive long wires with any data buffer. Hold repair
# uses the smaller data buffers to insert delay.
HOLD_BUFFERS = ('BUF_X1', 'BUF_X2', 'BUF_X4')
WIRE_BUFFERS = (*HOLD_BUFFERS, 'BUF_X8')
HOLD_MARGIN_NS = 0.025
DIRECT_HOLD_MARGIN_NS = 0.014
# Occupied area includes one tap per logic cell. Only unmirrored rows count.
TAPPED_UTILIZATION = 0.55
ELECTRICAL_MARGIN_PERCENT = 15
# OpenROAD warns that shorter targets than its delay optimum increase wire delay.
# Longer signal segments leave tapped-row space for post-clock repair.
# Keep the clock target shorter to limit the load on clock buffers.
WIRE_REPAIR_LENGTH_UM = 75
CLOCK_WIRE_REPAIR_LENGTH_UM = 60
# Scale strap pitch while keeping the installed widths, offsets and via stack.
SCALED_STRAP_PITCH_MULTIPLIER = 4
STAGE_TIMEOUT_SECONDS = 240
# Detailed routing gets longer than ordinary stages to accommodate path search
# and rip-up and reroute in larger cores, with a bound on a stalled route.
ROUTING_TIMEOUT_SECONDS = 600
# Allow the other stages to finish around a long detailed route.
FLOW_CHECK_GRACE_SECONDS = 120

# Fractional-N qualification thresholds and per-process containment cap.
FRACN_SETUP_SLACK_FRACTION = 0.10
FRACN_PEAK_RSS_LIMIT_BYTES = 3_000_000_000
FRACN_ADDRESS_SPACE_BYTES = 4 * 1024**3
