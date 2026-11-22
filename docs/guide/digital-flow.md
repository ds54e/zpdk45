<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Digital flow

The published library has 53 standard cells and seven-by-seven timing
tables. Timing results are predictive.

## Load the timing libraries

The kit installs a minimum and a maximum Liberty file at each of the typical,
slow and fast corners. In OpenSTA and OpenROAD, read the minimum file as the
early view for hold and removal and the maximum file as the late view for
setup and recovery. For example, after [building the kit](install.md#build-the-kit),
run this Tcl from the checkout root to load the typical pair.

```tcl
set libdir build/pdk/libs.ref/zpdk45_std/liberty
read_liberty -min [file join $libdir zpdk45_std__tt_1p00V_27C__min.lib]
read_liberty -max [file join $libdir zpdk45_std__tt_1p00V_27C__max.lib]
```

For the slow or fast corner, start a separate timing run and replace
`tt_1p00V_27C` in both filenames with `ss_0p90V_125C` or `ff_1p10V_m40C`.
The installed platform and flow scripts select the libraries for you. Timing
reports load the pair at each corner. Synthesis and the nominal OpenROAD
stages use the typical maximum library. Placement and electrical repair use
the slow maximum library. Hold repair uses the fast minimum library.
See the [Liberty limits](../limits.md#liberty-characterization) for what the
tables cover.

## Use the scan flip-flop

Instantiate `SDFF_X1` explicitly to use its scan input. On a rising edge it
captures `SI` when `SE` is high and `D` when `SE` is low. Yosys excludes this
cell from automatic synthesis mapping. The Liberty files omit the
`test_cell` group needed for tool-driven scan insertion.

## Simulate a synthesized netlist

After [building the kit](install.md#build-the-kit), run the counter flow
from the checkout root. It writes the synthesized netlist to
`build/counter-sim/synth.v`. The pinned Yosys loads that netlist and
the installed Verilog models, then writes a waveform for 20 clock cycles
to `build/counter-sim/count.vcd`.

<!-- guide: digital-simulation -->
```sh
python tools/zpdk45_flow.py --top counter4 \
  --verilog examples/digital/counter4/counter4.v \
  --sdc examples/digital/counter4/counter4.sdc --out build/counter-sim
yosys -p 'read_verilog build/pdk/libs.ref/zpdk45_std/verilog/zpdk45_std.v;
  read_verilog build/counter-sim/synth.v;
  prep -top counter4 -flatten;
  sim -clock clk -zinit -n 20 -vcd build/counter-sim/count.vcd'
```

The counter has no reset. The simulation uses `-zinit` to start it at
zero, so the first rising edge produces 1 and the count wraps after 15.
For a netlist that explicitly connects `VDD` and `VSS` on the cells, add
`-DUSE_POWER_PINS` to the first `read_verilog` command.
The [model limits](../limits.md#standard-cells-and-technology-lef)
describe what the simulation covers. Use Liberty for timing analysis.

## Read the routed timing results

The `zpdk45_flow.py` command above also places and routes the counter,
writing the layout to `build/counter-sim/merged.gds`. In the same directory,
`timing-tt.log`, `timing-ss.log` and `timing-ff.log` give the typical,
slow and fast timing reports. The record of the run, `flow.json`, lists the
stages and their inputs and outputs. The example check writes
`build/counter-check.json` with the peak slew and capacitance and their
violation counts at each corner. See the
[counter example commands](../../examples/digital/counter4/README.md).

After each run, review the placement logs and the antenna count in
`antennas.rpt`. Check setup and hold slack, slew and capacitance at each
corner, including slew and capacitance on clock nets. The flow can complete
successfully with post-routing timing or electrical violations. See the
[routed flow limits](../limits.md#rtl-to-routed-layout).
