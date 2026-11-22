<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Versions

Release 1.0 supports predictive analog, digital and mixed-signal design. It
passed the complete set of checks with the pinned tools. [Check results](../status.md)

The kit includes 53 standard cells and six Liberty files, a minimum and
a maximum file at each of the typical, slow and fast corners. The flow
loads the minimum file for early timing and the maximum file for late
timing at each corner.
See how to [load the timing libraries in OpenSTA and OpenROAD](digital-flow.md#load-the-timing-libraries).

The digital examples are a [four-bit counter](../../examples/digital/counter4/README.md),
a [programmable divider](../../examples/digital/divider/README.md), a
[fractional-N controller](../../examples/digital/fracn/README.md) and the
[ramp controller](../../examples/digital/ramp_ctrl/README.md) used by the converter.
The IO library has supply, analog and logic pads for the 1.0 V core, and the
mixed-signal example is a [4-bit converter](../../examples/mixed/converter/README.md)
with its die.
See the [release notes](../release-notes.md) and [roadmap](../roadmap.md)
for release scope and plans.

A patch release keeps device names, terminals, parameters and commands
compatible. Fixes can still change simulation values or layout check results.
Before 1.0, minor releases could change those interfaces. From 1.0 onward,
minor releases can add compatible options and devices. Incompatible interface
changes require a new major version.
