<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# LibreLane core flow

Build the kit with `make pdk` in the [pinned tool environment](../../../env/README.md).
With `TOOLS_PREFIX` set and its `bin` directory on `PATH`, run this from the
checkout root. To use two routing threads, run `export ZPDK45_JOBS=2` first.
Choose a whole number from 1 to 64. The example uses four routing threads
when `ZPDK45_JOBS` is unset.

```sh
"$TOOLS_PREFIX/bin/python" -m generators.digital.librelane.install build/librelane-venv
ZPDK45_JOBS="${ZPDK45_JOBS-4}" build/librelane-venv/bin/python -m generators.digital.librelane.flow \
  examples/digital/counter4/librelane.yaml --pdk build/pdk --out build/librelane-counter
```

The installer checks all 29 [pinned wheel hashes](../../../sources/librelane-3.0.17.json)
before installing LibreLane 3.0.17 offline from
`$TOOLS_PREFIX/share/zpdk45/librelane-wheels/`. `make tools` and `make image`
put the wheels there. To add them to an existing prefix, see the
[wheels-only update](../../../env/README.md#tool-environment).

Point `--pdk` at the installed ZPDK45 kit directory and `--out`
at a new output directory. For a user design, supply a configuration with
your RTL, SDC and clock port. See the [user guide](../../../docs/guide/librelane.md)
for a configuration template and where to find the reports.

The kit supplies synthesis, tapped placement, clock-tree synthesis,
electrical and hold repair, the power grid, timing with paired Liberty
views, and the DRC and LVS steps. LibreLane supplies the OpenROAD routing,
antenna checks and KLayout stream-out. The kit checks the routed
connectivity against synthesis before using it to generate the LVS
reference. Timing uses nominal placement parasitics. The flow supports
single-clock standard-cell cores. Pad rings, mixed-signal assembly, hard
macros, scan insertion, metal fill, routed extraction and power analysis
are outside its scope.

## Example checks

`make check` uses the four configurations in `examples/digital/` and
installs the wheels once for all four runs. The example checks also verify
mapped logic and exercise deliberate faults using the routed and
synthesized files.

For local development, set `ZPDK45_LIBRELANE_WHEELS` to use a different
wheel directory. To reuse an existing LibreLane 3.0.17 environment, set
`ZPDK45_LIBRELANE_PYTHON` to its Python interpreter's absolute path. The
check verifies all 29 wheel hashes before running with that interpreter.
