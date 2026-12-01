<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Place and simulate a spiral inductor

Place `ind_spiral` from the ZPDK45 PCell library in KLayout. Pin `A` is
the outer end of the square metal10 winding. The inner end crosses one
via9 to a metal9 underpass and exits at pin `B`. Connect at the two pin
squares on the left edge of the winding and keep other routes outside its
marker.

Enter the outside span `DOUT`, trace width `W` and edge gap `S` in nm, and
the turn count `N` as a whole number. The generated device table gives
each parameter's minimum, maximum and grid step. Half the trace width
must also land on the drawing grid. The winding must leave room for the
via landing and the inner bend. Wide, long parallel traces need a larger
gap. [Parameter bounds](reference/devices.md#ind_spiral)

In Xschem place `ind_spiral.sym` with the same dimensions and choose an
inductor selector. The tank uses `model_selector_zpdk45_inductor_typ.sym`
for the coil and `model_selector_zpdk45_passive_typ.sym` for the capacitor.
The inductor library has `typ`, `high` and `low` sections with identical
nominal resistance and inductance models.

In a SPICE deck, add this `.lib` line for the coil. The path is relative to
the checkout root. Keep the passive library line if the deck also uses its
devices. If the deck loads only the passive library, ngspice reports
`unknown subckt` for the coil.

```spice
.lib "build/pdk/libs.tech/ngspice/zpdk45_inductor.lib" typ
Xcoil P 0 ind_spiral DOUT=80000 W=1600 S=1500 N=4
```

## Select a wire corner after layout

In kit 1.4, use `spiral-rc.lib` in place of the nominal coil library to
select `low`, `typ` or `high` resistance at 27 °C. Load exactly one coil
definition. Replace the nominal inductor selector if an Xschem netlist
already loads it. Choose the same corner for the routing parasitics. For
example, if you saved the low-corner routing netlist as `routes-low.spice`,
connect its `coil_a` and `coil_b` nets to the coil in your bench.

```spice
.temp 27
.lib "build/pdk/libs.tech/pex/spiral-rc.lib" low
.include "build/postlayout/routes-low.spice"
Xcoil coil_a coil_b ind_spiral DOUT=80000 W=1600 S=1500 N=4
```

Use the centres of the `A` and `B` pin squares as the boundary between
the routing and the coil. The series card covers the metal10 winding,
via9 and the metal9 underpass through those planes. Extract the routes
outside those planes so their resistance and capacitance exclude the
coil geometry. Apply the chosen row's sheet and per-cut factors to the
routing resistance and its capacitance factor to mutual and
field-to-substrate capacitance. Transistor model selection is independent.
[Wire corner values](../decisions.md#wire-corners-and-spiral-bends)

The card uses the same partial inductance in all three sections. It
multiplies both metal paths by the sheet factor. The paths use the
centreline lengths divided by trace width, with a project value of +0.386
squares added per right-angle metal10 winding elbow. The via contribution
is the scaled resistance per cut divided by the number of parallel cuts.
On that same centreline basis, native extraction gives about +0.38629
squares and a uniform-sheet field solution gives about −0.44 squares.
The layout comparison reports raw resistance and applies the difference
between the native formula and the project value once per winding elbow.

## Run the LC tank

From the checkout root, use the shell from the [installation guide](install.md).
The installed tank places a MOM capacitor across the coil. Its bench
grounds the return port and drives the other port with a small current.
Xschem saves its settings in `build/tank/home`.

```sh
tank="$PDK_ROOT/$PDK/examples/inductor/tank"
mkdir -p build/tank/home
HOME="$PWD/build/tank/home" xschem --rcfile "$tank/schematic/xschemrc" \
  --tcl 'set XSCHEM_TMP_DIR [file normalize build/tank]' \
  -r -n -s -q -x -o build/tank "$tank/schematic/TANK.sch"
(
  deck=$(CDPATH= cd "$tank/sim" && pwd)/nominal.cir &&
  cd ./build/tank && ngspice -n -b "$deck"
)
python tools/zpdk45_drc.py --layout "$tank/layout/TANK.gds" --report build/tank/TANK.lyrdb
python tools/zpdk45_lvs.py --layout "$tank/layout/TANK.gds" --netlist build/tank/TANK.spice \
  --cell TANK --report build/tank/TANK.lvsdb
```

This tank is a check of the circuit model, not a prediction for silicon.
The coil model is a nominal series resistance and inductance for DC and low
frequency, and it has no skin or proximity effect. At 2.9 GHz the skin depth
in the metal is of the order of the trace width, so the resistance used here
is not the resistance a real coil would show there. The model also leaves out
winding and substrate capacitance, bend and via fields, external leads and
the return path. The example therefore sets no usable frequency range,
quality factor or self-resonant frequency for the coil.

Both data files are in `build/tank/`. In `impedance.dat`, frequency is in Hz
and impedance magnitude is in Ω. Look for a peak near 2.88 GHz and 79.7 Ω.
In `ring.dat`, time is in seconds and voltage in volts. Successive positive
crests are about 355 ps apart, with an amplitude decay time of 195 ps.
Open the GDS and DRC report together to inspect metal density warnings.
Flat LVS checks the two drawn devices, their dimensions and connections.

[Tank calculations and capacitance limits](../../examples/inductor/tank/README.md)
