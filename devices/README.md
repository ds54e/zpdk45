<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Device contracts

Each JSON file declares one device's name, terminals, layers, parameters and
range policy. These contracts are the single source for device interfaces.
Physical rules and stack quantities are resolved from `tech/`.

Numeric bounds are inclusive and grids are absolute. Booleans, nonfinite
values, unknown parameters and values outside a range or grid are errors.
Symbolic bounds refer to physical rules, tap geometry or the selected MOM
metal stack. Numeric implementation limits without a source are project values.

Core MOS W is per-finger width and L is drawn gate length, both in nm. NF is
the finger count; M is a parallel multiplier. The SPICE X wrappers take total
width in metres, so callers pass `w = W * NF * 1e-9`. D, G, S and B are the
terminal order. The explicit per-finger contract is required for model emission.

Passive contracts specify resistance geometry, MOM layer selections and
junction dimensions. Tap and via contracts describe interconnect geometry.
Their availability as data does not imply that every layout or electrical
view has been implemented.
