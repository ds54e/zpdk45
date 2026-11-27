<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Assemble a mixed-signal top

The assembler places circuit blocks inside a rectangular IO ring, draws the
specified wires and writes a chip layout and its matching hierarchical CDL.
ZPDK45 is predictive and has no silicon validation.
The [counter and OTA example](../../checks/top/fixture.json) connects a
counter output to the positive OTA input and an analog pad to the negative
input. Both blocks connect to the supply and ground pads. An input pad
drives the counter clock. The OTA bias input is open because the example
has no bias current source.

Build the kit once with `make pdk` and [select the installed kit](../../docs/guide/install.md#build-the-kit)
by exporting `PDK_ROOT` as its absolute parent directory and `PDK` as its
directory name. If you move or rename the kit, update these variables.
From the repository root, use the Python from the pinned tool environment.
Place the block GDS and CDL files at the paths named in `chip.json`, relative
to that file. Use fresh output directories.

```sh
python tools/zpdk45_top.py chip.json --pdk "$PDK_ROOT/$PDK" --out build/chip
python tools/zpdk45_drc.py --layout build/chip/top.gds --report build/chip/top.lyrdb
python tools/zpdk45_lvs.py --layout build/chip/top.gds --mixed-netlist build/chip/top.cdl \
  --cell CHIP --report build/chip/top.lvsdb
```

LVS against the generated `top.cdl` checks that the layout implements the
JSON wiring. An accidental exchange of the two OTA inputs in the JSON
passes that comparison. To check the wiring against your schematic, give
the assembler an independently written reference.

```sh
python tools/zpdk45_top.py chip.json --pdk "$PDK_ROOT/$PDK" \
  --out build/chip-checked --reference schematic.cdl
```

Supply a self-contained mixed CDL with your top subcircuit and the cell
definitions it calls. Match the spelling and case of the layout's top cell
name. Use the same port and net names as the layout. Use the declared port
names for the pad plates and `instance_pin` for deliberately open block and
logic core pins. You may omit the corner and filler instances from the
reference.
Top ports and instances may appear in any order, and instance names may
differ. Each instance connects its nodes in its master's CDL port order.
Mixed LVS shows which circuit each named port connects to and writes
`top.lvsdb` alongside the assembled files. A core supply pad has no device
for LVS to count. With `--reference`, the assembler compares the placed
supply pads with every instance of those pads in the reference hierarchy.
It compares totals for `IO_VDD` and `IO_VSS` by cell type. For `IO_CVDD`
and `IO_CVSS`, it follows each plate through the CDL instance ports to its
top net and compares the count for each cell type on each net. A count
mismatch names the cell and gives both counts. A core pad mismatch also
names the net. Supply pad counts are checked only with `--reference`.
Exit 0 means both checks match, 1 means a mismatch and 2 means an error.
For connectivity checks on an existing layout, you can give the reference
directly to `zpdk45_lvs.py --mixed-netlist`. The example uses a
[hand-written top](../../checks/top/reference.cdl) with the original
counter, OTA and IO library subcircuits.

Use the description's top cell name for `--cell`. The assembler uses the
IO library in `build/pdk` when you omit `--pdk`.
The standalone check for the counter and OTA requires the kit at
`build/pdk`. Run `make pdk` before
`python checks/top/check.py --out build/top.json`.

## Describe the placement

All coordinates and dimensions are integers in **layout database units**
(DBU). The database unit and manufacturing grid come from the kit.
The die's lower-left corner is (0, 0). Check the metal label positions
in a layout viewer using the block's own coordinate system.

| JSON field | Meaning |
| --- | --- |
| `name` | GDS and CDL top cell name. |
| `die_dbu` | Width and height, each a whole number of IO pitches with room for two corners and at least one slot. |
| `pads` | One object per pad with `instance`, library `cell`, `side`, zero-based `slot` and an external port name in `port` for each analog, logic or core supply pad. |
| `blocks` | One object per block with `instance`, `cell`, `gds`, `netlist`, `origin` and `orientation`. Input paths are relative to the description. |
| `open_pins` | Optional object mapping each deliberately unconnected `instance.pin` to a short reason. |
| `nets` | One object per routed net with its `name`, list of `pins`, two metal `layers` and one or more `paths`. |

Use letters, numbers and underscores for names, beginning with a letter.
Block port names may include scalar bus bits such as `q[0]`. Supply each
block's positional CDL with the subcircuits it calls. For a digital flow
block, use `merged.gds` and `routed.cdl` from the same run. The assembler
looks up every CDL port on the corresponding metal label layer of the
block cell and checks that the text is on drawn metal. A port with several
labels, such as a routed supply, offers several possible access points.

Give each `IO_ANA`, `IO_IN`, `IO_OUT` and `IO_BIDIR` pad its own
`port`. This name labels the physical metal10 plate and appears in the
generated CDL top ports. Signal port names are unique without regard to
case and must be distinct from other top net and port names. Every top
port name must differ from the top cell name, ignoring case. The assembler
refuses a signal net on two plates, such as separate force and sense pads.

Feed the ring rails with `IO_VDD` and `IO_VSS`. Their plates share the
ring's `VDD` and `VSS` ports. Each ring supply pad may specify its matching
rail as `port`, or omit it to use that rail. Give each `IO_CVDD` or
`IO_CVSS` pad a core supply name in `port`, such as `CVDD` or `CVSS`. The
names `VDD` and `VSS` are reserved for the ring. Pads of the same core
supply type can share a port when its spelling and case agree. Different
core supply port names give separate nets.

The assembler accepts descriptions with only supply pads or with an empty
`pads` list.

| Side | Slot 0 is next to | Increasing slots go |
| --- | --- | --- |
| north | upper-left corner | right |
| west | lower-left corner | up |
| south | lower-right corner | left |
| east | upper-right corner | down |

Each pad occupies one pitch. The assembler inserts four corners and fills
each gap with five-pitch and single-pitch fillers. The ring rails connect
VDD and VSS around all four sides.

Pad and block instance names must be unique across the chip, including the
corners and fillers the assembler adds. The assembler ignores letter case
when comparing instance names. It names corners `corner_<side>` and fillers
`fill_<side>_<slot>`, using the first slot the filler occupies. Only names
actually placed in the chip can cause a `Duplicate instance` error.

For example, take a square chip named `CHIP`, three IO pitches on each side,
with one `IO_VDD` pad in north slot 0 and empty `blocks` and `nets` lists.

| Conflicting user name | Generated instance | Working replacement |
| --- | --- | --- |
| `Corner_North` | `corner_north` | `north_supply` |
| `FILL_west_0` | `fill_west_0` | `north_supply` |

To fix the error, change the pad or block's `instance` in your description
and update every `instance.pin` reference to use the new name.

A block's origin is where its local (0, 0) lands after rotation. The supported
counterclockwise rotations are `R0`, `R90`, `R180` and `R270`. The transformed
bounds of every block must fit inside the ring and clear the interiors of
the other blocks.

## Draw the wires

For each net, list the endpoints as `instance.pin`. Give the horizontal
metal first and the vertical metal second. Each path names a `from` pin,
a `to` pin and an ordered list of absolute `points` including both pin
positions. Use horizontal and vertical segments of nonzero length on the
manufacturing grid. To connect three or more pins, give paths that join
them into one connected group. For example, the supply in the example has
two paths starting at `power.VDD`.

By default each segment uses its layer's minimum width and each via has a
single cut. A net can set `width_multiple` and `via_cuts` to positive
integers. Both supplies in the example use twice the minimum wire width
and two cuts in a horizontal row at each via level. The tool draws the
landings around each row using the kit's spacing and enclosure rules.

The assembler rejects a path that misses a pin and contact between
different nets' top wires, vias or pin points on the same layer. A route
may pass over a block or IO cell. Whole-chip DRC checks spacing against
that geometry, and LVS checks for unintended electrical contact. Several
labels for the same port are assumed to mark the same conductor.

Route each block pin and each pad's core pin, or list it in `open_pins`
with a reason. For example, `"ota.IBIAS": "No bias source"` declares a
deliberate open with the top port name `ota_IBIAS`. The analog `ANA`
terminal connects the plate directly to the core. Use the declared port
name, with the same spelling and case, for any route to that terminal.
This gives the plate, wire and block endpoint one net name while keeping
the external port attached to the same physical slot when the route changes.
An analog pad declared open keeps its port name. The logic pads' `PAD`
terminals are available at the die boundary. The same naming rule applies
if you route to a `PAD` terminal. Each logic pad's core pins use the names
of their own routes.

The ring already connects its VDD and VSS pins. Route each block supply
to its ring or core supply pad. For a core supply route, use a net with
the same name and case as the pad's `port`. If several pads share that
port, every contact must be routed with paths that join them on that net.
A single unused core contact can keep its port name with a reason in
`open_pins`. Leave each core pad contact on metal1 or metal2. A via stack
on the contact that reaches metal3 touches the ring's VSS rail.

A pin named VDD or VSS is refused on a net named for the opposite rail.
Detecting a block supply pin connected to a signal net requires an
independent reference.

The top GDS keeps its block and IO cell references. The placement record
`placement.json` gives the die dimensions, units, instance origins,
rotations, bounds, transformed pin positions, pin-to-net assignments,
deliberate opens with their reasons, and route rectangles. Its `pads` list
gives each pad's `port`, `cell`, `side`, `slot` and `plate_center_dbu` as an
`[x, y]` pair in die coordinates. Each port's slot comes from the description
alone. Compare the pad list with your bonding plan. The assembler validates
the description before publishing these three files together.

The top has whole-chip DRC and LVS checks. The assembler performs no
routing search, timing across blocks, power analysis or electromigration check.
Whole-chip DRC includes the per-metal antenna check. The example checks
the same gate wire with the analog pad's clamp diode connected and
disconnected. The clamp diode has no electrostatic discharge qualification.
Density warnings remain on the example die. The kit's fill
command requires one flat cell, while the assembled die uses cell
references. Mixed LVS reads the public labels placed in the top cell.
If a block's pin labels change, assemble the top again before running LVS.
