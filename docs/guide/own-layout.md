<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Lay out and check your own analog cell

Draw a CMOS inverter using two transistor PCells (cells whose geometry
comes from parameters) and two well taps. The pMOS pulls `OUT` up to
`VDD` when `IN` is low. The nMOS pulls `OUT` down to `VSS` when
`IN` is high. The two gates share `IN` and the two drains share `OUT`.
Each transistor's source connects to its well tap.

Run the commands in order from the checkout root with the
[installed tools and kit](install.md#build-the-kit).

## Place the devices and draw the wires

Use a 400 nm nMOS and an 800 nm pMOS, both with 100 nm channel length and
one finger. These are dimensions chosen for the exercise. The script
places the pMOS above the nMOS and mirrors it so both gate pads face
inward. The two taps sit to the left. The wide well rectangles join each
tap to its transistor's well. Metal1 joins the gates in the middle, the
drains around the right, and each source to its tap on the left.

Direct library placement with `ly.create_cell(..., "ZPDK45", ...)` into a 1 nm
(0.001 µm) database unit (DBU) layout silently rounds half-nanometer edges
off the 2.5 nm `GRID.1` grid. KLayout generates the PCell in the library's
own 0.0005 µm layout, then copies the geometry to the destination layout.
Set `ly.dbu = 0.0005` and use `zpdk45_pcells.create(ly, ...)` to check the
destination DBU before placement. This function raises `ValueError` if the
destination DBU differs from the technology DBU.

<!-- guide: own-layout-draw -->
```sh
mkdir -p build/own-layout
python - <<'PYTHON'
import os
from pathlib import Path
import sys

kit = Path(os.environ.get("PDK_ROOT", Path.cwd() / "build")) / os.environ.get("PDK", "pdk")
sys.path.insert(0, str(kit))  # Load the PCells installed in this kit.
from klayout import db
from generators.pcells import zpdk45_pcells
from generators.pcells.tapvia import Inputs

tech = Inputs(kit)
zpdk45_pcells.register(db, kit)
print(f"Loaded PCells from {zpdk45_pcells.__file__}")
layout = db.Layout()
layout.dbu = float(tech.dbu_nm / 1000)
top = layout.create_cell("MY_INV")

# PCell dimensions are in nm. Placement, wires and text below are in µm.
for name, params, x, y, mirror in (
    ("nfet_core", dict(W=400, L=100, NF=1, M=1), 0, 0, False),
    ("pfet_core", dict(W=800, L=100, NF=1, M=1), 0, 2, True),
    ("tap", dict(kind="ptap", W=300, L=300), -0.65, 0, False),
    ("tap", dict(kind="ntap", W=300, L=300), -0.65, 2, True),
):
    device = zpdk45_pcells.create(layout, name, params)
    top.insert(db.DCellInstArray(device.cell_index(), db.DTrans(0, mirror, x, y)))

def shapes(name, purpose="drawing"):
    layer = tech.layers[name]
    return top.shapes(layout.layer(layer["gds_layer"], layer["purposes"][purpose]))

shapes("pwell").insert(db.DBox(-0.705, -0.055, 0.485, 0.455))
shapes("nwell").insert(db.DBox(-0.705, 1.145, 0.485, 2.055))
metal = shapes("metal1")
metal.insert(db.DBox(0.135, 0.565, 0.270, 1.035))  # IN
metal.insert(db.DBox(0.665, -0.010, 0.800, 2.010))  # OUT
for y in (-0.010, 1.875):
    metal.insert(db.DBox(0.305, y, 0.800, y + 0.135))  # Drain to OUT
    metal.insert(db.DBox(-0.550, y, 0.125, y + 0.135))  # Source to tap
for name, x, y in (
    ("IN", 0.2, 0.8), ("OUT", 0.73, 0.8),
    ("VSS", -0.3, 0.05), ("VDD", -0.3, 1.95),
):
    shapes("metal1", "label").insert(db.DText(name, x, y))

# Export one cell with all device shapes inside it for the fill command.
top.flatten(True)
layout.write("build/own-layout/inverter.gds")
PYTHON
```

Open `build/own-layout/inverter.gds` in KLayout to see the result. Load
`$PDK_ROOT/$PDK/libs.tech/klayout/tech/zpdk45.lyp` as the layer properties to see
the kit's layer names.

To draw the same cell in KLayout, start it with
`klayout -e -j "$PDK_ROOT/$PDK/libs.tech/klayout"` so it loads the ZPDK45 PCell
library in editor mode. Create a layout with top cell `MY_INV` and use the
database unit in the [layer reference](reference/layers.md). Load the layer
properties shown above and set the drawing grid using `GRID.1` in the
[design rules](reference/rules.md). With the
Instance tool, select the ZPDK45 library and place the four instances with
the parameters and origins above. For the pMOS and its tap, mirror across
the local x-axis before placing them. On the well and `metal1.drawing`
layers, use the Box tool to draw the rectangles above. With the Text tool
on `metal1.label`, put each pin name's anchor inside the metal it names.
Use the same spelling as in the schematic. Keep the layout with instances
for editing, and flatten a copy before saving the GDS for fill.

## Write the schematic netlist

The transistor subcircuits take drain, gate, source and body in that order.
The netlist uses SPICE units, so `400n` means 400 nm. With one finger,
the netlist width equals the per-finger width entered in the PCell.

For physical LVS, wire power and ground through explicit `.subckt` ports,
such as `VSS` or a port named `gnd`. LVS reference netlists reject `.global`
cards and SPICE node `0`, and report `IMPLICIT_SUBCKT_GND` for an unported
`gnd`. Power ERC accepts node `0`, explicit ports and `.global gnd`. It
rejects an unported `gnd` inside a subcircuit unless `.global gnd` is declared.
It checks the selected circuit and the subcircuits that it instantiates, including
those called through other subcircuits.
Both checks require an explicit connection because ngspice 44.2 maps bare
`gnd` to global node `0` by default unless `set no_auto_gnd` is enabled.

<!-- guide: own-layout-schematic -->
```sh
cat > build/own-layout/inverter.spice <<'SPICE'
.subckt MY_INV IN OUT VDD VSS
XN OUT IN VSS VSS nfet_core_x w=400n l=100n nf=1 m=1
XP OUT IN VDD VDD pfet_core_x w=800n l=100n nf=1 m=1
.ends MY_INV
SPICE
```

## Run DRC and LVS

<!-- guide: own-layout-drc -->
```sh
python tools/zpdk45_drc.py --layout build/own-layout/inverter.gds \
  --report build/own-layout/inverter.lyrdb
```

Expect zero violations and only metal density warnings. Open
`build/own-layout/inverter.lyrdb` in KLayout's marker browser alongside the GDS
to see the rule names and the marked areas.

<!-- guide: own-layout-lvs -->
```sh
python tools/zpdk45_lvs.py --layout build/own-layout/inverter.gds --cell MY_INV \
  --netlist build/own-layout/inverter.spice --report build/own-layout/inverter.lvsdb
```

Expect `LVS: match (connectivity and drawn device parameters)`. If you
exchange the `IN` and `OUT` labels, the gates and drains will be on the
wrong named nets. LVS then prints
`LVS: mismatch (connectivity and drawn device parameters)` and returns 1.
Open `build/own-layout/inverter.lvsdb` in KLayout's Netlist Browser, expand
`MY_INV`, and compare the layout and schematic nets and devices. Select a
net to highlight its shapes. For a connection mismatch, follow the affected
net to each expected terminal and check the label's anchor and the joins
between wires and pads. For a device parameter mismatch, compare the drawn
width, length and finger count with the schematic. See the
[LVS limits](../limits.md#layout-versus-schematic-lvs).

## Add metal fill

Fill adds separate metal tiles to improve density on the layers you select
and writes a new GDS. Here it adds tiles on metal2, while all circuit wires
are on metal1. It keeps the existing shapes and labels. DRC counts fill in
density and spacing checks. LVS leaves isolated fill out of the circuit.
The JSON report lists density before and after, and exit 1 means the output
was written with some windows still outside the density limits.

<!-- guide: own-layout-fill -->
```sh
fill_status=0
python tools/zpdk45_fill.py --layout build/own-layout/inverter.gds \
  --output build/own-layout/inverter-filled.gds --report build/own-layout/fill.json \
  --layers metal2 || fill_status=$?
test "$fill_status" -le 1
```

Open `build/own-layout/inverter-filled.gds` to see the tiles on
`metal2.fill`. This run meets the density limits on metal2. Read
`build/own-layout/fill.json` for the result on each selected layer. Run
DRC and LVS again with the filled GDS. If DRC finds violations or the
command fails, fix the problem before continuing to LVS. Density warnings
alone allow LVS to run.

<!-- guide: own-layout-check-fill -->
```sh
python tools/zpdk45_drc.py --layout build/own-layout/inverter-filled.gds \
  --report build/own-layout/inverter-filled.lyrdb &&
python tools/zpdk45_lvs.py --layout build/own-layout/inverter-filled.gds --cell MY_INV \
  --netlist build/own-layout/inverter.spice --report build/own-layout/inverter-filled.lvsdb
```

The filled layout has one fewer density warning in
`build/own-layout/inverter-filled.lyrdb` and still matches the schematic
in `build/own-layout/inverter-filled.lvsdb`.

See the [metal fill limits](../limits.md#metal-fill) for layout requirements.

## Extraction limits

Kit 1.4 can [extract wire R and C from this inverter](../../generators/pex/layout_rc_USAGE.md)
using its saved schematic and placement data.

The legacy `--design` mode serves the three shipped analog layouts. It
needs matching design JSON and expects the device placements and metal2
ports of that layout flow. This command tries the shipped inverter's
design JSON with this inverter and checks that the legacy mode refuses
it with exit 2.

<!-- guide: own-layout-extraction -->
```sh
pex_status=0
python tools/zpdk45_pex.py --layout build/own-layout/inverter.gds \
  --design examples/analog/design/inv.json --output build/own-layout/inverter-extracted.spice \
  || pex_status=$?
test "$pex_status" -eq 2
```

The command reports `each net requires exactly one known M2 label` and leaves
the output unwritten. M2 means metal2. See the
[parasitic extraction limits](../limits.md#parasitic-extraction).

## Simulate at slow and fast corners

Use the same schematic with `ss` (slow nMOS and pMOS) or `ff` (fast nMOS
and pMOS) from `zpdk45_corner.lib`. These corners shift transistor threshold
voltages by project values. The simulation results are predictive. See the
[model limits](../limits.md). Load one transistor section per run and use the
`_x` device subcircuits in the netlist above. Set temperature in degrees Celsius
with `.temp`. This example sweeps the input at each corner at −40, 27 and 125 °C
with a 1 V supply.
The `-n` option skips your ngspice startup file so its commands cannot alter
the decks.

<!-- guide: own-layout-corners -->
```sh
(
  fail() {
    printf 'Sweep stopped at %s: %s\n' "${run##*/}" "$1" >&2
    exit 1
  }

  for corner in ss ff; do
    for temperature in -40 27 125; do
      run="build/own-layout/${corner}-${temperature}"
      rm -f "$run.dat" || fail "could not remove the previous curve"
      cat > "$run.cir" <<SPICE || fail "could not write the simulation deck"
Inverter transfer curve
.lib "$PDK_ROOT/$PDK/libs.tech/ngspice/zpdk45_corner.lib" $corner
.include "$PWD/build/own-layout/inverter.spice"
VDD VDD 0 1
VIN IN 0 0
XINV IN OUT VDD 0 MY_INV
.temp $temperature
.dc VIN 0 1 0.05
.control
set wr_vecnames
set wr_singlescale
run
wrdata $run.dat v(OUT)
quit
.endc
.end
SPICE
      ngspice -n -b "$run.cir" || fail "ngspice exited with status $?"
      if [ ! -f "$run.dat" ] || [ ! -s "$run.dat" ]; then
        fail "curve file is missing or empty"
      fi
    done
  done
)
```

The sweep removes each case's previous curve before running it. If a case
fails, the message gives its name and the reason. For example, `ss-27` is
the slow corner at 27 °C. Fix the reported problem, then paste the entire
block again to regenerate all six curves.

Each `.dat` file in `build/own-layout` contains the input sweep voltage
and the output voltage. Compare, for example, `ss-27.dat` with
`ff-27.dat` for the effect of the corner and `ss--40.dat` with
`ss-125.dat` for the effect of temperature. See the
[model library selectors](reference/models.md) for the other sections.
