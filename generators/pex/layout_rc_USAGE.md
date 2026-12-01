<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Extract wire resistance and capacitance from your layout

Use kit 1.4 and run the command from the checkout with the installed tools.
The command reads the kit selected by `PDK_ROOT` and `PDK`, or `build/pdk`
when both variables are unset.

First save the flat `MY_INV` drawing and its SPICE schematic using the drawing
and schematic commands in [the own-layout guide](../../docs/guide/own-layout.md).
Use the original `inverter.gds`. The extraction uses flat GDS on the kit grid,
one metal label per net including internal nets, and explicit metal1 landing
rectangles at the one-finger core MOS devices and their well taps. Draw
rectangular wires on metal1 through metal3 and use via1 and via2 cuts. Keep
the schematic to one subcircuit using the guarded `_x` MOS calls.

Paste the following block from the checkout root. The placement data uses
the instance names in the schematic and the MOS and tap origins in nm.
Rotation is the number of counterclockwise quarter turns after an optional
reflection across the local x axis.

```sh
cat > build/own-layout/inverter-placements.json <<'JSON'
{
  "schema_version": 1,
  "instances": {
    "XN": {
      "mos": {"origin_nm": [0, 0], "rotation": 0, "mirror": false},
      "tap": {"origin_nm": [-650, 0], "rotation": 0, "mirror": false}
    },
    "XP": {
      "mos": {"origin_nm": [0, 2000], "rotation": 0, "mirror": true},
      "tap": {"origin_nm": [-650, 2000], "rotation": 0, "mirror": true}
    }
  }
}
JSON

python tools/zpdk45_pex.py --layout build/own-layout/inverter.gds --cell MY_INV \
  --netlist build/own-layout/inverter.spice --placements build/own-layout/inverter-placements.json \
  --output build/own-layout/inverter-rc.spice
```

The first two lines of `inverter-rc.spice` are

```spice
* ZPDK45 predictive wire RC corner=typ temperature=27C R=ohm C=F
.subckt MY_INV IN OUT VDD VSS
```

Use this file in place of `inverter.spice` in the same bench. The subcircuit
keeps the schematic's name and pin order. Keep the bench's guarded-device
library include. To select a different set of wire factors, add
`--rc-corner low` or `--rc-corner high`. All three wire corners use the
project's values at 27 °C. The bench still selects the transistor corner
and simulation temperature. The extraction prints a JSON report on standard
error with the selected corner, units, included terms and any solver notices.
Exit 2 means the inputs were refused or extraction failed. The output is
replaced only after extraction succeeds.

Resistance covers the metal routes and via cuts up to the centres of
the device landing pads. The wire C calculation uses the drawn active and
poly masks and includes wire coupling and capacitance to the field substrate.
The guarded transistor models still supply device capacitance. The 15%
comparison band applies to the capacitance added by an isolated 100 µm
minimum-width metal1 lead (project value). Dense routing can overestimate
or underestimate capacitance. Coupling between layers is included only
where wires overlap when viewed from above. See the
[wire model limits](../../docs/limits.md#parasitic-extraction) for measured
errors in dense and stacked routing, allowable widths and section limits.

## Compare the schematic and extracted waveforms

Run this block from the checkout root in the shell set up for the kit.
Set `layout`, `schematic`, `placements` and `cell` for your drawing. The
`XDUT` line lists the bench nodes in the subcircuit's pin order. For a
different pin list, map its input, output, supply and ground to the bench
nodes `in`, `out`, `vdd` and `vss`. Both netlists must have the same
subcircuit name and pin order.

```
(
  set -eu
  kit=$(cd "${PDK_ROOT:-$PWD/build}/${PDK:-pdk}" && pwd)
  layout=build/own-layout/inverter.gds
  schematic=build/own-layout/inverter.spice
  placements=build/own-layout/inverter-placements.json
  cell=MY_INV
  run=$(mktemp -d "$PWD/build/wire-sim.XXXXXX")
  cp "$schematic" "$run/schematic.spice"

  for corner in low typ high; do
    python tools/zpdk45_pex.py --layout "$layout" --cell "$cell" \
      --netlist "$run/schematic.spice" --placements "$placements" \
      --output "$run/$corner.spice" --rc-corner "$corner" \
      > "$run/$corner.lvs.log" 2> "$run/$corner.json"
  done

  for leg in schematic low typ high; do
    mkdir "$run/$leg"
    cat > "$run/$leg/bench.cir" <<SPICE
ZPDK45 inverter wire comparison
.lib "$kit/libs.tech/ngspice/zpdk45_mc.lib" tt
.lib "$kit/libs.tech/ngspice/zpdk45_passive.lib" typ
.include "../$leg.spice"
.temp 27
VS vss 0 0
VDD vdd vss 1
XDUT in out vdd vss $cell
VIN in vss PULSE(0 1 500p 20p 20p 980p 2000p)
CLOAD out vss 10f
.control
set noaskquit
set wr_singlescale
set wr_vecnames
set numdgt=17
tran 0.5p 8000p 0 0.5p
let input_v = v(in)
let output_v = v(out)
wrdata wave.dat input_v output_v
echo ZPDK45_TRANSIENT_COMPLETE
quit 0
.endc
.end
SPICE
    (cd "$run/$leg" && ngspice -n -b bench.cir > ngspice.log 2>&1)
  done
  printf '%s\n' "$run"
)
```

Each `wave.dat` gives time in seconds and the input and output in volts.
Check each log for errors and a completed transient before reading the table.
All four runs use the project bench values of 1 V, typical transistors,
27 °C, a 10 fF load, 20 ps input edges and a maximum time step of 0.5 ps.
The same bench includes the schematic or one of the three extracted
subcircuits. The wire corner changes the extracted R and C.

For each input transition, find the one opposite output crossing.
Interpolate the input and output crossing times at 0.5 V between the
sample points, then subtract input time from output time to get delay.
At the midpoint between each pair of adjacent input crossings, read
the settled output voltage, interpolating between time samples if needed.

The guide's original `inverter.gds` has short wires and shows less than
1 ps of delay change. For its 140 µm minimum-width metal1 output lead, the
registered check allows at most 10 mV of settled output change and requires
a delay increase of 1 to 100 ps on every rise and fall at each wire corner.

The settled output must reach at least 0.9 V at low input and at most
0.1 V at high input. These project bands test that the lead changes
switching delay while the inverter still switches once per input transition
and reaches its rails. Use the readings from your own layout and load to
assess your circuit.
