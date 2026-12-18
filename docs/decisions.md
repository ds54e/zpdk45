<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Product decisions

- **Release 6.0 Monte Carlo current-factor mismatch.** Divide the Table 1
  `A_beta` values printed in %·µm by ten to reconcile the coefficient scale
  with Figs. 8b and 9 of 't Hart et al. (2020). The calibrated
  `A_beta_pct_um` is 0.56 / 0.74 / 0.95 for `nfet_core` and
  0.53 / 0.63 / 0.60 for `pfet_core`, at drawn lengths of 50 / 120 / 400 nm.
  The calibrated project values are 0.75 for `nfet_hvt`, 0.70 for
  `pfet_hvt`, 0.80 for `nfet_thkox` and 0.75 for `pfet_thkox`.
  The threshold mismatch coefficients (`A_VT_mv_um`) retain their original
  values. Selecting release 6.0 or later applies the calibration while
  preserving the earlier releases' frozen `tech/variation.json`,
  `models/lib/v40/zpdk45_v40_corner.lib` and `models/lib/zpdk45_mc.lib`.
  [Source paper](https://doi.org/10.1109/JEDS.2020.2976546)

- **Reduced-path SRAM equivalence bands (2026-12-03).** Reduced-path SRAM
  equivalence verification checks reduced transistor decks against flat
  extracted decks using closed-interval tolerances across all measured timing,
  voltage, and energy metrics:

  - Delay (`delay_ps`): `max(1 ps, 1%)`
  - Output transition (`slew_ps`): `max(1 ps, 2%)`
  - Timing constraints (`setup_ps`, `hold_ps`, `min_period_ps`,
    `min_pulse_width_high_ps`, `min_pulse_width_low_ps`): `1 ps`
  - Active, read, write, standby, off-state leakage, bitline, and input-edge
    energy: `5%`
  - Write margin and retention voltage (`write_margin_v`, `retention_v`): `10 mV`
  - Verdict agreement: zero false-pass disagreements (`false_pass_count == 0`).

  For word widths of four bits or more (such as `ZPDK45_SRAM_8X4`), the reduced
  deck must retain every bitcell on the active word line so active-row write and
  bitline-swing energy agrees with the flat deck (omitting two unprobed columns
  on `8x4` introduces a `-10.06%` energy bias versus `-0.081%` when retained).
  Calibration covers nominal `tt` at `27 °C` and skewed `sf`/`fs` corners at
  `25 °C` and `125 °C` with planted omission and skew-leakage controls. Any
  change to these bands requires a separate product decision.

- **Reduced-path SRAM constraint verdicts (2026-12-03).** Fine simulation
  probes measured a `-0.0781 ps` shift in the clock crossing across a boundary
  of the `0.944 ps` dyadic bisection grid. The `8x2` comparisons also showed
  single-leaf shifts in both directions (`±0.9746 ps`). A setup, hold, or clock
  comparison can pass when an endpoint changes verdict, provided a full search
  finds a reduced bracket within the frozen `1.0 ps` band and no reduced trial
  passes at `offset_ps <= flat_fail_ps - 1.0 ps`. Here `flat_fail_ps` is the
  failing endpoint of the flat bracket. Because both estimates are bisection
  midpoints, meeting the `1.0 ps` band places the continuous crossings less
  than two grid steps apart, a difference below `2 ps`. The summary counts
  flips at each endpoint. Fixed-stimulus trials still require verdict agreement and
  `false_pass_count == 0`. The SHA-256 sampling rate for the full-bisection
  audit remains `5%`, and any audit mismatch fails the check.

- **Version 3.0 standalone parasitic extraction (2026-12-05).** The
  [extractor](../tools/pex_sparse_schur.py) uses 2D finite-volume slices
  of a built-in three-wire structure on each of metal1 through metal4.

- **Version 3.0 standalone bandgap simulation (2026-12-05).** The
  [bandgap bench](../tools/pnp_bandgap.py) uses an unfitted vertical PNP
  model and a behavioral amplifier.

- **Version 3.0 standalone tiled SRAM compiler (2026-12-05).** The
  [compiler](../tools/sram_tiled_compiler.py) verifies physical tile and
  array assembly, DRC, LVS and behavioral views. Characterized timing and
  Liberty library generation are deferred.

- **Version 2.1 typical-corner temperature targets for high-threshold and thick-oxide transistors
  (2026-12-03).** The frozen project targets use six fit temperatures
  (−40, −10, 27, 40, 70 and 125 °C), four holdout temperatures
  (0, 60, 85 and 100 °C) and a diagnostic grid of −40, 25, 27, 40, 85,
  100 and 125 °C. Only 25 °C is exclusive to the diagnostic grid. The bounded
  fit varies `kt1`, `ute`, `at`, `ua1` and `ub1`. The project floors
  for the calculated saturation-velocity zero temperature are 150 °C for
  high-threshold and 350 °C for thick-oxide. The fitted values exceed
  750 °C and 400 °C, respectively.

  The project accepts these current ratios relative to the same device at
  27 °C. On-current decreases across the grid.

  | Temperature (°C) | High-threshold on-current | Thick-oxide on-current | Off-current, both families |
  | ---: | ---: | ---: | ---: |
  | −40 | 1.02–1.22 | 1.20–1.65 | 0.005–0.35 |
  | −10 | — | — | 0.02–0.55 |
  | 0 | — | — | 0.05–0.70 |
  | 27 | — | — | 0.99–1.01 |
  | 40 | — | — | 1.1–4.5 |
  | 60 | — | — | 1.5–12 |
  | 70 | — | — | 1.8–20 |
  | 85 | 0.84–0.97 | 0.78–0.96 | 2.5–35 |
  | 100 | 0.82–0.96 | 0.75–0.94 | 3.5–65 |
  | 125 | 0.80–0.95 | 0.72–0.92 | 5–150 |

  The default ngspice minimum conductance of `gmin = 1e-12 S` sets the
  off-current floor for `nfet_thkox` and `pfet_thkox` at −40 °C. Lowering it requires
  resealing the targets. The first contract version covers one nominal
  geometry per family at the typical corner. The next contract version
  will address holdout checks at other geometries, the slow and fast
  corners, and numeric zero-temperature-coefficient targets at the slow
  corner.

  `models/fit/v21_temp/zpdk45_hvt.lib` qualifies the bare `nfet_hvt` and
  `pfet_hvt` models directly. The `_x` subcircuits in `models/lib/zpdk45_hvt_x.lib`
  embed their own model cards and continue to use them even when the version 2.1
  temperature library is loaded. The `nfet_thkox_x` and `pfet_thkox_x` subcircuits in
  `models/fit/v21_temp/zpdk45_thkox.lib` use that library’s updated temperature cards.
  Publication preserves the version 1.2–1.6 libraries byte for byte.
  At 27 °C, the published devices reproduce the shipped DC results exactly.
  The bare-device high-threshold inverter and the thick-oxide subcircuit
  inverter each reproduce their shipped switching voltage at 27 °C.
  The pinned tools reproduce the fit with four fixed starts beginning at
  seed 0. If a tool change alters convergence, review the contract before
  changing the seed sequence.
  [Target checksums](../models/targets/v21_temp/SHA256SUMS) ·
  [Published checksums](../models/fit/v21_temp/SHA256SUMS) ·
  [Measured model limits](limits.md)

<a name="wire-corners-and-spiral-bends"></a>

- **Wire corners and spiral bends for 1.4 (2026-11-28).** The project approved
  these dimensionless multipliers as project values at 27 °C. They give
  predictive low and high cases around the nominal metal stack for design
  comparisons. Measured process variation and interconnect temperature
  coefficients are unavailable.

  | Wire corner | Metal sheet resistance | Via resistance per cut | Interconnect capacitance |
  | --- | ---: | ---: | ---: |
  | low | 0.90 | 0.85 | 0.95 |
  | typ | 1 | 1 | 1 |
  | high | 1.10 | 1.15 | 1.05 |

  Use the same capacitance multiplier for mutual capacitance and
  capacitance to the substrate in field regions. Select wire corners
  independently of device models. See the separate decision on analog
  bench conditions for the device model selectors and their temperature
  bands.

  For the isolated spiral winding, all three rows use the project value
  +0.386 squares per metal10 right-angle elbow above the pin-centre length
  divided by width. The bend coupon and isolated seven-elbow winding
  support using the native square-counting convention for agreement with
  layout extraction. A uniform-sheet field solution gives about −0.44
  squares on the same baseline. The unadjusted native extractor already
  adds about +0.38629 squares per elbow. The rounded project value makes
  the winding model lower by about 0.00029 squares per elbow on the same
  sheet resistance and geometry. Any change to these values or their
  comparison bands requires a separate decision under rule 5.
  [Wire corner declaration](../tech/extraction_corners.json) ·
  [Bend comparison](limits.md#passive-and-multiplier-checks)

- **Low-dropout regulator example (2026-11-28).** The project approved these
  project values for the predictive example. Use core MOS devices, a pMOS
  pass device and a transistor error amplifier. In pin order the interface is
  VIN, VSS, VREF, IBIAS, VOUT and FB. The bench grounds VSS, drives VREF at
  0.750 V, delivers 5 µA into IBIAS and links VOUT to FB for unity feedback.
  A separate 1.8 V IO implementation requires evidence on the actual bias
  and dynamics of every device. An external 100 pF capacitor with 1 Ω series
  resistance gives both circuit views the same output load.

  Sample 0.90, 0.95 and 1.00 V at 5, 25 and 50 µA drawn out of VOUT. Require
  output within ±15 mV of the reference, a line span of at most 10 mV at
  each load and a load span of at most 15 mV at each supply. Quiescent
  current is all signed supply and external bias current delivered to the
  regulator minus load current and must be between 0 and 30 µA. At 50 µA,
  lower the input from 1.000 to 0.750 V in 5 mV steps. Start in regulation
  and allow no return to regulation after output falls below 0.735 V.
  Require at most 150 mV of input-to-output headroom at the last regulated
  sample. If output stays regulated, report the endpoint headroom as a
  tested upper bound.

  At 0.95 V start settled at 5 µA. Ramp to 50 µA at 5 µs and back at
  15 µs, taking 100 ns per ramp. Run through 25 µs with steps of at most
  10 ns. Output must stay within ±75 mV of the reference and return to
  ±15 mV within 5 µs of each ramp end, then stay within it until the next
  edge or the end. The smaller band sets the recovery requirement while
  the larger band limits the peak deviation in either direction.

  Measure return ratio at 0.95 V and both endpoint loads by injecting at
  the high-impedance FB link with the DC connection and load in place.
  Sweep 1 Hz to 1 GHz at 20 points per decade. Require negative feedback,
  low-frequency loop gain greater than one, one descending unity crossing
  and at least 45° of phase margin. Interpolate the crossing in log frequency
  using unwrapped phase.

  From the 1.4 analog operating conditions, sample typical at 27 °C
  (`tt`), slow at 125 °C (`ss`) and fast at −40 °C (`ff`). For the
  extracted circuit select the corresponding routed resistance and
  capacitance settings `typ`, `high` and `low`. Both views must pass
  every absolute requirement. At matching points require output voltages
  within 10 mV on the DC grid and phase margins within 10°. These bands
  fix the comparison before sizing the circuit. The bounds include their
  endpoints except where stated otherwise.
  [Regulator specification](../checks/examples/ldo/spec.json)

- **Release 2.0 single-die IR and regulator budgets (2026-12-04).** The
  representative supply-grid check uses project-assumed peak currents of
  5 mA core, 10 mA IO and 0.5 mA analog, with respective IR-drop budgets of
  50 mV, 90 mV and 10 mV. The core and IO budgets cover both the supply and
  return paths. The analog budget covers the path from the regulator output
  to the comparator supply pin.

  The coupled regulator check uses a constant 5 mA core background load.
  At the comparator supply pin relative to local `VSS`, the allowable DC
  error from 0.750 V is 20 mV. The external output capacitor floor is 200 pF.
  These project values apply to the representative grid and the stand-alone
  extracted regulator. DRC and LVS are the checks on the assembled die.
  The routed-die resistance comparison also illustrates the voltage drop
  at a 1 mA core load.

- **Routed thick-oxide LVS for 1.4 (2026-11-28).** The project approved the
  isolated, rectangular nMOS and pMOS units with tied or separate body
  contacts and routes on metal1, metal2 and via1. The body tap lands on
  metal1 on the source side. The coupons trace nMOS bodies to VSS and
  pMOS bodies to VDDIO with a separate core rail in the mixed layouts.
  The approved criterion is exact agreement in device class, drawn width
  and length, D/G/S/B connectivity under one net mapping, and the drawn
  number of parallel IO units, each with NF = M = 1. These are project
  values. The analog temperature and corner decision records the separate
  simulation conditions and bands.

- **Installed thick-oxide limits for 1.3 (2026-11-30).** The predictive
  models are qualified at 25 °C (loaded AC) and 27 °C (DC) only, with no
  temperature sweep, process corners or mismatch. The 27 °C AC data serve
  as a paired holdout. An outside-scope full-drive simulation of the
  W = 1000 nm, L = 180 nm pMOS at 85 °C gives 43% of its 27 °C current
  magnitude with no simulator warning. The effective `vsat` reaches zero
  near 98.5 °C. Ngspice aborts that analysis at 98.5 °C and at 99 °C.

  All 7,680 installed loaded AC rows (1,920 per polarity and temperature)
  pass the strict per-row, frequency-spread and saturation on/off `Cdb`
  bounds (each normalized residual magnitude ≤ 1.0). Nominal DC passes
  138 of 138 evaluations. The installed check scores both the extracted
  drain-junction `Cdb` and the matched off-state `B←D` reading at
  `V_GS = 0 V`. The extracted value comes from the device drain admittance
  after subtracting intrinsic drain and gate-overlap capacitance.
  The saturation check compares the on- and off-state body readings.

  Exactly 18 paired 27 °C minus 25 °C `gds` rows exceed 1.0 and use the
  two-sided allowance `|residual| ≤ 1.05`. All use a 3000 µA bank current
  magnitude and `V_SB = 0`, with both body modes and all three frequencies.
  The nMOS contributes 6 of its 3,360 holdout rows at W = 1000 nm,
  L = 1800 nm and `V_DS = +0.90 V`. Its +1.030512 residual comes from
  default `ute` near the sharp saturation knee. The pMOS contributes 12
  of its 3,360 holdout rows at L = 180 nm and `V_DS = −0.90 V`.
  Its residuals are +1.025716 at W = 1000 nm and +1.003725 at W = 1010 nm.
  The default `at` acts on the fitted short-channel `vsat` of 7,859 m/s.
  Every other observable and unlisted row stays at a strict residual
  magnitude ≤ 1.0.

  The loaded DC circuit's measured `V_SB` reaches +0.582006 V for nMOS
  and −0.541506 V for pMOS. The 1.3 acceptance pins are those readings
  rounded to +0.582 V and −0.542 V, respectively, strictly within the
  declared [0, +0.65] V and [−0.75, 0] V intervals. The 1.2 pins remain
  +0.509 V and −0.501 V.
  [AC declaration](../devices/thkox/ac_range.json) ·
  [Installed check](../checks/models/thkox/installed.py) ·
  [Loaded DC declaration](../devices/thkox/loaded_range.json)

- **Loaded thick-oxide AC targets for 1.3 (2026-11-29).** The reference
  values use an analytical inversion-charge and velocity-limited current
  equation, scaled by the 1.2 electrical oxide, threshold and drive
  assumptions. The gate capacitances use the drawn gate area and an
  overlap and fringe term. The drain junction uses depletion capacitance
  over the drawn drain area and its gate and isolation edges. The
  transport, charge and junction coefficients are predictive project
  values. The reference is independent of the fitted model cards.

  Use the 1 µm, 25 °C rows and the frozen oxide and DC objective for
  fitting. Reserve the 27 °C nominal rows, the 1.25 µm width and two
  interior widths for validation. Re-bias to the same signed current
  at each temperature. With all fit rows at 25 °C and an expected change
  of less than 5% over 2 K, the 5% check on the paired 27 °C minus 25 °C
  difference screens for gross inconsistencies and cannot establish the
  sign or size of temperature dependence.
  Remove the parallel drain load at the drain port before scoring
  the output conductance.

  For gm, gds, Cgs, Cgd and Cdb respectively, the signed reference
  bands are ±40%, ±50%, ±35%, ±45% and ±40%. Their absolute half-width
  floors are 20 nS, 10 nS, 0.02 fF, 0.02 fF and 0.02 fF per bank.
  Use the larger of the relative half-width and the floor, including
  both endpoints. The bands and the separate numerical measurement
  allowances are project values.

  Score Cdb by driving the drain and sensing the body with the same
  device off at zero gate-to-source voltage. Keep drain and body
  bias, temperature and frequency matched. Below the saturation
  voltage, the on-state body reading can include substantial channel
  charge. In saturation, the on-state and off-state Cdb readings must agree
  within the larger of 20% of the target magnitude and the Cdb floor, and
  the separate agreement check across 100 kHz, 300 kHz and 1 MHz allows
  the larger of 2% of each target magnitude and one-fifth of its floor.
  [Analytical basis and criteria](../checks/models/thkox/ac_criteria.py) ·
  [Frozen target tables](../models/targets/thkox/ac13/)

- **SRAM controller clock and load constraints (2026-12-04).** Adopt a 2.0 ns
  period with equal phases, a 40 ps clock source slew, 0 ns external input
  and output delays, and a 4 fF load on registered outputs as project values.
  Qualify `CLKBUF_X4` with one SRAM `CLK` sink at 2.0 ns and a project allocation
  of 4 fF for external wire at high RC in addition to the characterized SRAM
  `CLK` pin capacitance.
  A single fixed set keeps timing and routing runs comparable and gives the
  clock driver a load target before the routed net is measured.
  [SDC constraints](../examples/digital/sram_ctrl/sram_ctrl.sdc) ·
  [SRAM controller example](../examples/digital/sram_ctrl/README.md#clock-and-load-constraints)

- **State-dependent digital power (2026-11-29).** Keep the Liberty `when`
  tables for each input state and retain the existing power tolerances.
  OpenSTA 3.1.0 gives equal weight to multiple `when` tables on a
  combinational output for the same related input. The power check records
  an out-of-band internal-power reading as a reader limit only when
  three conditions hold. Independent ngspice replay of both edges of
  every contributing table agrees within 3% or 0.02 fJ, whichever is
  larger, at the measured slew and load. OpenSTA matches the equal-weight
  mean within rounding tolerance. The exercised state's table power
  agrees with the connected circuit measurement within the usual
  in-circuit band of 15% or 5 nW, whichever is larger.
  In release 1.5 and later, see “State-dependent digital power” in the [model limits](limits.md).

- **Unloaded thick-oxide pair (2026-11-23).** The project
  approved exploring two body-tied transistors on a settled 1.8 V supply.
  The 2010 Precision Analog/RF Driver column gives a reported oxide thickness
  of 3 nm and a nominal gate length of 180 nm. The 27 °C bench, treating
  that oxide as 3 nm of electrical thickness at relative permittivity 3.9,
  and the thresholds and drive currents are project choices. Only the oxide,
  threshold and drive rows may guide a fit. The drive and threshold fitting
  width is 1 µm. The 1.25 µm device and the curve shapes are independent
  checks. The approved drawing uses one marker per isolated gate, with
  project minima of 200 nm width, 10 nm enclosure and 20 nm spacing.
  Luo's measured thresholds serve only to align the gate voltages. The
  normalized-current allowances are 0.05 for reading and 0.15 for process differences.
  The project chose the measured +5 V nMOS trace for the fractional-rail
  check. Each of its three normalized currents must agree within 0.20.
  The figure omits intermediate gate settings, so the absolute-overdrive
  comparison is indeterminate. The 0.15 limit on the difference between
  references cannot be evaluated. The pMOS output and both transfer checks
  use the observed orders. Seven questions remain open about the gate stack,
  effective dimensions and layout, absolute leakage, charge storage and
  resistance, shifter and pad switching, pad clamps, and pad plate and supply paths.
  The experiment establishes no supported device, circuit, corner or
  reliability rating. [Measured comparisons](../models/targets/thkox/comparison.json)
  · [2007 roadmap](../sources/itrs-2007-wireless.json)
  · [2005 roadmap](../sources/itrs-2005-wireless.json)

- **High-threshold marker for 1.1 (2026-11-22).** The marker encloses the
  gate by at least 10 nm on every side. Four steps on the 2.5 nm grid give
  the gate a visible border that fits inside the minimum well enclosure.
  The marker is at least 70 nm wide, enough for a 50 nm gate plus both
  borders. A 20 nm gap, twice the border, keeps distinct high-threshold
  regions apart and separates high- and standard-threshold markers. The
  gap fits between gates placed at the minimum 140 nm gate spacing.
  These three minima are project values. Hand-drawn minimum-size nMOS
  and pMOS coupons measured the width, enclosure and gap for both
  same-threshold and mixed-threshold neighbours.
  [Marker rules](../tech/hvt.json) ·
  [Test layouts](../tests/fixtures/threshold-coupons.gds)

- **High-threshold transistor targets for 1.1 (2026-11-22).** The project
  chooses one high-threshold nMOS and pMOS pair for the 1.0 V thin-oxide
  stack. At 27 °C, the high-threshold magnitude targets are the corresponding
  standard-threshold magnitude targets plus 95 mV for both nMOS and pMOS
  at 50 nm and 1 µm drawn length. This gives a more negative pMOS threshold.
  At 50 nm the shift equals one decade of the assumed subthreshold swing.
  This gives a source leakage target of 2 nA/µm for both devices. At
  1 µm the same calculation scales the standard device's leakage ceiling
  to about 0.00325 nA/µm. The drive estimates use the reduced gate
  overdrive with a short-device exponent of 1.3 and a long-device exponent
  of 2. All high-threshold targets are predictive project values.

  At both 0.05 V and 1.0 V drain bias magnitude, the measured threshold
  magnitude must rise by 35 to 155 mV. The project chooses the same band
  at long-length saturation, where the absolute target has only a lower
  bound relative to the linear threshold. At both lengths the measured
  drain drive must fall. At short length the high-to-standard source leakage
  ratio must lie between 0.025 and 0.40. At long length report both source
  currents and their measurement floors. Report a ratio only when both
  currents are resolved and the high-threshold device leaks less.
  Temperature dependence, peak frequency, noise, corners and mismatch
  await separate decisions. [nMOS targets](../models/targets/hvt/nmos.json) ·
  [pMOS targets](../models/targets/hvt/pmos.json)

  The matched inverter comparison uses the typical corner, 1.0 V and
  27 °C. Both circuits use single-finger devices at 50 nm drawn length,
  with nMOS and pMOS widths of 1 and 2 µm respectively and multiplier one.
  Use 20 ps linear rail-to-rail input ramps and a 5 fF load. Require
  output low ≤ 0.1 V, output high ≥ 0.9 V and finite positive delays
  between half-supply crossings. Measure settled supply leakage in each
  input state and delay on each edge. For each of these four comparisons,
  halve the maximum transient step for the delay repeat and sweep the input
  from the opposite rail to the measurement rail, solving DC again for the
  leakage repeat (project decisions from 2026-11-23).
  The leakage decrease or delay increase must exceed twice the larger
  absolute repeat difference across the two circuits for that quantity.
  These are project choices for the comparison.

<a name="mixed-signal-example-for-10"></a>

- **IO cells and the mixed-signal example for 1.0 (2026-11-21).** The IO
  cells run at the 1.0 V core supply only; thick-oxide devices stay out of
  1.0. The kit makes no claim about ESD, latch-up, bonding, probing or bumps
  for these cells, and their drive, delay and threshold values are
  descriptive. The IO cells have no Liberty view in 1.0. The mixed-signal
  example is a 4-bit single-slope converter, verified by transistor-level
  simulation before layout. A script assembles its die from a description;
  the OpenROAD pad flow is not used.
  [IO cells](../generators/io/README.md) ·
  [Converter example](../examples/mixed/converter/README.md)

- **Converter bench (2026-11-22).** The converter is simulated with a
  2.5 ns clock and a ramp that starts at 0.53 V and rises at 12.5 mV/ns. The
  controller's 2 ns timing constraint would end the conversion before the
  ramp reaches 0.95 V. The 0.53 V start lies 20 mV below the lowest input,
  and the slope is the comparator bench's 0.40 V span over 32 ns. These are
  project values for the example, not targets.
  [Converter limits](limits.md#four-bit-converter-simulation)

- **Supply pad path (2026-11-22).** Wide metal straps and parallel vias
  keep the voltage drop low. The project sets a 5 Ω limit from the plate
  to the core contact and to any ring rail the plate feeds. The resistance
  calculation uses the drawn shapes and the kit's nominal sheet and via
  resistance. The pads carry no current rating.
  [Supply path resistance](../generators/io/README.md#supply-path-resistance)

- **Converter supply budget (2026-11-22).** From the supply pad's plate to
  each block, the drop at each block's average current stays below 6.25 mV
  on each rail, a fifth of one code (one code is 31.25 mV of input: the
  12.5 mV/ns ramp over one 2.5 ns clock). The comparator also meets it at its
  peak current, on supply wires of its own; the controller's peak drop
  stays below 50 mV (5 % of the supply). Peaks of both blocks are assumed
  to coincide. The IO cells' own supply current is not included. These are
  project values for the example.
  [Converter limits](limits.md#four-bit-converter-simulation)

<a name="digital-cell-library-for-08"></a>

- **Digital cell library for 0.8 (2026-11-20).** The fifteen added cells
  are installed. The published Liberty libraries use a seven-by-seven grid
  from one characterization of all 53 installed cells. The denser grid
  addresses measured interpolation differences in the preview’s
  three-by-three tables.
  [Standard cells](../generators/digital/stdcells/README.md) ·
  [Liberty characterization limits](limits.md#liberty-characterization)

- **Liberty history starts (2026-11-20).** A history-dependent start is
  defined by one dwell: the last preconditioning ramp starts 500 ps before
  the measured ramp at every load, cell and corner. At launch the output must
  be within 0.5 mV of its DC level for the same input state and corner; an
  unsettled start is measured again with the dwell lengthened in 250 ps
  steps, up to 4000 ps. The DC start is the long-dwell limit, which an
  isolated node reaches only by leakage. The final grid measures every
  reachable start of every conditional propagation edge that has more than
  one, without a threshold. Stack nodes approach their DC level over
  nanoseconds, so the gap to the DC start depends on the dwell, and a dwell
  that grows with the load hides it. Within a looser launch limit the output
  is still on the tail of its own previous transition at large loads, and
  that tail, not the cell's internal state, sets the measured gap. Current
  into stack nodes that are still relaxing also holds the output off its DC
  level, so the limit lengthens the dwell of some such starts too; an entry
  measured after a longer dwell holds the gap of that dwell. A
  threshold between 0.1 and 1.0 ps would save 6% to 50% of the 133,410
  planned runs for the 38 cells and leave every edge below it at the DC
  start, with a left-out gap that has not been measured on the full grid.
  The dwell, step, limit and tolerance are project values.
  [Liberty generator](../generators/digital/liberty/README.md#history-dwell-and-measured-gaps)

<a name="liberty-views-for-08"></a>

- **Liberty views for 0.8 (2026-11-21).** Each corner is published as two
  libraries. Every delay and transition entry of the minimum library is
  the fastest, and of the maximum library the slowest, value measured
  over the reachable earlier input states of the cell (the starts of the
  entry above). Capacitance, leakage and constraint tables are the same
  in both, with one input capacitance per pin. Timing analysis reads the
  minimum library for early paths (hold, removal) and the maximum library
  for late paths (setup, recovery). The reason is the fast corner, where
  hold is checked: an isolated node inside the exclusive-or cells and the
  multiplexer keeps its charge (7.0 of 7.9 ps of its effect remain after
  100 ns), so the state that a single library from the DC start describes
  is one an ordinary circuit does not show, and that library would report
  paths through those inputs up to 7.9 ps later than they are (2.9 ps,
  4.7 %, on a measured one-gate path at nominal load). In the maximum library,
  delays differ from the DC start by at most 1.25 ps and transitions by at
  most 5.0 ps. The two libraries are measured extremes, not bounds: other
  settled histories were up to 0.2 ps earlier at ordinary loads and up to
  1.4 ps earlier on a four-input stack at 8 and 16 fF. The cost is six
  library files instead of three. A separate minimum and maximum capacitance per pin, which
  the clock-phase dependence of a flip-flop's data pin would need, is
  not part of this release; the limits state its measured effect.
  [Liberty characterization limits](limits.md#liberty-characterization) ·
  [Liberty generator](../generators/digital/liberty/README.md#liberty-views)

- **Digital antenna areas and repair (2026-11-20).** Cell LEF gives OpenROAD
  gate and n-diffusion areas to apply the kit's per-metal antenna rule.
  Layer jumps repair the guides with a 20% margin and the exemption suspended
  because detailed wires can reach the driver on a different layer. The routed
  check uses the full 300:1 limit and the exemption.
  [Digital flow](../generators/digital/README.md) · [Antenna limits](limits.md#rtl-to-routed-layout)

- **Post-clock repair on larger cores (2026-11-21).** The signal wire
  target moves from 55 to 75 µm and the clock wire target from 55 to 60 µm.
  The floorplan target is 55% of the unmirrored row area, including taps.
  These are project values. When a post-clock repair changes cells in a
  larger core, OpenROAD globally places every movable cell again with
  tap padding before assigning sites. This includes flip-flops and
  clock buffers. At nominal 75/60 µm settings on the fractional-N
  controller, this step reduced the largest move during the first
  detailed placement pass from 50.9 to 8.9 µm.
  Across five runs with the step, peak typical clock-buffer load was
  12.3 to 14.7 fF (16 fF limit), peak slow clock slew was 127.0 to
  158.3 ps (160 ps limit), and typical setup skew was 132.3 to 137.3 ps.
  The same nominal wire targets without the step gave 10.4 fF
  (9.7 fF on dedicated clock buffers), 113.8 ps and 126.3 ps.
  Clock nets receive no further electrical repair. A later release may
  repair clock nets after this placement.
  The complete example check passed at nominal wire capacitance and at
  97% and 103%. It also passed at 70 and 80 µm signal targets with nominal
  capacitance.
  [Routed timing limits](limits.md#rtl-to-routed-layout)

- **Wire capacitance and clock timing (2026-11-20).** The platform uses the
  kit field solver's area and fringe capacitance per length for a minimum-width
  isolated wire over the next conductor as a full plane, open above. This is a
  project choice for approximating routed wire load. For metal2 and metal3 it
  gives about 0.078 fF/µm, up from 0.013 fF/µm with area alone. The area-only
  estimate missed much of the capacitance extracted from sampled routes.
  Metal and via resistance still come from the technology stack.
  The routed timing flow propagates clocks before the placement estimate so
  the saved nominal parasitics include clock wires. Each Liberty corner
  reads that same network. Explicit coupling between individual neighbours,
  extraction from detailed routes and variation in wire resistance and
  capacitance remain outside this estimate.
  The clock tree uses bounded register clusters to reduce the load on
  clock branches. The flow repairs signal slew and capacitance at the slow
  corner and refreshes the estimate after clock-buffer legalization.
  With the v0.5 preview libraries, the fractional-N controller’s cell area
  rose from 16,212 to 19,174 µm² and routed wire length rose from 50,442 to
  75,839 µm, while typical setup slack fell from 2.733 to 1.997 ns.
  [Platform limits](limits.md#openroad-platform) ·
  [Timing limits](limits.md#rtl-to-routed-layout)

- **Fast-corner hold repair (2026-11-20).** OpenROAD uses the fast minimum Liberty
  library after clock-tree synthesis, repairs direct flip-flop connections
  to 14 ps and other paths to 25 ps, and checks both after legalization.
  The 25 ps target was chosen with the v0.5 preview libraries. In those
  measurements, analysis was up to 6.5 ps optimistic with side inputs held
  and up to 11.1 ps optimistic with simultaneous input changes on a
  four-input NOR when the divider modulus changed on the capture edge.
  The divider expects a modulus held constant between resets. That budget
  left about 7.5 ps for differences between estimated and routed clock-wire
  parasitics, variation and other paths. In the preview, correcting
  conditional arc senses removed about 4 ps of pessimism on the measured
  divider path.
  A direct wire has no gate with coincident inputs. With the published
  libraries and the 75/60 µm targets, the fractional-N direct path had
  21.485 ps of STA slack and 20.985 ps of SPICE margin at typical.
  The fast figures were 16.433 ps and 14.933 ps: on that path analysis was
  1.5 ps optimistic, and simulation was 0.9 ps above the 14 ps repair target,
  which is set on estimated wires. The controller protects
  its reset synchronizer net from buffering to preserve metastability
  resolution time. Both repair margins are project values for the predictive flow.
  Sign-off is outside the kit's scope.
  [Timing comparison limits](limits.md#liberty-characterization) ·
  [Clock-wire comparison](../checks/digital/paths/README.md#clock-wires)

- **Complete parallel wire sections (2026-11-20).** The Python SPICE writer
  offers the experimental complete-sections model as an opt-in choice.
  The earlier model remains the default. The complete model is intended for
  sections of up to a few dozen parallel wires on one to five layers. It
  needs the installed qualification record and uses the earlier model for
  sections that exceed its window limits.
  [Wire model and limits](../generators/pex/README.md#experimental-complete-parallel-sections)

- **Four checks at a time (2026-11-19).** The complete run shares the
  available processes among up to four checks, with at least two processes
  per check when the budget permits. The project measured the same tree
  on one 12-processor machine with two processes per check. Every check
  passed in each run.

  | Checks at a time | Processes | Wall seconds | Sum of the checks' seconds |
  | ---: | ---: | ---: | ---: |
  | 3 | 6 | 1,658.0 | 4,953 |
  | 4 | 8 | 1,258.1 | 4,991 |
  | 6 | 12 | 906.0 | 5,398 |

  At three checks at a time, the margin under the 1,800 s budget was about
  140 s, comparable to the 7% variation observed between two days. Four
  checks gave about 540 s of margin. At six, the longest single check set
  the pace. The complete run kept its 1,800 s budget until 2026-11-27.

- **Complete run time (2026-11-27).** One 3,600 s budget replaces the
  earlier 1,800 s budget. Exceeding it prints a warning and leaves the check
  results intact. Replaying the SRAM timing simulations takes about 2,325 s.
  Shortening the replay would reduce the timing behavior it checks.

- **Check duration (2026-11-28).** Completed checks keep the results they
  measured at any duration. New reports give the elapsed time and the
  process budget. Time limits stop work that is still running and name
  the stalled check, test jobs or guide phase. Reports from earlier runs
  keep their original wording and can still be verified. This replaces
  the 3,600 s run warning adopted on 2026-11-27.

- **Public direct transistor models (2026-11-19).** The project decided to
  keep the direct models in `zpdk45.lib` public. They are the primitives used
  by the checked subcircuits and standard-cell netlists. See
  [model limits](limits.md).

- **Interchangeable channel capacitances (2026-11-16).** The four source/drain
  capacitance parameter pairs are equal: drain values are copied to the source
  because the per-edge targets were measured at the drain. The change is
  recorded after checkpoint selection, without a new fit. For an odd finger
  count the two junctions have equal geometry and capacitance; for an even
  count they differ by geometry. LVS accepts either channel orientation and
  does not check this diffusion assignment. For one finger, capacitances must
  agree after exchanging the two terminals within a relative 1e-6, a project
  value. Checkpoints, targets and tolerances are unchanged. The exchange
  measurements and the unequal division near zero drain bias are described in
  the model limits.

- **Exact routed LVS dimensions (2026-11-16).** Routed LVS compares W, L and
  NF exactly for each transistor model in both circuits. Previously netgen's
  default relative tolerance accepted dimension differences below about 1 %.
  One technology-grid step must be a mismatch, for direct transistor lines
  and guarded subcircuit references alike. The setup sets floating-point zero
  tolerances (`0.0`) after loading the default properties and identifies both
  compared circuits explicitly. Integer `0` leaves the floating-point
  tolerance uninitialized in the pinned netgen; the native check requires
  `cutoff=0%` in a width-mismatch report for both transistor polarities.
  This changes comparison settings only; extraction and geometry rules are
  unchanged.

- **Computed whole counts (2026-11-15).** Finger and multiplier expressions
  are accepted within a relative 1e-9 of the nearest whole number (a project
  numerical value). The comparison is `abs(x-nint(x)) <= 1e-9*max(abs(nint(x)),1)`.
  Accepted counts use the nearest whole number in range guards, per-finger
  width, grid checks, transistor parameters and multiplier copy selection.
  This accepts division roundoff without accepting fractional devices or
  changing declared ranges. Farther values still trigger the whole-count
  refusal. Native checks compare expression and literal currents, probe both
  sides of the allowance, and remove the allowance in build-only copies.

- **Dimension rounding at inclusive limits (2026-11-15).** SPICE unit suffixes
  can round equivalent dimensions differently. Transistor and passive range
  guards use a relative allowance of 1e-12 (a project numerical value), below
  one part in a billion. The declared device ranges, geometry grid, integer
  counts, electrical targets and model parameters stay fixed. Native checks
  include unit and exponent spellings, require each intended transistor
  refusal name, delete every guard in turn, and compare every transistor
  section at two lengths against the base model with its expected threshold
  shift. Build-only controls remove or widen passive allowances, loosen grid
  checks, fix device lengths and alter embedded thresholds or corner shifts.
  Existing sensitivity
  records retain their original hashes: verification reverses only the exact
  reviewed guard allowance and private-model embedding before comparison.

- **Checked transistor interface (2026-11-15).** `nfet_core_x` and
  `pfet_core_x` enforce contract ranges, the geometry grid and whole finger
  and multiplier counts in typical, corner and Monte Carlo sections. Checks
  for the direct models in `zpdk45.lib` cover only length and width limits.
  Select one transistor subcircuit section and one passive section per run
  when both are needed.
  Duplicate transistor subcircuits retain the
  first definition; pinned ngspice exits zero and prints
  `Warning: redefinition of .subckt …, ignored`. The base library may also
  supply direct instances alongside typical or global-corner subcircuits.
  Direct instances, including digital cells, stay typical without a warning
  about mixing corners. Mismatch wrappers keep one private model before the
  nested copy definition. Each mismatch section adds parameter-free MOS
  recognition placeholders at library level; kit devices bind the wrapper model.
  The placeholders use binned-style names with no bin limits, allowing the
  simulator to recognise the private name during expansion while refusing a
  direct device that names it. Only a literal placeholder name could bind it;
  no device in the kit uses that name. Native checks require private-name
  refusals in all six Monte Carlo library sections and both polarities. A
  build-only copy with unsuffixed placeholders must expose the unwanted devices
  and fail those refusal probes in every mismatch section.
  This allows top-level user models and the base library in either loading
  order without making a full model card per expanded copy. A user MOS model
  kept only in an enclosing subcircuit fails with an error, as it already does
  beside any top-level model. The random quantities and their scaling are
  unchanged. The check compares exact paired seeded currents and neutralized
  nominal currents at five configurations. It identifies the previous library
  used in that comparison by its SHA-256 digest.
  A new 200-instance source-time check uses the maximum declared multiplier
  times the median of three typical loads as its bound (a project performance
  allowance). The parser handles that many conditional copies even at M=1.
  An initial fixed factor of 40 failed calibration because typical-load
  warmup changed its timing by about a factor of two; the contract-derived
  bound covers this parsing cost while the former per-copy model placement
  must still exceed it. No existing electrical tolerance changes. Whole-count guards negate the accepted condition
  so not-a-number counts are refused as well as fractional counts.

- **Licence and attribution (2026-10-30).** Project code and data use
  Apache-2.0. Every third-party fact needs a pinned source record and
  attribution in `NOTICE`. Quoted material retains its own licence. Tools are
  run as commands or imported at run time. The kit does not distribute them.
  This keeps the public kit's origins reviewable.

- **Predictive clean-room models (2026-10-31).** The project set the rule
  to fit transistors from BSIM4 defaults with listed inputs and a read log.
  The operative sentences, as the rule now reads, are:

  > In any change, never open, copy or compare against third-party compact-model
  > cards from PTM, FreePDK45, OpenRAM or any other source, or any fit artefact
  > from earlier private work, including result rows, unless this tree shipped
  > that artefact before the change. What this tree shipped of the fit before
  > the change (its records in `models/fit/log/shipped/` and the libraries made
  > from them) may be read; the rule's second paragraph still forbids carrying
  > values from them into a new fit.

  The method and the fit behind the shipped models both ran in the project's
  private predecessor repository under this rule, with the breaches
  described below. The logs do not date the method work or the fit task's
  first session, which ran J0 only; the oxide source record that the method
  log lists was admitted on 2026-11-07.
  The shipped fit replaced the earlier fixed-input fit and its library,
  called the “historical card” in the logs.
  The records do not say whether the pilot in the target specification was
  that fit or another trial, or whether it moved any target and in which
  direction.
  Before fitting, J0 compared against that earlier result in both sets of
  work. Those comparisons and the authors' reads of the earlier result
  rows breached rule 4. On 2026-11-08 the fit work resumed, repeated J0
  and replaced its earlier job records. It also tested execution capacity
  and evaluated fits from independent starts. The selected checkpoints,
  starts and logs were imported without a refit or parameter change.
  The shipped card applies the recorded symmetric channel capacitance and
  drawn junction geometry steps after the fit. [Fit records](../models/fit/README.md)

- **AI-authored fits before publication (2026-11-19).** The project revisited
  the use of AI agents to author fits and added publication notes to the
  two imported read logs. The logs list no third-party model card among
  the files and resources read. The project accepts the residual risk
  that the agents' training data influenced the models.
  [Fit records](../models/fit/README.md)

- **Physical and electrical oxide (2026-11-07).** Physical thickness TOXP
  supplies the oxide target checks; TOXE is electrical thickness, TOXM follows
  TOXE and DTOX is implicit. The meanings are recorded in the admitted ngspice
  oxide source. Separating them preserves the physical targets while allowing
  electrical fit.

- **Layer stack and rules (2026-10-30).** The NCSU FreePDK45 documentation is
  the primary source for the ten-metal stack and design rules. Pinned OpenRAM
  technology files supply layer identities and implementation references. Where
  they disagree, the NCSU table wins: via2 is 70 nm, contact-to-gate spacing is
  35 nm, and upper-metal enclosures and wide-spacing tiers follow that table.
  The layer map, derived heights and interpretations live in `tech/`.

- **Project values and missing data (2026-10-30).** Unsourced choices are
  labelled project values and carry a reason. Unavailable physical quantities
  remain missing until a justified value is introduced. The lateral grid,
  database unit, added recognition layers and device ranges remain explicit
  single-source declarations, so generated views can be checked against them.

- **Five global corners (2026-11-06; response calibration 2026-11-08).** tt is
  the fitted model. ff and ss lower or raise both threshold magnitudes; fs and
  sf apply opposite changes to nMOS and pMOS. Shift amplitudes use the frozen
  threshold target tolerances, corrected by recorded response gains and rounded
  to 0.1 mV. This defines a predictive uncertainty band without inventing a
  measured process distribution. Shifted sections require the supplied
  transistor subcircuits and reject direct transistor instances that could
  silently use the typical model.

- **Local mismatch (2026-11-04).** Published room-temperature coefficients
  supply three evaluation lengths. Their project tolerance is not a paper
  confidence interval. Interpolation and end clamping in the generated library
  are modelling assumptions; temperature dependence and other lengths are not
  validated by those measurements.

- **Frozen targets and stated limits (2026-11-08).** Target values and
  acceptance tolerances are not adjusted to suit a fit. Four long-channel rows
  remain outside their limits and are listed with their achieved values in
  [model limits](limits.md). Reproducing those misses is a regression check,
  not a claim that they pass.

- **Drawn junction geometry (2026-11-16).** Checked subcircuits pass source and
  drain areas and full perimeters from the transistor layout, including shared
  diffusions and narrow contact lobes, so simulation includes the drawn junctions.
  Direct instances get rectangular distances, with a capacitance shortfall of
  up to 9.7 % below 115 nm width. These dimensions and the 1 % allowance of the
  comparison with the drawing are project values. No target,
  fitted checkpoint, range or transistor layout changed.

- **Explicit transistor diffusion geometry (2026-11-16).** The checked
  transistor subcircuits accept optional `as`, `ad`, `ps` and `pd` in all
  typical, global-corner and mismatch sections. This revises the choice, made
  with the drawn junction geometry above, not to add a public parameter: a transistor
  inside a standard cell can have shorter or shared diffusions that differ
  from the stand-alone layout. All four negative (default -1, a project
  sentinel) selects the existing computed geometry; all four nonnegative
  selects supplied totals, including zero; mixed signs trigger the named
  `junction_geometry_partial` refusal. Areas and full perimeters include
  all fingers, with the multiplier applied on top. The kit does not check
  supplied geometry against a layout. Default formulas, range and count
  guards, model cards, targets and comparison allowances are unchanged.

- **Liberty grid and timing corners (2026-11-16).** The preview grid used
  10, 40 and 160 ps by 1, 4 and 16 fF. An early three-cell experiment on a
  seven-by-seven grid refused six constraint values because the nominal
  timing measurement did not settle at 320 ps data and clock slews. See the
  [0.8 cell library](#digital-cell-library-for-08) for the published grid.
  Interpolation differences are measured and reported
  without an acceptance bound.
  The libraries are stored with input identities and full independent-sample
  summaries; ordinary checks verify them without regenerating the tables.
  Delay must follow slow >= typical >= fast. Leakage has no ordering
  criterion between corners, because process, voltage and temperature change
  together: most states leak more at the slow, 125 °C corner, the two tie
  cells leak more at the fast, 1.1 V corner; the counts are recorded and
  stated in the limits. These are
  timing corners, not worst-case leakage corners. No numerical comparison
  allowance or model target changes with this decision.
- **Separate metal fill purpose (2026-11-17).** Metal1 through metal10 use GDS
  datatype 3 for fill, a project value. Drawing (0), label (1) and pin (2)
  retain their meanings. A separate purpose keeps fill apart from drawn metal
  for LVS and lets users remove or regenerate it. Width, spacing, grid and
  density checks count drawing and fill together; fill touching drawn metal
  produces a separate error. LVS excludes fill from conductors and refuses
  fill touching drawn metal, a contact cut or a via cut. Parasitic extraction
  ignores fill. Technology LEF and the OpenROAD platform describe routing
  layers and do not need this GDS purpose;
  this decision adds no fill to place-and-route flows.

- **MOS varactor project values and numerical allowances (2026-11-17).**
  The following are project values, with their classes and reasons; none is
  a measured process quantity. Intrinsic carrier density at 27 °C,
  ni=1e10 /cm³, is a physical modelling assumption that sets the Fermi levels
  and inversion onset. Its temperature law, ni proportional to
  T^1.5 exp(-Eg/(2kT)), and constant Eg=1.12 eV are physical modelling
  assumptions for temperature scaling when no separate material model is
  supplied. Silicon permittivity 11.7 epsilon0 is a physical modelling
  assumption for the uniform-well Poisson solution. Zero well series
  resistance is a model omission: the kit lacks a well mobility/profile and
  caller tap geometry sufficient to calculate it. The 1 MHz probe is a
  validation setting for the high-frequency capacitance assumption, not a
  frequency operating range. The -2 to +1 V interval is a validation setting
  that spans depletion, inversion onset and accumulation, not a breakdown
  rating. The C(V) allowance of 1e-5 relative is a numerical acceptance bound
  against the one-dimensional solution, tightened to detect small temperature-law
  implementation errors. The charge-return allowance of 4e-6 of absolute
  transferred charge is a numerical acceptance bound, rounded upward to one
  significant digit with at least 100 times the worst registered cycle error.
  These allowances cover numerical implementation error, not physical accuracy.

- **Field-region substrate reference for wire capacitance (2026-11-18).**
  The substrate plane is 300 nm below the silicon surface. Field oxide fills
  that depth with relative permittivity 3.9. These project values represent
  an assumed planar isolation depth and silicon-dioxide permittivity in
  `field_oxide_reference`. Device regions use device-model capacitances.
- **Wire coefficients solved on demand (2026-11-18).** This numerical policy
  solves each distinct rectangular section at 24 mesh divisions and extent
  32, with a cache for exact geometries and up to six processes. Spacing
  refinement put the projected table generation time above six hours.
  Direct solves use the verified pair model and avoid interpolation error.
  The project limit is 5,000 sections per layout, adjustable with
  `--section-limit`.

- **Version compatibility (2026-11-18).** A patch release keeps device names,
  terminals, parameters and commands compatible. Fixes can still change
  simulation values or layout check results. Before v1.0, a minor release
  can change those interfaces. From v1.0 onward, minor releases can add
  compatible options and devices. Incompatible interface changes require a
  new major version.

- **Wire capacitance on neighbouring layers (2026-11-18).** The limits state
  the measured errors where several wires run on neighbouring layers. The
  field check repeats a small set of complete-section comparisons to catch
  changes in the stated figures. The project measured an approach that
  calculated capacitance for pairs of wires on different layers separately
  and combined their effects. The project kept the existing model.
  The Python SPICE writer also offers an experimental model that solves
  complete parallel sections when selected.

- **Separate SRAM power Liberty view (2026-11-29).** Use a dedicated,
  marked `*.power.lib` file for power analysis. Its self-holding state
  lets the power analyzer account for activity on the SRAM outputs and
  downstream loads. The power reader checks the view against the
  corresponding late timing file, including its identity, operating
  conditions and pins. Timing and synthesis reject either the power-only
  markers or the self-holding state group, even after the file is renamed.
  The published timing libraries stay free of the self-holding group.

- **4×2 SRAM standby measurement (2026-11-29).** In the separate
  power-analysis view, standby leakage is the supply power 32 periods
  after the clock stops. The stopped-clock window increases from 20 to
  32 periods (51 ns) at the typical, slow and fast corners (TT, SS and FF).
  The period-to-period drift limit stays at 0.1%.
  The transient simulation can retry the anchor measurements at 1.5 ps
  between 2 ps and 1 ps. At the fast corner (−40 °C), standby leakage is
  about 0.092 µW. Charge on internal nodes in the control gates and at the
  sense-amplifier tails relaxes slowly through weakly conducting series
  nMOS transistors. That relaxation remains visible at such low leakage.

## Predictive core check

**2026-11-28.** A circuit check needs a fixed predictive matrix for
comparison, so it uses the kit's own corner sections.

The check covers guarded standard-threshold transistors at all 15 combinations
of `tt`, `ss`, `ff`, `fs` and `sf` with −40, 27 and 125 °C. The supply is
fixed at 1.0 V, and the poly resistor and MOM capacitor use the `typ` section
at every point. In `fs`, nMOS is fast and pMOS is slow. In `sf`, nMOS is slow
and pMOS is fast.

The corner set, temperatures, supply, `typ` passive section and comparison bands
are project values. The signed current must be within the larger of 1e−18 A
and 1e−6 times the magnitude of the reference current. The temperature must be
within 1e−6 °C of the requested value. The resistor comparison uses the existing
0.1 % band. Later 1.4 sections refer to this decision for the points and bands.

## Dual-domain converter terminal comparison

**2026-12-01.** The rated terminal voltage limits remain 1.1 V for core
thin-oxide transistors and the selected VDDIO, up to 1.8 V, for thick-oxide
transistors. Supply checks enforce `0 < VDDC <= 1.0 V` and
`0 < VDDIO <= 1.8 V` strictly.

The transient terminal-voltage comparison allows up to 0.1 mV (100 µV) above
the rated limit to disregard minor capacitive coupling and Miller feedthrough
on idle or rail-tied terminals. Idle output channels showed excursions of
13–14 µV, about 8 ppm of 1.8 V. These excursions were insensitive to ngspice
`reltol` settings from `1e-3` to `1e-6`, Gear integration and a 1 ps maximum
timestep.

Any excursion more than 0.1 mV above the rated limit fails, including
feedthrough of about 200 µV and millivolt-scale switching overshoot.
Receipts record the unclipped peak voltage, the rated limit and the
comparison tolerance.

## Technology interpretations

- **GDS layer map.** The project follows the FreePDK45 layer map used by the
  OpenRAM technology, DRC and LVS files where the NC State University Physical
  Layers table differs. Text labels use 239/0 from that map. The display
  properties list 230/0 for text, and the OpenRAM technology file also assigns
  239/0 to boundary. ZPDK45 has no separate boundary layer. Metal drawing,
  label and pin datatypes follow the layer map and the OpenRAM LVS and layout
  technology files. [Layer definitions](../tech/layers.json)

- **Recognition layers and database unit.** The `momcap` layer marks MOM
  capacitors for device recognition. FreePDK45 has no corresponding marker.
  The project assigns 32/0 after the poly resistor and pad markers, which
  use the unassigned pairs 30/0 and 31/0. All three pairs are project values.
  The 0.5 nm database unit is a project value that represents both the
  2.5 nm grid and integer-nanometre dimensions as whole database units.
  [Layer definitions](../tech/layers.json)

- **Spiral inductor outline.** The `inductor` layer marks the square
  occupied by the winding and gives both terminal exits a common boundary.
  The marker is a project value on the free GDS pair 33/0. The technology
  checks its layer assignment for collisions and applies design rules to
  the metal and via shapes. [Layer definitions](../tech/layers.json)

- **Stack heights and top-via resistance.** The grouped stack rows apply to
  each named layer. Heights accumulate from the silicon surface, with each
  via spanning its dielectric and the contact spanning poly and its
  dielectric. Geometry-based resistance uses resistivity times length
  divided by width squared. The source table states 0.5 Ω for via9, while
  applying its note 2 to the ILD 9 thickness gives 0.625 Ω. The project uses
  the stated 0.5 Ω and retains 0.625 Ω as a sensitivity bound.
  [Stack definitions](../tech/stack.json)

- **Metal density.** No admitted source states density limits. The project
  checks density separately on each of metal1 through metal10. The 20% and
  80% limits and the 100 µm square windows stepped by 50 µm are project values.
  The checks report warnings. A layout meets the limits after metal fill,
  which reports any windows it could not bring into range. Release 1.1
  removed the v0.8 error schedule for both density rules. Both remain warnings.
  [Rule definitions](../tech/rules.json)

- **Antenna and poly contact rules.** The antenna check applies the 300:1
  ratio to each metal separately, with the diode exemption from the OpenRAM
  DRC deck. The NC State University table describes a cumulative ratio.
  The project interprets the contact in `CONTACT.7` as a contact landing on
  poly, following the OpenRAM technology file and the rule's wording in the
  NC State University User Guide. [Rule definitions](../tech/rules.json)

- **Core device recognition and well taps.** The project requires `vtg`
  on core gates because the OpenRAM LVS device definitions use it to
  identify standard-threshold transistors. The project requires implant
  coverage of source, drain and tap regions. The source gives zero
  enclosure only as a helper. The project tap distance and per-island tap
  checks guard against latch-up. Islands without source or drain regions
  are exempt from the per-island requirement.
  [Rule definitions](../tech/rules.json)

- **Poly-resistor rules.** The `polyres` marker encloses the resistor's poly
  body across its width by at least `POLY.6` and stays at least `CONTACT.2`
  from contacts. Contacts land on the silicided poly heads outside the marker.
  The marker is at least twice `POLY.1` wide and cannot overlap active.
  These are the project rules `PRJ.POLYRES.1` through `PRJ.POLYRES.5`.
  [Rule definitions](../tech/rules.json)

- **Placeholder pad rules.** The pad opening is 40 µm, metal10 encloses it
  by at least 2 µm, and pad openings are at least 10 µm apart. These project
  values (`PRJ.PAD.1` through `PRJ.PAD.3`) have no bond or probe qualification.
  [Rule definitions](../tech/rules.json)

- **Upper-metal spacing and omitted rules.** For metal7 and metal8, the
  project uses the Development table's wide-spacing tiers. The alternative
  User Guide tiers are below the minimum spacing and would never apply.
  The extra metal9 and metal10 tier in the OpenRAM deck is absent from the
  NC State University table and would also never apply. The v0.5 rules
  omit minimum-area and end-of-line checks. The FreePDK45 1.2 release notes
  list the metal minimum-area rule as removed.
  [Rule definitions](../tech/rules.json)

## Source admissions

- **AlmaLinux 9 base image (2026-11-13).** The pinned x86_64 image supplies
  the base for the tool recipe. The build repository is GPL-3.0. Installed
  packages retain their individual licences. The record asserts no blanket
  image licence. [Source record](../sources/almalinux-9-container.json)

- **Kiene et al., flicker noise preprint (2026-10-30).** Only room-temperature
  measurements from Figure 7 and Equation 3 supply flat-band noise times
  area and a mobility-fluctuation coefficient. Foundry-model statements are
  excluded. The preprint is CC BY 4.0, based on the version 1 listing checked
  on 2026-11-18. The PDF is excluded from distribution.
  [Source record](../sources/arxiv-2405-17685.json)

- **BSD-3-Clause licence text (2026-11-08).** The complete legal text from
  SPDX License List Data v3.27.0 is included for the BSD-3-Clause
  attributions. Only trailing whitespace was removed.
  [Source record](../sources/bsd-3-clause-license.json)

- **'t Hart et al., characterization and modeling of mismatch (2026-11-04).**
  Table 1 on PDF page 5 (printed page 267) supplies twelve measured
  threshold and current-factor mismatch coefficients at 300 K for source
  lengths of 40, 120 and 400 nm. The paper is CC BY 4.0 according to
  publisher metadata. Only the measured facts are cited. The PDF is excluded
  from distribution. [Source record](../sources/hart-2020-cryo-mismatch.json)

- **'t Hart et al., subthreshold mismatch (2026-11-04).** The paper supplies
  qualitative temperature evidence at or below 300 K, with conflicting
  labels for the long device length. Its data are excluded from numerical
  calibration. The paper is CC BY 4.0 according to publisher metadata.
  The PDF is excluded from distribution.
  [Source record](../sources/hart-2020-subthreshold-mismatch.json)

- **Hu, *Modern Semiconductor Devices for Integrated Circuits* (2026-10-30).**
  Chapter 6 supplies factual relations for surface mobility, velocity
  saturation, thermal injection velocity, series-resistance extraction and
  bulk charge. The author-hosted textbook chapter is copyrighted,
  all rights reserved. Its text and figures are excluded from distribution.
  [Source record](../sources/hu-msdic-ch6.json)

- **International Technology Roadmap for Semiconductors, 2005 Edition
  (2026-10-30).** Tables 40a, 41a and 41c and notes 4, 5, 8, 9, 13 and 14
  supply cited oxide and inversion thicknesses, supply and threshold
  voltages, leakage, saturation current and gate capacitance facts.
  The Semiconductor Industry Association roadmap is copyrighted. Its text
  and tables are excluded from distribution.
  [Source record](../sources/itrs-2005-pids.json)

- **International Technology Roadmap for Semiconductors, 2007 Edition
  (2026-10-30).** Tables PIDS2a, PIDS3a and PIDS3c and notes 2, 5, 7, 8 and 9
  supply cited oxide thickness and device requirements. The Semiconductor
  Industry Association roadmap is copyrighted. Its text and tables are
  excluded from distribution. [Source record](../sources/itrs-2007-pids.json)

- **Wireless roadmaps and room-temperature CMOS measurements (2026-11-23).**
  A project decision admits three ITRS Wireless chapters for driver
  requirements and higher-voltage IO context, and two preprints for measured
  room-temperature facts, for the thick-oxide nominal experiment. The
  source records specify the permitted facts and document the licences.
  The captures stay outside distribution.
  [2005 Wireless](../sources/itrs-2005-wireless.json) ·
  [2007 Wireless](../sources/itrs-2007-wireless.json) ·
  [2009 Wireless](../sources/itrs-2009-wireless.json) ·
  [Luo et al.](../sources/arxiv-1811-09987.json) ·
  [Li et al.](../sources/arxiv-1811-11497.json)

- **KLayout 0.30.7 (2026-11-01).** The signed application RPM (GPL-2.0+)
  and the pinned Python wheel (GPL-3.0-or-later) supply layout, DRC and LVS
  tools. The command and Python API are used at run time. The packages are
  excluded from kit distribution. [Source record](../sources/klayout-0.30.7.json)

- **NC State University FreePDK45 documentation (2026-10-30).** The design
  rule tables and the User Guide's Metal Layers table and notes 1–3 supply
  rule values, stack thicknesses, resistivity, permittivity, via dimensions
  and via resistance. The documentation is Apache-2.0. The values are
  transcribed with attribution and the captured page is excluded from
  distribution. [Source record](../sources/ncsu-freepdk45-page.json)

- **Netgen 1.5.328 (2026-11-08).** The pinned GPL-1.0-or-later source
  supplies the external LVS command. Tool source and binaries are excluded
  from kit distribution. [Source record](../sources/netgen-1.5.328.json)

- **ngspice 44.2 bin selection (2026-11-04).** The named BSD-3-Clause
  parser and frontend files supply interface facts about per-finger
  width selection, option timing and variable precedence. Use is limited
  to interface facts, with source files, examples, tests, model cards,
  executables and the manual excluded from distribution.
  [Source record](../sources/ngspice-44.2-bin-selection.json)

- **ngspice 44.2 oxide definitions (2026-11-07).** Four strings from the
  ECL-2.0 parameter table in BSIM4's `b4.c` define TOXE, TOXP, TOXM and
  DTOX. The excerpt is limited to those definitions. Implementation
  code, the separate BSIM4 manual and electrical measurements are outside
  this admission. [Source record](../sources/ngspice-44.2-bsim4-oxide.json)

- **ngspice 44.2 Monte Carlo interface (2026-11-05).** The named source
  locations supply facts about instance parameters, subcircuit expansion,
  parameter and random expression evaluation, seeding, library lookup and
  parser refusals. They carry ECL-2.0 for the named BSIM4 files,
  LGPL-2.0-or-later for Numparam and modified BSD for the remaining named
  files. Process-model parameters and source code are outside this admission.
  [Source record](../sources/ngspice-44.2-mc-interface.json)

- **ngspice 44.2 distribution (2026-10-31).** The pinned source supplies
  the external batch simulator for model fits and checks. The distribution
  is modified BSD (BSD-3-Clause), with component exceptions listed in the
  record. Examples and third-party model cards are excluded from the build's
  use. The simulator is excluded from kit distribution.
  [Source record](../sources/ngspice-44.2.json)

- **NumPy 2.5.4 (2026-10-31).** The pinned Python 3.12 wheel supplies
  numerical arrays for fitting. Its PyPI licence expression is
  BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0. Wheel contents
  are excluded from kit distribution.
  [Source record](../sources/numpy-2.5.4-cp312-manylinux-x86-64.json)

- **OpenRAM FreePDK45 technology files (2026-10-30).** The pinned files
  supply GDS layer and datatype assignments, recognition definitions,
  rule implementation references and FreePDK45 kit identity and copyright
  attribution. OpenRAM is BSD-3-Clause and the FreePDK45 kit facts are
  Apache-2.0. Model files, SVRF content and device/SPICE lines in the
  technology file are excluded from use. The facts are transcribed with
  attribution. [Source record](../sources/openram-b2b069ce.json)

- **OpenROAD flow image 26Q2 (2026-11-07).** Selected files supply the
  OpenROAD (BSD-3-Clause), OpenSTA (GPL-3.0-or-later) and Yosys (ISC)
  commands and runtimes for project-generated inputs. Bundled platforms,
  PDK and cell data and ORFS scripts (BSD-3-Clause) are excluded. The
  image and runtimes are excluded from kit distribution, and the record
  asserts no blanket image licence.
  [Source record](../sources/openroad-orfs-26Q2.json)

- **AlmaLinux Python 3.12 (2026-11-15).** The AlmaLinux package supplies
  the interpreter for generators, fits and checks under the package's
  Python-2.0.1 declaration. The base-image record identifies the
  distribution, and Python follows its 3.12 patch updates. No interpreter
  binary is included in the kit.
  [Source record](../sources/python-3.12-distribution.json)

- **Sakurai capacitance formulas (2026-11-14).** Since 2026-11-14 the project
  has restricted inspection and use of lecture document 20000471 to pages
  44–45. They supply the single-wire and two-wire formulas C1, C2 and C12,
  their validity bounds, stated accuracy and examples. An earlier broad
  text search displayed lines of a teaching compact-model example on other
  pages. The project excluded those lines from use and removed the full-text
  extraction.
  The copyrighted reference has no recorded open redistribution grant.
  The kit distributes none of the document's text, figures or PDF.
  [Source record](../sources/sakurai-spn-20000471-capacitance.json)

- **SciPy 1.18.1 (2026-10-31).** The pinned Python 3.12 wheel supplies
  least-squares fitting. SciPy is BSD-3-Clause, and the bundled
  OpenBLAS/LAPACK, GCC runtime and libquadmath carry their individual
  licences as recorded. Wheel contents are excluded from kit distribution.
  [Source record](../sources/scipy-1.18.1-cp312-manylinux-x86-64.json)

- **Xschem 3.4.7 (2026-11-07).** The GPL-2.0-or-later source supplies the
  external schematic and netlisting command. The tool installation removes
  the documentation and examples. The tool is excluded from kit
  distribution. [Source record](../sources/xschem-3.4.7.json)

## Banked IO transient switching and predictive Liberty at 25 °C

**2026-12-01.** Release 1.6 banked-IO switching checks and predictive NLDM IO
Liberty characterization evaluate the loaded-AC thick-oxide BSIM4 model at a
single fixed temperature of 25 °C, with supplies bounded to 0 < VDDC <= 1.0 V,
0 < VDDIO <= 1.8 V, and thin-oxide terminal magnitudes bounded to <= 1.1 V.

The thick-oxide device contracts remain unchanged: unloaded and loaded DC
qualification is fixed at 27 °C (with BSIM4 `tnom=27`), and loaded small-signal
AC capacitance and admittance qualification is fixed at 25 °C (with 27 °C held
out). Evaluating the loaded-AC model at 25 °C shifts nominal drive current by
roughly 1 % relative to 27 °C while matching the temperature at which the
overlap, fringe, and junction capacitances were fitted. Temperatures above
25 °C are refused because the thick-oxide velocity-saturation parameter
degrades sharply at elevated temperature (collapsing near 98.5 °C).

This decision authorizes predictive large-signal transient use of the loaded-AC
thick-oxide model solely at 25 °C for banked-IO timing and switching checks in
release 1.6. It does not assert silicon transient accuracy, process-corner
variation for thick-oxide devices, temperature extrapolation, reliability, or
ESD compliance, and leaves the 1.2–1.4 installed thick-oxide DC library and
device-level contracts unchanged.

## Banked IO extra-vertex OpenSTA readback allowance

**2026-12-04.** For release 1.6, allow for single-precision rounding only in
OpenSTA timing readback of the second `PAD` graph vertex of `IO_BIDIR_IO`
(`PAD -> Y`), and only when its slew lies outside the table's slew axis.
The relative allowance is
`2e-6 + 2^-23 * (distance beyond the axis / adjacent axis interval)`.
Measure the distance from the nearest slew endpoint and use the interval
between that endpoint and its neighboring node. The relative allowance scales
with `max(|expected|, |reported|)`, the larger of the expected and reported
magnitudes. The comparison keeps the `1e-5 ps` absolute floor.

Every in-grid readback and every other arc still uses the `2e-6` relative
tolerance and the `1e-5 ps` absolute floor. This includes the first `PAD`
vertex, which is checked at every table node. The Liberty verifier's off-grid
comparison uses `max(50 ps, 5%)`, with the percentage taken from the simulated
timing. The release selection check compares held-out points against timing
from the extracted layout with a fixed 50 ps band. Published release reports
exclude extra-vertex readings.

This empirical allowance comes from measurements. A worst-case IEEE-754
bound would need to account for the magnitudes of the edge nodes. Scaling
with the extrapolated and reported magnitudes can make the check fail closed
by rejecting genuine OpenSTA results when the table falls toward the
extrapolated point. Across the measured integer-picosecond IO tables at slews
from 2,878 to 5,079 ps, the allowance stays at or below `1.67e-5` (`0.057 ps`),
about three orders of magnitude below the 50 ps release comparison band.

## On-die decoupling in the F0 quiet schedule

**2026-12-08.** The quiet-schedule recovery in `checks/mixed/counterfactual_f0.py` assumes
a 50 pF on-die capacitor with 1.5 Ω in series. Both are project values
recorded in every sealed receipt. Quiet-schedule recovery persisted across
the tested ranges of 5–100 pF and 0.15–15 Ω.

## Local threshold and mobility variation

**2026-12-08.** Schema-1 inputs describe extracted threshold and current-factor mismatch.
Both injectors use the full signed response in `models/mc/sensitivity.json`
and the same diagonal scaling as `models/mc/generate.py`. With
`c = S_vm/S_vv` and `r = S_bm/(S_bm - S_bv*c)`, they multiply the local
log-mobility draw by `r` and subtract `c` times that draw from `delvto`.
Flat `avt` and `amu` overrides set the pair-difference scales of `delvto`
and `ln(mulu0)` directly, without cross-term inversion.

## Source and drain capacitance at zero drain bias

**2026-12-08.** Probes with the pinned ngspice-44.2 on unmodified BSIM4.8
cards with `capmod=2` measured a relative difference near `1e-16` between
`C_sg` and `C_dg` when driving the gate. Driving the source and drain
separately gave a relative difference of about `0.13` between `C_gs` and `C_gd`.

With the gate driven, the source and drain currents must give the same
capacitance at gate voltages of 0.5, 0.7, 0.85 and 1.0 times the signed
supply. At zero drain bias, the largest relative difference across those
four points must satisfy
`gate_sd_relative_error = max(|C_sg - C_dg| / max(|C_sg|, |C_dg|, 1e-22)) <= 1e-6`.
Driving the source and drain separately and sensing the gate gives a different
measurement. The BSIM4.8 charge equations for `capmod=2` in `b4ld.c` use the
source as their reference. At 0.7 times the supply, each bin records the
resulting `gate_row_sd_asymmetry = |C_gs - C_gd| / max(|C_gs|, |C_gd|, 1e-22)`
in `model_form_limits.json`, with the fitted or default `clc` preserved.

## Early timing in the 5.0 preview

**2026-12-11.** The 5.0 preview ships one settled-start Liberty file per
corner. Timing values omit earlier input history and give no lower bound
for hold analysis. The release notes and timing limits disclose this
restriction. History-aware early and late characterization is deferred to
a later release.

## Release numbering

Kit releases use two-part `X.Y` numbers. Advance `X` for releases that require
re-signoff of device contracts, compact models, Liberty tables, or DRC, LVS and
PEX rules and their expected results. Advance `Y` for compatible additions,
tool and CLI bug fixes, and verified disclosures. Planned compatible releases
normally use `.5`. Reserve numbers such as `5.1` and `5.6` for urgent compatible
fixes that preserve the signoff asset digests byte for byte.
Before publishing `10.0`, check the version links in `release-notes.md`.
Verify that `#10` still points to `1.0` and `#100` points to `10.0`.
