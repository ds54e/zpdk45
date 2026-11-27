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

On each rising edge, the four-bit counter compares the count it had just
before that edge with the current `n`. Suppose the count is 5 when you lower
`n` from 12 to 2 while the divider is running. The counter counts through 15,
wraps to 0, then matches at 2. Including the first rising edge that samples
the new setting, the first toggle takes 14 rising edges. Later toggles take
3 rising edges as long as `n` stays at 2.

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
are relative to `clk`. Follow the
[installation guide](../../../docs/guide/install.md) to build the kit and
set the tool and kit paths. Run these commands from the checkout root.

```sh
python tools/zpdk45_flow.py --pdk "$PDK_ROOT/$PDK" --top divider \
  --verilog examples/digital/divider/divider.v \
  --sdc examples/digital/divider/divider.sdc --out build/divider
python tools/zpdk45_drc.py --layout build/divider/merged.gds \
  --report build/divider/drc.lyrdb
python tools/zpdk45_lvs.py --layout build/divider/merged.gds \
  --routed-netlist build/divider/routed.cdl --cell divider \
  --netgen-setup "$PDK_ROOT/$PDK/libs.tech/klayout/lvs/zpdk45_setup.tcl" \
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

The example check uses a kit built at `build/pdk` and runs in a fresh
directory. It checks recovery and removal at every reset pin. Its controls
remove the reset input delay and rerun the flow with hold repair disabled.

```sh
ZPDK45_JOBS=2 python checks/digital/divider/check.py --out build/divider-check.json
```

See the [digital flow documentation](../../../generators/digital/README.md)
for the predictive timing assumptions and the output files.

## Simulate the divider

Run this block from the checkout root with Yosys on your path. It simulates
the shipped Verilog directly, so you can run it before routing. The testbench
starts with reset asserted and sets `n` to 2. It asserts reset again when it
changes `n` to 5, then releases reset with the new setting held steady.

```sh
mkdir -p build/divider-waveform &&
cat > build/divider-waveform/bench.v <<'VERILOG' &&
module bench(input clk, output clk_out);
  reg [5:0] cycle = 0;
  always @(negedge clk) cycle <= cycle + 1'b1;
  wire rst_n = cycle > 0 && cycle != 19;
  wire [3:0] n = cycle < 19 ? 4'd2 : 4'd5;
  divider dut(.clk(clk), .rst_n(rst_n), .n(n), .clk_out(clk_out));
endmodule
VERILOG
yosys -p 'read_verilog examples/digital/divider/divider.v build/divider-waveform/bench.v;
  prep -top bench -flatten;
  sim -clock clk -n 40 -vcd build/divider-waveform/divider.vcd'
```

Open `build/divider-waveform/divider.vcd` in a waveform viewer and inspect
`clk` and `clk_out` in the top-level `bench` scope. Reset is active at the
first and twentieth rising input edges. After each reset, count rising
edges of `clk` from just after one `clk_out` transition through the next.
At `n=2`, `clk_out` toggles every three rising input edges, so a full period
takes six. At `n=5`, it toggles every six rising input edges, so a full period
takes twelve.
