<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Route and check your own digital design

Use the [installed tools and kit](install.md#build-the-kit) and run the
commands from the checkout root. The design below is an eight-bit shift
register. On a rising edge of `clk` with `enable` high, it shifts in one
bit at `data_in`. With `enable` low, it holds its state. The first eight
enabled edges fill the register with known bits.

## Write RTL

Use synthesizable Verilog and give `--top` the name of the top module.
Pass every source file after `--verilog`. Yosys flattens the design and maps
the logic using the typical maximum Liberty library. The
[counter](../../examples/digital/counter4/README.md) uses a rising-edge
register and an adder. The [divider](../../examples/digital/divider/README.md)
adds comparisons, conditional updates and an active-low asynchronous clear.
The [fractional-N controller](../../examples/digital/fracn/README.md) also
uses combinational `case` statements, concatenations, slices, signed
arithmetic and clocked input synchronizers. The converter's
[ramp controller](../../examples/digital/ramp_ctrl/README.md) counts clock
cycles and samples the comparator through two flip-flops.

Keep the design in one clock domain with multiple register clock pins after
synthesis.
Use synchronous logic and clock enables, and use individual bits for
standard-cell pins. The flow connects cell power and ground and adds the
`VDD` and `VSS` supply ports.

Multi-bit top-level buses can use descending ranges such as `[7:0]` or
ascending ranges such as `[0:7]`. Ranges can start at a nonzero index, as in
`[8:15]`. The layout merge checks each named bit against the synthesized
circuit. The shift register below uses `[0:7]` and passes routed layout
versus schematic (LVS).

The [cell catalog](reference/standard-cells.md) lists the cells available for
combinational mapping and the flip-flops chosen by Yosys. Taps and fillers
have no logic function. The flow inserts taps. For a net that must stay
high or low after synthesis, instantiate `TIEHI` or `TIELO` and connect its
`Y` pin. RTL literals used in arithmetic, comparisons and resets are fine
when synthesis absorbs them into gates. The flow has no pass that replaces
remaining literal connections with tie cells.

Instantiate `SDFF_X1` explicitly with scalar connections on `D`, `SI`,
`SE`, `CLK` and `Q`. On the rising edge it captures `SI` when `SE` is high
and `D` when `SE` is low. Automatic mapping excludes it. Scan insertion
requires a Liberty `test_cell` group, which the kit libraries omit. Since
the mapper never tries the scan cell, its exclusion has no refusal message.

| Input to fix | Message to look for |
| --- | --- |
| A top name that starts with a digit or contains characters other than ASCII letters, digits and underscores | `Top must be a simple Verilog identifier` |
| Syntax outside the plain Verilog reader, such as SystemVerilog `always_ff` | Yosys prints a `syntax error` in `synthesis.log`. |
| A missing RTL module or an instance of a cell the library does not contain | Yosys reports that the module `is not part of the design.` See the example below. |
| A latch left by an incomplete combinational assignment | Automatic synthesis leaves the latch unmapped. In `floorplan.log`, OpenROAD reports `ORD-2013` with `LEF master $_DLATCH_P_ not found.` for a latch with an active-high enable. |
| An empty connection on a one-bit cell pin | With an empty `D` connection on `DFF_X1`, the layout merge reports `Non-scalar cell pin` in `merge.log`. |
| Several bits on a one-bit cell pin | The flow stops after synthesis with `Cell port width mismatch` and exit code 2. The Yosys warning `Resizing cell port` in `synthesis.log` names the instance and pin. Connect only the intended bit. |
| A literal bit left on a port or cell pin in the synthesized netlist | The layout merge reports `Unmapped constant in synthesis`. Routing can stop earlier, for example with `DRT-0305` and `Net zero_ of signal type GROUND is not routable by TritonRoute.` |
| A clock driving only one register pin | `clock-tree.log` reports `CTS-0041` and `has 1 sinks. Skipping...`. With no clock tree, the merge reports `Unexpected physical cells or missing taps`. |
| A register clock pin left unbuffered while another clock tree is built | `Unbuffered clock endpoint` in `merge.log`. |
| A clock net wired to a data pin | Wiring the same clock to `CLK` and `D` of `DFF_X1` can give `Hold repair inserted no buffers below the hold margin` in `hold-repair.log`. In this example, excluding `D` from timing let routing finish. The clock tree had moved `D` to a buffered net and the merge reported `Synthesized connectivity changed`. Other wirings can fail earlier; with an inverter on the clock, OpenROAD stopped during clock-tree synthesis. |
| Two top-level outputs wired to the same bit | `Synthesized connectivity changed` in `merge.log`. |
| One top-level output aliases a named register | With `assign carry = carry_q;`, the output `carry` aliases the internal register `carry_q`. In this example the layout merge reports `Synthesized connectivity changed` in `merge.log`. |

<!-- guide: shift-register-rtl -->
```sh
mkdir -p build/shift-register
cat > build/shift-register/shift_register.v <<'VERILOG'
module shift_register(
  input wire clk,
  input wire enable,
  input wire data_in,
  output reg [0:7] q
);
  always @(posedge clk)
    if (enable)
      q <= {q[1:7], data_in};
endmodule
VERILOG
```

## Set the timing constraints

Use `create_clock` on the input clock port. Set its period from the intended
clock rate and use `set_clock_transition` for the incoming clock slew.
`set_input_delay` describes when external data arrives relative to the clock.
`set_output_delay` describes the time the receiving circuit needs outside
the design. Use separate `-min` and `-max` delays when the early and late
budgets differ. Set the external capacitance with `set_load`. The units here
are ns and pF.

The example SDC values are project values. The counter, divider and
fractional-N controller share timing settings. All three examples use a
0.04 ns clock transition, 0.004 pF on each output and 0.0 ns output delay.
These settings give a common output load and leave the full clock period for
setup inside the design. The counter uses a 2.0 ns period and has no data
inputs. The divider also uses 2.0 ns, with 0.0 ns input delay on its modulus
bits and reset. That models an ideal reset source and lets the timing
reports check recovery and removal on release. The divider times
`clk_out` as data. The fractional-N controller uses 4.0 ns. It excludes
paths from asynchronous pins to the first synchronizer stages with
`set_false_path` because those pins have no fixed timing relative to
`clk`. The paths between stages and the rest of the synchronous logic
remain timed.

The ramp controller uses the same clock transition, output load and output
delay. It uses a 2.0 ns period and a 0.0 ns input delay on `start`. Its SDC
excludes paths from the asynchronous `cmp` and `rst_n` inputs.

The shift register uses a 2.0 ns clock and the same project transition
and load. Its example interface supplies inputs between 0.10 ns and
0.20 ns after the clock edge and reserves zero time for the external
receiver. Use the delays and loads of your own surrounding circuit when
you replace this example.

The minimum input delay matters for hold. The clock reaches the registers
a little after the clock edge at the port, so an input that changes at
0 ns needs hold buffers. The flow adds them after its slew and
capacitance repair and does not repair again, so a hold buffer on an
input with many loads can exceed the slew limit at the slow corner: with
0 ns input delays this design had one such violation, 166 ps against
160 ps, on the buffer that drives the eight `enable` loads. The 0.10 ns
minimum delay keeps this example free of hold buffers. If your inputs
can change at the clock edge, read slew at every corner after the run
(see the [routed flow limits](../limits.md#rtl-to-routed-layout)).

<!-- guide: shift-register-sdc -->
```sh
cat > build/shift-register/shift_register.sdc <<'SDC'
create_clock -name clk -period 2.0 [get_ports clk]
set_clock_transition 0.04 [get_clocks clk]
set_input_delay 0.10 -min -clock clk [get_ports {enable data_in}]
set_input_delay 0.20 -max -clock clk [get_ports {enable data_in}]
set_output_delay 0.0 -clock clk [all_outputs]
set_load 0.004 [all_outputs]
SDC
```

## Synthesize, place and route

Use an empty or absent output directory and keep the RTL and SDC outside it.
The flow refuses a populated directory with `Output directory must be empty`
and nested inputs with `Inputs must be outside the output directory`.
The `--pdk` option selects the kit directory from your installation settings.

<!-- guide: shift-register-route -->
```sh
python tools/zpdk45_flow.py --pdk "$PDK_ROOT/$PDK" --top shift_register \
  --verilog build/shift-register/shift_register.v \
  --sdc build/shift-register/shift_register.sdc \
  --out build/shift-register/route
```

## Read the results

The files below are in `build/shift-register/route`.
Open `merged.gds` in KLayout to see the cells, wiring and port labels.
`synth.v` is the mapped logic. `routed.v` and `routed.def` show the
netlist and physical design after the flow adds clock buffers, repair
buffers and taps. Use `routed.cdl` for the layout comparison below.
Read `placement.log`, `clock-tree.log`, `post-clock-repair.log` and
`hold-check.log` for the placement and legalization results. The sign of a
legal placement depends on the floorplan. On a scaled floorplan (the flow
writes `scaled-floorplan.tsv`; this design with the 4.5 cells), look for
`Total Placement Failures: 0` in `placement.log`. When a design fits the
fixed floorplan (as with the narrower 5.0 cells), the flow places the cells
into tapped rows and verifies legality with `check_placement -verbose`;
`placement.log` then has no failure count and reports no placement error.
The last stage of routing reports the number of routing violations in
`detailed-route.log` and writes `antennas.rpt`. A successful route shows
`ROUTED_ANTENNA_VIOLATIONS 0` in the log. The antenna report can be empty
when there are no markers.

Each report loads the minimum Liberty file for early timing and the maximum
Liberty file for late timing. To load the selected kit's libraries directly
in OpenSTA or OpenROAD, use the
[counter example](../../examples/digital/counter4/README.md#load-the-timing-libraries).

| Report | Corner | Early and late Liberty files |
| --- | --- | --- |
| `timing-tt.log` | Typical | `zpdk45_std__tt_1p00V_27C__min.lib` and `zpdk45_std__tt_1p00V_27C__max.lib` |
| `timing-ss.log` | Slow | `zpdk45_std__ss_0p90V_125C__min.lib` and `zpdk45_std__ss_0p90V_125C__max.lib` |
| `timing-ff.log` | Fast | `zpdk45_std__ff_1p10V_m40C__min.lib` and `zpdk45_std__ff_1p10V_m40C__max.lib` |

The table names the 4.5 files. The 5.0 kit reads one file at each corner for
both: `zpdk45_v50_tt_1p00V_27C.lib`, `zpdk45_v50_ss_0p90V_125C.lib` and
`zpdk45_v50_ff_1p10V_m40C.lib`.

In each report, read the setup and hold worst slack and total negative slack
under `SUMMARY max` and `SUMMARY min`. Look for non-negative worst slack
and zero total negative slack. The `LIMIT_SLEW_BEGIN` and
`LIMIT_CAPACITANCE_BEGIN` sections give the limits, measured values and
slack by pin. Slew is in ns and capacitance is in pF. Look for `(VIOLATED)`
and inspect the largest slew and capacitance at each corner, including
clock pins. The same `nominal.spef`
supplies placement-based wire resistance and capacitance to all three
corners. The flow can exit successfully with timing or electrical
violations. See the [routed flow limits](../limits.md#rtl-to-routed-layout)
and [Liberty limits](../limits.md#liberty-characterization).

## Run layout checks

Run the kit design rule check (DRC) on the merged GDS. Open `drc.lyrdb` in
KLayout to locate markers. Look for zero violations. The flow leaves metal
fill out, so density markers may appear as warnings.

<!-- guide: shift-register-drc -->
```sh
python tools/zpdk45_drc.py --layout build/shift-register/route/merged.gds \
  --report build/shift-register/route/drc.lyrdb
```

Run routed layout versus schematic (LVS) with the same GDS and the flow's
CDL. Use the design's top module as `--cell`. Look for `LVS: match` and
read `lvs.rpt` for details. This compares the drawn MOS devices and
their connections with the routed reference. See the
[routed LVS limits](../limits.md#routed-lvs).

<!-- guide: shift-register-lvs -->
```sh
python tools/zpdk45_lvs.py --layout build/shift-register/route/merged.gds \
  --routed-netlist build/shift-register/route/routed.cdl \
  --netgen-setup "$PDK_ROOT/$PDK/libs.tech/klayout/lvs/zpdk45_setup.tcl" \
  --cell shift_register --report build/shift-register/route/lvs.rpt
```

## When the flow stops

The command returns exit status 2 on an input error or failed stage.
For a failed stage, read the last entry in `flow.json` and open the log
with that stage's name. Start with `tool-identity.log` for tool selection,
`synthesis.log` for RTL and mapping, and `floorplan.log` for netlist
linking or SDC input. The physical stages then cover placement, clock-tree
building, electrical and hold repair, the power grid, and global and
detailed routing. For a routing failure, inspect `detailed-route.log`,
`route.drc` and `antennas.rpt` where present. After routing, the flow
estimates wire parasitics, reports timing, then merges the layout and
checks connectivity. Read `parasitics.log`, the corner logs or `merge.log`
for those failures. Keep the failed directory for its logs and choose a
fresh output directory after fixing the input.

In `flow.json`, `exit_status` records the tool's exit code. A missing required
output stops the flow even when `exit_status` is `0`. If synthesis fails to
write the mapped netlist, `error` reads `Missing stage outputs: synth.v`.
Read `synthesis.log` before retrying in a fresh output directory.

For example, this design refers to a module missing from the input files.
The flow stops at synthesis with this message.

```text
ERROR: Module `\missing_register' referenced in module `\shift_register' in cell `\u_register' is not part of the design.
```

Run this block after writing the RTL and timing constraints above. Before
retrying, move `build/shift-register/refused` to an unused path to keep its
logs, for example with `mv build/shift-register/refused build/shift-register/refused-previous`.

<!-- guide: shift-register-refusal -->
```sh
(
  out=build/shift-register/refused
  if [ -e "$out" ] || [ -L "$out" ]; then
    if [ ! -d "$out" ] || ! entries=$(ls -Aq "$out") || [ -n "$entries" ]; then
      printf 'Output directory must be empty: %s\n' "$out" >&2
      exit 1
    fi
  fi

  cat > build/shift-register/missing_cell.v <<'VERILOG' || exit 1
module shift_register(
  input wire clk,
  input wire enable,
  input wire data_in,
  output wire [7:0] q
);
  missing_register u_register (.clk(clk), .enable(enable), .d(data_in), .q(q));
endmodule
VERILOG
  status=0
  python tools/zpdk45_flow.py --pdk "$PDK_ROOT/$PDK" --top shift_register \
    --verilog build/shift-register/missing_cell.v \
    --sdc build/shift-register/shift_register.sdc \
    --out "$out" || status=$?
  if [ "$status" -ne 2 ]; then
    printf 'Expected flow exit status 2, got %s\n' "$status" >&2
    exit 1
  fi
  if ! grep -Fxq \
    "ERROR: Module \`\\missing_register' referenced in module \`\\shift_register' in cell \`\\u_register' is not part of the design." \
    "$out/synthesis.log"; then
    printf 'Expected the missing-register error in %s/synthesis.log\n' "$out" >&2
    exit 1
  fi
)
```
