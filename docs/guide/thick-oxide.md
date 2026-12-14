<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Place and check thick-oxide IO transistors

The predictive kit's [device reference for nMOS](reference/devices.md#nfet_thkox)
and [device reference for pMOS](reference/devices.md#pfet_thkox) list the
available placements and their wiring. Use a kit that lists the thick-oxide
devices, and run the commands from the checkout root after
[installing the tools and kit](install.md#build-the-kit).

## Place a unit

Start KLayout in editor mode with the installed library.

```sh
klayout -e -j "$PDK_ROOT/$PDK/libs.tech/klayout"
```

Create a layout with top cell `TOP`. Use the database unit from the
[layer reference](reference/layers.md) and the drawing grid from
[`GRID.1`](reference/rules.md). Load the layer properties from
`$PDK_ROOT/$PDK/libs.tech/klayout/tech/zpdk45.lyp`. In the Instance tool, select
the ZPDK45 library and choose the device and parameters from its reference.
Save the layout as GDS after placing and labeling your unit.
For parallel units, keep each unit in its own well and connect the units in metal.

Start a Python session in the checkout root and register the installed library.

```python
import os
from pathlib import Path
import sys

kit = Path(os.environ.get("PDK_ROOT", Path.cwd() / "build")) / os.environ.get("PDK", "pdk")
sys.path.insert(0, str(kit))
from klayout import db
from generators.pcells import zpdk45_pcells
from generators.pcells.tapvia import Inputs

zpdk45_pcells.register(db, kit)
layout = db.Layout()
layout.dbu = float(Inputs(kit).dbu_nm / 1000)
top = layout.create_cell("TOP")
```

Run one `unit = ...` example from the device reference, then insert it at
the origin and save the masks.

```python
top.insert(db.DCellInstArray(unit.cell_index(), db.DTrans(0, False, 0, 0)))
out = Path("build/thick-oxide")
out.mkdir(parents=True, exist_ok=True)
layout.write(str(out / "unit.gds"))
```

Open the GDS in the editor to finish wiring. In this orientation the body
tap is to the left of the source, and the drain is on the far side of the
gate. Anchor each net name inside its wire or pad on `metal1.label`, using
the names from your schematic, and save the GDS again. Use the reported body
landing when wiring the tap.

## Wire the loaded pair

Use this wiring and the four-net CDL example below only if your
[limits page](../limits.md#thick-oxide-transistors) lists “Loaded DC and
reverse body bias” and your device reference offers independent source and
body wiring. A tied-only kit cannot place the loaded pair.

| Device | B connects to | S connects to |
| --- | --- | --- |
| nMOS | Ground (`VSS`) | Low-side mirror input (`LO_MIRROR_IN`) |
| pMOS | Raw 1.8 V IO supply (`VDDIO`) | High-side mirror output (`HI_MIRROR_OUT`) |

Keep `VCORE` on the separate core supply. LVS compares the connections in
the masks with the CDL. If both connect pMOS B to `VCORE`, LVS can match
even though the circuit needs that body on `VDDIO`. Trace each body wire
from the tap to its intended supply and check the body voltage in simulation.

## Compare the saved masks with CDL

Write the reference from the schematic. The four pins on each device are
drain, gate, source and body (`D G S B`), in that order. This example uses
one nMOS unit with four distinct named nets for independently wired S and B.

```spice
.subckt IO_N_UNIT D G S B
M1 D G S B nfet_thkox W=1000n L=180n NF=1 M=1
.ends IO_N_UNIT

.subckt TOP DN GN LO_MIRROR_IN VSS
XN DN GN LO_MIRROR_IN VSS IO_N_UNIT
.ends TOP
```

For the default nMOS strap, use `VSS` in both the S and B positions of
`XN`. Remove `LO_MIRROR_IN` from the `TOP` pin list and label the joined
metal `VSS`. Keep D and G on distinct nets in either case.

Save the CDL as `build/thick-oxide/unit.cdl`. The public mixed LVS command is
`python tools/zpdk45_lvs.py --layout GDS --mixed-netlist CDL --cell TOP --report REPORT`.
Run the following command for the saved example.

```sh
python tools/zpdk45_lvs.py --layout build/thick-oxide/unit.gds \
  --mixed-netlist build/thick-oxide/unit.cdl --cell TOP \
  --report build/thick-oxide/unit.lvsdb
```

- **Exit 0** means the saved masks match the CDL.
- **Exit 1** means a mismatch. Swapping distinct D and S nets or distinct S
  and B nets in the CDL gives this result.
- **Exit 2** means refusal before comparison for an invalid mask, such as
  a cut tap contact, a tap over the gate, a strap to the diffusion opposite
  the tap, or a shared well. For these masks the command prints the generic
  message `Error: KLayout application failed` and writes no report.

## Routed LVS and parasitic extraction

In kit 1.4, routed LVS supports isolated nMOS and pMOS units with tied or
separate body contacts. For this command, use metal1, metal2 and via1 for
routing. Place each rectangular unit on the technology grid and keep its
contacted body tap on the source side. A flat GDS or a hierarchy with
quarter-turn rotations and mirrors can contain the units. Core MOS may
share the layout.

Label each top-level port with its CDL name. For the saved example, use the
same positional MOS CDL as above. Keep the nMOS body on `VSS` and the pMOS
body on `VDDIO` when a separate core rail is present.

```sh
python tools/zpdk45_lvs.py --layout build/thick-oxide/unit.gds \
  --routed-netlist build/thick-oxide/unit.cdl --cell TOP \
  --report build/thick-oxide/unit.rpt
```

The command selects the routed setup from the installed kit. A match
requires exact IO device classes, drawn widths and lengths, and D, G, S
and B connections. Write each parallel IO unit as one CDL device with
`NF=1` and `M=1`. The report includes the ordered comparison after the
Netgen result. Exit 1 means a mismatch. Exit 2 means refusal before a
comparison report is written. Use mixed LVS for the higher-metal IO examples.

### Extract wire resistance and capacitance

Use kit 1.4 or later and write one flat SPICE subcircuit using the installed
guarded IO wrappers. For the four-net example, save this reference as
`build/thick-oxide/unit.spice`.

```spice
.subckt TOP DN GN LO_MIRROR_IN VSS
XN DN GN LO_MIRROR_IN VSS nfet_thkox_x w=1000n l=180n nf=1 m=1
.ends TOP
```

For the source-to-body strap, put `VSS` in both the S and B positions and
remove `LO_MIRROR_IN` from the subcircuit pins. Label each net once at the
top on `metal1.label` or `metal2.label`. The `VSS` wire is the field
substrate reference, including when the nMOS well has a separate body net.
Use rectangular masks, metal1 and metal2 routes, and via1 cuts. Flat
placements and on-grid child placements with quarter turns or mirrors are
supported. Each unit has its own well and one contacted tap on the source side.

```sh
python tools/zpdk45_pex.py --layout build/thick-oxide/unit.gds --cell TOP \
  --netlist build/thick-oxide/unit.spice --rc-corner typ \
  --output build/thick-oxide/unit-rc.spice
```

The command runs routed LVS on the same saved drawing, keeps the reference pin
order, and writes the guarded units with metal and via resistance, wire coupling
and field substrate capacitance. The installed model supplies channel and
junction capacitance. The command refuses a junction shape whose area or
perimeter differs from what the wrapper represents. It prints a JSON report
with the wire corner and the identities of the GDS, reference and LVS result.
Use `low`, `typ` or `high` for the wire corner. In the simulation bench,
load `libs.tech/ngspice/zpdk45_thkox.lib` from the installed kit with section
`tt`.

The DC comparison covers the body-tied operating point at 1.8 V and 27 °C,
with D driven independently to the source rail and G driven to the opposite
rail. The legacy `--design` command refuses marked IO masks with exit 2,
even when a core design JSON is supplied. Refused extraction preserves any
previous output. See the [parasitic extraction limits](../limits.md#parasitic-extraction).
See the [command exit codes](exit-codes.md) for the full table.
