<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Digital flow

The 5.0 library has 56 standard cells and the 4.5 library has 53. Both
publish seven-by-seven timing tables. Timing results are predictive.

## Load the timing libraries

The 5.0 kit installs one Liberty file at each of the typical, slow and fast
corners. It serves both early timing (hold and removal) and late timing
(setup and recovery). The 4.5 kit installs a minimum and a maximum file at
each corner: read the minimum file as the early view and the maximum file as
the late view. The block below reads whichever the installed kit holds.
After [building the kit](install.md#build-the-kit), keep the `PDK_ROOT` and
`PDK` exports set to the installed kit. Run this block from the checkout
root to save `build/read-std-liberty.tcl` and load the typical timing in each
tool.

<!-- guide: digital-timing -->
```sh
mkdir -p build
cat > build/read-std-liberty.tcl <<'TCL'
set libdir [file join $::env(PDK_ROOT) $::env(PDK) libs.ref zpdk45_std liberty]
set corner tt
set conditions 1p00V_27C
define_corners $corner
set single [file join $libdir zpdk45_v50_${corner}_${conditions}.lib]
if {[file exists $single]} {
    read_liberty -corner $corner $single
} else {
    set lib zpdk45_std__${corner}_${conditions}
    read_liberty -corner $corner -min [file join $libdir ${lib}__min.lib]
    read_liberty -corner $corner -max [file join $libdir ${lib}__max.lib]
}
foreach library [get_libs *] {
    puts "Liberty library [get_full_name $library]"
}
TCL
sta -exit build/read-std-liberty.tcl
openroad -exit build/read-std-liberty.tcl
```

For the slow corner, change `corner` to `ss` and `conditions` to
`0p90V_125C` to select the `ss_0p90V_125C` timing. For the fast corner, use
`ff` and `1p10V_m40C` for the `ff_1p10V_m40C` timing.

Run both batch commands again after each edit. For the selected corner, each
tool should list one library name on 5.0, or the minimum and maximum library
names on 4.5. OpenSTA may print
`Failed to load tclreadline.tcl` at startup. The optional script provides
interactive command-line editing, and the batch run can still load the
libraries.

The installed platform and flow scripts select the libraries for you. Timing
reports load the early and late timing of each corner. Synthesis and the
nominal OpenROAD stages use the typical late library. Placement and electrical
repair use the slow late library. Hold repair uses the fast early library.
On 5.0 the early and late library of a corner are the same file.
See the [Liberty limits](../limits.md#liberty-characterization) for what the
tables cover.

## Use the scan flip-flop

Instantiate `SDFF_X1` explicitly to use its scan input. On a rising edge it
captures `SI` when `SE` is high and `D` when `SE` is low. Yosys excludes this
cell from automatic synthesis mapping. The Liberty files omit the
`test_cell` group needed for tool-driven scan insertion.

## Use an explicit SRAM instance

`ZPDK45_SRAM_4X2` stores four two-bit words. On a rising `CLK` edge,
`CS=1` selects the addressed word and `WE=1` writes `DIN`. With `CS=1`
and `WE=0`, the edge reads that word onto `DOUT`. `DOUT` holds its last
value on writes and when `CS=0`. The words and `DOUT` start unknown, so
write a word before reading it.

The installed paths below are relative to the kit directory, including
after you move it.

| Use | Installed path |
| --- | --- |
| Functional simulation | `libs.ref/zpdk45_sram/verilog/ZPDK45_SRAM_4X2.v` |
| Explicit instance in synthesis | `libs.ref/zpdk45_sram/verilog/ZPDK45_SRAM_4X2_blackbox.v` |
| Layout | `libs.ref/zpdk45_sram/gds/ZPDK45_SRAM_4X2.gds` |
| Layout-versus-schematic comparison | `libs.ref/zpdk45_sram/cdl/ZPDK45_SRAM_4X2.cdl` |
| OpenROAD block abstract | `libs.ref/zpdk45_sram/lef/ZPDK45_SRAM_4X2.lef` |
| Early and late timing at TT | `libs.ref/zpdk45_sram/liberty/zpdk45_sram__tt_1p00V_27C__min.lib` and `libs.ref/zpdk45_sram/liberty/zpdk45_sram__tt_1p00V_27C__max.lib` |

For SS or FF, use `ss_0p90V_125C` or `ff_1p10V_m40C` in both Liberty
filenames. The functional model implements the storage and read logic. The
black box declares the interface so synthesis keeps the explicit macro instance.
Create `build/sram-example` and save this wrapper there as `sram_example.v`.

```verilog
module sram_example (
  input clk, cs, we,
  input [1:0] addr, din,
  output [1:0] dout,
  inout VDD, VSS
);
  ZPDK45_SRAM_4X2 mem (
    .CLK(clk), .CS(cs), .WE(we), .A(addr), .DIN(din), .DOUT(dout),
    .VDD(VDD), .VSS(VSS)
  );
endmodule
```

Save the Tcl below as `sram_timing.tcl` next to `sram_example.v`. Before
running either timing tool, set `export ZPDK45_KIT="$PDK_ROOT/$PDK"` in your
shell. The loader reads the standard-cell timing and the SRAM minimum and
maximum Liberty files for the selected corner. In OpenROAD it also reads the
technology, standard-cell and SRAM LEFs. The [SRAM commands](sram-views.md)
show how to simulate and synthesize the wrapper, run the timing script, and
check the installed layout.

```tcl
source [file join $env(ZPDK45_KIT) libs.tech openroad zpdk45_sram.tcl]
zpdk45::load_sram tt
read_verilog [file join [file dirname [info script]] sram_example.v]
link_design sram_example

create_clock -name sram_clk -period 2.0 [get_ports clk]
set_clock_transition 0.02 [get_clocks sram_clk]
set_max_transition 0.16 [current_design]
set_case_analysis 1 [get_ports cs]
set_case_analysis 0 [get_ports we]
set_load 0.002 [all_outputs]
set_output_delay -clock sram_clk 0.05 [all_outputs]
report_checks -path_delay min_max -through [get_pins {mem/DOUT[0]}]
```

The two reports show early (`min`) and late (`max`) timing on the same
ideal-clock read path from the rising edge of `clk` through `mem/DOUT[0]` to
`dout[0]`. The example's constraints use project values in ns and pF. Check
driver loading and write setup and hold separately in your own circuit.

To inspect the macro pin slews, append these lines to `sram_timing.tcl`
and rerun it with either [timing tool](sram-views.md#time-the-read-path).
The input delay gives STA a path from the address port to its setup and
hold checks. The input transition supplies the address slew.

    set_input_delay -clock sram_clk 0.05 [get_ports {addr[0]}]
    set_input_transition 0.020 [get_ports {addr[0]}]
    report_units
    report_checks -path_delay min_max -format full_clock_expanded -fields {slew} -digits 3 \
      -through [get_pins {mem/DOUT[0]}]
    report_slews -digits 3 {mem/A[0]}
    report_check_types -max_slew -violators -max_count 10

In the read path report, the `Slew` column at `mem/CLK` shows the
ideal clock transition set by `set_clock_transition`. A direct
`report_slews mem/CLK` prints zero for the ideal clock. Use that pin
report for a propagated clock. The address pin report shows early and
late slews for both edges. Both reports use ns, and the read path and
address report each show 0.020 ns (20 ps) at the macro in this example.
Compare the actual `CLK` and input pin slews with both ends of the
measured range, 0.002–0.160 ns (2–160 ps). Treat 0.001 ns and 0.200 ns as
outside the range even when STA reports a path. OpenSTA extrapolates the
read tables without a warning. The example's `set_max_transition` checks
the 0.160 ns upper bound on data pins and propagated clocks. For an ideal
clock, compare the `Slew` column at `mem/CLK` with the measured range by hand.
The max slew report flags a 0.200 ns slew at `mem/A[0]`. A 0.001 ns slew
is outside the measured range and gives no lower slew diagnostic.
Setup and hold use fixed scalar requirements for each pin, mode and edge.
Changing the reported slew leaves those values unchanged.

The first sampled load is 0.25 fF. Liberty sets a 4 fF maximum per
`DOUT` bit, including wire and receiver capacitance. The 8 and 16 fF
points are overload measurements. Append these commands to see the
load and limits in pF.

    report_net -digits 5 {dout[0]}
    report_net -digits 5 {dout[1]}
    report_check_types -max_capacitance -max_count 10 -digits 5

Use `set_load 0.00025 [all_outputs]` to see the first sampled load in the
net reports. At 8 fF per output, the capacitance check shows a 0.00400 pF
limit, a 0.00800 pF load and a −0.00400 pF slack on each bit. There is no
lower load check. With `set_load 0 [all_outputs]`, the capacitance check
reports `MET` and the read tables extrapolate to a shorter delay than at
0.25 fF.

OpenSTA and OpenROAD exit with code 0 even when a report shows a violation.
Read the `VIOLATED` and slack lines to see which limits were missed.

`CLK` alone loads its driver by about 22 fF (21.79 fF at TT, 21.57 fF at SS,
22.02 fF at FF), above the 16 fF maximum for standard-cell outputs with
characterized drive. In a copy of the example, add these lines before
the `mem` instance and change `.CLK(clk)` to `.CLK(clk_net)`.

    wire clk_net;
    BUF_X1 driver (.A(clk), .Y(clk_net));

Replace the `set_clock_transition` line with these commands.

    set_input_transition 0.020 [get_ports clk]
    set_propagated_clock [get_clocks sram_clk]

Append the following reports. The high end of the total capacitance
range gives the load quoted above, and the capacitance check flags
`driver/Y`.

    report_net -digits 5 clk_net
    report_check_types -max_capacitance -max_count 10 -digits 5

The constant outputs `TIEHI/Y` and `TIELO/Y` lack both a load rating and
switching timing arcs and cannot drive a clock. Release 1.1 has no
characterized kit driver for this load.

Use `report_check_types -min_period -min_pulse_width -max_count 10 -verbose`
to check the clock waveform against the read-inclusive minimum period and
the minimum high and low pulse widths in Liberty. The write-only periods
are measured separately. Find standby leakage in the Liberty cell's
`cell_leakage_power`. The `bounds.access_energy` entries give gross read
and write energy in fJ per access, including standby and output load.
[Measurement record](../../sram/liberty/record.json) ·
[Corner values and measurement conditions](../limits.md#sram-read-timing).
In the kit, the measurement record is at `libs.ref/zpdk45_sram/liberty/record.json`.

To replay measurements or verify the stored evidence, use a separate
checkout with the pinned tools on `PATH`. Run these commands from its
root to build its own `build/pdk` and run the two checks.

    make pdk
    python checks/sram/timing/check.py --out build/sram-timing.json
    python checks/sram/timing/samples.py --out build/sram-timing-samples.json

The timing check queries the installed views and runs 30 independent
electrical replay decks from the original collection of 4,680 cases.
The samples check verifies the full case inventory and the evidence
shipped in the compact record, including the replay references.
It runs no electrical decks.

## Simulate a synthesized netlist

With the kit paths still exported, run the counter flow from the checkout
root. Use an empty or absent output directory. The flow writes the
synthesized netlist to `build/counter-sim/synth.v`.

<!-- guide: digital-route -->
```sh
python tools/zpdk45_flow.py --pdk "$PDK_ROOT/$PDK" --top counter4 \
  --verilog examples/digital/counter4/counter4.v \
  --sdc examples/digital/counter4/counter4.sdc --out build/counter-sim
```

The pinned Yosys loads that netlist and the installed Verilog models, then
writes a waveform for 20 clock cycles to `build/counter-sim/count.vcd`.

<!-- guide: digital-simulation -->
```sh
yosys -p "read_verilog \"$PDK_ROOT/$PDK/libs.ref/zpdk45_std/verilog/zpdk45_std.v\";
  read_verilog build/counter-sim/synth.v;
  prep -top counter4 -flatten;
  sim -clock clk -zinit -n 20 -vcd build/counter-sim/count.vcd"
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
stages and their inputs and outputs. The separate
[counter example check](../../examples/digital/counter4/README.md#run-the-example-check)
requires a kit built at `build/pdk`. It writes `build/counter-check.json`
with the peak slew and capacitance and their violation counts at each corner.

After each run, review the placement logs. In `build/counter-sim`, look in
`detailed-route.log` for `ROUTED_ANTENNA_VIOLATIONS 0` to confirm the antenna
check finished without violations. A positive count stops the flow. If the
count is missing, treat the check result as unknown. Read `antennas.rpt` for
violation details. The report can be empty on a clean run. Check setup and
hold slack, slew and capacitance at each corner, including slew and
capacitance on clock nets. The flow can complete successfully with
post-routing timing or electrical violations. See the
[routed flow limits](../limits.md#rtl-to-routed-layout).
