<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Matched standard- and high-threshold inverters

Both predictive layouts use the pin order VDD, VSS, IN, OUT. The nMOS is
1 µm wide and the pMOS is 2 µm wide. Both devices have a drawn length of
50 nm, one finger and multiplier one. Each source and its external body tap
connect to the corresponding supply rail. The layouts use identical geometry
on every layer except the threshold-marker layers.

Run these commands from the source tree with the pinned tools selected.

```sh
make pdk
python examples/analog/hvt_inverter/layout.py --out build/inverter-layouts
python checks/examples/hvt_inverter/check.py --out build/hvt-inverter.json
```

The check builds both layouts and runs the public DRC and LVS commands. It
uses hand-written CDL for LVS and checks the extracted device classes, pin
connections and dimensions. It installs the Xschem mixed-TT selector and
guarded transistor libraries in an isolated work directory and uses them
to simulate the extracted circuits.

The supply is 1.0 V at 27 °C. Leakage is the current delivered by the VDD
source at a separate DC operating point for each input rail. A 5 fF output
load is used in every run. Propagation delays run from the input midpoint
to the opposite output midpoint on 20 ps input ramps. Output low must be
at most 0.1 V and output high must be at least 0.9 V. The transient repeat
halves the 5 ps maximum time step to 2.5 ps. Each DC repeat sweeps the input
from the opposite rail to the exact measurement rail and reads the supply
current at the final point. The sweep uses 0.125 V steps because eight equal
steps reach the opposite rail exactly and give a positive margin for both
leakage states in the inverter comparison and the same-model control. Both DC
analyses use the same ngspice tolerances.

| ngspice option | Both DC analyses |
| --- | ---: |
| `reltol` | 1e-3 |
| `abstol` | 1e-12 A |
| `vntol` | 1e-6 V |
| `pivrel` | 1e-3 |
| `pivtol` | 1e-13 |

The JSON result gives each original and repeat reading, the HVT/SVT ratio
and the repeat margin in amperes or seconds. The margin is twice the larger
absolute repeat difference across the two inverters. Each leakage margin
must be positive. Each leakage decrease and delay increase must exceed
its own margin. The check also swaps the complete nMOS marker and
requires a clean DRC result and a device-class
LVS mismatch. A separate simulation drives both inverter labels with the
standard-threshold wrappers and must fail each of the four comparisons.

At the typical corner, both leakage decreases and both delay increases
exceed their repeat margins. Both inverters meet the output voltage limits.

| Quantity | Units | SVT | HVT | HVT/SVT | Repeat margin |
| --- | --- | ---: | ---: | ---: | ---: |
| Leakage at IN = 0 | A | 1.5055529664544792e-8 | 2.6241408655411358e-9 | 0.174297 | 6.591359e-13 |
| Leakage at IN = 1 | A | 3.910607919504475e-8 | 5.060067213229974e-9 | 0.129393 | 3.386602e-14 |
| tPHL | s | 9.362324e-12 | 1.104548e-11 | 1.179780 | 1.697123e-13 |
| tPLH | s | 9.190079e-12 | 1.127406e-11 | 1.226764 | 2.276554e-13 |

With standard-threshold wrappers on both labels, the measurements fall
within their repeat margins for all four quantities. At IN = 1, the original
currents of 3.910607919504475e-8 A and 3.910607919504469e-8 A differ by
5.955700e-23 A, below the repeat margin of 1.693727e-17 A.

| Quantity | Units | Improvement | Repeat margin | Comparison |
| --- | --- | ---: | ---: | --- |
| Leakage at IN = 0 | A | 0 | 6.591359e-13 | Rejected |
| Leakage at IN = 1 | A | 5.955700e-23 | 1.693727e-17 | Rejected |
| tPHL | s | 0 | 1.972483e-14 | Rejected |
| tPLH | s | 0 | 1.663072e-13 | Rejected |
