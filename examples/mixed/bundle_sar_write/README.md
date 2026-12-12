<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# SRAM write coupling into a split capacitor DAC

Copy this entire directory to an empty working directory. Run the replay
with Python 3.12 or later, the installed kit and its pinned ngspice.

```sh
python3 -B replay.py --pdk /path/to/installed/pdk --ngspice /path/to/ngspice
```

The replay writes three single-line JSON results to standard output. The
nominal route passes, a metal6 write wire crossing the capacitor array fails,
and restoring its route passes. All three use a simulated 6T SRAM write
stimulus and all eight combinations of package, substrate and wire coupling.
Exit status 0 means the three verdicts matched, 1 means a verdict differed,
and 2 means an input, digest or simulator error.

The fixture contains the LVS-bound device cards, summed parallel capacitances
from the verified parasitic ledger, and the change in capacitance from the
injected route. The replay checks the fixture and model digests. It needs no
checkout and saves no waveforms.

To extract the coupon and test the layout faults from a source checkout, run
`python3 -B -m examples.mixed.bundle_sar_write.replay --out build/sar-write --matrix`
with the pinned tools. `--matrix` compares the response against all five fault
fixtures. `--fault NAME` runs a single-fault demonstration against nominal.
To check a SPICE netlist's behavioral boundaries, run
`python3 -B replay.py --check-netlist circuit.cir` from the bundle directory.
The check covers element letters and expressions, with `.model` validation outside its scope.

## Behavioral boundaries and bench idealizations

The bench component values, source settings, timing and bank size are project values.

- `bootstrap_drive` models the sample-gate boost with a behavioral voltage
  source and a 20 Ω gate resistor. `sar_control_logic` supplies preset codes
  and clock phases through independent voltage sources.
- The comparator input has an ideal 150 fF hold capacitor and a 100 GΩ leak
  resistor. The two floating DAC nodes use 10 GΩ bias resistors. Vref,
  supply, common-mode and input sources are ideal, with an 8 Ω package
  resistor and a 2 Ω Kelvin resistor.
- The write stimulus is replayed one way. The simulated 64-cell equivalent
  SRAM supply current is drawn from the converter Vref, 5% of the SRAM
  ground current is injected into the substrate, and the simulated storage-node
  voltage change drives the write wire.
- Drawn poly resistors represent the substrate and guard return. Removing the
  guard ring changes extracted fine-node capacitance by about 0.001 fF. The
  simulated guard-removal response is dominated by deleting the 500 nm poly
  shunt resistor.
- The bench uses a single typical corner with no noise or mismatch. The 10 µV
  detection floor applies to the noiseless simulation and is below the
  349 µV rms kT/C noise estimate for the 34 fF DAC node.

## What the extracted check covers

Nominal PASS means the simulated write response agrees with the comparison
baseline, the parasitic ledger is complete, the latch resolves both input
polarities at over 200 mV overdrive, and the excess carry step agrees with
the charge prediction. The nominal ramp decreases at all 31 carry boundaries.
The standalone replay compares the eight mask responses against the stored
fixture and checks that DC and self-capacitance agree across masks.
The layout check labels package, substrate and wire coupling as `P`, `S` and
`W`, and the shift with all three paths off as `quiet_000`.

For the nominal coupon, the full extracted network predicts a −1.764 mV
excess step every 32 codes. Direct coupling of 0.132 fF from the DAC top plate
to the fine bottom plates dominates. Those edges alone predict −2.001 mV,
and removing them leaves +0.051 mV. Keeping all edges incident on the fine
node alone gives −0.130 mV. Keeping only fine-node shunts and control-line
edges gives +1.033 mV. The balanced coupling to complementary control lines
contributes shunt capacitance in the nominal charge solve.

The simulated excess step is −1.617 mV, about 8.4% from the full network
prediction. The prediction omits comparator-gate and reset-switch junction
capacitance on the two floating nodes. The project requires the simulated and
predicted steps to have the same sign and an absolute difference no greater
than 20% of the absolute prediction. A zero prediction requires a zero
simulated step. Disagreement yields `INCONCLUSIVE`.
