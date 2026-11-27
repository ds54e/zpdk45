<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Build and check a pad ring

The `zpdk45_io` library has supply, analog, input, output and bidirectional
pads, plus corners and fillers. Use the core voltage listed in the
[IO cell catalog](reference/io-cells.md) and keep logic signals between
VSS and VDD. The catalog gives the pitch, pin locations, view files and
simulated pad behavior.

## Place the cells

Use the width of a single pad as the pitch. For a rectangular ring, give
opposite sides the same number of pitches, counting the corner cells
separately. Pack the straight cells edge to edge so both metal3 rails
continue across every join. Use `IO_FILL_1` for a gap of one pitch and
`IO_FILL_5` for five. In the unrotated cell VSS runs along the core edge
and VDD along the outer edge. Keep that order around the whole ring.

Use these counterclockwise rotations. For each side, start at the listed
corner and place straight cells in the direction shown. Each corner joins
two sides, so place it only once.

| Side | Start corner | Rotation of corner and straight cells | Place straight cells toward |
| --- | --- | --- | --- |
| Top | Upper left | 0° | Right |
| Left | Lower left | 90° | Up |
| Bottom | Lower right | 180° | Left |
| Right | Upper right | 270° | Down |

Always place `IO_VDD` and `IO_VSS` to feed the two rails. The logic pads
and the clamp diodes of the logic and analog pads use those rails. To
share those feeds with the core, route the core's power and ground from
the metal1 pins of `IO_VDD` and `IO_VSS`. To give the core its own power
and ground feeds, add `IO_CVDD` and `IO_CVSS` and route the core from
their metal1 pins. The ring rails pass through these core pads separately
from their plates. Use the same nominal 1.0 V and ground for both sets of
feeds. The signal pads provide no level shifting. LVS shows separately
routed grounds as distinct nets because it omits the substrate that joins
them. Follow the [assembler routing notes](../../generators/top/README.md#draw-the-wires)
when wiring core supply pads.

For an analog or supply pad, the plate and its matching metal1 access are
parts of one pin. On a logic pad, route the core to the inward-facing `A`,
`OE` or `Y` pins as applicable.

## Read the LEF in OpenROAD

Start at the checkout root with the kit path set as shown in
[Install ZPDK45](install.md#build-the-kit).
Read the technology LEF first for the layer definitions, then the combined
IO LEF for the cell outlines, pin shapes and routing obstructions. The
following command lists the loaded IO cells, including `IO_CORNER` and
`IO_BIDIR`. The ring below uses GDS for the drawn layout.

<!-- guide: pad-ring-lef -->
```sh
mkdir -p build/pad-ring &&
cat > build/pad-ring/read-io.tcl <<'TCL' &&
set kit [file join $::env(PDK_ROOT) $::env(PDK)]
read_lef -tech [file join $kit libs.tech lef zpdk45.tech.lef]
read_lef -library [file join $kit libs.ref zpdk45_io lef zpdk45_io.lef]
foreach lib [[ord::get_db] getLibs] {
    foreach master [$lib getMasters] {
        puts "IO cell [$master getName]"
    }
}
TCL
openroad -threads 1 -exit build/pad-ring/read-io.tcl
```

## Draw a small ring

This ring has five pitches between corners along the top and bottom,
two along the left and right, and an empty center. It uses all 11 IO
cells, including separate feeds for the ring and the core, both filler
sizes and one of each logic pad. The script places the installed GDS
cells and copies each signal label to the ring top with a unique name.
It labels each supply once, at its pad.
It writes `build/pad-ring/ring.gds`.

<!-- guide: pad-ring-build -->
```sh
python - <<'PY'
import json
import os
from pathlib import Path

from klayout import db

kit = Path(os.environ["PDK_ROOT"]) / os.environ["PDK"]
library = kit / "libs.ref/zpdk45_io"
sides = [
    ("IO_FILL_5",),
    ("IO_VDD", "IO_CVDD"),
    ("IO_ANA", "IO_VSS", "IO_IN", "IO_FILL_1", "IO_OUT"),
    ("IO_BIDIR", "IO_CVSS"),
]
labels = {
    "IO_VDD": {"VDD": "VDD"},
    "IO_VSS": {"VSS": "VSS"},
    "IO_CVDD": {"CVDD": "CVDD"},
    "IO_CVSS": {"CVSS": "CVSS"},
    "IO_ANA": {"ANA": "ANA"},
    "IO_IN": {"PAD": "IN_PAD", "Y": "IN_Y"},
    "IO_OUT": {"PAD": "OUT_PAD", "A": "OUT_A"},
    "IO_BIDIR": {"PAD": "BI_PAD", "A": "BI_A", "OE": "BI_OE", "Y": "BI_Y"},
}
corner = "IO_CORNER"
layout = db.Layout()
for name in sorted({corner, *(name for side in sides for name in side)}):
    layout.read(str(library / "gds" / (name + ".gds")))

pitch = layout.cell("IO_FILL_1").bbox().width()
top, left, bottom, right = (sum(layout.cell(name).bbox().width() for name in side)
                            for side in sides)
if (top, left) != (bottom, right):
    raise ValueError("Opposite sides of the ring must have equal lengths")
width, height = top + 2 * pitch, left + 2 * pitch
layers = json.loads((kit / "tech/layers.json").read_text())["layers"]
text_layers = [layout.layer(layer["gds_layer"], layer["purposes"]["label"])
               for layer in layers if layer["name"] in ("metal1", "metal10")]
ring = layout.create_cell("PAD_RING")
offsets = ((0, 0), (width, 0), (width, height), (0, height))
side_y = (height - pitch, width - pitch, height - pitch, width - pitch)
for turn, side in enumerate(sides):
    rotation = db.Trans(turn, False, *offsets[turn])
    x = 0
    for name in (corner, *side):
        cell = layout.cell(name)
        transform = rotation * db.Trans(x, side_y[turn])
        ring.insert(db.CellInstArray(cell.cell_index(), transform))
        pin_names = labels.get(name, {})
        for layer in text_layers:
            for shape in cell.shapes(layer).each():
                if shape.is_text() and shape.text.string in pin_names:
                    label = shape.text
                    point = transform * db.Point(label.x, label.y)
                    ring.shapes(layer).insert(db.Text(pin_names[label.string], point.x, point.y))
        x += cell.bbox().width()
layout.write("build/pad-ring/ring.gds")
PY
```

## Run DRC and LVS

Run DRC on the drawn ring. Open `build/pad-ring/ring.lyrdb` with the layout in
KLayout to inspect the markers. The run gives zero rule violations and
some metal density warnings. The DRC summary counts the warnings separately.

<!-- guide: pad-ring-drc -->
```sh
python tools/zpdk45_drc.py --layout build/pad-ring/ring.gds \
  --top PAD_RING --report build/pad-ring/ring.lyrdb
```

For LVS, append a top-level circuit to the combined cell CDL. The names in
the top circuit match the labels placed in the ring top. The commands run
LVS only after both the installed CDL and the top circuit are written.
Connect each pad by the pin order of its own `.subckt` line. Corners
and fillers continue the rails in the drawing and have no devices to
add to the circuit.

<!-- guide: pad-ring-lvs -->
```sh
cat "$PDK_ROOT/$PDK/libs.ref/zpdk45_io/cdl/zpdk45_io.cdl" > build/pad-ring/ring.cdl &&
cat >> build/pad-ring/ring.cdl <<'CDL' &&
.subckt PAD_RING VSS VDD CVSS CVDD ANA IN_PAD IN_Y OUT_PAD OUT_A BI_PAD BI_A BI_OE BI_Y
Xvdd VSS VDD IO_VDD
Xvss VSS VDD IO_VSS
Xcvdd VSS VDD CVDD IO_CVDD
Xcvss VSS VDD CVSS IO_CVSS
Xana VSS VDD ANA IO_ANA
Xin VSS VDD IN_PAD IN_Y IO_IN
Xout VSS VDD OUT_PAD OUT_A IO_OUT
Xbi VSS VDD BI_PAD BI_A BI_OE BI_Y IO_BIDIR
.ends PAD_RING
CDL
python tools/zpdk45_lvs.py --layout build/pad-ring/ring.gds \
  --mixed-netlist build/pad-ring/ring.cdl --cell PAD_RING \
  --report build/pad-ring/ring.lvsdb
```

Look for `LVS: match (connectivity and drawn device parameters)` and open
`build/pad-ring/ring.lvsdb` in KLayout for the comparison. In the layout,
show metal3 and trace both rails to check that each forms a closed loop.
With one break, the pads can still share a net through the other direction.

## What the cells cover

The openings and clamp diodes are predictive. The library carries no
rating for electrostatic discharge, latch-up, bonding, probing or bumps.
The clamp simulations describe voltage and current under specific test
conditions. The supply pads have no current rating. The drawn shapes give
about 1.9 Ω from each ring supply plate to its rail. All four supply pads
have about 3.1 to 3.2 Ω from plate to core contact when a wire uses the
whole 14.24 µm contact. A narrow wire that lands at the pin label adds a few
tenths of an ohm. See the
“Supply path resistance” table in the installed IO notes at `libs.ref/zpdk45_io/README.md`.
The signal pads have no Liberty timing data. Use the functional Verilog
for logic simulation and the CDL and kit models for circuit simulation.

The [four-bit converter exercise](converter.md) simulates a circuit with
analog, logic and supply pads connected.

See the installed supply and analog pad notes at `libs.ref/zpdk45_io/README.md`,
[signal pad notes](../../generators/io/README.logic.md),
[pad opening limits](../limits.md#pad-openings) and
[IO signal pad limits](../limits.md#io-signal-pads).
