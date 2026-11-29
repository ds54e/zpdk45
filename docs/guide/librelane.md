<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Route a core design with LibreLane

ZPDK45 provides a core RTL-to-GDS flow for LibreLane 3.0.17 and the
`zpdk45_std` standard-cell library. Use the pinned Linux x86-64 tool
environment and its Python 3.12 interpreter. Follow the [installation
guide](install.md) to build the kit and set the tool and kit paths.
Keep the ZPDK45 source checkout for the flow and verification commands.

The pinned tool installation supplies all 29 LibreLane wheels in
`$TOOLS_PREFIX/share/zpdk45/librelane-wheels/`. The LibreLane installer
verifies their SHA-256 hashes and installs them without network access.
To add the wheels to an existing tool installation, see the
[wheels-only update](../../env/README.md#tool-environment). The following
commands run the divider from the checkout root. Set `ZPDK45_JOBS` to the
number of routing threads you want to use.

<!-- guide: librelane-divider -->
```sh
"$TOOLS_PREFIX/bin/python" -m generators.digital.librelane.install build/librelane-venv &&
  ZPDK45_JOBS="${ZPDK45_JOBS:-4}" build/librelane-venv/bin/python -m generators.digital.librelane.flow \
    examples/digital/divider/librelane.yaml --pdk "$PDK_ROOT/$PDK" --out build/librelane-divider
```

The installer needs a fresh environment directory. After a successful
installation, rerun the flow from the `ZPDK45_JOBS=...` line using the same
`build/librelane-venv/bin/python` and a new directory for `--out`. `--pdk`
takes the path to the installed kit directory, which can be moved after
installation. The counter, ramp controller and fractional-N controller
have their own configurations in `examples/digital/`.

## Run your own design

Put a YAML configuration next to your Verilog and SDC files. This example
uses a top module named `my_core` with a clock port named `clk`.

```yaml
DESIGN_NAME: my_core
VERILOG_FILES: [dir::my_core.v]
PNR_SDC_FILE: dir::my_core.sdc
CLOCK_PORT: clk
```

`dir::` paths are relative to the configuration file. Use synthesizable
Verilog with one clock domain and multiple register clock pins after
synthesis. Supply the clock and the input and output constraints described
in the [timing constraints guide](own-digital-design.md#set-the-timing-constraints).
To keep a named synchronizer net intact during hold repair, add it to the
`HOLD_DONT_TOUCH` list, as in the [ramp controller
configuration](../../examples/digital/ramp_ctrl/librelane.yaml). Use the
name preserved in the synthesized design. Pass your YAML file in place of
the divider configuration in the command above.

## Read the results

The kit runs Yosys synthesis, floorplanning, placement with one abutting
well tap per cell, clock-tree synthesis, electrical and hold repair, and
power-grid generation and connectivity checks for `VDD` and `VSS`.
LibreLane runs OpenROAD global and detailed routing and antenna checking,
with jumper-only antenna repair, and uses KLayout to stream out the GDS.

The kit checks legal placement, signal connectivity back to the synthesis
netlist, routing and antenna violations, and timing at the typical, slow
and fast corners. Each corner uses both early and late Liberty views with
the same nominal placement-estimated parasitics. The flow requires
nonnegative setup and hold slack and zero total negative slack at each
corner, plus zero slew and capacitance violations at typical.

For LVS, the kit checks the routed database against the synthesis netlist
before writing the reference CDL. It then extracts the GDS with KLayout and
compares the circuits with Netgen. Find the layout in `final/gds/`, the
reference in `final/cdl/`, and the OpenROAD, DRC and LVS reports in their
numbered step directories under `--out`.

After the divider run finishes, open its layout and DRC markers together
from the checkout root with
`klayout build/librelane-divider/final/gds/divider.gds -m build/librelane-divider/[0-9]*-zpdk45-drc/routed.lyrdb`.
The shell finds the numbered DRC directory. If you used a different `--out`
directory for the divider, replace `build/librelane-divider` in both paths
with that directory. A density warning marks an area where metal coverage
falls outside the density limits. This flow leaves out metal fill and can
finish with density warnings.

During divider stream-out, KLayout may report
`No mapping for purpose 'OUTLINE' - layer is ignored` in
`zpdk45-streamout.log`. This refers to the DEF `DIEAREA` outline, which has
no GDS layer mapping. KLayout continues merging the cell layouts and
writes the GDS. The divider flow then checks the GDS with DRC and compares
it with the routed CDL in LVS.

One top-level output can trigger the shared layout connectivity check when it
aliases a named register. In the example `assign carry = carry_q;`, the output
`carry` aliases the internal register `carry_q`. The routed connectivity step
reports `Synthesized connectivity changed`. The [own-design guide](own-digital-design.md)
also shows the separate case of two top-level outputs wired to the same bit.

The example checks in `make check` also compare mapped logic with RTL.
The divider check reports reset recovery and removal. The ramp controller
check verifies protection for its synchronizer nets. The fractional-N
check also verifies the reset buffer tree, powered rows and timing margins.

This predictive flow covers single-clock standard-cell cores. Pad rings,
analog and mixed-signal assembly, hard macros, scan insertion, metal fill,
routed parasitic extraction, power estimation, voltage drop and current
capacity are outside its scope. For pad rings and mixed-signal assembly,
see the [pad ring guide](io-ring.md) and the [top assembly
instructions](../../generators/top/README.md).
