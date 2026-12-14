<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Compare the regulator schematic and layout

The low-dropout regulator in kit 1.4 is a predictive core-MOS example.
It uses an external voltage reference, bias current source and output
capacitor. Unity feedback connects `VOUT` to `FB` outside the circuit.
The output capacitor stays connected through its series resistor during
DC, feedback-loop and load-step measurements.

## Open the schematic and run the comparison

From the checkout root with kit 1.4 or later selected, set `TOOLS_PREFIX`
to the pinned tool environment and build the kit.

```sh
make pdk
xschem_home=$(mktemp -d "$PWD/build/ldo-xschem.XXXXXXXX")
sch="$PWD/build/pdk/examples/analog/ldo/schematic"
HOME="$xschem_home" TMPDIR="$xschem_home" \
  PDK_ROOT="$PWD/build" PDK=pdk \
  "$TOOLS_PREFIX/bin/xschem" --rcfile "$sch/xschemrc" "$sch/tt/LDO.sch"
```

The pass transistor supplies current from `VIN` to `VOUT`. The amplifier
compares `FB` with `VREF` and drives the pass transistor's gate.
The ordered circuit pins are `VIN VSS VREF IBIAS VOUT FB`.

Run the comparison from the checkout root.

```sh
"$TOOLS_PREFIX/bin/python" checks/examples/ldo/post_layout/check.py --out build/ldo-post.json
```

The command netlists the installed schematics with Xschem and checks the
installed `layout/ldo.gds` with DRC and LVS. It runs the public extractor
on the same mask for the low, typical and high wire selections. The
`low.spice`, `typ.spice` and `high.spice` files contain the seven
transistors plus the wire resistances and capacitances. The model libraries
provide the transistor junction capacitance. The simulation bench adds one
external 100 pF capacitor with 1 Ω in series to either view.

## Find the extracted waveform

Open `build/ldo-post.json`. The `measurements.directory` field names the
run directory. Under `measurements.extracted`, choose `tt/27/typ` for
typical transistors at 27 °C and typical wire resistance and capacitance.
The `batches.transient` field gives a path inside the run directory.
Open `wave.dat` in that folder. Plot `vout_v` against `time` in seconds
and compare it with `load_a`, the applied load current in amperes.
For the schematic waveform, use the same field under
`measurements.schematic` → `tt/27`. The saved `circuit.cir` and
`ngspice.log` show what the simulator ran. The DC and feedback-loop
folders contain the other sweep results.

The load changes from 5 to 50 µA at 5 µs and returns to 5 µA at 15 µs.
Each ramp lasts 100 ns. Check the largest excursion from 0.750 V and how
long the output takes to return to the allowed band after each ramp.
The full comparison checks all three wire selections at typical 27 °C,
slow 125 °C and fast −40 °C. The wire values use the kit's 27 °C reference
at each transistor temperature. Both circuit views must meet the
[regulator limits](../limits.md#low-dropout-regulator).

## Compare the measured results

At typical 27 °C with typical wires, the measured load-step excursion was
7.052 mV in the schematic and 7.051 mV in the extracted circuit. Both traces
stayed within the ±15 mV recovery band. At 50 µA the phase margin was
61.08° in the schematic and 56.24° after extraction.

Across all nine comparisons the lowest extracted phase margin was 54.04°
at fast −40 °C with high wire resistance and capacitance, at 50 µA. That
case also had the largest phase margin change, 5.14°. The largest shift
in DC output was 5.38 µV at slow 125 °C with the high wire selection.

Run `make check` in the pinned tool environment to publish the [complete
check results](../status.md) together with the [input
identities](../status.inputs.toml).
