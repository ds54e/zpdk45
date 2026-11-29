<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Predictive digital views

The published library has 53 standard cells. Its six Liberty libraries have
seven-by-seven timing tables, with a minimum and a maximum file at each of
the typical, slow and fast corners.

`make pdk` generates `zpdk45_std` under `build/pdk/libs.ref/`, with GDS,
LEF and CDL for every cell, combined library LEF and CDL files, and
functional Verilog. It installs the published Liberty files alongside them. The
technology LEF is `build/pdk/libs.tech/lef/zpdk45.tech.lef`.

Layers, rules and stack data come from `tech/`; transistor terminals and
parameter bounds come from `devices/`. The cell architecture supplies the
project choices for topology and placement. Cells use metal1 routing and
rule-derived sites and rails. Their project template envelope is Wn/Wp
115–250 nm on the declared grid, with L fixed to the minimum poly width.
The generator rejects values outside either the device contract or this
narrower envelope. CDL uses direct transistor lines, with each physical
finger drawn and emitted separately.

Cell LEF records the gate area connected to each signal pin and the area of
connected n-diffusion outside the n-well. Both are in square micrometres
without a layer qualifier. OpenROAD divides the metal area by the gate area
and uses the diffusion area to apply the exemption, including for pass-gate
inputs. The tie-high output reaches only p-diffusion.

`make check-fast` checks logic, geometry, parameters and view consistency
without EDA tools, including spacing and enclosure of every cell and both
row orientations at default geometry. Structure checks also cover width corners.
`make check` adds exhaustive pure-Python width sweeps, KLayout
DRC beside taps and in complete rows in both orientations, LVS through the
user command, and native reading of the generated files. Deliberate faults
exercise the checks. LVS reports cells containing devices separately from
rail-only fillers and taps. Density warnings count clean fixtures only.

See [the generated limits](../../docs/limits.md) for the cell inventory and
what these checks do not establish. These are predictive layouts, with no
silicon, manufacturing or sign-off validation.
The [digital flow guide](../../docs/guide/digital-flow.md) shows how to load
the Liberty pairs in OpenSTA and OpenROAD and how to simulate a synthesized
netlist. The scan flip-flop `SDFF_X1` is available for explicit instances.
Automatic synthesis mapping excludes it. Tool-driven scan insertion needs a
`test_cell` group, which the libraries omit.

## OpenROAD platform

`make pdk` installs `libs.tech/openroad/` beside the other views. It contains
`config.mk`, `def-gds-map.json`, `floorplan.tcl`, `tapcell.tcl`, `tracks.tcl`,
`pdn.tcl`, `rc.tcl` and `route.tcl`. The structural route uses the typical
maximum library. Paths to the cell views and that library are relative to
this directory, so the installed PDK can be moved.

Source `route.tcl` from the pinned OpenROAD after setting `zpdk45_netlist` to
a structural Verilog file and `zpdk45_top` to its top module. For example,
from a build directory, with the installed PDK beside it:

```tcl
set_thread_count 6
set zpdk45_netlist [file normalize design.v]
set zpdk45_top design
source ../pdk/libs.tech/openroad/route.tcl
exit
```

The flow writes placed, power-grid and routed DEF/database files and routing
reports in the working directory. If detailed routing leaves any design-rule
violations, the flow stops before writing the routed layout and database.
It uses the same antenna repair and routed check described below. Supply pins
are connected to VDD and VSS.
Placement packs cells deterministically in separated unmirrored rows, with
an abutting tap for every cell. It refuses cells wider than the well-tap
reach or designs that do not fit. This simple placement is intended for
small designs; it does not optimize timing or wire length.

The floorplan size, margins, tap policy, power-strap multiples, signal routing
range and track offset are project choices recorded in `platform/choices.py`.
Physical dimensions come from the cell architecture and `tech/`. Track pitches and routing directions come
from the technology LEF. The chosen offset is one manufacturing grid step,
keeping tracks off the cell boundary; other on-grid offsets can also route. Metal1
is reserved for cell routing; signal routing uses metal2 through metal10.
The power grid uses metal1 followpins and metal3/metal4 straps, with vias
from the technology LEF. Supply terminals are declared on the top strap metal.

`rc.tcl` explicitly selects ohms, picofarads and micrometres before setting
nominal layer RC. Resistance uses sheet resistance and minimum wire width;
the kit's field solver supplies area and fringe capacitance per length for
a minimum-width isolated wire over a full plane at the next conductor
below, open above.

The platform check routes two fixed designs covering the 34 original and 15
added signal cells, checks supply rails and pins for geometric continuity, and merges
the kit GDS before running the complete DRC deck. Density markers are reported
separately; both well-tap rules must pass. Deliberate wrong tracks, missing
taps, wrong resistance, missing RC units and disconnected supply vias must be
detected. The wrong-track control tests grid alignment only. Both designs use
metal1 through metal4 and via1 through via3; it does not establish routed DRC
coverage of the upper metals and cuts.

`check_power_grid` passes connectivity for VDD and VSS, in addition to the
geometric check of every supply rail and cell supply pin. Removing supply
via1 connections fails both checks. The unmodified power-grid DEF is also
read back through the same path as the removed-via control; both supply
connectivity checks must pass before the control runs. Voltage drop and current capacity are not
analysed: there is no activity or source model.
The flow in the next section adds clock-tree synthesis and routed LVS.
Timing repair, fill, OpenRCX rules and a field solver are outside this
platform's coverage.

## RTL to routed layout

`tools/zpdk45_flow.py --top NAME --verilog FILE... --sdc FILE --out DIRECTORY`
runs the kit's synchronous-design flow with the pinned tools selected
by `TOOLS_PREFIX`. `--pdk` selects the installed kit. The default is the kit
root's `build/pdk`. Generate it with `make pdk` first. The output directory
must be empty or absent. `ZPDK45_JOBS` controls the process budget.
Repeat `--hold-dont-touch NET` to protect synthesized nets by exact name
from hold repair.

Group source files as `--verilog leaf.v top.v` or repeat the option as
`--verilog leaf.v --verilog top.v`. Both forms pass the files to synthesis
in the order given.

The flow synthesizes the design with the typical maximum library. It keeps the
installed floorplan and deterministic tapped packing when the synthesized
cell and tap area fits within 55% of its unmirrored row area. Larger
designs use a roughly square core sized for that same target utilization,
with the installed margins and rounding to whole sites and pairs of rows.
OpenROAD places the pins, places the cells globally and legalizes them
with space for an abutting tap at every cell. It repairs slew and
capacitance with the slow maximum library and the kit's data buffers, using
a 15% repair margin on the electrical limits before legalization.
The utilization and repair margin are project values.

OpenROAD builds a clock tree with the typical maximum library and register clusters
of up to six sinks and a maximum diameter of 30 µm. Those project values
limit the load on clock branches. OpenROAD repairs long clock wires in
larger cores and legalizes the added buffers with taps. The placement-based
wire-length targets are 75 µm for signals in all cores and 60 µm for
clocks in larger cores. Both are project values. OpenROAD warns that a
target below its delay optimum can increase wire delay. The flow estimates
signal load again with the slow maximum library after clock-buffer legalization
and repairs slew and capacitance before hold repair. In larger cores, when a post-clock
repair changes cells, OpenROAD globally places every movable cell again
with tap padding before detailed placement. This includes flip-flops and
clock buffers. Clock nets receive no further electrical repair. A later
release may repair clock nets after this placement.

Hold repair then uses the fast minimum library, propagated clocks and
placement-based wire resistance and capacitance. The flow repairs a flip-flop output
wired directly to a flip-flop data input to +0.014 ns estimated hold slack
and other paths to +0.025 ns. It checks both margins after legalization.
Both are project values. The power grid connects every unmirrored row's metal1
rails through metal4 vertical straps
and metal3 horizontal straps. The larger floorplan uses four times the
installed strap pitch, with the same widths, offsets, spacing within each
pair and via stack. The multiplier is a project value. The flow checks
VDD and VSS connectivity.

OpenROAD tries up to five passes of antenna repair on the global routing
guides by moving part of a wire to a higher layer. During repair it suspends
the n-diffusion exemption and applies a project margin of 20% to the per-metal
limit of 300:1. The library has no antenna diode cell. The routed check uses
the full limit and the n-diffusion exemption. The detailed router ignores the
antenna rules, so if it moves a net to a higher layer and causes a violation,
the routed check stops the flow. The flow writes `antennas.rpt`. To remedy a
violation, change a placement or routing setting and rerun the flow. The
example checks apply the kit's DRC to the merged layout.
In the v0.5 preview, the fractional-N controller’s worst checked ratio in
the kit’s DRC was 231.78:1 on metal2. Nets that reach n-diffusion are
exempt from that check and can have higher ratios.
The kit's stricter DRC also counts top-level port metal (up to about 0.25 ratio
units in the preview examples) and cell pin metal on metal1, below the signal routing
layers.

Before the post-clock global placement step was added, the fractional-N check with the
published libraries and a 55% floorplan target passed at 70 µm signal and
60 µm clock targets with nominal capacitance and at 97%. It also passed
with a 75 µm signal target.
With the clock target held at 60 µm, detailed routing left one antenna
violation at a 65 µm signal target and two at 103% capacitance with a
70 µm signal target.
With a 50% floorplan target and 55 µm on both signal and clock wires,
post-clock legalization failed at nominal and 103% capacitance. At 97%,
the resulting route had one antenna violation. With both wire targets
at 50 or 60 µm, post-clock legalization failed.

With the global placement step after post-clock repair, the complete
fractional-N check passed at the selected 75 µm signal and 60 µm clock
targets with nominal wire capacitance and at 97% and 103% of nominal.
It also passed at 70 and 80 µm signal targets with nominal capacitance.
All five runs used a 55% floorplan target and had zero routed antenna
violations. The slow corner still had one slew violation at nominal
settings, at 103% capacitance, and at the 70 µm signal target.
Across the five runs, peak typical clock-buffer load ranged from 12.3 to
14.7 fF against a 16 fF limit. Peak slow clock slew ranged from 127.0 to
158.3 ps against a 160 ps limit. Typical setup skew ranged from 132.3 to
137.3 ps. At the same nominal 75/60 µm settings before the added placement,
the three figures were 10.4 fF (9.7 fF on dedicated clock buffers),
113.8 ps and 126.3 ps. At those settings with the added placement, they
were 14.1 fF, 127.0 ps and 133.0 ps.

Routing violations, unwired signal nets and remaining OpenROAD antenna
violations stop the flow. Each stage starts a fresh process, writes logs, and
stops subsequent work on failure. With two jobs and the pinned tools, the
counter took about 8.1–9.1 seconds, the ramp controller 19–20 seconds, the
programmable divider 45.4–48.0 seconds and the fractional-N controller 4–5
minutes. The flow lets each stage finish by default. Add
`--timeout SECONDS` to set a time limit for each stage.
Exit 0 means the stages completed. Post-routing electrical violations and
negative setup or hold slack are reported without failing the command.
Exit 2 means an input or stage failure. The example checks apply timing,
DRC and routed LVS acceptance to the flow's output.

The output directory contains these files.

- `synth.v` and `synth.json` record synthesized logic and connections.
- Stage databases, `routed.def` and `routed.v` record the physical design.
- `antennas.rpt` records OpenROAD's antenna violations after detailed routing.
- `merged.gds` contains exact installed cell geometry, routing and
  top-level labels. The flow and platform check share the DEF reader in
  `flow/physical.py`.
- `routed.cdl` contains hierarchical cell definitions and routed connections
  for `zpdk45_lvs.py --routed-netlist`. Assembly checks that the original
  synthesized connectivity is preserved through the added taps and buffers.
- `hold-repair.log` records protected nets, hold estimates after the clock
  tree and the inserted buffer count. `hold-check.log` gives the legalized
  estimates for direct connections and other paths.
- `nominal.spef` and `timing-tt.log`, `timing-ss.log` and `timing-ff.log`
  record nominal placement RC on signal and clock nets and timing at all
  three Liberty corners, including clock skew, worst paths, slacks, total
  negative slacks and electrical limits. At each corner the timing report
  uses the minimum library for early paths and the maximum library for late paths.
- `inventory.tsv`, `physical.json`, stage scripts and logs, and `flow.json`
  record cell and pin counts, commands, input SHA-256 identities, imported
  module and executable identities, output identities, exit statuses and
  durations. The output directory also contains temporary tool state.
  A requested timeout stops the stage and its child processes and keeps its log.

See the [counter](../../examples/digital/counter4/README.md),
[programmable divider](../../examples/digital/divider/README.md),
[fractional-N controller](../../examples/digital/fracn/README.md) and
[ramp controller](../../examples/digital/ramp_ctrl/README.md).
The checks require zero routing violations and unwired nets, zero
non-density DRC markers, a routed LVS match, and non-negative setup and
hold slack with zero total negative slack at all three Liberty corners,
using the same placement-based wire resistance and capacitance. The typical
corner also requires zero slew and capacitance violations. The results
record the largest checked slew and capacitance and the violation counts
at every corner. The slow and fast electrical limits are reported for
the example routes.
The fractional-N check also requires typical setup slack of at
least 10% of the period and peak resident memory of at most 3 GB per process.
It caps each process at 4 GiB of address space. These are project values.
All four examples passed with the published libraries. The registered
fractional-N check used up to 1.01 GB of resident memory per process with
eight jobs. Routed LVS in the v0.5 preview used up to 0.609 GB per process
with two jobs. See the
[routed timing results](../../docs/limits.md#routed-example-measurements).

The programmable divider's active-low reset `rst_n` asserts asynchronously.
It uses an ideal source with a project input delay of 0.0 ns against `clk`
and no input transition, driving cell, synchronizer or reset tree. The check
covers recovery and removal on reset release. The resulting slack applies
to this ideal source.
The flow treats `clk_out` as a data output and defines no generated clock
for it. Timing analysis excludes logic clocked by `clk_out`.

These results are predictive. The SPEF uses placement distances and the
lowest allowed signal layer to estimate nominal wire resistance and
capacitance. OpenROAD propagates the clock before estimating the parasitics.
Across 290 timed flip-flop inputs in the v0.5 preview fractional-N controller,
placement-based slack minus slack using wire RC estimated from routed centerlines
ranged from −11.1 to +7.4 ps for fast-corner hold, with worst slacks of
29.2 ps and 29.5 ps respectively. For slow-corner setup the difference
ranged from −27.7 to +25.7 ps, with worst slacks of 1,130.3 ps and 1,158.1 ps.
Routed-geometry extraction, explicit coupling between neighbours, wire RC variation,
setup optimization, fill, voltage drop, current capacity and power analysis
are outside the flow. The power-grid checks establish connectivity.
Inputs must synthesize to supported cells and scalar cell connections.
Assembly refuses unmapped constants and unsupported connectivity.
