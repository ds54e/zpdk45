<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# SRAM controller scorer fixture

This circuit, its views and its power coupon use synthetic project values.
The fixture is private to the checks. Its report carries the
`synthetic-fixture` classification.
Run the scorer with the pinned tool environment selected by `TOOLS_PREFIX`.

```sh
python -m checks.digital.sram_ctrl.score --fixture --out build/ctrl-score.json
python -m checks.digital.sram_ctrl.score --manifest case.json --out build/score.json
python -m checks.digital.sram_ctrl.score --manifest case.json \
    --results build/score.json --out build/rescored.json
```

The manifest format is the same for both sources. Paths are relative to the
manifest unless absolute. For supplied characterized inputs, use
`qualified-input` and a supplier coupon with the same classification. The
caller supplies the qualification and the scorer checks the specified evidence.
Keep the native log and script paths relative to the saved result when rescoring.
The scorer verifies the artifacts and recomputes the measurements from the logs.
Each native log binds the case, input digests, generated Tcl and pinned tool
identity. A fixture verdict requires a fresh `--fixture` run to verify the
negative controls. Use `--manifest` with `--results` to replay measurements.

- [manifest.json](manifest.json) names the structural Verilog, top, corner
  pairs, self-contained SDC, wire SPEF, min/max Liberty views and optional
  power cases. Each declared mode runs in its own OpenSTA process for each
  corner pair. The timing views use ns and pF. The ground-capacitance SPEF
  must declare `PIN_CAP NONE`. OpenSTA attaches the receiver capacitance from
  Liberty. The clock wire in this fixture has 6 fF of ground capacitance and
  32 fF of receiver capacitance, for a 38 fF total load.
- [expectations.json](expectations.json) names the routed pins, assigned
  modes, required setup and hold paths, transition directions and approved
  clock, slew and load ranges. Each macro arc declares its related pin,
  conditional expression and triggering edge. Optional known constraint
  margins follow the listed path transition pairs. The write mode lists
  one inactive capture endpoint and the disabled read arc that accounts for it.
- Power windows include routed pin declarations inside the VCD instance
  scope and expected rise, fall, initial and final values. The private waveforms
  use the `.vcd.txt` suffix so source sync preserves them. Terminal aliases
  refer to the same history. Explicit constants also agree with the linked
  design. Clock periods are checked on the routed clock nets and duty is
  checked at the clock root. Native switching for the listed drivers is
  compared with the independent counts, native capacitance and supply voltage.
- [coupon.json](coupon.json) binds the cell master, supply voltage, PVT and
  exact SRAM power Liberty digest. It declares the exclusive conditions and
  energy per counted event, in joules, for read, write and clocked idle.
  OpenSTA's macro internal power is compared with the sum of these energies
  divided by window seconds. Controls used in the selected mode condition
  must hold that mode through the window. A window spanning multiple modes
  receives an unsupported-workload result. The scorer compares each coupon
  energy with its Liberty rise or fall table using the coupon's relative band.
  It evaluates scalar, slew-indexed and load-indexed tables using the late
  transition and output load reported in the native power run. The report
  records the lookup coordinates and the contribution from each edge's
  counted events. A declared energy of zero still requires its own table.

The fixture adds 8 fF at the write-data driver and repeats the same read
window. Four rising edges at 1 V over 16 ns predict 2 µW more switching.
The comparison uses the design and the driver switching columns, with
the project 1% band and the combined report rounding.
