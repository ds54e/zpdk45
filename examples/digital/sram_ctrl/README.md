<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# SRAM controller before layout

This predictive example has one clock and one single-port SRAM. Set the
pinned tool prefix as described in the [installation guide](../../../docs/guide/install.md).
From the checkout root, install a fresh kit and run the example.

```sh
make pdk
python -m checks.digital.sram_ctrl.functional --pdk build/pdk --out build/ctrl-functional
```

The generated `top.v` instantiates the SRAM as `sram` and binds its pins in
contract order. Use it with `controller.v` for RTL, and use the installed SRAM
black box for synthesis. Connect the `VDD` and `VSS` ports to the core supplies.
The installed functional model starts with unknown storage and output.

Drive `request`, `write_enable`, `address` and `write_data` before a rising
edge. The SRAM samples the registered command on the next rising edge.
On a read, `readback` captures the word one edge after the macro samples the
address. A low `request` queues an idle command even when `write_enable`
is high. A high `reset` combinationally deselects the SRAM through `CS`.
Sampling reset at a rising edge clears the registers and discards pending
work while preserving SRAM contents.

`stimulus.json` lists the inputs at each edge. The RTL and mapped replay
each write `observations.json` with sampled macro inputs, the SRAM output,
the word before and after each capture edge, and operation counts. The
idle and active VCDs each cover 13 clock cycles (26 ns) after initialization.
The idle window has 13 deselected edges. The active window has five writes,
six reads and two deselected edges, including the edge that captures the
last word. Each VCD starts at tick zero and ends at the exact window
duration. The observations give the original trace boundaries, the
`1ps` timescale, the `bench/dut` scope and transitions per bit within that
scope. Counts separate binary transitions from transitions involving X or Z.

`result.json` records the mapped instance, controller flip-flops, negative
controls and OpenSTA setup and hold paths at the typical, slow and fast
corners. OpenSTA uses the installed early and late libraries and an ideal
clock.

## Replay a routed netlist

Keep the `sram_ctrl` module name and the same core ports. Put the steps from
the core to the SRAM instance
in a JSON map, one list element per instance name. For example,
`{"macro": ["memory_block", "macro_instance"]}` names the instance
`macro_instance` inside `memory_block`. Use `{"macro": ["bank/renamed"]}`
for a single Verilog escaped instance named `\bank/renamed`. In the activity
report, a slash inside a name appears as `%2F`, and a percent sign appears
as `%25`. Replay the routed netlist with the same stimulus and the installed
functional models.

```sh
python -m checks.digital.sram_ctrl.functional --pdk build/pdk \
  --netlist build/routed.v --instance-map build/macro-instances.json \
  --out build/ctrl-routed
```

Use `--power-pins` if the routed standard-cell instances have explicit supply
ports. This replay uses zero-delay models. The routed activity files and
pin histories go in the `routed/` subdirectory of the output directory.

## Clock and load constraints

`sram_ctrl.sdc` uses project values of 2 ns per cycle with equal phases,
a 40 ps clock source slew, zero external input and output delays, and
4 fF on the registered outputs.

Qualify `CLKBUF_X4` with one SRAM `CLK` sink at the same 2 ns period. The
project load includes a 4 fF external wire allocation at high RC in addition
to the SRAM `CLK` pin capacitance from the characterized Liberty view.
Measure the actual clock net load after routing. The pre-layout replay and timing
baseline cover controller function and constrained paths. Qualification of
the driver into the 4×2 SRAM load is a separate check.

## Route the 8×2 prototype

Use the qualified `CLKBUF_X4` handoff from the clock driver check. Supply its
physical views, Liberty files and `qualification.json` in `build/clock-driver`,
or select their directory with `--clock-driver`.

```sh
python -m checks.digital.sram_ctrl.physical --pdk build/pdk --out build/ctrl-physical
```

The check adds the fixed 8×2 SRAM and driver to a copy of the installed kit.
It uses the 2 ns constraint above for placement and clock tree synthesis.
The SRAM Liberty shell provides pin declarations and the measured clock
capacitance. Electrical timing requires complete SRAM characterization and
separate controller timing checks.

The output includes the routed database, DEF, Verilog, CDL, and merged GDS.
The pin map tracks each memory bit from synthesis to its routed net and
physical access. The check replays the scoreboard on routed logic, compares
the extracted transistors against the intended circuit, and writes the DRC
and fault reports alongside the good design.
