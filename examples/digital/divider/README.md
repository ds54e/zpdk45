<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Four-bit programmable divider

The example uses the published digital library. Timing results are predictive.

The divider counts input clock edges from zero through `n` and toggles the
registered `clk_out` at each match. Hold `n` constant between resets to
divide the input frequency by twice `n + 1`. The shipped `DFFR_X1` cells
implement the example's reset.

The divider's active-low reset `rst_n` asserts asynchronously. Static timing
checks recovery and removal on reset release against `clk`. The reset source is
ideal, with a project input delay of 0.0 ns against `clk` and no input
transition, driving cell, synchroniser or reset tree. Removal slack applies
only to this ideal source. The flow treats `clk_out` as a data output and
defines no generated clock for it. Timing analysis excludes logic clocked
by `clk_out`.

The SDC sets a 2.0 ns clock with 0.04 ns transition, 0.0 ns input delays
on each bit of `n` and on `rst_n`, and a 0.0 ns output delay and 0.004 pF
load on `clk_out`. These are project values. The input and output delays
are relative to `clk`. With the pinned tools installed, set
`TOOLS_PREFIX` to the tool installation and run the following commands
from the kit root with its Python.

```sh
make pdk
python tools/zpdk45_flow.py --top divider \
  --verilog examples/digital/divider/divider.v \
  --sdc examples/digital/divider/divider.sdc --out build/divider
python tools/zpdk45_drc.py --layout build/divider/merged.gds \
  --report build/divider/drc.lyrdb
python tools/zpdk45_lvs.py --layout build/divider/merged.gds \
  --routed-netlist build/divider/routed.cdl --cell divider \
  --report build/divider/lvs.rpt
```

The flow output directory must be empty or absent. OpenROAD checks hold
after the clock tree and repairs violations with kit buffers, then
legalizes placement before routing. Inspect `hold-repair.log` for the
buffer count. DRC must report zero non-density markers and routed LVS
must match.

Hold repair uses fast-corner estimates before routing. The registered check
requires both setup and hold slack to be non-negative with zero total negative
slack at all three Liberty corners, using the same placement-based wire
resistance and capacitance.
The typical corner also requires zero slew and capacitance violations.
The flow writes `timing-tt.log`, `timing-ss.log` and `timing-ff.log`.

The worst hold path on the route with the 75 µm signal target started at
a modulus input. With the side inputs held, the typical STA slack and
SPICE margin were 43.452 ps and 45.952 ps. At fast, the figures were
32.268 ps and 33.768 ps. In the separate modulus-change sweep, the
smallest sampled margins were 32.024 ps at typical and 24.183 ps at fast. See the
[routed hold comparison](../../../checks/digital/paths/README.md#hold-measurements).

The registered check repeats the user commands in a fresh directory. It
checks recovery and removal at every reset pin. Its controls remove the
reset input delay and rerun the flow with hold repair disabled.

```sh
ZPDK45_JOBS=2 python checks/digital/divider/check.py --out build/divider-check.json
```

See the [digital flow documentation](../../../generators/digital/README.md)
for the predictive timing assumptions and the output files.
