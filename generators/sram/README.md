<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Four-word SRAM

The macro reads or writes one two-bit word on the rising clock edge.
With CS high, WE selects a write when high and a read when low.

## Output load

Each DOUT bit supports a maximum load of 4 fF. For a larger load, put a
buffer after DOUT and keep the wire and buffer input within that limit.
At SS with 160 ps clock slew and 4 fF load, the settling margin is 28.7 ps.
The 8 and 16 fF columns in the seven-by-seven delay and transition
tables are beyond the maximum load. The read-window requirement applies
at loads up to 4 fF. A stronger output stage is a possible improvement
for a later release. Release timing remains unqualified.
