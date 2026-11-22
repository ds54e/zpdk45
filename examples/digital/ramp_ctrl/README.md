<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Four-bit ramp controller

This digital example counts the clock cycles of a single-slope conversion.
An external circuit starts a ramp when `ramp_en` rises and drives `cmp` high
when the ramp passes the input voltage. The layout uses the published digital
library and its timing results are predictive.

## Start, count and read a conversion

Pulse `start` for one rising edge of `clk` while `ramp_en` is low. The
controller raises `ramp_en` and clears `done` and `data` on that edge. It
ignores requests while `ramp_en` is high. When the conversion ends,
`ramp_en` falls and `done` rises. The controller holds `data` and `done`
until the next accepted start or reset.

The controller samples `cmp` through two flip-flops. Count the start edge as
edge 0. If the second flip-flop goes high at edge 5, the controller reads
it at edge 6 and returns 5. A comparator level already high at the second
flip-flop when the start is accepted gives code 0 and a one-cycle
`ramp_en` pulse. Allow both stages to sample a pre-existing high level
before asserting `start` to guarantee code 0. If the synchronized signal
has yet to go high by edge 15, the controller finishes with code 15, meaning
at or above range.

With two sampling stages, a rise on `cmp` just after clock edge `k` reads
`k + 2` up to code 15, so codes 0 and 1 require `cmp` high at or before
the start and edges 13 or later read 15.

`rst_n` is active low and assertion and release each go through two
flip-flops. Hold it low across at least three rising edges. Reset cancels
any conversion and clears the outputs on the edge after the second
flip-flop goes low. Keep `clk` running during reset and allow two rising
edges after releasing the pin before requesting a conversion.

A comparator transition near a rising clock edge can be captured at that
edge or the next, shifting the result by one code away from the range ends.
The check expects 5 for a transition in the low phase before edge 4 and 6
for one in the high phase after edge 4. At edge 4 it accepts either code
with the corresponding completion cycle. The two clock phases exercise
both capture times in logic simulation. A physical synchronizer's
metastability needs separate analysis.

## Constraints and commands

The SDC uses a 2.0 ns period, 0.04 ns clock transition, 0.0 ns delay on
`start` and the outputs, and 0.004 pF on each output, all project values.
Timing excludes the paths from `rst_n` and `cmp` to their first sampling
flip-flops. The paths between the sampling stages and into the rest of the
design are timed. The command protects the wires between the sampling
stages from hold repair.

Select the pinned tools with `TOOLS_PREFIX` and run from the kit root
using the pinned Python interpreter.

```sh
make pdk
python tools/zpdk45_flow.py --top ramp_ctrl \
  --verilog examples/digital/ramp_ctrl/ramp_ctrl.v \
  --sdc examples/digital/ramp_ctrl/ramp_ctrl.sdc \
  --hold-dont-touch reset_sample --hold-dont-touch cmp_sample --out build/ramp_ctrl
python tools/zpdk45_drc.py --layout build/ramp_ctrl/merged.gds \
  --report build/ramp_ctrl/drc.lyrdb
python tools/zpdk45_lvs.py --layout build/ramp_ctrl/merged.gds \
  --routed-netlist build/ramp_ctrl/routed.cdl --cell ramp_ctrl \
  --report build/ramp_ctrl/lvs.rpt
ZPDK45_JOBS=6 python checks/digital/ramp/check.py --out build/ramp-check.json
```

The flow output directory must be empty or absent. The registered check
runs the flow in a fresh directory. It requires no routing or antenna
violations, no DRC markers other than density warnings, and a routed LVS
match. It requires non-negative setup and hold slack and zero total negative
slack at all three corners with the minimum and maximum Liberty libraries.
It uses nominal placement-based wire resistance and capacitance for all
three corners. The typical corner requires zero slew and capacitance
violations. The check records the peak values and violation counts at each
corner.

The check exercises the same conversions in the RTL and mapped cell
netlist, including a short comparator pulse before start, reset during a
ramp and a new conversion after completion. It tests a bypassed comparator
synchronizer, a result that changes after completion, a stuck `done` and
a counter that wraps.

For outputs and other limits, see the
[digital flow documentation](../../../generators/digital/README.md).
