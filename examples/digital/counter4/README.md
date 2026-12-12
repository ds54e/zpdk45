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
and external output load there are also project values. Follow the
[installation guide](../../../docs/guide/install.md) to build the kit and
set the tool and kit paths. Run these commands from the checkout root.

<!-- guide: counter-route -->
```sh
python tools/zpdk45_flow.py --pdk "$PDK_ROOT/$PDK" --top counter4 \
  --verilog examples/digital/counter4/counter4.v \
  --sdc examples/digital/counter4/counter4.sdc --out build/counter4 &&
python tools/zpdk45_drc.py --layout build/counter4/merged.gds \
  --report build/counter4/drc.lyrdb &&
python tools/zpdk45_lvs.py --layout build/counter4/merged.gds \
  --routed-netlist build/counter4/routed.cdl --cell counter4 \
  --netgen-setup "$PDK_ROOT/$PDK/libs.tech/klayout/lvs/zpdk45_setup.tcl" \
  --report build/counter4/lvs.rpt
```

DRC runs only after routing succeeds, and LVS runs only after DRC succeeds.
The flow output directory must be empty or absent. If routing refuses an
occupied directory, keep the previous results and choose a fresh directory.
Replace every `build/counter4` path in the block with that directory before
retrying. All flow outputs and temporary files stay under `--out`. DRC and
LVS write their reports and caches beside the requested report files.

The flow writes `timing-tt.log`, `timing-ss.log` and `timing-ff.log`. At each
Liberty corner, both worst slacks must be non-negative and both total negative
slacks must be zero. The typical corner also requires zero slew and capacitance
violations. All three corners use the same placement-based wire resistance
and capacitance. DRC must have no non-density markers, including well-tap
markers. Density warnings are reported separately because this flow has no
fill. Routed LVS must match.

## Simulate the counter

To simulate the synthesized counter, load the Verilog models from the
selected kit. The `-zinit` option starts the registers at zero. In
`build/counter4/count.vcd`, the count goes from 15 back to 0 on the
sixteenth rising edge.

<!-- guide: counter-waveform -->
```sh
yosys -p "read_verilog \"$PDK_ROOT/$PDK/libs.ref/zpdk45_std/verilog/zpdk45_std.v\";
  read_verilog build/counter4/synth.v;
  prep -top counter4 -flatten;
  sim -clock clk -zinit -n 20 -vcd build/counter4/count.vcd"
```

## Load the timing libraries

To load the same timing libraries in OpenSTA and OpenROAD, run this block.
It loads separate typical, slow and fast corners in each tool. The 5.0 kit
has one library at each corner for early and late timing. The 4.5 kit has a
minimum library for early timing and a maximum library for late timing.
OpenROAD runs only after the Tcl file is written and OpenSTA exits successfully.

<!-- guide: counter-timing-libraries -->
```sh
cat > build/counter4/read-liberty.tcl <<'TCL' &&
set libdir [file join $::env(PDK_ROOT) $::env(PDK) libs.ref zpdk45_std liberty]
define_corners tt ss ff
foreach {corner conditions} {tt 1p00V_27C ss 0p90V_125C ff 1p10V_m40C} {
    set single [file join $libdir zpdk45_v50_${corner}_${conditions}.lib]
    if {[file exists $single]} {
        read_liberty -corner $corner $single
        continue
    }
    foreach mode {min max} {
        set lib zpdk45_std__${corner}_${conditions}__${mode}
        read_liberty -corner $corner -$mode [file join $libdir $lib.lib]
    }
}
foreach lib [get_libs *] {
    puts "Liberty library [get_full_name $lib]"
}
TCL
sta -exit build/counter4/read-liberty.tcl &&
openroad -threads 1 -exit build/counter4/read-liberty.tcl
```

OpenSTA may print `Failed to load tclreadline.tcl` at startup. The pinned
tool environment omits this optional script for interactive command-line
editing. Batch commands still run. See the [tool environment](../../../env/README.md).

In each tool's output, look for the library at each corner (TT, SS and FF),
or on 4.5 for both its `min` and `max` libraries. Investigate any
library-read error.

## Run the example check

To repeat the example check, including deliberate LVS and timing faults,
use a kit built at `build/pdk`.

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
