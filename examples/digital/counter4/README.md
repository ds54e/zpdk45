<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Four-bit counter

The example uses the published digital library. Timing results are predictive.

This synchronous binary counter has one clock and no reset. Its initial state
is unspecified. Neither structural LVS
nor static timing needs a known initial state. Simulation needs an initial
state supplied by a testbench to show counting.

The clock period is 2.0 ns, a project value in `counter4.sdc`. The transition
and external output load there are also project values. With the pinned tools
installed, run these commands from the kit root, using its Python interpreter
and setting `TOOLS_PREFIX` to the tool installation:

```sh
make pdk
python tools/zpdk45_flow.py --top counter4 \
  --verilog examples/digital/counter4/counter4.v \
  --sdc examples/digital/counter4/counter4.sdc --out build/counter4
python tools/zpdk45_drc.py --layout build/counter4/merged.gds \
  --report build/counter4/drc.lyrdb
python tools/zpdk45_lvs.py --layout build/counter4/merged.gds \
  --routed-netlist build/counter4/routed.cdl --cell counter4 \
  --report build/counter4/lvs.rpt
```

The flow output directory must be empty or absent. Use `--pdk` to select a
relocated `make pdk` installation; its default is `build/pdk` in the kit.
All flow outputs and temporary files stay under `--out`. DRC and LVS write
their reports and caches beside the requested report files.

The flow writes `timing-tt.log`, `timing-ss.log` and `timing-ff.log`. At each
Liberty corner, both worst slacks must be non-negative and both total negative
slacks must be zero. The typical corner also requires zero slew and capacitance
violations. All three corners use the same placement-based wire resistance
and capacitance. DRC must have no non-density markers, including well-tap
markers. Density warnings are reported separately because this flow has no
fill. Routed LVS must match.

To repeat the registered example check, including deliberate LVS and
timing faults, run:

```sh
ZPDK45_JOBS=6 python checks/digital/counter/check.py --out build/counter-check.json
```

The check runs the same user command in a fresh directory. It swaps two data
inputs, removes one register, removes the top-level layout labels and applies
an impossible clock, requiring each fault to be detected for its reason.

This example is predictive. Hold repair after the clock tree uses
fast-corner estimates. On the published route with the 75 µm signal
target, the worst register hold slack was 88.580 ps at typical and
67.400 ps at fast. The corresponding SPICE margins were 88.080 ps and
66.900 ps. See the
[routed hold comparison](../../../checks/digital/paths/README.md#hold-measurements).

The flow checks power-grid connectivity.
Setup optimization, routed-geometry extraction, explicit coupling between
neighbours, wire RC variation, fill, voltage drop, current capacity
and power analysis are outside its scope.
See [digital commands](../../../generators/digital/README.md) for outputs
and project choices.
