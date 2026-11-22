<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Predictive IO cells

`zpdk45_io` provides basic pads for a 1.0 V core.

ZPDK45 is predictive and has no silicon validation.

- `IO_VDD` and `IO_VSS` connect their pad plates to the matching
  ring rails and to metal1 pins facing the core.
- `IO_ANA` connects the pad plate to a metal1 pin facing the core.
  Two clamp diodes connect the signal to VSS and VDD. The n+/p-well
  diode makes the pad net eligible for the layout antenna exemption.
  In a simulation that forces 1 µA into or out of the pad, the check
  requires the pin voltage to be 0.45 to 0.9 V beyond the corresponding
  rail. The drop depends on current.
- `IO_CORNER` turns both rails through 90°. `IO_FILL_1` and
  `IO_FILL_5` carry both rails across one and five pitches.

The cells use a 60 µm pitch and height, both project values. In the
unrotated pad and filler cells, the core is on the bottom edge. VSS is on
that edge and VDD is on the outer edge. Both rails are 2 µm wide on
metal3, a project choice. The unrotated corner is the upper-left corner.
Rotate the cells by quarter turns to form the other sides.
On a pad cell, the plate and its corresponding core access are two
ports of the same LEF pin. The rail ports are also exposed in LEF.

## Supply path resistance

`IO_VDD` and `IO_VSS` feed their matching rail and core contact through a
wide metal9 strap and rows of parallel vias. The matching metal1 core
contact is 14.24 µm wide and 1 µm deep in both GDS and LEF. Assembler
routes can connect to the center of that contact.

| Pad | Plate to core contact (Ω) | Plate to ring rail (Ω) |
| --- | ---: | ---: |
| `IO_VDD` | 3.24 | 1.88 |
| `IO_VSS` | 3.14 | 1.91 |

These estimates use the drawn metal and vias with the kit's nominal sheet
resistance and resistance per cut. Each measurement treats the plate and
the selected contact as ideal terminals and leaves the third port open.
The calculation divides the metal into tiles up to 0.5 µm on each side,
with a 0.15 µm cap on metal1 to resolve current spreading below the cuts.
Halving both sizes changes each estimate by less than 0.01 Ω.
The rail measurement ends at the rail inside the pad. The project target
is 5 Ω per path. The supply pads have no current rating or electromigration
qualification.

## Pad openings and views

The rectangular 40 µm openings, 2 µm metal10 enclosure and 10 µm minimum
opening spacing are placeholder project values. A fully drawn pad plate
can exceed the metal10 density ceiling when checked by itself.

The installed library contains GDS, LEF and CDL. To simulate the CDL,
load one section (`typ`, `high` or `low`) of `zpdk45_passive.lib`.
The library has no Liberty view. It carries no qualification for bonding,
probing or bumps, electrostatic discharge, or latch-up. The clamp diodes
are not electrostatic discharge protection.
