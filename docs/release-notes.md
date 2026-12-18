<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# ZPDK45 release notes

## 6.0

Release 6.0 is predictive only. All six commands in `bin/zprobe` work
after you move the installed kit. They are `match-audit`, `sta-audit`,
`lut-size`, `ms-check`, `view-audit` and `pex-audit`.

- **Parasitic extraction.** This release fixes extraction for thick-oxide
  devices and IO cells. Stage 2 qualification of the complete extractor
  passed with zero stage failures. The corpus covered 707 layouts and
  5,527 complete sections. One layout used fallback extraction. The run
  also checked 20,879 groupings and 12,202 preservation cases.
- **Layout and circuit checks.** This release tightens DRC, LVS, Liberty
  parsing and timing checks. It improves Monte Carlo interpolation across
  transistor lengths, analog sizing and replay, and static noise margin
  and readback sensing in the single-bank `v45_sram_kib` checks.
- **Running the tools.** First-run diagnostics are clearer. Command-line
  tools restrict where they write temporary files. Static checks cover
  module loading and isolation from the source tree.

The `pex-audit` test structures have no 3D field-solver baseline. The
64×32 SRAM layout shows placement only and remains unrouted. See the
[measurement limits](limits.md) and [check results](status.md).

Run `make kit-version VERSION=6.0 && make pdk` to build this release.
For an earlier kit, replace `6.0` with `4.5`, `5.0` or `5.5`.

## 5.5

This predictive release installs five measured records in
`models/lib/v55_receipts/`. See the [results and measurement limits](limits.md#release-55-evidence-cards).

- **Analog layouts.** Common-centroid pair matching, current mirror layout
  and cascode layout passed their checks at the typical corner.
- **Mixed-signal fault robustness.** In the zero-margin leave-one-seed-out
  check, 240 of 4,320 trials exceeded their own fault’s `[min, max]`
  calibration interval (2 extremes in each of 120 corner–fault cells).
  Of those 240, 58 fell outside every fault’s interval with overhangs of
  0.506–283.297 µV, yielding UNSUPPORTED. The other 182 fell inside another
  fault’s interval and counted as detected. Detection was 98.66% (4,262/4,320),
  with zero false alarms and zero threshold misses. All 7 negative controls
  passed, as did Icarus Verilog cycle parity on all 1,024 codes. The current
  stimuli left 27 fault pairs indistinguishable. Release 6.0 plans to correct
  the leave-one-seed-out margin and remeasure with stimuli that distinguish
  those pairs.
- **Timing tables.** The audit passed for 1 routed-SI case (`metal1 L50 tt`) and 1 sequential LVF case (`DLH_X1 tt`). The current consumer excludes 71 of 106 LVF records, all combinational, including 4 with negative values tracked for 6.0.

Run `make kit-version VERSION=5.5` and then `make pdk` to build this release.
The [version guide](guide/versions.md#which-release-am-i-using) covers
selection of the 4.5 and 5.0 kits.

## 5.0

A preview with predictive results. Complete check results are recorded in
[status.md](status.md), including three checks with known failures listed.
See the [limits](limits.md#release-50-compact-standard-cells).

- **Standard cells.** `make pdk` installs 56 cells with shared diffusion: the
  53 names of 4.5, and `CLKBUF_X4`, `FA_X1` and `SDFFR_X1`.
- **Timing libraries.** One file per corner under `liberty/v50/`, with
  seven-by-seven tables over 2 to 120 ps and 0.5 to 128 fF. Each timing value
  starts from a settled state without earlier input history, so early (hold)
  timing gives no lower bound. In a fast-corner spot check, `XOR2_X1` was
  3.0 ps (6%) faster than its table value. The 4.5 minimum libraries cover
  history-aware early timing for their cells.
- **Timing model.** The 53 base cell tables come from the 4.0 tables in
  `liberty/v40/`, converted to ns, pF and pJ. The 4.0 tables used the
  [models from `models/lib/v40/`](limits.md#release-40-transistor-library-fit)
  in place of the default `libs.tech/ngspice/` models, and none of the 54
  [routed 4.0 timing cases](limits.md#release-40-routed-timing) passed the full gate.
- **Units.** The 5.0 files are in ns, pF and pJ, matching the installed 4.5
  files and unitless constraint files. The archived 4.0 files in `liberty/v40/`
  are in ps and fF.
- **Power tables.** The input pins `D`, `SI`, `SE` and `RN` of `SDFFR_X1`, `A`
  of `CLKBUF_X4`, and `A`, `B` and `CI` of `FA_X1` have no `internal_power`
  table of their own. Clock-pin power of `SDFFR_X1` and the output switching
  energy of the three cells are characterized.
- **Routed timing comparison** on 20 paths of three designs
  ([table and limits](limits.md#release-50-evidence-cards),
  records in `models/lib/v50_receipts/`). `fracn` passes with 8 judged paths,
  simulated minus late arrival from -5.67 to +15.49 ps. `ramp_ctrl` passes with
  8 judged paths, from -17.94 to +0.92 ps. `sram_ctrl` is inconclusive: 1 of
  4 paths is judged and 3 cross the memory macro. Passing means within 10% of
  the static arrivals. The records do not name the timing libraries used, so
  they do not qualify the 5.0 files. SHA-256 of the combined card:
  `c8e4c80198d7083dcf4a2c26d9ddc045024a4d2cdd65915962df2bdae685ebf2`.

`make kit-version VERSION=4.5` followed by `make pdk` builds the 4.5 kit.
This checkout accepts `VERSION=4.5` and `VERSION=5.0`. To build
`VERSION=4.0`, use a 4.0 checkout.

## 4.5

`make pdk` installs the files of the 4.0 kit, labelled 4.5, plus three sealed
result records in `models/lib/v45_receipts/`, the benches that produced them and
the files those benches import. All results are predictive pre-layout simulations in ngspice 44.2
and are not part of `make check`.

- **10-bit split-DAC SAR converter**
  ([bench](../generators/mixed/v45_sar10b.py),
  [record](../models/lib/v45_receipts/sar10b_summary.json)). At the tt, ss and
  ff corners, ENOB is 9.98, 10.03 and 10.01 bits and SFDR is 73.9, 72.6 and
  73.5 dB. Maximum INL/DNL is 0.16/0.25 LSB at tt, and below the roughly
  0.25 LSB ramp step at ss and ff. Inverting the largest capacitor leaves
  0.91 bits at each corner. Switches and conversion logic are idealized and
  there is no noise or mismatch, so these are not achievable performance figures.
- **Banked SRAM core**
  ([generator](../generators/sram/v45_sram_kib.py),
  [record](../models/lib/v45_receipts/sram_kib_summary.json)), at the typical
  corner, 1.0 V and 27 °C. For 64 × 16 and 128 × 64, row enable to a 50 mV
  read differential takes 80.91 and 84.32 ps, a write takes 82.05 and 86.24 ps,
  read noise margin is 170.34 mV and standby leakage is 4.78 and 38.27 µA.
  Slower wordlines and a weak write driver are rejected at both sizes. The core
  has no sense amplifier, layout or timing library.
- **Substrate isolation**
  ([check](../checks/mixed/v45_dnwell_sub.py),
  [record](../models/lib/v45_receipts/dnwell_sub_summary.json)). From 10 MHz to
  1 GHz at the nominal bias, minimum isolation is 21.86 dB for the p-substrate
  path, 38.74 dB with a guard ring and 46.44 dB with a deep n-well. The guard
  ring still has the smaller peak disturbance during switching, 18.40 mV
  against 20.41 mV. The coupon is a lumped circuit of project values, not an
  extraction of a layout.

Rerun a bench from the top of the source tree or the installed kit. The
benches need Python 3.12 or later, NumPy, SciPy and ngspice 44.2.
In the installed kit, set `TOOLS_PREFIX` to the absolute path of the tool
installation. The installed copies of `examples/analog/schematic.py`,
`tools/clkbuf_handoff.py` and `tools/release_closure.py` hold only the
functions the benches use. The substrate check has no command-line entry point,
so call its `main` function.

Save results in a new private directory outside the installed kit. Writing
files inside the kit invalidates its inventory and changes its digest.
If you set `TMPDIR`, make sure it points outside the kit before running
`mktemp`. Run the commands in the same shell so they share `$OUT`.

```sh
OUT=$(mktemp -d)
chmod 700 "$OUT"
python3 -B generators/mixed/v45_sar10b.py simulate --corner tt --out "$OUT/sar10b-tt.json"
python3 -B generators/sram/v45_sram_kib.py simulate --size 128x64 --out "$OUT/sram-kib"
python3 -B -c 'from checks.mixed.v45_dnwell_sub import main; raise SystemExit(main())' simulate --out "$OUT/dnwell.json"
```

See the [4.5 circuit bench limits](limits.md#release-45-circuit-benches).

## 4.0

`make pdk` installs the nominal and corner model libraries
`models/lib/v40/zpdk45_v40.lib` and `models/lib/v40/zpdk45_v40_corner.lib`,
three-terminal passives, and the technology records `tech/pvt.json`,
`tech/package.json`, `tech/substrate.json` and `tech/variation.json`.
The core suite has 60 checks.

- The six transistor families use BSIM4.8 with `capmod=2` and `xpart=0.5`.
  Gate-driven source and drain capacitances agree at the tested biases.
  Driving source or drain can give unequal gate-charge derivatives in this
  model form. See `models/lib/v40/model_form_limits.json` for the
  family results. The accompanying `default_dominance_ledger.json`
  records the dominant defaults for a 1 µm channel length, with zero undeclared at that length.
  The six model cards pass 21% to 86% of their fit target rows, with the
  nMOS and pMOS thick-oxide cards passing 158 of 491 and 104 of 491 rows,
  respectively (see the [fit record](../models/lib/v40/m1_reseal_handoff.json)
  and [limits page](limits.md#release-40-transistor-library-fit)).
- `generators/digital/stdcells/euler_v2.py` generates diffusion-shared cells.
  The three additional Liberty files in `liberty/v40/` each hold the same 53
  `euler_v2` cells, one file per corner (159 cell entries in all). The 47 cells
  with timing arcs have measured seven-by-seven tables in every corner; the
  three fillers, the tap cell and the two tie cells have none. The tables extend to
  128 fF load and 120 ps slew, with `internal_power`, two-dimensional setup
  and hold tables and cell-internal extraction.
- `tools/m2_rtl_pnr_proof.py` checks post-route timing in OpenSTA using SPEF
  across three wire corners and three process, voltage and temperature corners.
  The 54 measured cases cover `sram_ctrl`, `ramp_ctrl` and `fracn` with 0 and
  4 sequential pad sites. All 54 have 0 router violations, no double counting
  and positive setup slack, but none passes the full gate. The gate requires
  extraction to be accepted and four limits to hold: 10% truncation, 0 ps hold
  slack, 120 ps transition and 128 fF load. The limits are unchanged.
  Extraction is accepted only if truncation stays within 10% and every
  per-net capacitance estimate stays within its computed bounds. It was
  rejected in all 54 cases. All nine `ramp_ctrl` cases with 0 pad sites meet the
  truncation limit and extraction was still rejected; five of them also exceed
  the transition limit and the other four meet all four numeric limits.
  `sram_ctrl` (43 nets) fails truncation and hold in every case. With 0 pad
  sites its worst truncation is 38.039% and its hold slack ranges from -50.3 to
  -24.4 ps. With 4 pad sites the worst truncation is 25.805% and hold slack
  ranges from -45.4 to -22.5 ps. The
  [limits page](limits.md#release-40-routed-timing) lists the other designs.
- Use `tools/zpdk45_mc.py` for deterministic Monte Carlo sampling and
  `tools/zpdk45_cosim.py` for mixed-signal co-simulation.
  `checks/mixed/counterfactual_f0.py` compares simulations to attribute
  changes in the F0 result. The `res_poly_hr` resistor and `cap_mom_v40`
  capacitor PCells both include a substrate terminal.

See the [model and flow limits](limits.md) and [product decisions](decisions.md).

## 3.0

`make pdk` installs the same base 650-file kit as in 2.2. `make check`
runs the 60 core checks. See the [check results](status.md) for this
checkout. The following predictive tools run separately from the installed
kit and the core checks.

- The [SRAM timing comparison](../tools/sram_reduction_equivalence.py)
  checks reduced simulation paths against full extracted 8×2 and 8×4 SRAM
  circuits. The comparisons cover the typical corner and the skewed
  fast-nMOS/slow-pMOS and slow-nMOS/fast-pMOS corners. The [product decisions](decisions.md)
  give the acceptance bands for timing, voltage and energy.
- The [metal-fill test-structure tool](../tools/pex_sparse_schur.py)
  recomputes the resistance-capacitance network of a built-in 100 µm,
  three-wire test structure. A sparse two-dimensional field solver works
  on slices of the structure, accounts for floating fill, and supplies the
  capacitances used in the network reduction. The geometry is built into the
  tool, which has no arbitrary layout reader. The calculation omits 3D end
  effects.
- The [tiled SRAM compiler](../tools/sram_tiled_compiler.py) generates
  physical, SPICE and Verilog views for small memories from 16×4 through 32×8.
  A characterized Liberty timing library is deferred.
- The [Monte Carlo tool](../tools/mc_yield_sensitivity.py) estimates
  yield sensitivity under Pelgrom local mismatch and global process variation.
- The [vertical PNP and bandgap tool](../tools/pnp_bandgap.py) generates
  predictive vertical PNP layouts and simulates a bandgap voltage reference.
  The closed-loop simulation uses an unfitted stand-alone vertical PNP model
  and a behavioral amplifier.
- The [noise and supply tool](../tools/noise_transient_ir.py)
  checks noise models in ngspice and synchronizes current draws to circuit
  activity to simulate transient voltage drop on multiple rails at once.

## 2.2

`make pdk` installs the same base 650-file kit as in 2.1. `make check`
runs the 60 core checks. See the [check results](status.md) for this
checkout. The following tools run separately from the installed kit and
its core checks.

- [Mirrored standard-cell rows](../tools/mirrored_block_closure.py)
  use half-width rails that join at shared row edges. The layout examples
  check row and macro-edge taps, [diagonal abutment](../tools/integrated_closure.py)
  and [voltage drop and electromigration](../tools/mirrored_flow_ir_em.py)
  on a representative power grid.
- [Utility cells and scan insertion](../tools/utility_cells.py)
  cover integrated clock-gating cells, antenna diodes, decoupling capacitors
  and hold-delay cells. A separate example supplies the scan views for
  tool-driven insertion. The installed Liberty files retain their existing
  scan support for explicit instances.
- [Timing characterization](../tools/multicell_fast_harness.py) tests
  shorter transient windows and starting the timing search from nearby
  results. It compares against full simulations across different kinds of
  cells, timing paths and corners, including setup and hold at all three
  corners. The installed timing tables continue to use their existing data.
- [SRAM layout checks](../tools/sram_tile_invariance.py) verify that the
  full-width rail layout, netlists and interface definitions for the SRAM
  tiles stay unchanged as mirrored rows are added to the cell generator.
- [OpenRCX rules](../tools/openrcx_rules.py) are compared with the kit's
  native extraction on routed examples and write a separate SPEF file.
  The generator uses `DIAGMODEL OFF` and is qualified only for isolated
  minimum-width wires and 1×/1× minimum-width via routes with arms 128 wire
  widths long.
  With the model off, total capacitance for parallel wires reads up to 56%
  low on adjacent layers and 14% to 31% low two layers apart against native
  extraction. On the responsive diagonal test pairs at the typical corner,
  it reads 8.5% to 44% low against the field-solver reference. Other via routes
  read up to 22.5% low in capacitance, and wider wires use the minimum-width
  resistance table. Use native extraction for these cases. See the
  [standalone OpenRCX limits](limits.md#version-22-standalone-openrcx-rules-limits).

  The [`DIAGMODEL ON` investigation](../tools/openrcx_diagmodel.py)
  failed qualification with the outcome `negative_binary_additive_cgnd`.
  On responsive parallel wires at the typical corner, OpenRCX added coupling
  to the unchanged ground capacitance and read total capacitance 16.19% to
  26.49% above the field-solver reference. The bias ranged from 17.56% to
  26.11% at the min and max corners. The tested partial overlaps and
  perpendicular crossing produced zero cross-net coupling with all three
  rule variants. With `DIAGMODEL ON`, the aligned coupon with a wider upper
  wire reads mutual capacitance 12.96% low against the field-solver reference.
- [Analog parasitic extraction](../tools/analog_pex_ext.py) adds test
  structures for multi-finger MOS transistors, poly resistors, MOM capacitors
  and interconnect from metal1 through metal6.

## 2.1

`make pdk` installs the same base 650-file kit as in 2.0. The 60 core checks
remain in `make check`. See the [check results](status.md) for this checkout.

The source tree adds an [artifact dependency ledger](../tools/artifact_ledger.py),
batched cell DRC and LVS, and a check runner that adjusts to available
process slots. A standalone [device qualification matrix](../checks/models/qualification_matrix.py)
records which device cases are covered. Separate checks cover
[wire-capacitance correlation](../tools/pex_correlation_ladder.py),
[multidomain power electrical rules](../checks/lvs/power_erc.py) and a
[four-terminal Kelvin interconnect coupon](../checks/pex/kelvin.py).
These tools and standalone checks are available from the source tree.

The high-threshold and thick-oxide libraries in `models/fit/v21_temp/`
cover −40 °C to 125 °C for one nominal geometry per family at the typical
corner. The libraries shipped in 1.2–1.6 are preserved byte-for-byte.
At 27 °C, the published devices reproduce the shipped DC results exactly,
and each family reproduces its shipped inverter switching voltage.
At −40 °C the default ngspice minimum conductance of `gmin = 1e-12 S`
sets the off-current floor for the thick-oxide pair.
See the [measured limits](limits.md#version-21-typical-corner-temperature-models)
and [product decisions](decisions.md) for the scope of the predictive checks
and the project targets.

## 2.0

`make pdk` installs the same base 650-file kit as in 1.7. The 60 checks
in `make check` cover that base kit. See the [check results](status.md)
for this checkout.

The source tree adds generators and standalone verification scripts outside
`make check`. The [`tools/single_die_closure.py`](../tools/single_die_closure.py)
tool runs four stages and checks the resulting files and reports.

1. `floorplan` checks design rules and bus connectivity on a separate abstract
   480 × 480 µm banked IO floorplan with placeholder block outlines.
2. `die_lvs` checks the assembled 1200 × 600 µm die with DRC and compares the
   dual-domain layout against both the generated and independent mixed netlists
   in LVS. The abstract floorplan and routed die had zero non-density DRC
   violations. Both reports record density warnings.
3. `power_ir` checks a separate representative 480 × 255 µm wide-trunk supply
   grid for resistance and IR drop at the `low`, `typ` and `high` wire resistance
   corners. It uses project-assumed peak currents of 5 mA core, 10 mA IO and
   0.5 mA analog. At the high-resistance corner the grid paths are 0.66 Ω analog,
   4.17 Ω core supply, 3.07 Ω core return, 2.87 Ω IO supply and 2.84 Ω IO return.
4. `ldo_coupled` simulates transient droop and loop stability using the kit's
   stand-alone extracted low-dropout regulator layout at the high wire RC
   corner and the representative grid's high-corner resistance estimates.
   The simulation includes a constant 5 mA core background load. The nine cases
   combine three transistor and temperature corners with three capacitor series
   resistances. With a 200 pF external output capacitor and 100 ns load ramps
   between 5 and 50 µA, phase margin was at least 66.0° (measured minimum
   66.09°). The comparator supply pin relative to local `VSS` stayed within
   8.35 mV of 0.750 V. The measured maximum deviation and its static component
   were both 8.343 mV at the stated precision.

The [assembled die](../examples/mixed/single_die/assemble.py) uses 0.14 µm
minimum-width metal5/metal6 for top-level supply wires, with single-cut vias.
At the high-resistance corner, the top-level `VDD_ANALOG` path is about 537 Ω.
At block supply pins, paths span 1,159–2,418 Ω on `VDDC` and 1,047–2,310 Ω
on `VSSC`. Across the 18 level-shifter pins on each core rail, the ranges are
805–2,709 Ω on `VDDC` and 791–2,599 Ω on `VSSC`. Level-shifter paths span
936–2,110 Ω on `VDDIO` and 1,016–2,000 Ω on `VSSIO`.
The supply paths range from about 0.5 to 2.7 kΩ and are too resistive to carry
the assumed supply currents. The controller has the lowest-resistance block
supply and return paths, which give more than 2 V of calculated drop at an
illustrative 1 mA core load. No IR-drop or coupled-regulator result applies to
the routed die.
[Resistance comparison and check limits](limits.md#single-die-assembly-and-supply-grid-limits-in-release-20)

Run the standalone checks with an installed kit and verify the resulting handoff.
Add `--run-controls` to exercise the handoff's fault controls during the run.

```sh
python -m tools.single_die_closure run --pdk build/pdk --out build/v20-closure
python -m tools.single_die_closure verify --closure build/v20-closure
```

These are predictive checks. Silicon validation, manufacturing sign-off and
electromigration sign-off are outside their scope.

## 1.7

`make pdk` installs the same base 650-file kit as in 1.6, and the 60 checks
in `make check` cover that base kit. See the [check results](status.md)
for this checkout.

The source tree adds generators, the converter verification tool
(`tools/converter_closure.py`), and standalone verification scripts
outside `make check`. They assemble and check the four-bit mixed-signal
converter in an active banked IO ring. The flow covers a compact two-row
extracted comparator, propagated-clock static timing analysis for the ramp
controller, dual-domain die LVS, and closed-loop post-extraction transient
simulation. The die uses converter-private conditioned copies of `IO_UP`,
`IO_OUT_IO` and `IO_IN_IO` in place of the 1.6 library cells. The `IO_UP`
level shifter includes kickback and slew conditioning.

The full ten-input sweep of the extracted 720 × 600 µm die used a behavioral
ramp source at the typical transistor corner (`tt`), with `typ` wire RC, 25 °C, 1.0 V on
`VDDC` and 1.8 V on `VDDIO`. The transient check uses a [0.1 mV terminal comparison allowance](decisions.md#dual-domain-converter-terminal-comparison)
for small capacitive feedthrough above the rated terminal limit. The
supply limits remain strict.

Only 0.550 V and 0.625 V passed, returning codes 7 and 9, respectively.
In the pre-layout single-supply converter simulations, both slow and fast
corners returned codes 3 and 5 at the same inputs. The passing slice used
`--vin-slice 0/5 --pex-corners typ`. The other eight inputs failed
in the full sweep (`--vin-slice 0/1 --pex-corners typ`), which exited with
status 1. At 0.70 V and 0.775 V the core reached codes 11 and 14,
respectively, but `pad_done` had an unsettled logic level at 65.5 ns.
At 0.93 V and 0.95 V the core reached code 15 and `pad_done` failed the
same logic-level check at 65.5 ns.

The ramp enable reached 0.9 V at the pad 26,062.67 ps into the run, about
10.6 ns (four clocks) after the start edge. The ramp started at that crossing.
The delay put ramp equality after the last countable clock edge at
0.85, 0.8577, 0.875 and 0.91 V. The simulation timed out at code 15 at
all four inputs, failing the timeout criterion for inputs below 0.92 V.

The converter-local output pad series resistor was lengthened from 40 µm
to 46 µm to move the comparator transition off the sampling edge at 0.550 V.
The extracted output pad tested on its own had 24 ns rise and 19 ns fall
times into 2 pF.

The extracted die drew 1.98 mA from `VDDIO` at idle. The local IO and core
grounds differed by 0.21–0.28 V DC with both ground pads at 0 V. Local
`VDDIO` was 1.67–1.70 V and the `IO_UP` output-low level was 0.24–0.31 V.
Extraction omitted substrate capacitance for 42.9 mm of poly resistor bodies
and a conductive substrate path between the IO and core ground domains.
The extracted core clock peaked at 0.86–0.96 V and took 654–884 ps to rise
from 20% to 80%. Static timing analysis assumed an 80 ps rise time at the
core clock input and an 8 fF load at each controller output. Extracted
wire capacitance touching each controller output is 32–41 fF, including
mutual capacitance. See the
[dual-domain converter limits](limits.md#dual-domain-converter-limits-in-release-17)
for the extraction assumptions and the separate comparator results.

## 1.6

Release 1.6 includes everything in 1.5. `make pdk` installs the same base
650-file kit, and the 60 checks in `make check` cover that base kit. The `io`
check exercises the base 1.0 V IO pads and runs the base banked-cell checks.
See the [check results](status.md) for this checkout, the [limits](limits.md)
for known failures, and the [decisions](decisions.md) for the banked IO
electrical scope and OpenSTA readback allowances.

The source tree adds [an active banked IO pad ring](../generators/io/README.banked.md)
with a 1.0 V core and 1.8 V IO, along with standalone verification scripts
outside `make check`. The tools and checks cover wide-strap clamp-diode supply
returns, active ring assembly in OpenROAD, mixed-voltage LVS and routed
parasitic extraction. Generate the banked cell library with
`python -m generators.io.active --out build/io-banked`.

| Cells | Generated views |
| --- | --- |
| `IO_IN_IO`, `IO_OUT_IO`, `IO_BIDIR_IO`, `IO_UP`, `IO_DOWN` | GDS, LEF, CDL, SPICE, Verilog, Xschem |
| `IO_IN_C`, `IO_OUT_C`, `IO_BIDIR_C` | GDS, LEF, CDL, Verilog, Xschem |
| `IO_VDDC`, `IO_VSSC`, `IO_VDDIO`, `IO_VSSIO`, `IO_ANA_C`, `IO_ANA_IO` | GDS, LEF, CDL, Xschem |
| Corners, fillers, breakers and rail clamps | GDS, LEF, CDL |

No banked IO Liberty (`.lib`) file is checked into Git or installed by default
with `make pdk`. Build and characterize banked IO Liberty from the source
tree with `generators/io/liberty_v16.py` and `tools/io_v16_pex_plan.py`.
Verify closure with `tools/banked_io_closure.py`. The default mode uses
synthetic analytic timing. Real extracted/STA timing requires all four inputs
(`--liberty`, `--characterization`, `--extracted` and `--sta`).

At 25 °C, the source-tree tools characterize predictive IO Liberty timing
tables from routed extraction netlists using typical transistor models. Wire
resistance and capacitance use a 27 °C extraction reference at the typical,
low and high RC corners (`tt:typ`, `tt:min` and `tt:max`). Verification
includes OpenSTA readback and ngspice waveform comparisons at points between
table entries. The banked IO switching checks and Liberty characterization
use the loaded-AC thick-oxide model only at 25 °C and the `tt` corner. This
predictive use does not qualify the model for transients. Its scope allows
`0 < VDDC <= 1.0 V` and `0 < VDDIO <= 1.8 V`, with thin-oxide terminal
voltage differences limited to 1.1 V in magnitude. Thick-oxide process corners,
elevated temperatures and ESD ratings remain out of scope.

The `checks/io/dual_domain_switching.py` script is an early schematic switching
prototype outside Release 1.6 verification. It expects the 1.2 DC-only
thick-oxide model and does not run against a 1.3-or-later installed kit.
In the recorded 27 °C DC-only run, the prototype failed its thin-oxide
voltage-peak and `IO_BIDIR_IO` pull-down drive checks. The peaks were
1.206 V on `IO_DOWN` and 1.200 V on `IO_IN_IO`, above the 1.1 V limit.
With the installed loaded-AC model, `IO_IN_IO` still exceeded the 1.1 V
limit, reaching 1.101 V at both 25 °C and 27 °C. The prototype's transient
figures are unqualified for timing sign-off.

## 1.5

In Release 1.5, `make pdk` installs the same base 650-file kit as in 1.4,
including `ZPDK45_SRAM_4X2` and the 53-cell timing libraries. The installed
timing libraries omit internal power. See the [limits](limits.md).

The 60 checks in `make check` cover the base kit. The new flows described below
use source-tree tools and standalone verification scripts outside `make check`.
See the [check results](status.md) for this checkout.

The repository does not pre-package the `ZPDK45_SRAM_8X2`, `ZPDK45_SRAM_8X4`,
or `CLKBUF_X4` Liberty views or the power-annotated standard-cell libraries.
The default `make pdk` leaves those views out of the installed kit. Use the
source-tree tools below to build and characterize them.

The banked SRAM characterization, release and installation tools
(`tools/sram_a2_release.py` and `generators/sram/`) can build and install six
Liberty views per macro into a built kit alongside `ZPDK45_SRAM_4X2`.
`ZPDK45_SRAM_8X2` has 8 words × 2 bits, and `ZPDK45_SRAM_8X4` has 8 words × 4 bits.
Each macro has `min` and `max` views at the `tt`, `ss` and `ff` corners.
See the [SRAM views guide](guide/sram-views.md) for the four-word macro.

The digital power characterization tools (`generators/digital/power/`) can
produce separate copies of the timing libraries with power data added for
the 53 standard cells and the `CLKBUF_X4` prototype SRAM clock driver, and
`tools/clkbuf_handoff.py` verifies and seals the `CLKBUF_X4` handoff. The
default `make pdk` timing libraries include cell leakage but omit internal power.

Native routed digital SPEF extraction (`generators/digital/rcx/`) uses the `low`,
`typ` and `high` wire corners, which the controller check maps to the `min`,
`typ` and `max` SPEF corners, respectively. The routed SRAM controller example
(`examples/digital/sram_ctrl/`) has standalone routed-power and routed-SPEF
verification scripts. A separate prototype (`checks/digital/scan_insertion/`)
checks scan insertion.

## 1.4

The 1.4 suite with the pinned tools covers 60 checks. In the release check run,
57 passed and three passed with known failures. See the [check results](status.md)
for this checkout and the [limits](limits.md) for known failures.

Release 1.4 includes the loaded AC checks from 1.3
and adds predictive wire resistance and capacitance corners, extraction for
saved analog layouts and routed LVS for isolated thick-oxide transistors.
The [spiral inductor guide](guide/spiral-inductor.md#select-a-wire-corner-after-layout)
shows how to select a matching winding resistance. The
[regulator example](guide/ldo.md) compares schematic and extracted results
across transistor, temperature and wire corners.

## 1.3

Release 1.3 includes everything in 1.2. The 1.3 suite with the
pinned tools covers 51 checks. In the release check run, 48 passed and three
passed with known failures. See the [check results](status.md) for this
checkout and the [limits](limits.md) for known failures.

Release 1.3 adds predictive settled loaded-AC checks in the typical `tt` section for nMOS and pMOS
`gm`, `gds`, `Cgs`, `Cgd` and drain-junction `Cdb` at 100 kHz, 300 kHz and 1 MHz.
Qualification covers 25 °C (loaded AC) and 27 °C (DC) only, with no temperature sweep,
process corners or mismatch. The AC drain load is 500 Ω ∥ 1 pF to a 0.85 V return at AC ground.
Keep nMOS B at ground and pMOS B at the 1.8 V IO rail. Tie B to S for zero source-to-body bias
or use separate wiring at the listed bias points.
The separate DC bench uses two 500 Ω arms and a 100 Ω differential termination.
The checked tied nMOS example at `V_DS = +1.80 V` uses 12 units of W = 1000 nm and L = 180 nm
at +250 µA each for +3000 µA total. The paired 27 °C minus 25 °C `gds` screen allows
`|residual| ≤ 1.05` only for 18 rows at 3000 µA bank current magnitude and zero source-to-body bias.
All other rows and quantities retain the strict bounds.
See the [checked thick-oxide limits and bank example](limits.md#thick-oxide-loaded-ac-in-release-13).

## 1.2

Release 1.2 includes everything in 1.1. The complete 1.2 run with the
pinned tools covers 51 checks. Of those, 48 passed and three passed with
known failures listed in the [check results](status.md) and [limits](limits.md).

Metal fill, DRC, LVS, parasitic extraction and the digital flow now run
without a time limit by default. Use `--timeout SECONDS` to set one.

The kit adds a square spiral inductor, `ind_spiral`: a KLayout PCell with a
metal10 winding and a metal9 underpass, an Xschem symbol, layout-versus-
schematic support and a SPICE model in its own library,
`zpdk45_inductor.lib`. The model gives the coil's DC resistance and its
inductance, summed from the partial inductances of its drawn segments, as a
series resistor and inductor; its `typ`, `high` and `low` sections are
identical. It has no winding capacitance or substrate loss. It is a
prediction with no measurements.
[Place and simulate a spiral inductor](guide/spiral-inductor.md)

The kit adds two guarded thick-oxide transistor models, `nfet_thkox_x` and
`pfet_thkox_x`, and their Xschem symbols. They cover selected steady DC
voltages at a nominal 1.8 V and 27 °C in the `tt` section. The loaded DC
declaration gives the limits for simulating a source away from its rail
with the body still on its rail. The loaded checks solve both polarities of
a resistive load with a 0 V or 1 V latch input.
The KLayout layout cells strap the source to the local body tap in the
default tied placement. If the device reference lists separate-body
placement, you can wire the source and body independently. The installed
KLayout design-rule checks cover the width, spacing and gate enclosure of
the thick-oxide marker. Mixed layout-versus-schematic comparison (LVS)
compares saved masks with four-pin CDL in drain, gate, source and body
order. Routed LVS and parasitic extraction (PEX) refuse thick-oxide layouts
whatever the body placement. See the device reference for the selected
kit's placement choices.
[nMOS device reference](guide/reference/devices.md#nfet_thkox) ·
[pMOS device reference](guide/reference/devices.md#pfet_thkox) ·
[Loaded DC declaration](../devices/thkox/loaded_range.json)
See the placement and mixed LVS steps in the [thick-oxide placement guide](guide/thick-oxide.md).

The models are predictions fitted at 27 °C. The project chose the absolute
threshold voltages and drive currents. There are no measurements of this
pair at 1.8 V. [Model limits](limits.md#thick-oxide-transistors)

## 1.1

- **Use high-threshold transistors.** The kit adds `nfet_hvt` and `pfet_hvt`
  with the core devices' geometry and terminals and a higher threshold
  magnitude set by the project. Checks cover the installed ngspice models
  and Xschem symbols, the threshold marker in KLayout and layout-versus-
  schematic comparison that distinguishes the two threshold families. The
  installed inverter example shows lower leakage and longer switching
  delays for the high-threshold pair at the tested load. The high-threshold
  models are qualified only at the typical corner, 1.0 V and 27 °C.
  [Compare the inverters](guide/hvt-inverter.md) ·
  [High-threshold model limits](limits.md#high-threshold-transistors)
- **Route a digital core with LibreLane.** The kit supplies a movable
  configuration for LibreLane 3.0.17 and the standard-cell library. The
  counter, divider, ramp controller and fractional-N controller passed
  placement, routing, timing, design rule and layout-versus-schematic checks.
  The flow covers single-clock standard-cell cores and uses wire resistance
  and capacitance estimated from placement for timing.
  [Route a core design with LibreLane](guide/librelane.md)
- **Check noise in the standard-threshold transistor models.** The noise
  report gives simulated flicker noise, white noise and the frequency where
  they are equal. The checks compare 136 cases with calculations from the
  model equations. The results are predictive and there are no measured
  noise data for this process.
  [Core MOS noise results](mos-noise.md#what-the-comparison-checks) ·
  [Model library guide](guide/reference/models.md)
- **The standard-threshold fit skips the ngspice startup script.** With
  `-n` alone, ngspice 44.2 still looks for `spinit` and runs it if found.
  The 1.0 fit records did not describe the lookup. The pinned tools supply
  no script, and 1.0 replays reported it missing. The fit launcher now uses
  `-Dno_spinit`. A test script confirmed the lookup was disabled, and replay
  measurements matched. The shipped card and fit values are unaffected.
  [Fit read log](../models/fit/log/shipped/read-log.md#11-verification-reads) ·
  [Pinned tool setup](guide/install.md)
- **Use a four-word SRAM.** Instantiate `ZPDK45_SRAM_4X2` for four two-bit
  words with one rising-edge read/write port. The kit installs Verilog for
  functional simulation and a Verilog black box for synthesis, GDS for
  layout, CDL for layout-versus-schematic comparison and block LEF for
  OpenROAD. Liberty comes in early and late timing pairs at the typical
  (TT), slow (SS) and fast (FF) corners.
  Checks covered layout rules, circuit agreement and OpenROAD pin access.
  Verilog readback matched transistor simulations.
  Predictive routed simulations support up to 4 fF of total load per
  output bit, including the wire. Read data must settle within 700 ps of
  the rising clock edge. Consecutive reads set the Liberty minimum clock
  periods, which round up to 701 ps at TT and FF and 780 ps at SS.
  `CLK` loads its driver by about 22 fF (21.79 fF at TT, 21.57 fF at SS,
  22.02 fF at FF), above the 16 fF maximum for standard-cell outputs with
  characterized drive (`TIEHI/Y` and `TIELO/Y` have no rating), and release
  1.1 has no characterized kit driver for this load.
  The limits page gives the clock pulse widths, write-only periods and
  the conditions used to measure setup and hold.
  [Instantiate and time the SRAM](guide/digital-flow.md#use-an-explicit-sram-instance) ·
  [SRAM timing limits](limits.md#sram-read-timing)

## 1.0

ZPDK45 is an open, predictive process design kit for planar 45 nm CMOS
with analog, digital and mixed-signal design flows. There is no foundry
or silicon, so the kit has no silicon comparison, is not for manufacturing
and makes no sign-off claim. It works with the open-source tools ngspice,
Xschem, KLayout, netgen and OpenROAD ([project overview](../README.md)).

### What you can do

- **Draw and simulate an analog circuit.** Use Xschem symbols and ngspice
  libraries for nMOS and pMOS transistors, poly resistors, metal capacitors
  (MOM), MOS varactors and diodes. The transistor libraries offer BSIM4 models
  with process corners, temperature and local mismatch.
  [Devices](guide/reference/devices.md) · [Model libraries](guide/reference/models.md)
- **Lay out and verify the circuit, then simulate it again.** Use KLayout
  parameterized layout cells and the metal1 through metal10 stack. Check
  design rules (DRC), compare layout with the schematic (LVS), and extract
  wire and via parasitics for simulation in ngspice. The extraction command
  is checked only on the inverter, current mirror and OTA examples and is not a general layout
  device recognizer. The guide walks through an operational transconductance
  amplifier (OTA).
  In the Python SPICE writer, `wire_model='complete'` selects the experimental
  model for parallel wire sections, which can include coupling between wires on
  different layers even when their projections do not overlap. The default
  wire model remains `present`.
  The finest-grid, whole-bus and layout corpus comparisons use the same
  solver with a finer mesh or a larger window to test the mesh and window
  choices. The panel calculations and extraction test structures provide
  independent comparisons.
  [Physical stack](guide/reference/stack.md) · [Analog walkthrough](guide/analog-flow.md) ·
  [Complete wire model limits](../generators/pex/README.md#experimental-complete-parallel-sections)
- **Try the digital flow.** Take a synchronous Verilog design through
  synthesis, placement, routing, DRC, LVS and static timing analysis. The
  kit includes OpenROAD platform files and standard cells with GDS layout,
  LEF placement and routing data, CDL circuit netlists and Liberty timing.
  The cell LEF includes gate and n-diffusion antenna areas. The digital flow
  and installed routing script can repair antenna violations with layer jumps
  after global routing and check the detailed route.
  The installed functional Verilog library, `libs.ref/zpdk45_std/verilog/zpdk45_std.v`,
  lets you simulate the logic of a gate-level netlist without timing.
  Each conditional XOR, XNOR and multiplexer arc has its own sense, so timing
  analysis can choose delay tables based on the other inputs.
  Before routing, hold repair uses the fast minimum library and targets 25 ps
  of estimated hold slack. The target is 14 ps for direct flip-flop-to-flip-flop
  data connections.
  Both targets are project values.
  The counter, programmable divider, fractional-N controller and ramp
  controller passed with the published libraries.
  The flow is meant for small synchronous designs. The flow command can exit
  with status 0 even when setup or hold slack is negative, so read its
  timing reports. The example checks enforce the slack criteria. Internal
  power is not characterized.
  [Digital flow](../generators/digital/README.md#rtl-to-routed-layout) ·
  [Counter](../examples/digital/counter4/README.md) ·
  [Divider](../examples/digital/divider/README.md) ·
  [Fractional-N controller](../examples/digital/fracn/README.md) ·
  [Ramp controller](../examples/digital/ramp_ctrl/README.md)
- **Add IO cells.** The `zpdk45_io` library has supply pads, an analog pad
  with two clamp diodes, input, output and bidirectional logic pads, a corner
  and two fillers for the 1.0 V core, with GDS, LEF, CDL and, for the logic
  pads, Verilog. Each supply pad links its plate to the core and to the ring
  rail through wide metal and via arrays (about 3.1 to 3.2 Ω to the core and
  1.9 Ω to the rail, computed from the drawn shapes; the project target is
  5 Ω). The pad openings and spacing are placeholder project values; DRC
  checks the cells against them, and a pad plate drawn alone can exceed the
  metal10 density limit.
  [IO cells](../generators/io/README.md) · [Signal pads](../generators/io/README.logic.md) ·
  [IO cell catalog](guide/reference/io-cells.md) · [Build a pad ring](guide/io-ring.md)
- **Assemble and check a die.** `tools/zpdk45_top.py` builds a die from a
  description: the pad ring with a port name per pad, blocks with their
  placement and orientation, and top nets as paths of horizontal and
  vertical segments through points you give. It writes the GDS, a netlist
  and a pad list. Check the die with `tools/zpdk45_drc.py` and with
  `tools/zpdk45_lvs.py` against the generated netlist. With `--reference` the
  assembler also runs LVS against a netlist you write from your intent and
  compares the number of supply pads. Only the comparison with your own
  netlist shows that the die follows your design.
  [Top assembler](../generators/top/README.md)
- **Follow a mixed-signal design to its die.** The example is a 4-bit
  single-slope converter: a comparator compares the input with an external
  ramp, and a routed digital controller counts clock cycles and returns the
  code. The whole converter with its pads is simulated at transistor level
  before layout, and its die is checked by DRC and LVS with deliberate
  faults. [Converter](../examples/mixed/converter/README.md) ·
  [Simulate the converter](guide/converter.md)
- **Use the guide from start to finish.** The guide now covers your own
  digital design, your own analog layout, the IO cells, a pad ring and the
  converter, and lists the exit codes of the commands. The guide check runs
  every command block in the guide except opening the tool container.
  [Guide](guide/README.md) · [Exit codes](guide/exit-codes.md)

### What was checked

The published 1.0 check inventory lists 49 checks. All passed with the
pinned tools. The run took longer than the 1,800-second budget.

| Group | What the checks show |
| --- | --- |
| Python tests | Assertions, parameter grids and repeatable samples exercise the kit without EDA tools. |
| Devices and models | Transistor checks cover convergence, physical behavior, junction capacitance and typical-corner targets (known failures, see the next section). Library and schematic checks cover parameter bounds, model selection and electrical behavior, including varactor charge and capacitance. |
| Layout and verification | KLayout opens the technology and layout cells. The checks exercise sampled device layouts, design rules, density, metal fill and circuit comparison, including deliberate faults. |
| Analog examples and extraction | Checks cover the inverter, current mirror, OTA and comparator (known failures, see the next section), the electrostatic solver and extraction test structures (known failures, see the next section). The guide check builds the kit, sweeps an nMOS, simulates the extracted OTA, routes the counter and the custom digital design, builds a pad ring, simulates one conversion and checks a custom analog layout. |
| Complete wire model | The check compares capacitances from the opt-in model for parallel wire sections with reference values on sampled layouts and exercises boundary cases and refusals. |
| Digital | Checks cover standard-cell views, technology LEF, timing tables and tool compatibility. Two platform test designs exercise placement, supply connectivity and routing across the signal cells. The example checks start from Verilog and cover routed layout, DRC, LVS and static timing. |
| IO cells and mixed signal | Checks cover the IO cells' views, DRC, LVS and clamp-diode simulations, the assembly of a die from pads and blocks with deliberate faults, and the transistor-level simulation of the 4-bit converter with its pads. |

A pass means the recorded expectations hold. It establishes no agreement
with physical measurements, and no check compares anything with silicon.

### Known limits and failures

- The typical transistor models meet 52 of the 56 transistor target
  measurements checked and miss 4, all project values. For
  long-channel devices, drain bias reduces the threshold magnitude too much
  in both nMOS and pMOS. The pMOS threshold magnitude is too low at high drain
  bias, and pMOS subthreshold current changes too slowly with gate voltage.
  [Transistor target limits](limits.md#model-limits)
- Corners shift threshold voltage by project values, not measured process
  spread. Use the checked `_x` transistor subcircuits and select one transistor
  and one passive section per run when both are needed. Direct `nfet_core` and
  `pfet_core` instances stay at the typical corner and bypass strict range,
  geometry grid and count checks. When sections define the same transistor
  subcircuit, ngspice keeps the first definition. When an `alterparam` and
  `reset` sweep tries a refused value, ngspice keeps the last good circuit.
  Both can exit with status 0, so read the simulator messages. Transistor
  gate capacitance in depletion and accumulation is not a checked quantity.
  For pMOS, it differs from a calculation based on the doping and oxide by
  well over 100% at the worst points. Use the MOS varactor as a capacitor.
  [Checked transistor instances](limits.md#checked-transistor-instances) ·
  [Library section selection](limits.md#library-section-selection) ·
  [Corner limits](limits.md#model-limits)
- Local mismatch checks exercise the simulator's random draws and multiplier
  behavior. They do not validate device-to-device variation against measured
  statistics, and the mismatch coefficients have no temperature dependence.
  The transistor models have fitted noise parameters and no noise check.
  [Mismatch checks](limits.md#passive-and-multiplier-checks) ·
  [Mismatch model](../models/mc/README.md#typical-corner-and-local-mismatch) ·
  [Noise coverage](roadmap.md)
- SPICE extraction is checked on metal1, metal2 and via1 in the flat,
  rectangular inverter, current mirror and OTA layouts. It needs matching
  design data. The extractor adds one extra square to wire resistance,
  measured from port centres, with no correction. The excess on the 50-square
  test wires is 2% against a 1% tolerance (a project value). This causes
  11 known failures among 66 extraction test structures. Substrate capacitance
  rests on unsourced project values for field-oxide depth and permittivity.
  For minimum-width isolated poly wires, the largest change in capacitance
  was about 30% in the four variations tried. Two older substrate test
  structures cannot be evaluated. With the default wire model, extracted
  netlists are unreliable for dense multi-layer routing, with wire capacitance
  totals up to 154% too high in the worst tested layouts. The default model
  omits coupling between
  layers where wires do not overlap. Extraction omits resistance below device
  pads, same-net capacitance and metal fill.
  [Extraction limits](limits.md#parasitic-extraction) ·
  [Metal fill limits](limits.md#metal-fill)
- A slanted shape on a layer used for device extraction can make LVS check
  the entire layer for each affected device. A single triangle on the well
  layer beside an earlier 2,935-cell fractional-N controller layout from the
  v0.5 preview caused the routed LVS command to time out.
  [Routed LVS limits](limits.md#routed-lvs)
- The inverter's DC output rises slightly near the rails, failing the
  requirement that it never rise as the input increases.
  [Analog example limits](limits.md#analog-examples)
- The published library has 53 standard cells, including taps and fillers,
  with seven-by-seven Liberty tables at typical, slow and fast corners. The
  kit installs six timing libraries. At each corner load the minimum library
  for early paths and the maximum library for late paths. The OpenROAD flow
  loads these pairs for timing reports. `SDFF_X1` is available for explicit
  instances. Automatic synthesis mapping excludes it, and tool-driven scan
  insertion requires a `test_cell` group, which the libraries omit.
  [OpenSTA and OpenROAD loading commands](guide/digital-flow.md#load-the-timing-libraries)
- Routed example timing uses the same nominal, placement-based wire resistance and
  capacitance at each corner. The estimate includes area and fringe
  capacitance on signal and clock nets. Routed-geometry extraction,
  explicit coupling between neighbours and wire RC variation are outside
  this estimate. A separate simulation bench checks cell table entries,
  with samples rerun by `make check`. The benches share the cell circuits,
  model libraries, corner voltages and temperatures, measurement conventions
  and Liberty reader, so the comparison tests the bench code and the table
  writer.
  In 288 sampled comparisons between grid indices, interpolated delay and
  transition values from the DC-start tables differed from independent
  simulations by up to 3.3% (median 0.16%).
  These comparisons have no acceptance bound.
  OpenSTA checks table use and reports example timing.
  No registered check compares routed timing with circuit simulation, and
  sequential timing has no comparison with measured devices or silicon.
  The routed timing limits give the slacks and electrical results measured
  for all four examples with the published pairs.
  [Cell inventory](limits.md#standard-cells-and-technology-lef) ·
  [Routed timing limits](limits.md#rtl-to-routed-layout) ·
  [Liberty limits](limits.md#liberty-characterization)
- The IO cells carry no qualification for electrostatic discharge, latch-up,
  bonding, probing or bumps; the clamp diodes are not electrostatic discharge
  protection, and the supply pads have no current rating. Their drive, delay
  and threshold values are simulation results at 1.0 V and 27 °C, not
  specifications, and the IO cells have no Liberty view.
  [IO cells](../generators/io/README.md) · [IO signal pad limits](limits.md#io-signal-pads)
- The converter is simulated at ten inputs from 0.55 to 0.95 V with one ramp,
  one 2.5 ns clock and an ideal supply, at the typical corner and 27 °C,
  before layout. It can return only the codes 3 through 14 and the timeout
  code 15, which inputs from about 0.92 V give. There is no claim of
  linearity, noise, metastability or speed. The die has no post-layout
  simulation and its top wires are not extracted. Its supply budgets cover
  the blocks' currents only. One supply pad pair feeds both the ring and the
  core, and in this bench the IO cells' own current peaks at about 10.6 mA,
  mostly from the output pads charging their 2 pF loads. The estimated
  added drop is about 34 mV using the full core-contact resistance. That
  drop has no budget.
  [Converter limits](limits.md#four-bit-converter-simulation)
- The top assembler does not route: you give each wire's path. LVS shows
  which circuit each named port connects to; the slot of each port comes
  only from the description, so compare the pad list with your bonding plan.
  The assembler does no timing across blocks, power analysis or
  electromigration check. Density warnings remain on the example dies (433
  on the converter die), and the fill command takes only flat layouts, so it
  does not apply to an assembled die.
  [Top assembly limits](limits.md#mixed-signal-top-assembly)

### How the transistor models were made

AI agents fitted the nMOS and pMOS models from BSIM4 defaults to the
project's [targets](../models/targets/README.md), and more than half of the
72 target rows are project values. The fit records list what the authors
read, and they also describe reads of results from an earlier private fit
that the project's own clean-room rule forbids
([fit records](../models/fit/README.md), [rule 4](../CONTRIBUTING.md#4-clean-room-models)).
Contamination from training data cannot be excluded
([training data statement](../README.md#model-training-data)).

### What you need

The recipe is for AlmaLinux 9 on x86_64 and downloads the pinned tools.
Use it for a native installation or a local container build. The kit
distributes the recipe without a prebuilt image or tool binaries. The kit's
licence does not cover the tools. If you build and redistribute an image,
you must meet the licences of the tools and their dependencies.
[Tool environment recipe](../env/README.md)
The kit commands require Python 3.12 or later. The host commands for getting
the tools require Python 3.9 or later. Start with [installation](guide/install.md),
then plot an [nMOS drain-current curve](guide/first-exercise.md).

### Licence and contributions

The kit uses the [Apache-2.0 licence](../LICENSE), with file licence
information in SPDX headers or [REUSE.toml](../REUSE.toml).
ZPDK45 has no affiliation with FreePDK45 and follows its public documentation
for rule values and the metal stack ([third-party attribution in NOTICE](../NOTICE)).

Follow the [contribution guide](../CONTRIBUTING.md) and include tests with changes.

### Roadmap

Release 1.0 passed the complete set of checks in the pinned tool environment
and completed the roadmap's IO cells, mixed-signal example and guide.
Release 1.1 added high-threshold transistors, LibreLane and four-word SRAM
views. Release 1.2 adds thick-oxide transistors, the spiral inductor and
tool commands with no time limit by default. See the [roadmap](roadmap.md)
for later work.
