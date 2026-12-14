<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# ZPDK45 user guide

This checkout selects [release 5.5](../release-notes.md#55). Build it with
`make pdk`. The kit includes the 56-cell library and the measured records
linked from the [release limits](../limits.md#release-55-evidence-cards).
See the [check results](../status.md) and [version guide](versions.md#which-release-am-i-using).

<details>
<summary>Release 5.0 preview notes</summary>

This checkout is for the [5.0 preview](../release-notes.md#50).
Build it with `make pdk`. The kit installs 56 standard cells with new timing
libraries. Read the [limits](../limits.md#release-50-compact-standard-cells)
and [check results](../status.md) first, or build the 4.5 kit with
`make kit-version VERSION=4.5` followed by `make pdk`.
`make kit-version VERSION=5.0` selects this release again.

</details>

ZPDK45 is an open 45 nm CMOS process design kit for circuit simulation and
layout with open-source tools. The guide uses ngspice, Xschem and KLayout
for analog design, and Yosys, OpenROAD and OpenSTA for digital design.

**Predictive only.** There is no foundry, no silicon correlation, no shuttle
and no sign-off claim. The Z stands for zero silicon.

**AI-generated models.** The compact models start from BSIM4 defaults and
are fitted to 45 nm-generation targets. Of the 72 standard-threshold target rows, 31 have a roadmap,
textbook, preprint or peer-reviewed paper classification. The other 41 are
project values, with their reasons recorded where known. The high-threshold
pair has 46 nominal project target rows, 16 paired comparison rows and 26
deferred rows.
The thick-oxide pair has 13 rows per polarity with four fitted and one
fixed project value, three roadmap entries, three project checks and two
shape comparisons with a preprint.
See the [model targets](../../models/targets/README.md) for source counts
and the reasons for project values.
Contamination from training data cannot be excluded. The
[fit logs](../../models/fit/README.md) record what the transistor model authors read.

**Independent project.** ZPDK45 is written from scratch and is not derived
from any commercial PDK. It is not affiliated with, or a version of, NC State's
FreePDK45. Rule values and the metal stack follow the public FreePDK45
documentation. Layer numbers follow the FreePDK45 layer map in the OpenRAM
technology files. See [NOTICE](../../NOTICE) for attribution.

- [Install ZPDK45](install.md)
- [Plot an nMOS drain-current curve](first-exercise.md)
- [Take the OTA from schematic to post-layout simulation](analog-flow.md)
- [Compare the regulator schematic and extracted waveforms](ldo.md)
- [Compare standard- and high-threshold inverters](hvt-inverter.md)
- [Simulate corners, temperature and Monte Carlo mismatch](corners-and-monte-carlo.md)
- [Lay out and check your own analog cell](own-layout.md)
- [Place and check thick-oxide IO transistors](thick-oxide.md)
- [Place and simulate a spiral inductor](spiral-inductor.md)
- [Simulate a synthesized counter and read its routed timing](digital-flow.md)
- [Route and check your own digital design](own-digital-design.md)
- [Work with the installed SRAM views](sram-views.md)
- [Route a core design with LibreLane](librelane.md)
- [Build and check a pad ring](io-ring.md)
- [Simulate the four-bit converter](converter.md)
- [Standard-cell catalog](reference/standard-cells.md)
- [IO cell catalog](reference/io-cells.md)
- [Devices](reference/devices.md), [model libraries](reference/models.md),
  [design rules](reference/rules.md), [GDS layers](reference/layers.md) and
  [physical stack](reference/stack.md)
- [Version compatibility](versions.md)
- [Command exit codes](exit-codes.md)
- [What ZPDK45 leaves out or approximates](../limits.md)

The standard-cell library has 56 cells and seven-by-seven timing tables.
The kit installs one Liberty file for each of the typical, slow and fast
corners. The OpenROAD flow loads the same file for early and late paths at
each corner. See the [5.0 timing limits](../limits.md#release-50-compact-standard-cells).

The [digital flow guide](digital-flow.md) shows how to load the timing
libraries, simulate the synthesized counter and read its routed timing.
The [routed example checks](../limits.md#routed-example-measurements) on
the four-bit counter, programmable divider, fractional-N controller and
ramp controller passed with the 4.5 libraries.
