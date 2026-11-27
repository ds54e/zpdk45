<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Predictive IO cells

`zpdk45_io` provides basic pads for a 1.0 V core.

ZPDK45 is predictive and has no silicon validation.

- `IO_VDD` and `IO_VSS` connect their pad plates to the matching
  ring rails and to metal1 pins facing the core.
- `IO_CVDD` and `IO_CVSS` supply the core separately from the ring.
  Each plate connects to its own metal1 pin, `CVDD` or `CVSS`. Both
  metal3 rails pass through the cell, isolated from the plate.
- `IO_ANA` connects the pad plate to a metal1 pin facing the core.
  Two clamp diodes connect the signal to VSS and VDD. The n+/p-well
  diode makes the pad net eligible for the layout antenna exemption.
  In a simulation that forces 1 µA into or out of the pad, the check
  requires the pin voltage to be 0.45 to 0.9 V beyond the corresponding
  rail. The drop depends on current.
- `IO_CORNER` turns both rails through 90°. `IO_FILL_1` and
  `IO_FILL_5` carry both rails across one and five pitches.

Use `IO_VDD` and `IO_VSS` to feed the ring even when the core has its own
supply pads. The logic pads draw power from the ring rails, and the logic
and analog clamp diodes connect to those rails. For a shared feed, route
core VDD from the `VDD` metal1 contact on `IO_VDD` and core VSS from the
`VSS` metal1 contact on `IO_VSS`. For separate core feeds, route them from
`IO_CVDD` and `IO_CVSS`. Both power feeds must be at the same nominal 1.0 V
and both grounds at the same ground potential.
The signal pads provide no level shifting. Core and ring ground meet in
the substrate, which LVS omits. LVS shows them as separate nets when
their metal wiring is separate.

The cells use a 60 µm pitch and height, both project values. In the
unrotated pad and filler cells, the core is on the bottom edge. VSS is on
that edge and VDD is on the outer edge. Both rails are 2 µm wide on
metal3, a project choice. The unrotated corner is the upper-left corner.
Rotate the cells by quarter turns to form the other sides.

## LEF pins for routing

On each ring supply pad, use the metal1 contact named for the supply you
are routing. The plate pin connects its metal1 contact, metal10 plate and
metal3 ring rail. The other pin connects its metal1 contact to the other
metal3 ring rail.

| Pad | Plate pin and its layers | Other supply pin and its layers |
| --- | --- | --- |
| `IO_VDD` | `VDD` (`metal10`, `metal1`, `metal3`) | `VSS` (`metal1`, `metal3`) |
| `IO_VSS` | `VSS` (`metal10`, `metal1`, `metal3`) | `VDD` (`metal1`, `metal3`) |

The metal10 plate and the metal1 contact facing the core are two ports
of the same LEF pin on the separate core supply pads (`CVDD` on `IO_CVDD`
and `CVSS` on `IO_CVSS`) and the analog pad (`ANA` on `IO_ANA`).

For buffered signal pads, use the plate pin for the external connection.
Route between the core and the metal1 signal pins in the table.

| Pad | Plate pin on metal10 | Core signal pins on metal1 |
| --- | --- | --- |
| `IO_IN` | `PAD` | `Y` |
| `IO_OUT` | `PAD` | `A` |
| `IO_BIDIR` | `PAD` | `A`, `OE`, `Y` |

The signal pads also have metal1 contacts and metal3 ring rail ports on
`VDD` and `VSS` for the ring supplies.

## OpenROAD pad placement

Read `zpdk45.tech.lef` with `read_lef -tech` and then `zpdk45_io.lef`
with `read_lef -library`. The IO library defines `zpdk45_io_site` for pads
and fillers and `zpdk45_io_corner_site` for `IO_CORNER`. Both sites are
60 µm square, with `CLASS PAD` and `SYMMETRY R90`. `make_io_sites` needs
both names loaded. OpenROAD reports a missing pad site if you load only
the technology LEF.

OpenROAD places the cells on its default rows without a warning, so placement
can appear successful even though all eight rows face the wrong way for these
cells and leave the ring open. The rail check reports
`VSS rail does not form one closed loop` for the default rows and
`VDD rail does not form one closed loop` when the VDD rail in a filler is
deliberately shortened. Set the row orientations explicitly in the floorplan
DEF. Use `N`, `E`, `S` and `W` on the north, east, south and west sides,
respectively. Use those same orientations for the northwest, northeast,
southeast and southwest corners, respectively.
Name the side rows `IO_NORTH`, `IO_EAST`, `IO_SOUTH` and `IO_WEST`, and
the corner rows `IO_CORNER_NORTH_WEST`, `IO_CORNER_NORTH_EAST`,
`IO_CORNER_SOUTH_EAST` and `IO_CORNER_SOUTH_WEST`.

With those rows, `place_corners IO_CORNER`, `place_pad` and `place_io_fill`
place a ring with both ring supply pads, the analog and logic pads, and
both filler sizes. The fill proceeds in 60 µm steps on each side, and each
`IO_FILL_5` covers five steps. Applying the positions and rotations from the
written DEF to the LEF pin shapes shows that the two metal3 rails meet all
the way around the die as separate loops. `connect_by_abutment` joins each
loop's pins into its own supply net.

## Supply path resistance

`IO_VDD` and `IO_VSS` feed their matching rail and core contact through a
wide metal9 strap and rows of parallel vias. The matching metal1 core
contact is 14.24 µm wide and 1 µm deep in both GDS and LEF. Assembler
routes can connect to the center of that contact.

| Pad | Plate to core contact (Ω) | Plate to ring rail (Ω) |
| --- | ---: | ---: |
| `IO_VDD` | 3.24 | 1.88 |
| `IO_VSS` | 3.14 | 1.91 |
| `IO_CVDD` | 3.24 | Isolated |
| `IO_CVSS` | 3.24 | Isolated |

These estimates use the drawn metal and vias with the kit's nominal sheet
resistance and resistance per cut. Each measurement treats the plate and
the selected contact as ideal terminals and leaves any other ports open.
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
If the attached circuit includes a spiral inductor, also load a section of
`zpdk45_inductor.lib`.
The library has no Liberty view. It carries no qualification for bonding,
probing or bumps, electrostatic discharge, or latch-up. The clamp diodes
are not electrostatic discharge protection.
