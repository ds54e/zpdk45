<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Versions

## Which release am I using?

After [building the kit](install.md#build-the-kit), read its installed version.

```sh
cat "$PDK_ROOT/$PDK/tech/kit.json"
```

The `version` field identifies the kit in that directory. Release 1.2
includes 1.1's [high-threshold transistors](hvt-inverter.md),
[LibreLane flow](librelane.md) and [four-word SRAM views](sram-views.md).
It adds a [thick-oxide transistor pair](thick-oxide.md) and a
[spiral inductor](spiral-inductor.md). The tool commands covered in the
[release notes](../release-notes.md#12) run without time limits by default.
The [check results for this kit](../status.md) show which checks have run.

If the version field reads `1.3`, you are using Release 1.3. It adds settled
loaded-AC checks for the thick-oxide transistors. See the [release notes](../release-notes.md#13).

If the version field reads `1.4`, you are using Release 1.4. See the
[release notes](../release-notes.md#14) for wire extraction, routed thick-oxide
LVS and the regulator example.

If the version field reads `1.5`, you are using Release 1.5. The source tree
adds SRAM release and installation tools, digital power characterization,
native routed SPEF extraction and standalone checks for the routed SRAM
controller. See the [release notes](../release-notes.md#15).

If the version field reads `1.6`, you are using Release 1.6. `make pdk`
installs the same base kit as in 1.5. The [release notes](../release-notes.md#16)
describe the source-tree banked IO ring generators, tools and standalone
checks for post-layout IO Liberty characterization at 25 °C.

If the version field reads `1.7`, you are using Release 1.7. `make pdk`
installs the same base kit as in 1.6. The [release notes](../release-notes.md#17)
describe the source-tree compact comparator, tools and standalone checks
for closed-loop post-extraction simulation of the four-rail converter die.

If the version field reads `2.0`, you are using Release 2.0. `make pdk`
installs the same base 650-file kit as in 1.7. The
[release notes](../release-notes.md#20) describe the source-tree generators
and four-stage single-die verification flow, including checks on a separate
abstract floorplan, DRC and LVS on the assembled die, and separate fixtures
for IR drop and the stand-alone extracted regulator. These checks run
separately from `make check`.

If the version field reads `2.1`, you are using Release 2.1. `make pdk`
installs the same base 650-file kit as in 2.0. The
[release notes](../release-notes.md#21) describe the separate verification
tools and temperature libraries.

If the version field reads `2.2`, you are using Release 2.2. `make pdk`
installs the same base 650-file kit as in 2.1. The
[release notes](../release-notes.md#22) describe the separate layout,
characterization and extraction tools.

If the version field reads `4.5`, the installed kit holds the files of the
4.0 kit, labelled 4.5, plus the circuit benches with the files they import
and `models/lib/v45_receipts/`. Use `make kit-version VERSION=4.0` or
`make kit-version VERSION=4.5` and then `make pdk` to build that release.
See the [4.5 release notes](../release-notes.md#45).

If the version field reads `4.0`, the installed kit includes
`models/lib/v40/`, `liberty/v40/` and `tech/variation.json`.
See the [4.0 timing limits](../release-notes.md#40).

If the version field reads `3.0`, you are using Release 3.0. `make pdk`
installs the same base 650-file kit as in 2.2, and `make check` runs the 60
core checks. The [release notes](../release-notes.md#30) describe the
separate SRAM, yield and circuit simulation tools. They also cover the
metal-fill calculation for a built-in 100 µm, three-wire test structure
using 2D slices and the bandgap simulation with an unfitted stand-alone
vertical PNP model and a behavioral amplifier.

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
