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

Outside reset, the idle controller samples the level of `start` on each
rising edge of `clk`. A high level while `ramp_en` is low starts a
conversion, raises `ramp_en` and clears `done` and `data`. The controller
ignores `start` while `ramp_en` is high. On the completion edge, `ramp_en`
falls and `done` rises. If `start` stays high, the next rising clock edge
starts another conversion and clears `done` and `data`.

With `cmp` held low, the outputs have these values after each listed
rising edge of `clk`.

| Start request | Clock edge | `ramp_en` | `done` | `data` |
| --- | --- | --- | --- | --- |
| One-edge pulse | Completion | 0 | 1 | 15 |
| One-edge pulse | Next rising edge | 0 | 1 | 15 |
| Held high | Completion | 0 | 1 | 15 |
| Held high | Next rising edge | 1 | 0 | 0 |

Sample `data` while `done` is high. With `start` held high, the result is
valid for one clock period after completion. To keep the result, use a
one-edge pulse or bring `start` low before the next rising edge after
completion. The controller holds `data` and `done` until the next accepted
start or reset.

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

Follow the [installation guide](../../../docs/guide/install.md) to build
the kit and set the tool and kit paths. Run these commands from the
checkout root.

```sh
python tools/zpdk45_flow.py --pdk "$PDK_ROOT/$PDK" --top ramp_ctrl \
  --verilog examples/digital/ramp_ctrl/ramp_ctrl.v \
  --sdc examples/digital/ramp_ctrl/ramp_ctrl.sdc \
  --hold-dont-touch reset_sample --hold-dont-touch cmp_sample --out build/ramp_ctrl
python tools/zpdk45_drc.py --layout build/ramp_ctrl/merged.gds \
  --report build/ramp_ctrl/drc.lyrdb
python tools/zpdk45_lvs.py --layout build/ramp_ctrl/merged.gds \
  --routed-netlist build/ramp_ctrl/routed.cdl --cell ramp_ctrl \
  --netgen-setup "$PDK_ROOT/$PDK/libs.tech/klayout/lvs/zpdk45_setup.tcl" \
  --report build/ramp_ctrl/lvs.rpt
```

From the checkout root, check that hold repair accepted both net names.
`reset_sample` carries the sampled reset between its two flip-flops, and
`cmp_sample` carries the sampled comparator signal between its two flip-flops.
This command succeeds only when both complete lines appear in the log.

```sh
grep -Fx 'HOLD_PROTECTED_NET reset_sample' build/ramp_ctrl/hold-repair.log &&
grep -Fx 'HOLD_PROTECTED_NET cmp_sample' build/ramp_ctrl/hold-repair.log
```

If `build/ramp_ctrl/hold-repair.log` says `Unknown hold repair net: cmp_sampl`,
the hold repair stage stopped because it could not find that name. The log
can still show `HOLD_PROTECTED_NET reset_sample` from before the failure.
Look in `build/ramp_ctrl/synth.json` under `modules.ramp_ctrl.netnames` for
the synthesized spelling. Correct the corresponding `--hold-dont-touch`
flag and rerun the flow with `--out` pointing to a fresh directory, keeping
the other routing arguments.

To run the example check, use a kit built at `build/pdk`.

```sh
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

The check also verifies the wiring of the sampling flip-flops in the
synthesized design. It exercises the same conversions in the RTL and mapped cell
netlist, including a short comparator pulse before start, reset during a
ramp and a new conversion after completion. It tests a bypassed comparator
synchronizer, a result that changes after completion, a stuck `done` and
a counter that wraps.

For outputs and other limits, see the
[digital flow documentation](../../../generators/digital/README.md).
