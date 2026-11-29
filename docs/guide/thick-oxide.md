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

Routed Netgen LVS (`--routed-netlist`) refuses thick-oxide IO in either body
mode with exit 2 and writes no new report.
`python tools/zpdk45_pex.py --layout GDS --design JSON --output SPICE` also
refuses thick-oxide IO in either mode with exit 2 and writes no new netlist.
PEX detects the IO marker on the masks even if you supply a core design JSON.
For a supported extraction example, see the [shipped core inverter](../../examples/analog/README.md)
and the [parasitic extraction limits](../limits.md#parasitic-extraction).
See the [command exit codes](exit-codes.md) for the full table.
