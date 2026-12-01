<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Low-dropout regulator

This predictive core-MOS example targets a 0.750 V output using an external
source at `VREF`. Connect `VOUT` to `FB` for unity feedback. `FB` drives the
input on the diode-connected side of the amplifier's pMOS mirror. A rise at
`FB` raises the gate voltage of the pMOS pass transistor and reduces the
current it supplies.

The ordered interface is `VIN VSS VREF IBIAS VOUT FB`. The bench uses an
ideal 0.750 V source at `VREF`, an ideal 5 µA current source into `IBIAS`,
and a 5–50 µA load sinking current at `VOUT`. Connect the external 100 pF output
capacitor to `VOUT` through its 1 Ω series resistance. The sizes, stimulus
values and acceptance limits are project values. The complete bench inputs
and limits are in [spec.json](../../../checks/examples/ldo/spec.json).

Run these commands from the checkout root with kit 1.4 selected and
`TOOLS_PREFIX` exported.

```sh
make pdk
"$TOOLS_PREFIX/bin/python" checks/examples/ldo/views/check.py --out build/ldo-views.json
```

Find the installed circuit in `build/pdk/examples/analog/ldo`. The
schematics are in `schematic/{tt,ss,ff}/LDO.sch`. The `netlist/` directory
contains the guarded SPICE subcircuit and the independent circuit
description for LVS. The routed mask is `layout/ldo.gds`. The pass transistor
has a short connection to the output pad and faces the amplifier to shorten
its gate route. The two transistor groups each share a well tap. The supply
routes and output pad use multiple via cuts.

Generate the matching transistor and tap placements for parasitic extraction
from the checkout root.

```sh
"$TOOLS_PREFIX/bin/python" -m examples.analog.ldo.layout build/ldo-placements.json
```

The views check netlists the installed schematics with Xschem, then uses the
common ngspice bench at the three corner and temperature pairs specified for
this circuit. It also runs public DRC on the mask and LVS against the Xschem
netlist. See `build/ldo-views.json` for the measured results. Each run
saves the placement file and native logs under
`build/checks/examples/ldo/views/run-*/`. Schematic waveform tables are in the
`schematic-*` directories within each run.

Follow the [regulator guide](../../../docs/guide/ldo.md) to extract the same
mask and compare the schematic and layout waveforms with the common bench.
