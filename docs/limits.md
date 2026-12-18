<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Model limits

The shipped tt transistor models meet 52 of 56 target rows. The four
misses below are predictive model limits at 27 °C, with W=1 µm and
long-channel L=1 µm. Every target in this table is a project value.
The achieved values are recorded project measurements; this table alone
does not indicate a new simulation run.

| Row | Quantity | Project target and acceptance | Achieved | Meaning for a designer |
| --- | --- | --- | --- | --- |
| N-L-05 | nMOS drain-induced barrier lowering | ≤ 15 mV/V | 15.574711498 mV/V | Drain voltage lowers nMOS threshold more than the project bound; allow for extra drain-bias dependence in long devices. |
| P-L-02 | pMOS saturated threshold magnitude | At least linear threshold magnitude minus 0.015 V (≥ 0.342924078 V) | 0.337173945984 V | The pMOS threshold magnitude drops too far at high drain bias; do not assume the linear-bias threshold is preserved. |
| P-L-05 | pMOS drain-induced barrier lowering | ≤ 15 mV/V | 21.8422437222 mV/V | The pMOS drain-bias sensitivity exceeds the project bound; account for it in bias and leakage estimates. |
| P-L-06 | pMOS subthreshold slope | 80 mV/dec; accepted 75–85 mV/dec | 85.4963061641 mV/dec | The pMOS subthreshold current changes more slowly with gate voltage than the accepted band allows; weak-inversion gain and leakage estimates inherit this limitation. |

The pMOS threshold and drain-induced barrier-lowering misses describe related
drain-bias behaviour. The subthreshold target also gives a descriptive range;
its acceptance band is the centre plus or minus the target’s stated tolerance.
The comparison does not widen that tolerance.

These models have no silicon validation or manufacturing or sign-off use.
Global corners describe threshold shifts, not measured process spread.
Local mismatch interpolation and passive approximations need separate
validation for a particular design.

## High-threshold transistors

The high-threshold nMOS and pMOS are qualified at the typical corner,
27 °C and 1.0 V. The project threshold magnitude targets shift by
95 mV at 50 nm and 1 µm drawn length for each polarity. Temperature,
process corners, mismatch, noise and peak transition frequency are
outside this qualification. The optimizer used a 5% inward margin
in the fit loss only. The shipped checks use the original acceptance bands.

### Transconductance at zero drain bias

At Vds = 0 there is no channel current. The source current comes from
gate leakage, so the gm/Is check measures the gate-current response.
The shipped standard-threshold nMOS and pMOS models both fail this
check at zero drain bias. High-threshold model acceptance excludes
only this drain-bias line from the gm/Is check.

## Simulator multipliers

In ngspice 44.2, using `M` on any instance of a subcircuit causes
element-line multipliers inside that subcircuit to be dropped for
all its instances. For example, `C1 a b 1p m=3` gives 3 pF alone,
but 1 pF when the deck also instantiates that subcircuit with `M=1`.
This is simulator behaviour, not a kit parameter or model rule.
Use separate devices or an explicit value expression for an internal
element multiplier when also using a subcircuit instance multiplier.

## Thick-oxide transistors

The kit provides guarded nMOS and pMOS models and their Xschem symbols
for unloaded, settled 1.8 V DC at 27 °C. KLayout checks the design rules
for the thick-oxide marker around IO transistors.
Each unit has 1 well, 1 transistor island and 1 contacted body tap.
Connect parallel units in metal. B lands on the tap’s `metal1`.
In the default `body=tied` layout, the tap-side source is strapped to B.
With `body=separate`, the strap is absent. Route S and B independently.
Keep the tap wholly on S side of the gate so mixed LVS can identify S.

The DC fit uses project targets for absolute threshold voltage and drive current.
Core corners and Monte Carlo sections give no thick-oxide variation.
The guarded models check geometry. Check electrical bias and temperature in the circuit.

For the unloaded slices, tie source and body to ground for nMOS and to
the 1.8 V supply for pMOS. The unloaded slices exclude external drive.
The nominal checks verify the supply, temperature, body connection and
voltages at all four terminals.

In voltage magnitudes relative to source, sweep gate from 0 to 1.8 V
with drain at 0.10 V, or sweep drain from 0 to 1.8 V with gate at 1.8 V.
Two further points use 1.8 V drain with gate at 0 or 1.0 V.
The pMOS gate and drain voltages are negative relative to its source.

Curve shapes are compared with measurements in a different process.
For nMOS the output comparison uses fractions of each supply voltage.
The published curves lack the gate labels needed to match absolute
gate overdrive. The checks give no switching or reliability rating.

### Loaded DC and reverse body bias

The predictive models cover loaded settled DC at 1.8 V
and 27 °C in the `tt` section. The checks solve both
polarities of a resistive load with a 0 V or 1 V latch input.
Each of the two settled states uses both 500 Ω arms and the
100 Ω differential termination.
The 500 Ω arms alone, disabled output and start-up remain unverified.
Tie the body to ground for nMOS and to the 1.8 V supply for pMOS.
The intervals are inclusive. `V_SB`, `V_GB` and `V_DB` are the
source, gate and drain voltages measured from the body.

| Device | Source to body | Gate to body | Drain to body |
| --- | --- | --- | --- |
| nMOS | `V_SB` [0, +0.65] V | `V_GB` [0, +1.8] V | `V_DB` [0, +1.8] V |
| pMOS | `V_SB` [−0.75, 0] V | `V_GB` [−1.8, 0] V | `V_DB` [−1.8, 0] V |

Preserve the source and drain orientation and the sign of `V_DS`.
With the gate on the body rail, `V_GS` can reach `−V_SB`. The other
`V_GS`, `V_GD` and `V_DS` limits follow the unloaded ranges.
Forward body junctions, floating wells, independent well drive
and transients are outside these checks.

The loaded circuit reaches only `V_SB` = +0.582 V for nMOS and −0.542 V
for pMOS. Only the low-drain threshold sweep reaches the declared endpoints.
Under reverse bias, the sweep checked only the direction and monotonicity of
the threshold shift, the sign of the body current and an upper bound on
its magnitude. In the release 1.3 AC cards, `k1` is fitted to the reverse-bias rows at `V_SB` = 0, +0.325 and +0.65 V for nMOS (`k1` = 0.13626) and 0, −0.375 and −0.75 V for pMOS (`k1` = 0.20212), with `k2` fixed at 0.
The simulator’s minimum conductance sets the body current seen in the sweep,
so these results give no leakage value.

<a name="thick-oxide-loaded-ac-in-release-13"></a>
### Thick-oxide loaded AC in release 1.3

Qualification of the predictive nMOS and pMOS in `tt` is at **25 °C (loaded AC)** and
**27 °C (DC)** only, with no temperature sweep, process corners or mismatch. The
27 °C AC remeasurements serve only as holdout evidence for the paired difference screen.
Transients, noise, reliability, layout coupling and silicon accuracy are outside this qualification.
Release 1.6 banked-IO switching checks and predictive 25 °C IO Liberty evaluate this loaded-AC model in bounded
25 °C transients under a separate scope decision in [Product decisions](decisions.md); that decision does not
alter the 1.2–1.4 device-level DC or small-signal AC qualification bounds.

An outside-scope full-drive simulation of the W = 1000 nm, L = 180 nm pMOS at 85 °C gives 43%
of its 27 °C current magnitude with no simulator warning. Its effective `vsat` reaches
zero near 98.5 °C. Ngspice aborts the DC analysis at 98.5 °C and at 99 °C.

The guarded units allow `W` from 1000 to 1250 nm on a 2.5 nm grid,
`L` of 180 nm or 1800 nm, `NF=1` and `M=1`. Only four widths were checked.
The AC fit used W = 1 µm at 25 °C alongside the frozen oxide and DC targets.
The held-out samples include 27 °C, W = 1.25 µm and the interior widths
1010 nm and 1107.5 nm. Use the checked points only. Interpolation across widths,
biases, temperatures or frequencies has no qualification.

The drain sees **500 Ω ∥ 1 pF** to a
0.85 V return held at AC ground. The ideal drain clamp sets the DC
bias and supplies the DC balance. This AC load and the discrete electrical samples are project
values. The separate loaded DC bench uses two 500 Ω arms and a 100 Ω
differential termination. The AC checks sample 100 kHz, 300 kHz and 1 MHz only.

Bank drain current magnitudes are 1, 3, 10, 30, 100, 300, 1000, 3000 µA. Current into D is positive
for nMOS and negative for pMOS. Keep nMOS B at ground and pMOS B at the 1.8 V IO rail.
Use the declared count for the selected geometry, bias and bank current. Divide the bank
current by that count to find the current for each unit.
Re-bias the gate at each temperature for the same signed current, from `V_GS = 0` toward
`V_GB = +1.75 V` for nMOS or `−1.75 V` for pMOS. Preserve the signed
`V_GB = V_GS + V_SB` and `V_DB = V_DS + V_SB` bounds in the loaded DC table above.
The table below lists the checked drain and reverse body biases. Tied B follows S and requires zero
`V_SB`. Separate B stays at its own AC return during a source drive.

| Device | Body modes | `V_SB` (V) | Checked `V_DS` (V) |
| --- | --- | --- | --- |
| nMOS | `tied`, `separate` | 0 | +0.10, +0.90, +1.80 |
| nMOS | `separate` | +0.325 | +0.10, +0.90 |
| nMOS | `separate` | +0.65 | +0.10, +0.90 |
| pMOS | `tied`, `separate` | 0 | −0.10, −0.90, −1.80 |
| pMOS | `separate` | −0.375 | −0.10, −0.90 |
| pMOS | `separate` | −0.75 | −0.10, −0.90 |

A terminal admittance is the AC current into the sensed terminal divided by the applied
AC voltage. Hold the other terminals at AC ground for each terminal reading. The tied circuit
uses a common S and B drive. The separate four-terminal readings still drive each pin independently.

| Quantity | Terminal reading | Band per bank | Absolute floor |
| --- | --- | --- | --- |
| `gm` | Drive G and take the real part of the D current response | ±40% | 20 nS |
| `gds` | Real part of D response to D drive, after subtracting the external load | ±50% | 10 nS |
| `Cgs` | Minus imaginary G response to S drive, divided by angular frequency | ±35% | 0.02 fF |
| `Cgd` | Minus imaginary G response to D drive, divided by angular frequency | ±45% | 0.02 fF |
| `Cdb` | Drive D and extract the drain-junction capacitance from the D response | ±40% | 0.02 fF |

For each row, use the larger of the percentage of the target magnitude and the floor
as the inclusive half-width. The analytical targets and bands are project values.
The installed check extracts junction `Cdb` by subtracting the intrinsic drain and
gate-overlap capacitances from the device’s imaginary drain admittance divided by angular
frequency, after removing the external load. It also scores the off-state
`B←D` reading, obtained by driving D and taking minus the imaginary part of the B
response divided by angular frequency at `V_GS = 0 V`.
Keep the instance, drain-to-source, source-to-body and drain-to-body voltages, temperature
and frequency matched. The on-state body reading can include channel charge below saturation.

All **7,680** installed loaded AC rows (1,920 per polarity and temperature)
passed the strict per-row, frequency-spread and saturation on/off `Cdb` bounds (each normalized
residual magnitude ≤ 1.0). All 138 of 138 nominal DC evaluations passed.
The frequency-spread half-width is the larger of 2% of the
300 kHz target magnitude and one-fifth of its absolute floor.
For saturation on/off `Cdb`, the half-width is the larger of
20% of the target magnitude and the `Cdb` floor.

The paired 27 °C minus 25 °C difference is measured after re-biasing at each point.
Subtract the project target difference from the measured difference and divide by the half-width.
The half-width is the larger of 5% of the larger target magnitude
and one-fifth of the observable’s floor. The 2026-11-30 allowance is two-sided
(`|residual| ≤ 1.05`) for exactly 18 `gds` rows above 1.0.
They all use a 3000 µA bank current magnitude, `V_SB = 0`, both body modes and all
three frequencies.

- nMOS, 6 of 3,360 holdout rows, at W = 1000 nm, L = 1800 nm
  and `V_DS = +0.90 V`. Residual +1.030512 comes from default `ute` near the sharp saturation knee.
- pMOS, 12 of 3,360 holdout rows, at L = 180 nm and `V_DS = −0.90 V`.
  The W = 1000 nm residual is +1.025716 and the W = 1010 nm residual is +1.003725.
  Default `at` acts on the fitted short-channel `vsat` of 7,859 m/s.

Every other observable and unlisted row stays at a strict residual magnitude ≤ 1.0.
The pair screens for large inconsistencies and establishes no temperature trend.

Outside the checked AC points, a separate-terminal probe at 25 °C and 300 kHz with
`V_GS = V_SB = V_DS = 0 V` gives small negative `Cgs` with the fitted `noff`.
For W = 1000 nm and L = 1800 nm, it reads −0.71 fF for nMOS and −0.31 fF for pMOS.
At `V_DS = 0 V`, `Cgs` stays negative through weak inversion up to
`|V_GS|` ≈ 0.48 V for nMOS and 0.31 V for pMOS. The most negative values are
−1.36 fF at `|V_GS| = 0.26 V` for nMOS and −0.50 fF at `|V_GS| = 0.16 V` for pMOS.
At `|V_DS| = 20 mV`, `Cgs` is positive for both devices from `|V_GS| = 0` to 0.48 V.

The [operating points and bank counts](../devices/thkox/ac_range.json),
[analytical bands](../checks/models/thkox/ac_criteria.py) and
[frozen project targets](../models/targets/thkox/ac13/) define these comparisons.

<a name="checked-bank-sizing-example"></a>
#### Checked bank-sizing example

At `V_DS = +1.80 V` and `V_SB = 0 V`,
a tied nMOS bank with W = 1000 nm, L = 180 nm and N = 12
conducted **+3000 µA for the bank** and **+250 µA per unit** (rounded).
Use one guarded X instance per unit, each with its own well, transistor island and
contacted body tap. Join corresponding terminals in metal. Terminal currents
and small-signal capacitances add linearly at identical per-unit bias. The bench
omits layout coupling between units.

| Point | Measured gate-to-source voltage | Gate headroom |
| --- | --- | --- |
| 25 °C loaded AC | +1.558 V | 0.192 V |
| 27 °C separately re-biased holdout | +1.564 V | 0.186 V |

Headroom is the distance to the `|V_GB| = 1.75 V` bench endpoint.
With this tie, B follows S during a source drive. With separate wiring, B instead
stays at its own AC return during that drive. The independently driven body’s
`D←B` current is a separate transfer response. At 25 °C and 300 kHz, the bank's junction
`Cdb` is 4.34 fF and the bank’s drain admittance has a total capacitive term of
5.14 fF. The drain node sees that admittance plus the external parallel R and C.
The bank was sampled at 100 kHz, 300 kHz and 1 MHz only.

## Checked transistor instances

Use `nfet_core_x` and `pfet_core_x` for checks against the declared
ranges, the geometry grid and whole finger and multiplier counts.
The typical section is `tt` in `zpdk45_mc.lib`; the four shifted
corners are in `zpdk45_corner.lib`, and the five Monte Carlo sections
are in `zpdk45_mc.lib`. Each embeds its own private transistor model.
A stale `zpdk45.lib` beside a circuit cannot replace that model.

Direct transistor instances in `zpdk45.lib` do not enforce the geometry
grid, whole finger or multiplier counts, or their maximum counts.
A width or length up to about 1 nm below the declared minimum or above
the maximum can be accepted. Use the subcircuits for the checked form.
Their dimension range comparisons allow a relative numerical difference
of 1e-12 (a project value) so equivalent `u`, `n` and exponent spellings
are accepted at the limits. The declared ranges remain unchanged.

Finger and multiplier counts within a relative 1e-9 of the nearest whole
number are accepted and use that whole number in every expression. This
is a project numerical allowance; for example `nf={1.17u/90n}` uses 13.
Values farther from a whole number are refused.

A range or whole-count refusal prints `could not find a valid modelname`.
The line above names `zpdk45_refuse_<reason>` for the guard that refused
the value. In a `.control` sweep using `alterparam` and `reset`, a refused
value prints the error while ngspice keeps the previous circuit and exits
0. Every later point repeats the last good result because later
`alterparam` commands are ignored. Source the netlist again to continue.
Inspect the messages as well as the exit status.

The transistor cards were fitted to current targets. Their gate
capacitance in depletion and accumulation is not a checked quantity.
It has been compared with a solution that follows the doping and oxide
values only for the pMOS card: the
[varactor comparison table](#comparison-with-pmos-gate-capacitance)
records differences of well over 100 % at the worst points, most of it
a flat-band offset. Use the MOS varactor when you need a capacitor.

### Terminal capacitances

The four source and drain capacitance parameter pairs are equal. For
one finger, the
two body-junction capacitances agree at zero bias, and exchanging the
channel terminals preserves capacitances seen by the circuit at nonzero
drain bias. The check covers |Vds| = 10 mV, 100 mV and 1 V, with
|Vgs| = 0 and 1 V, within a relative 1e-6 (a project allowance).
LVS accepts either orientation.

With the channel on, near zero drain bias, the compact model divides
the gate share, the body share and the capacitance seen looking into
each channel terminal unequally between the two terminals. A body
share can be negative. The table gives larger-to-smaller ratios for
the gate shares and terminal totals at Vds = 0 and |Vgs| = 1 V, with
the other terminals AC-grounded. It also gives the measured intervals
of |Vds| where those shares become equal as the drain bias grows.

| Device | W/L (µm) | Gate ratio | Terminal-total ratio | Gate crossing (mV) | Terminal-total crossing (mV) |
| --- | ---: | ---: | ---: | ---: | ---: |
| nMOS | 0.09/0.05 | 1.68 | 1.79 | 50–100 | 100–200 |
| nMOS | 0.09/20 | 1.7 | 1.44 | 100–200 | 100–200 |
| nMOS | 20/0.05 | 1.69 | 2.35 | 50–100 | 100–200 |
| nMOS | 20/20 | 1.68 | 1.44 | 100–200 | 100–200 |
| nMOS | 1/0.2 | 1.52 | 2.26 | 50–100 | 100–200 |
| pMOS | 0.09/0.05 | 1.72 | 1.81 | 50–100 | 100–200 |
| pMOS | 0.09/20 | 1.75 | 1.45 | 100–200 | 100–200 |
| pMOS | 20/0.05 | 1.73 | 2.4 | 50–100 | 100–200 |
| pMOS | 20/20 | 1.73 | 1.44 | 100–200 | 100–200 |
| pMOS | 1/0.2 | 1.55 | 2.29 | 50–100 | 100–200 |

Near zero, the larger gate share and terminal total follow the channel
node at the higher voltage for nMOS, or the lower voltage for pMOS.
The shares exchange abruptly when the sign of Vds changes. The drawn
orientation decides their assignment only at exactly zero drain bias.
The sign step is resolved between −1 pV and +1 pV, with identical
results in both sweep directions. The near-zero imbalance fades as
|Vds| grows towards the crossings above; farther away, the shares
continue to vary with bias and need not stay equal. The sums over
both terminals are continuous through zero. A transistor used with
source and drain tied together is not affected by this split. It
matters for a switch or pass transistor that is on and simulated
around Vds = 0. At zero drain bias, separate one-finger measurements
at |Vgs| = 0 and 1 V excite the gate, the body, and source and drain
together. The complex currents at the two channel terminals agree
within the relative 1e-6 allowance for each excitation. In these
measurements the unequal division acts on source–drain voltage only.

The table is taken at |Vgs| = 1 V. A separate one-finger sweep at zero
drain bias records |Vgs| = 0 to 1.1 V in 0.1 V steps (project values) for these geometries.
Both ratios grow at every sampled step within 0.6–1.1 V in every recorded case.
The largest recorded nMOS terminal-total ratio is 10.1, at W/L = 0.09/20 µm and |Vgs| = 0.4 V.
The largest recorded pMOS terminal-total ratio is 49.3, at W/L = 20/20 µm and |Vgs| = 0.3 V.
The two gate shares have opposite signs at some recorded gate voltages.

Changing `xpart` to 0.5 or 1 did not remove the step. Changing `capmod`
to 0 or 1 retained an on-state step and changed the model's target measurements.
The shipped `capmod` and `xpart` remain unchanged.

These are project measurements with pinned ngspice 44.2, at the
typical corner and 27 °C, at the four geometry range corners and
W=1 µm, L=0.2 µm, using 1 MHz AC excitation (a project value).
The checked transistor subcircuits compute source and drain diffusion
area and perimeter from the drawn geometry, including shared diffusions
and narrow contact lobes. Source gets both outer diffusions for an even
finger count; each terminal gets one for an odd count. LVS treats source
and drain as interchangeable: a layout with its outer diffusions on the
schematic's drain passes LVS while simulation assigns the two unequal
junction capacitances to the opposite nets.
For a transistor whose diffusions differ from the stand-alone transistor
layout, such as one inside a standard cell, give `as`, `ad`, `ps` and `pd`:
all four or none; the checked subcircuits refuse a partial set. The values are
totals over all fingers, areas in m² and perimeters in m including the gate edge.
The kit does not check supplied values against any layout. The LVS netlist reader
accepts these terms on direct and checked instances, including a partial set
that the simulator refuses on a checked subcircuit.
At W=1 µm per finger, NF=2, zero bias and 27 °C, the measured source/drain
junction-capacitance ratios are 1.46 for nMOS, 1.45 for pMOS.

Unchecked direct model instances without explicit areas and perimeters
use rectangular diffusion distances. At per-finger widths of 115 nm
and above they reproduce the transistor layout. Below 115 nm
they omit the contact lobes: zero-bias junction capacitance is low by
up to 9.7% at 90 nm (project measurements). Checked subcircuits and
instances with explicit areas and perimeters do not have this omission.
An instance that supplies only some of AS, AD, PS and PD gets the other
terms from the card's distances; give all four or none.

Generated cell netlists carry explicit AS, AD, PS and PD from their drawn
diffusions. Shared areas and isolation edges are divided between terminals;
each terminal keeps its gate edge. Exact per-net geometry checks and
zero-bias junction-capacitance checks at the typical corner and 27 °C cover
all generated cells. LVS checks connectivity and transistor dimensions,
but does not compare diffusion areas or perimeters. These areas describe
the generated cells; hand-edited cell netlists have no such guarantee.

Only zero-bias junction capacitance at 27 °C is checked against the drawing.
Its dependence on bias, the absence of a temperature dependence, and the
junction leakage current come from the compact model's defaults and are
not project values.

## Library section selection

When you use passives, select one passive section per run. If you use
transistor subcircuits, select one transistor section per run.
The base `zpdk45.lib` may also supply direct
instances alongside global-corner or typical subcircuits. Those direct
instances always simulate the typical corner.

When two transistor sections define the same subcircuit, the pinned
ngspice exits with status zero and retains the first definition. Look for
`Warning: redefinition of .subckt …, ignored` in its output. The libraries
cannot reliably reject this combination.

With `zpdk45_mc.lib` or `zpdk45_corner.lib` loaded, combining passive
sections can make pinned ngspice 44.2 print
`Warning: redefinition of .subckt res_poly, ignored`, keep the first section's
definition and exit with status 0. Combining passive sections in a standalone
passive run can give a parameter error. Check the log for redefinition warnings
even if ngspice exits successfully.

Loading the base library beside a global-corner section produces no
warning about mixing corners: direct instances stay at the typical
corner while subcircuits take the selected corner. A netlist mixing
direct instances, such as digital cells, and subcircuits therefore leaves
those digital cells at typical conditions during a corner run.

Typical, global-corner and mismatch subcircuits can run beside the base
library and user `.model` statements before or after the instance.
MOS, diode, switch and resistor models are covered. Models beside their
devices inside instantiated user subcircuits and passive devices work.
A user's nested MOS subcircuit whose model is defined only in an enclosing
subcircuit fails with `could not find a valid modelname` when a mismatch
section is loaded. The base library or any top-level model already causes
the same error. Keep that model beside its MOS device.

## Large circuits

Each transistor subcircuit instance carries its own model copy. Loading
many instances grows roughly with the square of their count. With pinned
ngspice 44.2, one project measurement of the `tt` section, nMOS W=1 µm,
L=200 nm and NF=M=1, took 2.167 s, 44.601 s and 210.216 s to source 1500, 6000 and 12000
instances respectively, without an operating-point analysis. These are
elapsed load times on one machine, not performance guarantees.

For the same geometry and pinned tool, sourcing 200 instances in
`tt_mc` took 3.973 s, compared with 0.124 s in `tt` (the median of
three typical loads). These serial measurements exclude operating-point
analysis. A mismatch sample re-reads the circuit, so this load cost recurs
for every sample. Timings depend on the machine and circuit.

## Layout versus schematic (LVS)

With `--reference` (JSON) or `--netlist` (SPICE), KLayout compares
connectivity and drawn device parameters. The comparison excludes
transistor diffusion areas and perimeters and uses no model values.

With `--mixed-netlist` (CDL), label each port and wire of the top in
the layout top. Internal block nets are matched by connectivity. Device
connections and drawn parameters must agree under one net mapping.
Moves within a net, consistent whole-net renames, and exchanges of
equivalent terminals or identical unlabeled branches are invisible.

Top labels must match the CDL spelling, including case. Mixed LVS
ignores other top labels, child labels, `--netgen` and `--netgen-setup`.
A missing or misplaced required top label gives exit 1. The net names
appear only in the report file.

Mixed LVS counts identical transistors in parallel on the same four
nets across the whole top. More than 100 in the CDL gives
`OUT_OF_RANGE: M` (exit 2).

With two jobs and the pinned tools, DRC and LVS each took about four
seconds on the inverter. Use `--timeout SECONDS` with either
command to limit each tool invocation. A KLayout timeout gives
`KLayout application could not run` (exit 2).

All LVS modes treat separately drawn p-wells in two ground domains
as separate nets unless a conductor joins them. The p-substrate
provides no electrical connection in LVS.

## Routed LVS

With `--routed-netlist` (CDL), netgen compares MOS connectivity
and the drawn W, L and NF exactly. It groups parallel devices and
excludes diffusion areas and perimeters from the comparison.

In kit 1.4, routed LVS also checks isolated, on-grid thick-oxide nMOS and
pMOS units with tied or separate bodies. Use metal1, metal2 and via1.
The saved masks must provide a contacted metal1 body landing on the
source side. The ordered comparison checks class, drawn W and L, D/G/S/B
connections and the number of units, each with NF = M = 1.
Thin MOS can share the layout and keeps its usual terminal and parallel
device rules. [Thick-oxide placement and LVS](guide/thick-oxide.md#routed-lvs-and-parasitic-extraction)

The published fractional-N layout matched its CDL with 17,846 grouped
MOS devices per side, or 20,132 transistors counting parallel copies.
In the v0.5 preview, the controller matched at 18,058 grouped devices
per side, or 19,982 transistors counting parallel copies. With two separate
copies of that preview layout (5,870 synthesized cells), LVS matched
36,116 grouped devices per side.
With two jobs, this larger LVS run used up to 1.112 GB of resident memory
per process. These v0.5 preview measurements apply to the
checked layouts with axis-parallel shapes and the pinned tools.

One slanted shape on a tested layer, such as a well, implant, marker, poly,
contact or capacitor metal layer, makes each device that uses it test the
whole drawn layer. On an earlier v0.5 preview route of the fractional-N
controller using area-only wire capacitance, adding a single 45° triangle
on the n-well layer made the run slow enough that it was stopped while
KLayout was still working. The largest process used 0.590 GB of resident
memory with two jobs.

## Passive and multiplier checks

The shipped `res_poly` model uses the generic `poly` sheet resistance of 7.8 ohm/sq from
`tech/stack.json` as a placeholder pending a dedicated silicide-blocked sheet resistance in v7.0.
All three sections follow the library formula within 0.1 % at -40, 27 and 125 °C.
Temperature coefficients and section multipliers are project values.

The square spiral is a nominal series R–L model for DC and low frequency.
The `typ`, `high` and `low` sections of `zpdk45_inductor.lib`
use the same nominal resistance and inductance. The spiral has no
characterized process corners. The passive library `zpdk45_passive.lib`
does not define `ind_spiral`.
Resistance includes both metals from pin centre to pin centre and the
nominal via9 cut resistance. The addition of 0.386 squares per metal10
elbow is a project value chosen to match the kit's layout resistance extraction.
The extractor's formula for a right-angle metal10 bend adds
2·ln(2) − 1 = 0.38629 squares. The extractor gave 0.38629 squares on the
1.2 µm bend coupon. The correction comes from that formula and has no
physical measurement basis.
A field solution for a uniform-sheet right-angle bend gives about −0.44
squares relative to the same centreline count. The elbow term accounts
for up to about 6% of the model's DC resistance. Using the field correction
would lower the modeled DC resistance by up to about 13% of the model
value, as for a two-turn coil with 120 µm span, 23 µm width and 1.5 µm
spacing.

The rectangular-bar sum gives the partial inductance of the open path
from A to B. It omits winding and substrate capacitance, bend and via
fields, external leads and the return path, and skin and proximity effects.
There is no RF quality factor, self-resonance or silicon validation.

In the [LC tank](guide/spiral-inductor.md), the circuit model of a 1.402 pF
MOM capacitor across a grounded four-turn coil gives a 2.88 GHz impedance
peak near 79.7 Ω and a 355 ps ring-down period with a 195 ps amplitude decay
time at 27 °C (numerical band 1%). This frequency is far above the DC and
low-frequency range of the coil model and the winding capacitance has no
established upper bound, so the resonance is a circuit-model demonstration only.

The opt-in `spiral-rc.lib` uses the selected wire corner at 27 °C.
The sheet factor multiplies both metal paths, including the signed
metal10 elbow term. The via factor applies to the resistance per
cut divided by the number of parallel cuts. The partial inductance
uses the same rectangular bars in every section.
The checks compare simulated DC resistance within 1e-10 relative
and partial inductance within 2e-5 relative against the saved masks.
The layout comparison reports raw native resistance and applies
the difference between +0.386 and 2·ln(2) − 1 squares once per metal10
winding elbow at the selected sheet resistance. The sampled coils
must agree within 1%, and the one-bend measurement must transfer to
the seven-bend coupon within 0.0000005 Ω.

Monte Carlo multipliers instantiate independent random copies. Their
individual currents need not be identical. The library check measures
exact current scaling with instance mismatch offsets neutralized at
run time, and separately checks finite operating points with the shipped
random expressions active. Paired seeded currents and nominal currents
must equal the previous library exactly, at small, large and multi-finger
geometries as well as the nominal geometry. This
comparison does not validate the physical mismatch statistics.

## Standard cells and technology LEF

This section describes the 4.5 standard-cell library. See the
[5.0 compact standard cells](#release-50-compact-standard-cells) for the current kit.

The predictive `zpdk45_std` library contains 53 cells:

`INV_X1`, `NAND2_X1`, `DFF_X1`, `TAPCELL_X1`, `NOR2_X1`, `AOI21_X1`, `OAI21_X1`, `TIEHI`, `TIELO`, `FILL_X1`, `FILL_X2`, `FILL_X4`, `BUF_X1`, `AND2_X1`, `OR2_X1`, `XOR2_X1`, `MUX2_X1`, `NAND3_X1`, `NOR3_X1`, `AOI22_X1`, `OAI22_X1`, `INV_X2`, `INV_X4`, `BUF_X2`, `BUF_X4`, `NAND2_X2`, `NOR2_X2`, `DFFR_X1`, `DLH_X1`, `CLKBUF_X1`, `CLKBUF_X2`, `NAND4_X1`, `NOR4_X1`, `AND3_X1`, `OR3_X1`, `XNOR2_X1`, `AOI211_X1`, `OAI211_X1`, `NAND2B_X1`, `NOR2B_X1`, `AOI31_X1`, `OAI31_X1`, `OAI221_X1`, `AOI221_X1`, `NOR4_X2`, `DFFR_X2`, `DFF_X2`, `DFF_X4`, `INV_X8`, `BUF_X8`, `NAND2_X4`, `NOR2_X4`, `SDFF_X1`.

Rows are 1.4 µm high, with 140 nm supply rails.
These dimensions are derived from the technology and project architecture.
Logic cells have no body contacts; place tap cells so every source/drain
region is within 20 µm of a tap of its well type
under PRJ.WELL.TAP.1 (a project value).
Native DRC and LVS cover default cell geometry beside a tap; DRC also
covers all cells abutted in normal and mirrored rows. Pure Python spacing
and enclosure checks cover every cell and both rows at default geometry;
full tests sweep each cell over both width axes, corners and seeded joint
points in the declared template envelope. Density warnings count clean fixtures.
LVS matches of cells with devices and rail-only matches of fillers and the
tap are counted separately; rail-only matches establish supply nets only.

Sequential cell logic is checked at switch level. The Verilog check
takes expected combinational outputs from the same truth table used to
generate the Verilog. It simulates the sequential models and compares
their outputs with the expected sequence. The cells' transistor netlists
are outside this logic simulation. LVS establishes connectivity and
device parameters. It does not check timing, races, setup or hold times.
The [platform](#openroad-platform) and [routed flow](#rtl-to-routed-layout)
sections describe the checks that use complete designs.

`libs.ref/zpdk45_std/verilog/zpdk45_std.v` contains functional Verilog
models without delays, timing checks or power-aware behavior. The
`USE_POWER_PINS` macro adds `VDD` and `VSS` ports for connectivity.
Combinational outputs are unknown if the known inputs do not
determine the output. Taps and fillers have no modeled function.
Storage starts unknown. Flip-flops capture the data value on a
rising edge, and the latch passes data while its gate is high.
The scan flip-flop `SDFF_X1` captures `SI` instead of `D` when `SE` is high.
Use it by explicit instance. Automatic synthesis mapping excludes it.
The libraries have no `test_cell` group, so tool-driven scan insertion is unsupported.
An unknown data value is passed or captured like any other value.
Under Verilog event rules, transitions involving unknowns can count
as edges. Reset clears only when low, and an unknown latch gate
holds the previous value. When reset goes from high to unknown without
a clock edge, event-driven simulators load the resettable flip-flop's
data value, while the pinned Yosys keeps the state.

Cell CDL uses direct transistor lines; the generator checks their
geometry against device contracts. These lines do not provide the
checked analog subcircuit interface described above.

Technology LEF gives a separate antenna ratio limit for each metal
layer. Connected n-diffusion exempts the net at that layer.
Technology LEF has no cut or cumulative antenna limits, capacitance
tables, end-of-line rules or area rules.
Routing directions are project conventions. Exact parse-back and
KLayout reading are checked. The digital smoke check reads technology and cell
LEF in OpenROAD and compares layer, via, library-cell and instance counts.
It checks no routing or rules in OpenROAD.

## SRAM read timing

The routed 4-word, 2-bit SRAM samples on the rising clock edge. The
predictive simulations include resistance and capacitance estimated from
the routed wires and a capacitive load on each output bit. In the tests,
row 0 represents addresses near the column periphery and
row 3 represents addresses at the far end. Their adjacent words are in rows
1 and 2, respectively.
The write flips the target word from binary 01 to 10 or from 10 to 01.
The next two edges read the target and neighbor. The neighbor has either
the same new word or its complement, so consecutive reads can switch
between 01 and 10 in both directions.

At legal loads, each bit of both words must stay at or below 0.1 VDD
for low or at or above 0.9 VDD for high, from 700 ps after its
launching CLK 50% crossing until the next rising edge. The window comes
from the 800 ps cycle used to qualify the core. It reserves 50 ps for
DFF_X1 setup, rounded up from 49.5 ps across the three maximum timing libraries.
It also reserves 50 ps for clock and data uncertainty (project value).

The first sampled load is 0.25 fF.
There is no lower load check. At zero load, the capacitance check reports
`MET` and the read tables extrapolate to a shorter delay than at the first sampled load.
Each DOUT bit supports a maximum load of 4 fF. Liberty stores the limit
as `max_capacitance`. For a larger load, put a buffer after DOUT and keep
the wire and buffer input within that limit.
The read-window requirement applies at loads up to 4 fF.

In the SS pilot with 1,000 ps between edges, row 3 read 10 and
row 2 read 01. In DOUT[0], DOUT[1] order, the rail crossings were
671.269 and 643.033 ps after the target launch and
644.490 and 669.909 ps after the neighbor launch.
At SS with 160 ps clock slew and 4 fF load, the settling margin is 28.7 ps.

The propagation tables cross clock slews of 2, 5, 10, 20, 40, 80, 160 ps with
output loads of 0.25, 0.5, 1, 2, 4, 8, 16 fF. The read grid has
49 combinations per corner, with 35 legal and 14 overload points.
Keep CLK and input slews at the macro pins within 2–160 ps.
OpenSTA extrapolates the read tables without a warning. Compare the pin
reports with both ends of the measured range even when STA reports a path.
The example uses `set_max_transition` to check the upper bound on data pins
and propagated clocks. For an ideal clock, compare the `Slew` column at
`mem/CLK` with the measured range by hand.
STA gives no diagnostic below the first sampled slew.
[Inspect pin slews in the read example](guide/digital-flow.md#use-an-explicit-sram-instance).

The early and late bounds are selected independently for each bit,
polarity and quantity. Delay runs from CLK 50% to DOUT 50%. Output
transitions run from 20% to 80% on a rise and 80% to 20% on a fall.

Each bit of DOUT supports at most 4 fF of combined wire and receiver load.
The 8 and 16 fF points use a 2,000 ps read cycle to measure delays and
transitions beyond that limit.

A stronger output stage could raise the load limit in a later release.
Measure write timing again, including cases in which a stronger output
stage also changes the routing or the write path.

Setup and hold measurements use 5 slew pairs, with clock slew first
and input slew second, in ps. The sampled pairs are (2, 2), (2, 160), (160, 2), (160, 160), (20, 20).
The other 44 combinations of the seven clock and seven input slews
were left unmeasured.
Both outputs carry 2 fF during these measurements. The follow-up reads
use 20 ps clock slew. Each setup or hold value in Liberty is the largest
signed passing requirement across the sampled pairs for that pin, mode
and input edge. Address checks apply in read and write, data checks on
writes, WE checks when CS is high, and CS checks in all modes. Both
timing views use the same scalar values, including negative hold times.
Changing the pin slew leaves these scalar requirements unchanged.

At each corner, the Liberty minimum period uses the longest measured passing
bound among access pairs that include a read. It preserves the 700 ps
readback window. Write-only minimum periods are reported separately as
measurements. STA checks the Liberty period and the high and low pulse
widths against the clock waveform.

| Corner | Liberty minimum (ps) | Limiting access pair | Write-only minimum (ps) |
| --- | ---: | --- | ---: |
| TT | 700.5859375 | read/read | 392.057291667 |
| SS | 779.1015625 | read/read | 557.259114583 |
| FF | 700.5859375 | read/read | 320.3125 |

The 700.586 ps TT/FF read period reflects the 700 ps readback-window floor, and faster operation is unmeasured.

The timing was measured in circuit simulations. The provisional flag only
marks that the raw data file was written during collection.

The timing check runs 30 independent electrical replay decks
from the original collection of 4,680 cases. The samples check
verifies that inventory, the compact record’s 32,322 deck receipts
and its stored evidence, including the replay references, without running
electrical decks.
[Run the timing and samples checks](guide/digital-flow.md#use-an-explicit-sram-instance).

### Clock measurements

Clock pulse widths and periods were measured with 4 fF on each output. For
each high or low width, both Liberty views use the largest passing value
across clock slews, rows, histories and the four ordered read/write pairs.

| Corner | Minimum high width (ps) | Minimum low width (ps) |
| --- | ---: | ---: |
| TT | 268.04296875 | 277.7890625 |
| SS | 389.869140625 | 384.021484375 |
| FF | 197.87109375 | 218.337890625 |

The write/write measurements below give the passing minimum period for
each clock slew.

| CLK slew (ps) | TT (ps) | SS (ps) | FF (ps) |
| ---: | ---: | ---: | ---: |
| 2 | 386.393229167 | 549.70703125 | 288.216145833 |
| 5 | 386.393229167 | 549.70703125 | 288.216145833 |
| 10 | 386.393229167 | 550.651041667 | 288.216145833 |
| 20 | 385.44921875 | 550.651041667 | 286.328125 |
| 40 | 381.673177083 | 548.763020833 | 282.552083333 |
| 80 | 378.841145833 | 544.986979167 | 280.6640625 |
| 160 | 392.057291667 | 557.259114583 | 320.3125 |

After stressing two consecutive accesses at cycles 5 and 6, the clock
tests read back the priming, target and neighbor words at normal spacing
in cycles 7 through 9. An unsettled or wrong follow-up word fails the
trial. The limits use the passing endpoint of each fail/pass bracket.
Simulator errors, invalid rail readings and unreadable initial priming
reads are excluded from these endpoints.

The table gives the endpoints for the high and low pulse widths, the
read-inclusive periods and the longest write/write period at each corner.

| Corner | Limit | Access pair | CLK slew (ps) | Target row | Failed (ps) | Passing (ps) | What failed |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| TT | High width | read/read | 2 | 0 | 267.068359375 | 268.04296875 | cycle 5, expected `01` (observed `00`) |
| TT | Low width | write/read | 160 | 0 | 276.814453125 | 277.7890625 | cycle 6, expected `01` (observed `00`), cycle 9, expected `01` (observed `00`) |
| TT | Read-inclusive period | read/read | 2 | 0 | 700 | 700.5859375 | cycle 5, expected `01` (read window closed) |
| TT | Write/write period | write/write | 160 | 0 | 391.11328125 | 392.057291667 | cycle 8, expected `11` (observed `01`) |
| SS | High width | read/read | 20 | 0 | 388.89453125 | 389.869140625 | cycle 5, expected `01` (unsettled) |
| SS | Low width | read/read | 160 | 0 | 383.046875 | 384.021484375 | cycle 6, expected `10` (unsettled) |
| SS | Read-inclusive period | read/read | 20 | 0 | 778.515625 | 779.1015625 | cycle 5, expected `01` (unsettled) |
| SS | Write/write period | write/write | 160 | 3 | 556.315104167 | 557.259114583 | cycle 8, expected `11` (observed `01`) |
| FF | High width | read/read | 2 | 0 | 196.896484375 | 197.87109375 | cycle 5, expected `01` (observed `00`) |
| FF | Low width | write/read | 160 | 0 | 217.36328125 | 218.337890625 | cycle 6, expected `10` (observed `11`), cycle 9, expected `10` (observed `11`) |
| FF | Read-inclusive period | read/read | 2 | 0 | 700 | 700.5859375 | cycle 5, expected `01` (read window closed) |
| FF | Write/write period | write/write | 160 | 0 | 319.368489583 | 320.3125 | clock missed its 20–80% swing |

### Input capacitance and standby leakage

Input capacitance is the measured charge divided by the voltage step.
For each pin and edge, both Liberty views use the maximum across the
seven measured slews. The pin capacitance is the larger of the two
edge values.

| Input | TT rise / fall (fF) | SS rise / fall (fF) | FF rise / fall (fF) |
| --- | ---: | ---: | ---: |
| `CLK` | 21.7889390876 / 21.0861463911 | 21.5715856363 / 20.9070595903 | 22.0164053297 / 21.2772678984 |
| `CS` | 2.42936397554 / 2.42940468279 | 2.41038328374 / 2.41038533957 | 2.45098817814 / 2.45100785494 |
| `WE` | 2.42701760996 / 2.42705859437 | 2.40803727616 / 2.40803929413 | 2.44864176037 / 2.44866057791 |
| `A[1]` | 2.62874940498 / 2.62879082619 | 2.60976901682 / 2.60977160708 | 2.65037362839 / 2.65039281065 |
| `A[0]` | 2.66042446143 / 2.66046552455 | 2.6414436364 / 2.64144627184 | 2.68204874308 / 2.68206863466 |
| `DIN[1]` | 2.82891598361 / 2.82895852223 | 2.80994335557 / 2.80993151086 | 2.85054003017 / 2.85056058762 |
| `DIN[0]` | 2.83008974669 / 2.83013178875 | 2.81110885736 / 2.8111125852 | 2.85171400482 / 2.85173487708 |

`CLK` loads its driver by about 22 fF (21.79 fF at TT, 21.57 fF at SS, 22.02 fF at FF),
above the 16 fF maximum for standard-cell outputs with characterized drive.
The constant outputs `TIEHI/Y` and `TIELO/Y` lack both a load rating and
switching timing arcs and cannot drive a clock. Release 1.1 has no
characterized kit driver for this load.

Standby is an average over 1 ns in idle with all four rows set to the same word.
Both Liberty views store the largest standby power among the four word
patterns at each corner as `cell_leakage_power` in µW.

| Corner | Maximum standby power (µW) | Supply current (µA) | Stored word |
| --- | ---: | ---: | --- |
| TT | 0.338883353551 | 0.338883353551 | `11` |
| SS | 1.59659934975 | 1.7739992775 | `11` |
| FF | 0.138216913721 | 0.125651739747 | `11` |

### Supply energy per access

The `bounds.access_energy` entries give gross energy in the measurement
record. Each range covers both target rows, both neighbor histories,
both target words and the measured slew/load points. Energy is the time
integral of power drawn from VDD over one access cycle,
including standby and output load. The write interval updates the
target to the word shown. The read interval is the next access, which
reads the updated target. Each interval is 1,000 ps at legal loads
and 2,000 ps at overloads.
[Measurement record](../sram/liberty/record.json).

| Corner | Operation | Output load | Range (fJ/access) | Minimum measured with | Maximum measured with |
| --- | --- | --- | ---: | --- | --- |
| TT | read | Legal | 99.3406032351–116.21097523 | 0.25 fF, 10 ps, row 0, matching, word `01` | 4 fF, 160 ps, row 3, complementary, word `10` |
| TT | read | Overload | 107.737149543–129.020586181 | 8 fF, 10 ps, row 0, matching, word `01` | 16 fF, 160 ps, row 3, complementary, word `10` |
| TT | write | Legal | 98.386701698–108.49699974 | 1 fF, 10 ps, row 0, matching, word `01` | 2 fF, 160 ps, row 3, complementary, word `10` |
| TT | write | Overload | 98.7103276531–108.811188097 | 8 fF, 10 ps, row 0, matching, word `01` | 8 fF, 160 ps, row 3, complementary, word `10` |
| SS | read | Legal | 80.9081036617–91.5181811088 | 0.25 fF, 10 ps, row 0, matching, word `01` | 4 fF, 160 ps, row 3, complementary, word `10` |
| SS | read | Overload | 89.0312079331–103.210823542 | 8 fF, 10 ps, row 0, matching, word `01` | 16 fF, 160 ps, row 3, complementary, word `10` |
| SS | write | Legal | 80.1284143013–85.2826247728 | 4 fF, 10 ps, row 0, matching, word `01` | 0.25 fF, 160 ps, row 3, complementary, word `10` |
| SS | write | Overload | 81.6369362739–86.7819882912 | 16 fF, 10 ps, row 0, matching, word `01` | 8 fF, 160 ps, row 3, complementary, word `10` |
| FF | read | Legal | 121.752569456–152.761636141 | 0.25 fF, 5 ps, row 0, matching, word `01` | 4 fF, 160 ps, row 3, complementary, word `10` |
| FF | read | Overload | 131.706895074–168.09789762 | 8 fF, 5 ps, row 0, matching, word `01` | 16 fF, 160 ps, row 3, complementary, word `10` |
| FF | write | Legal | 120.819274437–143.088228369 | 4 fF, 5 ps, row 0, matching, word `01` | 4 fF, 160 ps, row 3, complementary, word `10` |
| FF | write | Overload | 120.952593391–143.215112984 | 8 fF, 5 ps, row 0, matching, word `01` | 16 fF, 160 ps, row 3, complementary, word `10` |

## OpenROAD platform

The generated platform uses the kit site, cell GDS and LEF, technology LEF
and the typical maximum Liberty library for routing. Placement packs cells
in site order with one abutting tap per logic cell, in separated
unmirrored rows. Every separate
well island receives a tap; a cell wider than the tap-distance contract
or a design exceeding the available rows is refused.
The default floorplan has 200 sites across and 9 usable rows. These are project choices.
Power straps use project choices expressed as multiples of the kit row
height and minimum metal widths in `generators/digital/platform/choices.py`.
The track offset is a project choice of 1
manufacturing grid step, keeping tracks off the cell boundary; other
on-grid offsets can also route. Pitch and pin directions follow technology LEF.
The signal routing range is a project choice: metal2 through metal10.
If detailed routing leaves any design-rule violations, the flow stops
before writing the routed layout and database.
Two OpenROAD test designs cover the 34 original and 15 added signal cells.
The platform check covers placement legality,
power vias, geometric continuity of every supply rail and cell supply pin,
global and detailed routing, and the merged layout under the full kit DRC
deck. Density results are reported separately. Both well-tap rules must pass.
Wrong track alignment, omitted taps, wrong layer resistance, missing RC
units and omitted via connectivity are deliberate controls. The track
control tests grid alignment only. This adds routing coverage to
the separate cell and technology-LEF checks described above.
The fixture uses metal1 through metal4 and via1 through via3 for routing
and power; it does not establish routed DRC coverage of upper metals or cuts.
Supply terminals are declared on the top strap metal. OpenROAD
`check_power_grid` passes connectivity for VDD and VSS, in addition to
the geometric check. Removing supply via1 connections fails both checks.
Voltage drop and current capacity are not analysed: no activity or source
model is provided.
Nominal layer resistance comes from the technology stack. The kit field
solver gives area and fringe capacitance per length for a minimum-width
isolated wire over a full plane at the next conductor below, open above.
This geometry is a project choice for estimating wire load.
All ten metals and ten cuts are read back from OpenROAD within a
relative allowance of 1e-6.
Command units are explicitly ohms, picofarads and micrometres, independent
of the Liberty resistance unit. Explicit coupling between neighbours,
wire RC variation and an OpenRCX rule file are outside this platform.
The platform check itself includes no clock tree, timing repair, fill,
routed LVS or timing closure.

## RTL to routed layout

The kit command synthesizes synchronous designs with the typical maximum
Liberty library. It then runs floorplan, tapped placement, clock tree, hold
repair, power-grid connectivity, routing, GDS layout assembly, routed CDL
and static timing.

The floorplan target is 55% of the unmirrored row area,
including the area of an abutting tap for each cell. This is a project
value. Designs that fit this target keep the installed floorplan and
packing. Larger designs get a roughly square core with the installed
margins, rounded to whole sites and pairs of rows. OpenROAD places and
legalizes the cells, reserving space for taps. It repairs slew and
capacitance using the slow maximum library with kit data buffers and a project
repair margin of 15% on the electrical limits.
The placement-based wire-length targets are 75 µm
for signal nets in all cores and 60 µm for clock nets in larger cores.
Both are project values in `generators/digital/flow/choices.py`.
OpenROAD warns that a target below its delay optimum can increase wire delay.
The flow uses the typical maximum library for the clock tree and repeats
signal repair with the slow maximum library after clock-buffer legalization
with a fresh placement estimate. In larger cores, if repair changes cells,
OpenROAD globally places every movable cell again with tap padding before
detailed placement. This includes flip-flops and clock buffers. Clock nets
receive no further electrical repair. A later release may repair
clock nets after this step.

Across the five fractional-N runs with this placement step, the peak
clock-buffer load at typical was 12.3 to 14.7 fF (16 fF limit), the peak
clock slew at slow was 127.0 to 158.3 ps (160 ps limit), and typical setup
skew was 132.3 to 137.3 ps. At the same nominal 75 µm signal and 60 µm clock
targets without the step, these were 10.4 fF, 113.8 ps and 126.3 ps.
Dedicated clock buffers peaked at 9.7 fF in that run.
In the matched run with the step, they were 14.1 fF, 127.0 ps and 133.0 ps.

OpenROAD can repair violations flagged on the global routing guides by
moving part of a wire to a higher layer. During repair it suspends the
n-diffusion exemption and applies a project margin of 20%
to the per-metal limit of 300:1. The library has no antenna diode cell.
The routed check uses the full limit and the n-diffusion exemption.
The detailed router ignores the antenna rules, so if it moves a net to a
higher layer and causes a violation, the routed check stops the flow.
The flow writes `antennas.rpt`. To remedy a violation, change a placement
or routing setting and rerun the flow.
In the v0.5 preview, the fractional-N controller’s worst checked ratio
in the kit’s DRC was 231.78:1 on metal2. Nets that reach n-diffusion
are exempt from that check and can have higher ratios. The example checks
apply the kit’s DRC to the merged layout.
The stricter DRC also counts top-level port metal (up to about
0.25 ratio units in the preview examples) and cell pin metal on metal1, below
the signal routing layers.

The grid connects each unmirrored row with metal1 rails, metal4 vertical
straps and metal3 horizontal straps. Larger cores use a project value of
4 times the installed strap pitch with the
installed widths, offsets, spacing within each pair and via stack.
The connectivity checks cover VDD and VSS.

Project clock-buffer choices are CLKBUF_X1, CLKBUF_X2,
with root CLKBUF_X2 and clock-tree options
`-sink_clustering_enable -sink_clustering_size 6 -sink_clustering_max_diameter 30 -dont_use_dummy_load`. Hold repair uses propagated clocks, nominal
placement RC and BUF_X1, BUF_X2, BUF_X4. With the fast minimum library
it repairs to an estimate of at least +0.014 ns for a flip-flop output wired
directly to a flip-flop data input and +0.025 ns for other paths.
The flow checks both margins after legalization.
Both are project values. Designs can protect named synthesized nets from
hold repair. The fractional-N controller protects the net between its reset
flip-flops. Routing and later timing can give different slack.
Global routing uses 0% critical nets, a project value.
With two jobs and the pinned tools, the whole flow took about 8.1–9.1 seconds
for the counter, 19–20 seconds for the ramp controller, 45.4–48.0 seconds for the
programmable divider and 4–5 minutes for the fractional-N controller.
The flow lets each stage finish by default. Add `--timeout SECONDS`
to set a time limit for each stage.

The counter, programmable divider, fractional-N controller and ramp
controller checks require zero routing and antenna violations, zero
unwired nets, zero non-density DRC markers and a routed LVS match.
They require non-negative setup and hold slack and zero total negative
slack at the typical, slow and fast Liberty corners.
Timing reports read the minimum library for early paths
and the maximum library for late paths at each corner.
OpenROAD propagates the clocks before estimating
placement-based wire resistance and capacitance, so the same nominal
SPEF covers clock and signal nets at all corners.
Typical timing requires zero slew and capacitance violations. Slow and fast
timing report these violations without enforcing those electrical limits.
A violation can put a timing lookup outside the characterized grid.
Each corner result records the violation counts and the largest checked
slew and capacitance.
The flow writes timing paths, slacks and skew for each corner.
After the last placement, the flow reports slew and capacitance without
repairing or enforcing their limits. Post-routing electrical violations and
negative setup or hold slack do not cause the flow command to fail.
The example checks enforce the timing criteria above.
After each run, review the placement logs and the antenna count in
`antennas.rpt`. Read the slew and capacitance in each corner timing report,
including the values on clock nets.

### Routed example measurements

All four examples passed with the published library pairs. The
fractional-N controller uses a 4 ns clock. The other examples use 2 ns.
Both periods are project values. The table uses the placement-based wire
estimates. The flow added four hold buffers to the divider, two to the
fractional-N controller, one to the ramp controller and none to the
counter.

| Example | Corner | Worst setup slack (ns) | Worst hold slack (ns) | Slew violations | Peak slew (ps) | Capacitance violations | Peak capacitance (fF) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Counter | Typical | 1.799156 | 0.088580 | 0 | 84.695 | 0 | 7.537 |
| Counter | Slow | 1.710477 | 0.123558 | 0 | 115.227 | 0 | 7.471 |
| Counter | Fast | 1.853337 | 0.067400 | 0 | 64.588 | 0 | 7.605 |
| Divider | Typical | 1.633865 | 0.043452 | 0 | 110.233 | 0 | 6.079 |
| Divider | Slow | 1.477194 | 0.063219 | 0 | 159.043 | 0 | 6.053 |
| Divider | Fast | 1.731423 | 0.032268 | 0 | 79.055 | 0 | 6.106 |
| Fractional-N | Typical | 1.931553 | 0.021485 | 0 | 120.302 | 0 | 14.309 |
| Fractional-N | Slow | 1.031623 | 0.031600 | 1 | 164.427 | 0 | 14.270 |
| Fractional-N | Fast | 2.487383 | 0.016433 | 0 | 91.280 | 0 | 14.350 |
| Ramp controller | Typical | 1.707980 | 0.038786 | 0 | 97.761 | 0 | 11.141 |
| Ramp controller | Slow | 1.583933 | 0.055684 | 0 | 132.497 | 0 | 10.911 |
| Ramp controller | Fast | 1.786654 | 0.029587 | 0 | 74.864 | 0 | 11.380 |

The five runs cover one design, the 2,907-cell fractional-N controller,
in a roughly 227 µm square core. The clock tree and repair buffers raised
tapped utilization from 55% to about 75%. OpenROAD reported 78.4% to 80.4%
use of the available placement area during post-clock global placement.
The floorplan stays fixed as buffers are added. The wire-length and
utilization targets are flow settings with no command-line options.
The full fractional-N check passed with the default settings and with
wire capacitance scaled to 97% and 103% of nominal. It also passed at
signal wire targets of 70 and 80 µm with the default clock target.
All five routes had zero antenna violations. They reached 15.50 fF of
capacitance at typical (16 fF limit), 168.1 ps of slew at slow (160 ps
limit), and 158.3 ps of clock slew at slow. One slow-corner slew violation
remained at nominal settings, at 103% capacitance and at the 70 µm
signal target.
[Placement and routing trials](../generators/digital/README.md#rtl-to-routed-layout)

The fractional-N check also requires typical setup slack of at
least 10% of the period and limits peak resident memory to 3 GB per process.
It caps each process at 4 GiB of address space. These are project values.
With two jobs and the pinned tools, DRC and LVS each took about four
seconds on the inverter. Use `--timeout SECONDS` with either
command to limit each tool invocation. A KLayout timeout gives
`KLayout application could not run` (exit 2).
The registered fractional-N check used up to 1.01 GB of resident memory
per process with eight jobs. Routed LVS on the v0.5 preview controller
used up to 0.609 GB per process with two jobs.
See the [routed LVS limits](#routed-lvs) for the effect of slanted shapes.

The divider's active-low reset `rst_n` asserts asynchronously and uses
an ideal source with a project input delay of 0.0 ns against `clk`.
The source has no input transition, driving cell, synchronizer or reset
tree. The check covers recovery and removal on reset release. The
resulting slack applies to this ideal source. The flow treats
`clk_out` as a data output and defines no generated clock for it. Timing
analysis excludes logic clocked by `clk_out`.

The fractional-N controller samples its reset and serial inputs through two
flops and emits a synchronous clock enable.

The ramp controller uses a 2 ns clock and samples reset and the
comparator output through two flip-flops each. Timing excludes the paths
from those pins to the first stages. The flow protects the two wires
between sampling stages from hold repair. The controller returns a
four-bit code and holds it until the next accepted start or reset.
A comparator transition near a rising edge can shift the result by one
code away from the range ends. The logic check exercises both capture
times. Metastability, the analog ramp and comparator, and the accuracy
of the complete converter need separate analysis.

[Ramp controller](../examples/digital/ramp_ctrl/README.md)

Across 290 timed flip-flop inputs in the v0.5 preview fractional-N controller,
placement-based slack minus slack using wire RC estimated from routed centerlines
ranged from −11.1 to +7.4 ps for fast-corner hold, with worst slacks of
29.2 ps and 29.5 ps respectively. For slow-corner setup the difference
ranged from −27.7 to +25.7 ps, with worst slacks of 1,130.3 ps and 1,158.1 ps.

The placement estimate uses the resistance and capacitance of the
lowest permitted signal layer. Routed-geometry extraction, explicit
coupling between neighbours, wire RC variation, setup optimization, fill,
voltage drop, current capacity and power analysis are outside this flow. The results are
predictive and establish no silicon, manufacturing or sign-off validation.

## Liberty characterization

This section describes the 4.5 library. For 5.0, see the [compact standard-cell timing limits](#release-50-compact-standard-cells).

The 53-cell library has two Liberty files at each of three corners.
Use the minimum library for early paths (hold and removal) and the
maximum library for late paths (setup and recovery). See the
[loading commands for OpenSTA and OpenROAD](guide/digital-flow.md#load-the-timing-libraries).
The two libraries share constraint tables, leakage and one input
capacitance per pin.

Characterization uses cell netlists with checked transistor subcircuits
and drawn diffusion geometry. Results are pre-layout and predictive.
The seven-by-seven characterization grid uses project values. Input slews are
2, 5, 10, 20, 40, 80, 160 ps. Loads are 0.25, 0.5, 1, 2, 4, 8, 16 fF.
The project corners are tt at 1 V and 27 °C, ss at 0.9 V and 125 °C, ff at 1.1 V and -40 °C.
These are timing corners. None is a worst-case leakage corner.
Fast process at high temperature is not characterized.
Input slew is the 20% to 80% time of a linear ramp. Output transition
uses the same thresholds. The load is one capacitor to ground.
Delay uses input and output 50% crossings. Each sensitizing side-input
state has its own conditional arc.
Constraint tables use data and clock slew, with a 4 fF load, a 512 ps
partner margin and a 20% delay-increase boundary (project values).
Setup, hold, recovery and removal are bracket midpoints with resolution ±0.5 ps.
The default limits for output transition (160 ps) and capacitance (16 fF)
are the upper ends of the measured range. The transition limit can be
reached before the capacitance limit. For a 10 ps input transition,
interpolating the maximum-library tables gives a 160 ps output transition
on the slowest edge of `NAND2_X1` at about 14.5 fF at the typical corner
and 10.4 fF at the slow corner. For `NOR4_X1` the corresponding loads
are 4.6 fF and 2.9 fF. At 16 fF, the longest output transitions of
`INV_X1` are 173 ps at typical and 238 ps at slow. The larger `BUF_X8`
drives 16 fF with transitions of at most 24 ps at typical and 34 ps at
slow, rounded to the nearest ps. For a drive like this, 16 fF is the
end of the measured range even though the output still meets the
transition limit. Check both slew and capacitance at every corner.
Behavior outside the grid is uncharacterized.
The simulator aborted eleven setup probes with a time step too small:
eight at the slow corner (`DFFR_X1`, `DFFR_X2`, `DLH_X1` and `SDFF_X1`)
and three at the typical corner (`SDFF_X1`). They completed at half the
time step.

For each input edge and grid point, the minimum library holds the fastest
delay and shortest transition. The maximum library holds the slowest delay
and longest transition. For combinational arcs, the measurements cover
every reachable earlier input state, including the start from a DC operating
point. A history launch starts at least 500 ps after the previous
input edge with the output within 0.5 mV of its DC level.
The wait grows in 250 ps increments as needed, up to 4000 ps.
These are project values.
The resulting entries are measured extremes. Real circuits can fall outside them.
Sequential arcs use only the DC start. Clock-to-output delays and
transitions and all constraint tables are identical in both libraries.

The table gives the largest differences from the DC start in each corner,
with their signs. The minimum delay in the exclusive-or and multiplexer
group differs most at `XNOR2_X1` input `B` with a 160 ps input transition
and 1 fF load. The group with no floating node has its largest delay
difference at `NOR4_X1` input `A`. Where no internal node floats before
launch, maximum delay equals the DC-start delay. Median delay differences
in magnitude are below 0.15 ps in each group and corner. The largest
transition differences are at input `B` of `XOR2_X1` or `XNOR2_X1` with
a 160 ps input transition.

| Entry minus DC-start value (ps) | Fast | Slow | Typical |
| --- | ---: | ---: | ---: |
| Minimum delay, floating node in XOR, XNOR or multiplexer | −7.9 | −11.4 | −10.2 |
| Minimum delay, floating node in another cell | −0.8 | −0.9 | −1.2 |
| Minimum delay, no floating node | −1.1 | −1.7 | −1.6 |
| Maximum delay, all groups | +1.15 | +1.02 | +1.25 |
| Minimum transition, all groups | −6.9 | −10.5 | −9.0 |
| Maximum transition, all groups | +3.1 | +5.0 | +4.6 |

At the fast corner, 7.0 ps of the 7.9 ps delay difference on that
`XNOR2_X1` edge remains 100 ns after the previous edge. At the slow
corner, the 11.2 ps difference on `XOR2_X1` input `B` at 160 ps slew
and 0.5 fF falls to 10.4, 8.9, 6.6, 3.4, 0.3 and 0.0 ps after 1, 2, 4,
8, 16 and 32 ns, respectively. The typical-corner measurements give the
table gaps above at the characterization dwell. The longer-period sweep
covered the fast and slow corners.

In a simulated flip-flop–gate–flip-flop path with a 500 ps period and
nominal loads, analysis with the DC-start table put the arrival through
`XOR2_X1` input `B` later than the fastest history by 2.9 ps (4.7%) at
fast, 5.2 ps (4.5%) at slow and 4.0 ps (4.8%) at typical. After removing
the offset on the same path with a DC start, the fastest histories arrived
earlier than the minimum-library arrival by the amounts below. The capture
clock was low throughout the data transition. In the heavy-load NOR4
fixtures, the next capture edge was 1 ns after launch at fast and slow
and 1.5 ns at typical.

| Arrival before the minimum-library prediction after DC correction (ps) | Fast | Slow | Typical |
| --- | ---: | ---: | ---: |
| `XOR2_X1` input `B`, nominal load | 0.05 | 0.14 | 0.07 |
| `NOR4_X1` input `A`, nominal load | 0.05 | 0.21 | 0.10 |
| `NOR4_X1` input `A`, 16 fF fast and typical, 8 fF slow | 0.15 | 1.42 | 1.05 |

The timing tables describe cells whose nets have finished their previous
transition. Keep each net’s 20% to 80% transition time below one sixth of
the shortest interval between its edges. For data nets, use one sixth of
the clock period as the `set_max_transition` limit. With a 160 ps
transition on the launching flip-flop output, its clock-to-output delay
was 16.5 ps shorter at the fast corner and 22.7 ps shorter at the slow
corner than the settled start at 500 ps between edges. At 750 ps the
differences were 1.5 and 3.2 ps, and at 1000 ps they were 0.1 and 0.4 ps.

The libraries give a flip-flop data pin its capacitance with the clock low
(about 1.1 to 1.2 fF). With the clock high the pin loads its net with about
0.23 fF. The flip-flop decides its own hold check while its latch is
still open, when the low-clock capacitance applies. Other cells on the
same net can see the edge earlier while that clock is high. With an X1
driver and about 2 fF of other load, the edge was 5.0 ps earlier at the
fast corner, 8.2 ps at the slow corner and 6.3 ps at the typical corner
compared with the clock-low simulation. Allow for this in the hold margin
of those other cells. On the routed setup slices at the typical corner
with ideal pin clocks, the final arc was 11.6 ps faster with the capture
clock high than low on the counter (an `XNOR2_X1` driver) and 10.1 ps
faster on the fractional-N controller (an `AOI31_X1` driver). The
controller slice uses one stable assignment per cut side net. Its
sequential reachability was not established.

Input capacitance is charge into the pin during a 40 ps edge divided
by the voltage step, with the output switching into 4 fF. This includes
charge coupled from the output.
For a pin with sensitizing states, only its first sensitizing state is measured.
Clock and latch-gate capacitance initializes storage low for rising edges
and high for falling edges.
Leakage is supply current times supply voltage only. It covers binary input
vectors after sampling the data input. Other storage histories at the same
input vector may give different leakage.
Fillers and the tap cell have supply pins and areas. Their models give no
signal timing, capacitance or leakage.
Internal power is not characterized. Sequential timing has no external
measured-device or silicon comparison.

`make check` checks file and input identities, structure, sequential state
and corner ordering, and tests whether it detects deliberate faults.
OpenSTA reads every library and checks cells, pins and directions. For each
library it compares 12 grid values from six arc classes covering inverter,
buffer and NAND delays and flip-flop clock-to-output, setup and hold.
At each corner the paired conditional-path run uses the minimum library for
early paths and the maximum for late paths. The minimum library has no
separate conditional-path run of its own. The check times pins with multiple
conditions in every sensitizing state using tie cells and case analysis.
It checks that the possible input edge uses the condition’s table and that
the other input edge gives no path for that output edge. With free side
inputs it checks the fastest and slowest conditional path delays.
Yosys compares combinational truth tables and sequential next states.
An independent state check requires the exact timing groups for each
sequential cell kind, including related pins and edges. Removing the latch
data arc tests that the check detects the fault.
The scan flip-flop and the cells drawn by the seeded simulation sample
have their netlist terminal order checked against the library pins.
The independent simulation sample draws eight entries per corner and
library view, one of each measurement kind, with a different selection per corner.
The benches share cell circuits, model libraries, corner voltage and
temperature, measurement conventions and the Liberty reader. Each bench
uses its own simulator decks, waveform capture and searches.
The history replay samples 192 of the 223,440 minimum and maximum delay
and transition entries across the three corners. It repeats the history
measurement at 48 seeded combinational grid points and requires the measured
extremes to agree with the tables within 0.002 ps absolute. When the check’s
launch error is within 0.001 mV of the settling limit, it allows either that
dwell or the next one for that start.
The published files passed the full independent simulation comparison and corner ordering.
The record shows 569 of 569 independent entries matched.
Corner ordering exceptions total 0 for the minimum view and 0 for the maximum view.

With the capture clock low, all five routed setup measurements at the
typical corner arrived later than the maximum-library prediction.
SPICE was 0.5 to 4.4 ps later on the counter and divider and 21.7 ps
later on the fractional-N controller. The differences were 0.2% to 1.2%
of the predicted late arrival. The maximum library gives measured
extremes, and setup arrivals can exceed its prediction. The project
guidance is to keep setup slack of at least 2% of the data arrival.
The standalone comparison allows 10% of each STA arrival at that end
of the interval.

| Example | Early-to-late interval width (ps) | Early-end allowance (ps) | Late-end allowance (ps) |
| --- | ---: | ---: | ---: |
| Counter | 6.5 | 23.0 | 23.7 |
| Divider | 4.6 | 36.5 | 37.0 |
| Fractional-N | 142.4 | 215.8 | 230.0 |

The counter and divider measurements cover ideal pin clocks and their
shared clock trees. The divider uses the worst path with reachable,
stable side inputs. The fractional-N slice uses one stable assignment
per cut side net. Its sequential reachability was not established.
With ideal pin clocks it gave arrivals of 2311.5 ps with the capture
clock high and 2321.6 ps with it low, against STA arrivals of 2157.6 ps
(early) and 2299.9 ps (late).
[Routed setup measurements](../checks/digital/paths/README.md#results-with-the-published-libraries)

Timing arcs are measured with one input switching. In isolated gate
simulations for the v0.5 preview at the fast corner with 10 ps input
slew and 1 fF load, the delay was up to 6.5 ps shorter with two inputs
switching at once and up to 7.6 ps shorter with four, compared with the
fastest preview table arc. With 5, 10 and 20 ps between two inputs, the
largest gains were 4.1, 1.9 and 0.0 ps, respectively. The command
`sh checks/digital/paths/compare.sh --cells` produces the cell table.

The routed hold comparisons use the published libraries, 75 µm signal
and 60 µm clock wire targets, and post-clock global placement in the
fractional-N core. With side inputs held, the counter register margins
in SPICE were 0.5 ps smaller than STA at typical and fast. The
fractional-N register margin was 20.985 ps in SPICE versus 21.485 ps in
STA at typical, and 14.933 ps versus 16.433 ps at fast. The divider's
SPICE margins with side inputs held were 1.5 to 2.5 ps larger than
STA. In the separate modulus-change sweep, the smallest sampled SPICE
margins on the divider's input path were 32.024 ps at typical and
24.183 ps at fast, against overall STA slacks of 43.452 and 32.268 ps.
The divider expects a modulus held constant between resets.
[Routed hold comparisons](../checks/digital/paths/README.md#hold-measurements)

In 288 seeded delay and transition comparisons, bilinear interpolation
of the seven-by-seven DC-start tables was compared with independent
simulation at slew and load points between adjacent grid indices.
These descriptive results have no acceptance bound. Relative differences
use simulation as the denominator.
The largest relative difference is 3.29636%. The median is 0.157485%.
The largest absolute difference is 2.24392 ps. The median is 0.0401243 ps.
In the minimum libraries, the slow corner has higher leakage than typical in 380 of 382 states.
The fast corner has higher leakage than typical in 10 states.
The cells with states at or below typical at the slow corner are `TIEHI`, `TIELO`.
In the maximum libraries, the slow corner has higher leakage than typical in 380 of 382 states.
The fast corner has higher leakage than typical in 10 states.
The cells with states at or below typical at the slow corner are `TIEHI`, `TIELO`.

These are descriptive counts, with no leakage ordering criterion.
All leakage values must be finite and positive.

### State-dependent digital power

In the 1.5 digital power evaluation, the pinned OpenSTA 3.1.0 reader
gives equal weight to multiple `when` internal-power tables for the
same combinational input-to-output arc. The Liberty tables retain the
energy measured for each input state. At 20 ps input slew and 4 fF load,
the equal-weight mean of rise-plus-fall energy differs from each state’s
own energy across TT, SS and FF by −41% to +39% for `OAI31_X1` input `B`,
−39% to +37% for `AOI31_X1` input `B`, −34% to +36% for `OAI221_X1`
input `C`, −33% to +34% for `AOI221_X1` input `C`, and up to +27% for
`XNOR2_X1` input `B`. Over the full characterized 7×7 grid, deviations
reach −42% and +43% for `OAI31_X1` input `B`.

For `MUX2_X1` with `A=0, B=1`, toggling select gave OpenSTA internal
power up to +21.35% at TT, +18.38% at SS and +15.09% at FF compared
with the connected ngspice circuit. The power check records this
difference separately when independent replay of both edges of every
contributing table agrees within 3% or 0.02 fJ, whichever is larger,
at the measured slew and load, the reported power matches the
equal-weight mean within rounding tolerance, and the exercised state’s
table power agrees with the circuit measurement within 15% or 5 nW,
whichever is larger.

## Leakage currents

Ngspice's default absolute current tolerance is 1 pA at any current.
This absolute error matters for currents of the order of 1 pA to tens
of pA. Set a smaller `abstol` when leakage currents matter, for example:

```spice
.options reltol=1e-9 abstol=1e-18 vntol=1e-12
```

In the 1,200-point project run, the two orientations of a transistor
differed by more than the exchange allowance at 104 points.
At those points, tighter options changed the default source current by up to **2.9561 %** of the tightened current
and the largest absolute change was **5.18656e-13 A**.
The largest relative change occurred on a default current of about 9.6 pA;
the largest absolute change occurred on about 33 pA.
Points where the orientations agreed were not compared with tighter options.
These observed differences are project measurements, not error bounds.

## Analog examples

The inverter, current mirror, five-transistor OTA and comparator have
11 of 12 passing pre-layout bench outcomes at the typical corner and 27 °C.
The OTA includes a sixth transistor that supplies its bias.

The inverter fails the strict non-increasing DC transfer criterion near the rails.
This criterion permits no positive step; its bound is a project value.
The recorded maximum positive output step is 4.33697513404e-07 V,
with a 5 mV input step. This small reversal is a known failure.
The check fails if any recorded typical bench outcome changes class
in either direction.

All functional bounds are project values and apply only at the typical
corner and 27 °C. Switching voltage, delays, mirror ratio, OTA gain,
unity-gain frequency and phase margin are descriptive measurements
with no performance bounds. A separate set reports the five transistor
corners at −40, 27 and 125 °C. Finite data and the sampling grids are
required for these additional measurements; their functional classifications
are reported separately. These results do not qualify performance across
corners. Density warnings remain separate from layout rule violations.
Post-layout simulation is not covered here.

The comparator raises a logic signal as a rising ramp passes the input in a
4-bit single-slope converter. It has no hysteresis, offset trim or silicon
comparison.

The chosen input range is 0.55–0.95 V at a 1 V supply. The example is accepted
at the typical corner and 27 °C only. With a 6.2 fF load, the ramp crossed
that range in 32 ns. All 41 inputs sampled at 10 mV intervals produced one
rising transition and reached valid logic levels.

The chosen range leaves margin at both ends. In the same ramp bench with 1 mV
input steps, the total trip error rose from 24.98 mV at 0.494 V to 25.10 mV at
0.493 V, beyond the 25 mV bound. At the high end, the output reached 0.913 V
at 0.987 V. At 0.988 V, the ramp ceiling of 1 V left too little headroom for a
valid high, and the output reached only 0.881 V.

The DC sweep used 0.1 mV ramp voltage steps and measured static offsets of
−0.61, +0.13, +3.05 mV at inputs of 0.55, 0.75, 0.95 V, respectively. The
static offset is the ramp voltage minus the input voltage at the output
midpoint in the DC sweep.

During the ramp, the voltage difference at the output midpoint includes static
offset and lag. At this slope of 12.5 mV/ns, the total equals the delay from
input equality multiplied by the slope. Across the chosen range, the total was
7.04–20.16 mV with a spread of 13.12 mV. The delay was 0.56–1.61 ns, with the
longest delay taking most of the controller’s 2 ns timing constraint. Lag
contributed 4.65–20.76 mV at the three DC test inputs.

The project limits require one rising transition, output levels within 10% of
each supply rail, and the magnitude and spread of the total trip error (static
offset plus lag) each within 25 mV (the ramp rise over the controller’s 2 ns
timing constraint).

The other corner and temperature runs recorded these cases.

- slow-slow (ss), −40 °C, input 0.55 V had total trip error +27.2 mV, beyond
  the 25 mV bound.
- fast-fast (ff), 125 °C, input 0.95 V had total trip error −38.6 mV, beyond
  the 25 mV bound.
- fast-slow (fs), −40 °C, input 0.95 V had no transition and the output stayed
  low (0.023 V at the end).
- fast-slow (fs), 125 °C, input 0.95 V had total trip error −39.1 mV, beyond
  the 25 mV bound.
- slow-fast (sf), −40 °C, input 0.55 V had total trip error +26.9 mV, beyond
  the 25 mV bound.

## Low-dropout regulator

The [regulator example](guide/ldo.md) uses 0 V ground, 0.750 V at `VREF` and 5 µA of external bias.
The output has one external 100 pF capacitor in series
with 1 Ω. Model junction capacitance is included in
both views. The extracted view also includes wire resistance and capacitance.

The checked transistor and temperature points are TT at 27 °C, SS at 125 °C, FF at -40 °C. The corresponding
wire selections in the bench specification are `typ`, `high`, `low`. The check also
compares schematic and extracted results for all three wire selections at every point.

| Measurement | Sampled conditions | Project acceptance |
| --- | --- | --- |
| DC output and quiescent current | VIN 0.9, 0.95, 1 V at 5, 25, 50 µA | Output within ±15 mV of the voltage at `VREF`, line and load spans ≤10 and ≤15 mV, quiescent current 0–30 µA |
| Dropout | VIN from 1.00 to 0.75 V in 5 mV steps at 50 µA | Starts in the DC band and stays below 0.735 V once it drops out. Headroom at the last regulated point ≤150 mV |
| Feedback loop | VIN 0.95 V, 5, 50 µA, 1 Hz to 1 GHz at 20 points per decade | Negative feedback, low-frequency gain >1 V/V, one downward unity-gain crossing, phase margin ≥45° |
| Load steps | VIN 0.95 V with 5, 50, 5 µA load, 100 ns ramps starting at 5, 15 µs in a 25 µs trace with a maximum step of 10 ns | Starts within ±15 mV of `VREF`, excursion ≤75 mV, then back within ±15 mV within 5 µs after each ramp |
| Paired change | Same bench drives, models and temperature | DC output change ≤10 mV and phase margin change ≤10° |

Every absolute band applies to both views. These are predictive simulations
at the listed points, with project values for the bench and its limits.

## Four-bit converter simulation

The pre-layout transistor simulation connects the comparator, mapped ramp
controller and IO pads with ideal wires. It checks the conversion code and
completion cycle at selected inputs from 0.55 to 0.95 V at the typical
corner and 27 °C, with an ideal shared 1.0 V supply.
Each output pad drives 2 pF. The ramp, bias, input and clock use ideal
external sources. The bench uses one ramp slope of 12.5 mV/ns and
one 2.5 ns clock. The controller timing constraint is 2 ns.

At typical, this ramp and clock can give codes 3 through 14
and timeout code 15 (at or above range). The timeout region starts at about
0.92 V and includes the 0.95 V end point.

These conversions establish no linearity, noise or speed specification.
Extracted wiring and synchronizer metastability are outside the simulation.

### Slow and fast corners

The 2.5 ns clock and ramp settings were chosen at typical.
The same ten inputs, ramp, clock, pad loads and 1.0 V supply were used
at the slow transistor corner (125 °C) and fast transistor corner (−40 °C).
The table gives the pad code and completion edge (start is edge 0). The delay
uses the first rising crossing of ramp equality and of 0.5 V at the comparator
output. A negative delay means the comparator crossed first.
The pad readings use samples three quarters of a cycle after each buffered
clock edge. Code 15 with `done` asserted counts as a completion. A dash
marks a missing observation. The corner measurements are descriptive.

| Input (V) | Slow code | Slow done edge | Slow delay (ps) | Slow completed | Fast code | Fast done edge | Fast delay (ps) | Fast completed |
| ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | --- |
| 0.55 | 3 | 4 | 1609.4 | Yes | 3 | 4 | 1498.8 | Yes |
| 0.625 | 5 | 6 | 1295.8 | Yes | 5 | 6 | 1176.9 | Yes |
| 0.7 | 8 | 9 | 1036.6 | Yes | 8 | 9 | 985.7 | Yes |
| 0.775 | 10 | 11 | 798.6 | Yes | 10 | 11 | 843.3 | Yes |
| 0.85 | 12 | 13 | 511.3 | Yes | 12 | 13 | 693.4 | Yes |
| 0.8577 | 12 | 13 | 473.1 | Yes | 12 | 13 | 676.1 | Yes |
| 0.875 | 13 | 14 | 365.8 | Yes | 13 | 14 | 628.2 | Yes |
| 0.91 | 14 | 15 | 174.8 | Yes | 14 | 15 | 575.3 | Yes |
| 0.93 | 15 | 15 | 20.1 | Yes | 15 | 15 | 565.4 | Yes |
| 0.95 | 15 | 15 | -100.9 | Yes | 15 | 15 | 656.9 | Yes |

### Converter die layout

With the 5.0 controller, the 480 × 300 µm die has 24 top-level instances,
including 14 pads. Whole-die DRC found zero violations and 433 density warnings.
Both LVS comparisons matched 722 MOSFETs and 24 clamp diodes.

The [5.0 current record](../examples/mixed/converter/currents-v50.toml) uses
the routed controller netlist and the wire loads for this die.

With the 4.5 controller, the 480 × 300 µm die has 24 top-level instances, including 14 pads.
Whole-die DRC found zero violations and 433 density warnings.
Both LVS comparisons matched 672 MOSFETs and 24 clamp diodes.
LVS checked the die against the hand-written schematic and the generated CDL.
In one four-process run on the project’s machine, DRC took 10.687 s and
439024 KiB peak RSS. Assembly and LVS against the schematic
took 4.764 s and 436728 KiB. LVS against the generated CDL alone took
4.595 s and 436532 KiB.

The check verifies pad slots and rejects a missing comparator supply via,
exchanged comparator inputs and a rotated controller. Exchanging the analog
pad routes pairs vin with vramp at the named plates and fails LVS against
the independent schematic. Both exchanged layouts match their generated CDL.
Replacing the ground pad with a second power pad fails the schematic pad count.

The current sweep adds lumped top-wire loads at the block outputs.
The comparator output adds 14.517 fF. The six controller outputs add
10.256–33.106 fF each, before the pad buffers.

The routed controller VDD/VSS current bounds are 18/16 µA average and 754/862 µA peak.
The top wires meet the 6.25 mV average budget on each rail.
Comparator VDD/VSS average drops are 0.259/0.903 mV and peaks are
2.900/2.452 mV. Routed controller averages are 0.456/0.615 mV
and peaks are 19.090/33.157 mV against a 50 mV peak limit.

The VDD/VSS resistances from plate to the full core contact are 3.240/3.140 Ω,
and from plate to ring rail they are 1.885/1.914 Ω.
The smaller route landings give shared resistance bounds of 3.454/3.598 Ω.
From the plates, average drops are 0.360/1.037 mV at the comparator
and 0.556/0.749 mV at the controller. Comparator peak drops reach 5.930/5.759 mV
and controller peaks reach 22.120/36.464 mV when peak currents coincide.
The supply drop budgets cover the block currents and are project values.
From the plate to each block, average drops and comparator peak drops stay
below 20% of a code (6.25 mV). Controller peak drops stay below 50 mV.
Both top wires land at the centre of the 14.24 µm contacts. The pad estimates
use the actual overlaps and include both block currents with the routed controller.

Across the ten inputs, the pad cells draw up to
203/37 µA on average and 10560/4807 µA at peak (VDD/VSS), rounded up to whole µA. The peaks come mostly from the output pads charging
and discharging their 2 pF loads during the 60.5 ns run.
These currents apply only to this test bench.

For pad-cell currents, the resistance from each plate to the full core
contact bounds the transfer from the ring rail. The pad cells add up to
0.658/0.116 mV on average and 34.218/15.095 mV at peak.
For the block currents, the larger of the two route-landing resistances
on each rail bounds the shared drop. Adding both contributions gives
0.758/0.249 mV on average and 37.248/18.402 mV if the peaks coincide.
The bounds are shown to the nearest 0.001 mV.

The comparator and controller share the path from each plate to its core
contact, where their wires branch. Both see the added pad-cell drop at
their supplies on top of their plate-to-block drops. The budgets
above cover only the block currents. The pad-cell drops have no budget.

VIN and VRAMP wire estimates are 2.563 and 2.640 fF. These are 1.453
and 1.376 fF below the 4.016 fF lower bound for each simulated pair of
clamp junctions. The wire adds to that load. Top wires have no extracted
parasitics. The cmp wire runs beside the ramp wire, and the bias wire beside
the input wire. The estimate omits their coupling and via capacitance.
Die-level post-layout simulation, ESD and bonding qualification are outside
the scope of the 480 × 300 µm die.
The [converter example](../examples/mixed/converter/README.md) gives
wire lengths, currents, route resistances and verification resources.

## Dual-domain converter limits in release 1.7

The extracted 720 × 600 µm four-rail converter with slew-conditioned IO
was simulated at all ten bench inputs using the typical transistor (`tt`)
and wire RC (`typ`) corners at 25 °C, with 1.0 V on `VDDC` and 1.8 V on
`VDDIO`. The converter ramp uses a behavioral source.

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

The full die drew 1.98 mA from `VDDIO` at idle. Current through the
slew-control circuits causes voltage drops across the on-die supply and
return resistances. The local IO and core grounds differed by 0.21–0.28 V DC
with both ground pads held at 0 V. Local `VDDIO` was 1.67–1.70 V and
the `IO_UP` output-low level was 0.24–0.31 V.

The IO slew-control resistors and bias dividers account for 42.3 mm of poly
across 1,734 resistor bodies.
The simulation includes resistor values and extracted wiring parasitics.
It omits capacitance to the substrate from all 1,737 poly resistor bodies
(42.9 mm of poly) and a conductive substrate path between the ground domains.

The extracted full-die core clock peaked at 0.86–0.96 V and had 20–80% rise
times of 654–884 ps. Static timing analysis assumed an 80 ps rise time at
the core clock input and an 8 fF load at each controller output. Extracted
wire capacitance touching each controller output is 32–41 fF, including
mutual capacitance.

The earlier comparator layout placed its transistors in a single row.
In the separate extracted comparator check, it had a
rising-trip offset of 43.530–46.529 mV across three wire RC corners at
`tt`, 27 °C, 1.0 V, 0.75 V input and 10 µA bias, exceeding the rising-trip
limit of 25 mV.

The compact two-row layout used in the dual-domain die met the 25 mV
rising-trip limit at all 27 checked points. The check combined three
transistor corner and temperature pairs (`tt` at 27 °C, `ss` at 125 °C,
`ff` at −40 °C) with inputs of 0.55, 0.75 and 0.95 V and low, typical and
high wire RC, all at a 1.0 V supply and 10 µA bias. The maximum rising-trip
offset magnitude was 21.794 mV. The falling-trip offset magnitude reached
25.703 mV. Both peaks occurred at `ss`, 125 °C, 0.55 V input and high wire RC.

## Parasitic extraction

The native checks run 66 analytic test structures: 55 pass and 11 have known failures.
All ten via and contact chains pass. Their resistance per cut comes
from the same table as the expected number, so these checks verify
the number of cuts and the geometry, not physical via accuracy.
Two older substrate test structures remain unevaluable because sourced
field-oxide depth and permittivity are missing. Wire capacitance instead
uses the project assumptions described below.

The eleven test wires measure one extra square of resistance. The extraction tool
uses the centres of the square end ports, making the measured length
L + W instead of the wire body length L.
The extra square is a larger share of the resistance on shorter wires.
For these 50-square test wires the recorded excess is 2%, against the unchanged 1% comparison
tolerance (a project value). No correction is applied. The check passes
only when each test structure keeps its recorded pass or failure outcome
and its measured value within 1e-9 relative (a project value);
the pinned native extraction is deterministic for these fixed layouts.
A failure becoming a pass also requires a deliberate update.

The command-line SPICE writer is checked on metal1, metal2 and via1
in the flat inverter, current mirror and five-transistor OTA layouts.
It requires the matching design data and rectangular device placements.
It is not a general layout device recognizer. Higher routing layers are
mapped but are not covered by these circuit checks. Separate test structures
exercise poly and metal1–metal10 wires, contact and via1–via9 chains,
and all 45 metal plate pairs.

Device terminal ports sit at the centres of their metal1 connection pads.
Resistance from each pad centre to its connecting wire is included,
adding up to half the pad length divided by its width in squares.
Nothing below those ports is extracted: no poly, contact,
active or well resistance. Same-net capacitances are omitted.
These results are predictive only, with no silicon validation,
manufacturing or sign-off use.

In release 6.0 the capacitance extraction of routed digital designs (`tools/field_rc.py`)
still adds up all capacitance of one pair of nets, or of one net to ground, and puts
the whole sum on the node nearest the largest single contribution. It slices wire
shapes along horizontal bands, so a route turned by 90 degrees is sliced differently.
On a symmetric metal1 route this can move ground capacitance from the middle to one
end while the total stays the same, so the RC delay depends on the routing direction.
The `zprobe pex-audit` check `check_orientation_invariance` compares SPEF files of a
route and its 90-degree turn and reports `orientation_anisotropy` and
`single_node_aggregation`. It is a Python function in `generators/zprobe/pex_audit.py`,
not yet a `zprobe` command, and needs one driver and one receiver on each net with
resistors. It does not see a misplacement that both directions share. A spatial 3D
or 2.5D replacement of this placement is planned for release 7.0.

Wire capacitance includes plate area, edge fringe, nearest same-layer
neighbours and a field-region substrate plane. Drawn poly connects
through contacts and shields lower conductors, including on the same net.
Capacitors connect net pin or label nodes. The substrate endpoint is the
single net shared by every nMOS body; ambiguous body nets are refused.
Routed metal over diffusion has neither a substrate nor a junction term.
Device models retain their capacitances over drawn active regions.
Device poly remains a conductor and shield.

The kit solves two-dimensional rectangular sections directly with its
finite-volume solver at 24 mesh divisions and extent 32, with at most six
processes within the allocated budget (project settings). Excited terminals
share one sparse factorization. A named section store can reuse
solved matrices across extractions.
No coefficient interpolation or precomputed extraction tables are used.
The default limit is 5,000 distinct sections (project value); raise it
with `--section-limit`. The report gives solves, time, clamps and width notices.
Extracting the three analog layouts together took 160 solves and 13.02 seconds
of solve time in the recorded batch with 6 processes sharing solved sections.
The command extracts one layout at a time. With 6 processes and no named store,
the inverter took 106 solves and 9.66 seconds of solve time,
the current mirror 112 solves and 9.20 seconds, and the OTA 160 solves and 14.71 seconds.
The three separate commands took 39.13 seconds of wall time in total.
Cost depends on geometry and hardware.

Conductors on different layers couple only where their projections overlap.
There is no fringe coupling between non-overlapping projections. Projection
boundaries divide area and edge intervals. Each visible conductor is treated
locally as a plane, and uncovered portions see the next conductor.

The listed error figures apply to the qualified geometries for isolated wires
and same-layer arrays, including those over or under wide planes. Several wires
on neighbouring layers fall outside those figures, including a bus under a wide
conductor with another bus below.
A project comparison against complete finite-section solves covered 272
two-layer and 412 three-layer layouts. It used three- and five-wire buses,
one wire over or under a bus, flanked stacks and side-by-side stacked nets,
with widths of 1 and 4 times the minimum in the two-layer sweep.
No layout was refused.

Extracted netlists are unreliable for dense multi-layer routing because the
capacitance errors go in both directions. Most wire totals were too high.
The largest underestimates were 49% in two-layer layouts and
56% in three-layer layouts.
The extraction omits the nearest inter-layer mutual entirely (−100%) wherever
upper and lower wires have no overlap in projection.
This affected 547 of the 684 measured layouts.

In the two-layer layouts, a wire total was up to 98% high, a same-layer
adjacent mutual up to 157% high (390% with a common pitch), the nearest
inter-layer mutual up to 440% high, and stacked-net substrate capacitance
up to 63% low. In the three-layer layouts, the corresponding worst errors
were +154%, +220%, +530% and +116%.
In the three-layer layouts with a wide upper conductor, wire totals were
up to 63% high.

The table shows the largest absolute error in each family, with its sign.
Three-layer rows combine the added single-wire, bus and wide-conductor cases.
The worst-error figures exclude mutuals below 1% of the smaller wire total
from the complete-section solve.

| Layers | Layout family | Wire total | Same-layer adjacent mutual | Nearest inter-layer mutual | Stacked-net substrate |
| --- | --- | ---: | ---: | ---: | ---: |
| 2 | Three-wire buses | +76.9% | +157.3% | +261.9% | — |
| 2 | Five-wire buses | +76.9% | +157.5% | +262.5% | — |
| 2 | One wire over three | +98.1% | +146.2% | +419.4% | — |
| 2 | One wire over five | +97.8% | +149.0% | +440.1% | — |
| 2 | One wire under three | +81.7% | +53.8% | +350.7% | — |
| 2 | One wire under five | +80.8% | +62.8% | +370.0% | — |
| 2 | Flanked stack | +76.9% | +56.7% | +261.9% | — |
| 2 | Side-by-side stacked nets | +77.0% | +72.9% | +259.9% | -62.6% |
| 2 | Three-wire buses, common pitch | +46.0% | +389.6% | -100.0% | — |
| 2 | Five-wire buses, common pitch | +45.8% | +390.1% | -100.0% | — |
| 3 | Three-wire buses | +122.6% | +184.4% | +511.3% | — |
| 3 | Five-wire buses | +122.5% | +191.0% | +529.9% | — |
| 3 | One wire over three | +126.0% | +76.0% | +451.8% | — |
| 3 | One wire over five | +125.4% | +77.7% | +455.1% | — |
| 3 | One wire under three | +154.3% | +119.2% | +507.1% | — |
| 3 | One wire under five | +154.1% | +121.0% | +528.9% | — |
| 3 | Flanked stack | +122.6% | +105.6% | +511.3% | — |
| 3 | Side-by-side stacked nets | +76.8% | +127.3% | +295.0% | +116.4% |
| 3 | Three-wire buses, common pitch | +119.6% | +219.2% | +512.4% | — |
| 3 | Five-wire buses, common pitch | +119.5% | +219.5% | +530.2% | — |
| 3 | Centred three-wire stack | +147.5% | — | +217.5% | — |

The field check repeats the following observations at minimum width and spacing.
Shifted buses move by half the lower bus pitch.
Each observed error must stay within 2 percentage points of its recorded figure (project setting).

| Observed layout | Wire total | Same-layer adjacent mutual | Nearest inter-layer mutual | Stacked-net substrate |
| --- | ---: | ---: | ---: | ---: |
| metal1/metal2, centred buses | +18.9% | +9.4% | +75.7% | — |
| metal1/metal2, shifted buses | +22.3% | +9.4% | -100.0% | — |
| metal4/metal5, centred buses | +38.3% | +2.5% | +261.9% | — |
| metal4/metal5, shifted buses | -11.6% | +17.1% | -100.0% | — |
| metal4/metal5, one wire over five | +48.4% | +10.4% | +440.1% | — |
| metal4/metal5, side-by-side stacked nets | +38.5% | -2.6% | +259.9% | -62.6% |

End faces carry no edge term. An end-on neighbour receives half the lateral
term. Same-layer wires shield more distant neighbours.
Pair corrections share each edge with its fringe term.
With neighbours on both sides, negative combined plane charge is clamped
to zero and counted; lateral terms remain the pair mutuals.

Uniform minimum-pitch arrays of three and five wires on metal1, metal4
and metal7, with adjacent or poly lower planes and open or adjacent upper
planes, meet 10% wire-total and 15% adjacent-mutual bounds (project values).
The worst total error is 3.9434% (metal7 over poly, open above);
the worst adjacent-mutual error is 11.9069% (metal7 over poly, open above).
Dense arrays far from the lower conductor overestimate the inner mutual by up to 11.9069%.
Omitted outer-pair coupling reaches 6.9010% of the outer wire total.

The 10,152 unequal-width flanked sections meet a separate 15% wire-total bound (project value).
Worst centre error is 9.4330% (metal10 over substrate, open above);
worst outer error is 2.0082% (metal10 over substrate, open above).
The largest in-range adjacent-mutual error is 42.5435% (metal3 over substrate, open above).
There are 545 mutual exceptions among 10,152 cases.
Of these, 266 exceed the 20% bound within the cut-off. The rest omit a term beyond it.
There are 13 clamped cases. Omitted outer-pair coupling reaches
16.2149% of an outer total.

Lateral terms beyond 32 H are omitted, with H the larger of thickness
and the nearer plane gap (the lower gap for an open top). At that cut-off,
the largest measured mutual is 0.8574% of the smaller isolated total
(metal8 / metal7 / open), over one to 64 minimum widths.
This does not bound the tail for arbitrarily wider wires.

Above 64 minimum widths, edge coefficients continue linearly in log width
from direct solves at 32 and 64 minimum widths; plate area stays analytic.
Continuation was verified at two, four and eight times that endpoint for
isolated and paired metal1 wires over poly, with an open top or metal2 above.
Other environments are outside that verification.
Worst edge errors at those multiples are 2.5242%, 6.5533%, 11.9322%.
The larger pair edge errors are accepted exceptions; every checked total
stays within 1%. Beyond eight times the endpoint extraction continues
unverified and reports a notice.

The field oxide is 300 nm deep with relative permittivity 3.9:
unsourced project values, not measured process data. The plane lies below
the silicon surface and does not shift the documented metal stack above it.
Minimum-width isolated totals change as follows when only the named
field-oxide quantity changes (project sensitivity observations):

| Variation | Poly total (fF/um) | Poly change | Metal1 total (fF/um) | Metal1 change |
| --- | ---: | ---: | ---: | ---: |
| nominal | 0.06217265 | +0.0000% | 0.05189456 | +0.0000% |
| depth_low | 0.07847766 | +26.2254% | 0.05709214 | +10.0157% |
| depth_high | 0.05508392 | -11.4017% | 0.04852645 | -6.4903% |
| epsilon_low | 0.04321233 | -30.4962% | 0.04481743 | -13.6375% |
| epsilon_high | 0.07961497 | +28.0547% | 0.05546289 | +6.8761% |

Above metal10 the medium continues homogeneously with relative permittivity
2.5; physical passivation remains missing.
Exact plate and coaxial checks, mesh/domain refinement, charge balance and
reciprocity verify the solver; all 30 fixed published-formula comparisons
stay within 15%, with worst difference 10.6104% (project criterion).
This verifies a predictive calculation, not silicon accuracy.
The digital flow uses a separate per-length wire estimate described under
[OpenROAD platform](#openroad-platform). There are no well/junction
substrate coupling networks, inductance, frequency dependence or additional
three-dimensional end/corner terms. Non-Manhattan geometry is refused.

### Wire extraction for a saved user layout

Kit 1.4 can extract wire resistance and capacitance for flat core MOS
drawings with explicit one-finger device and tap landings, metal1 through
metal3 routes, and via1 and via2 cuts. Supply a matching guarded SPICE
subcircuit, placements and one label per net. Low, typical and high wire
corners use project factors at 27 °C. Device capacitance stays in the
guarded transistor models.

The electrical checks compare an isolated 100 µm minimum-width metal1
lead extension against sheet resistance within 1% and against the
nominal per-length substrate capacitance within 15% (project values).
The isolated lead is the scope of the 15% comparison. The dense and
stacked routing limits above apply to saved user layouts too.
The command refuses widths outside the wire model range.
See the [inverter recipe](../generators/pex/layout_rc_USAGE.md).

### Wire extraction for thick-oxide IO units

Kit 1.4 also extracts on-grid rectangular thick-oxide units in isolated
wells with metal1, metal2 and via1 routes. It checks the ordered terminal
connections with routed LVS and keeps the drawn junction area and
perimeter represented by the installed guarded wrapper.
Wire coupling and capacitance to the field substrate (VSS) are included.
The transistor models supply channel and junction capacitance.

At all three wire corners, extensions 20 and 70 times the minimum metal1 width
check the resistance increment within 1% of sheet resistance times
the added squares and the positive capacitance increment within 5%
of the same wire without devices. A single series via1 is checked
within 1% of its selected cut resistance. These are project values.

The body-tied DC comparison covers the zero drain-to-source voltage
point at the typical model corner, 1.8 V and 27 °C, with the gate at
the opposite rail. It checks local terminal voltages and drawn device
geometry at that point. The wire-model limits above apply.
See the [thick-oxide wiring guide](guide/thick-oxide.md#extract-wire-resistance-and-capacitance).

## Metal fill

The GDS command adds isolated fill on metal1 through metal10 using
a greedy geometric method. It preserves drawn shapes and reports
every remaining deficient or overfull density window. A remaining
deficit does not prove that a different placement cannot meet density.
Fill keeps only minimum spacing to wide wires: no generated tile
reaches a wide-spacing run-length threshold. Wide spacing is judged
per facing shape pair; a row of separate tiles is not one long neighbour.
Explicit keepouts can prevent filling a window. DRC counts drawing
and fill together for width, spacing, grid and density. Density checks
report warnings. Use metal fill to meet the limits. The rule data still
lists an unused schedule for errors from v0.8. Fill touching
drawn metal is a separate error. LVS refuses fill touching drawn metal,
a contact cut or a via cut, and otherwise excludes fill from conductors.
Parasitic extraction ignores fill and does not include its capacitance.

The command accepts one flat cell with rectangular geometry and the
technology database unit. Hierarchy, paths, nonrectangular polygons,
unknown purposes and existing fill are refused. The density domain
is the drawing bounding box; undrawn die margins are not included.
Project resource limits are 100 µm per axis
(10000 µm²), 10,000 selected input rectangles
plus keepouts, 100,000 total input shapes and 16 MiB of input.
With the pinned tools, filling all ten layers took about 0.7 seconds on
a 10 µm by 10 µm test layout with 100 rectangles and about 21 seconds
on a 100 µm by 100 µm layout with 10,000 rectangles. Fill uses one process.
Use `--timeout SECONDS` to set a time limit for fill.
A refusal prints one sentence and publishes no partial GDS.

Fill inside place-and-route is not part of this command. Technology
LEF and the OpenROAD platform need no separate fill purpose.

## Mixed-signal top assembly

The [top assembler](../generators/top/README.md) places blocks in an IO ring
and draws straight metal segments and vias from explicit waypoints.
The whole top has DRC and LVS checks. LVS against the generated CDL
checks the wiring in the description. Analog, logic and core supply pads
carry explicit port names on their plates. LVS against a separately written
CDL shows which circuit each named port connects to. With `--reference`, the
assembler compares placed supply pad counts with the counts in the CDL hierarchy.
It counts each ring supply pad type separately and counts each core supply
pad type separately on each plate net.
Each port's slot comes from the description alone. Compare the pad list in
`placement.json` with the bonding plan. The assembler refuses a signal net
on two plates, such as separate force and sense pads.
DRC counts the density warnings that remain on the example die.

Core supply pads use separate metal nets at the same nominal 1.0 V and ground
as the ring. Pads of the same core supply type may share one port when the
top wires join all their contacts. Core supply pads have no protection device.
The analog and logic pad diodes clamp to the ring rails. The core supplies
have no clamps to those rails. LVS reports separately routed core and ring
grounds as distinct nets. It omits the p-type substrate that joins them.
The routed OTA example with core supply pads passes whole-die DRC and
matches a separately written CDL with four distinct supply nets.
Its core supply wires use minimum width and single-cut vias. The example
shows connectivity and gives no current rating.

The fill command accepts only flat layouts within its size limit.
There is no routing search, timing across blocks, power analysis or
electromigration check.

### Single-die assembly and supply-grid limits in release 2.0

Stage 1 checks design rules and bus connectivity on a separate abstract
480 × 480 µm banked IO floorplan with placeholder block outlines. Stage 2
checks the assembled 1200 × 600 µm die with DRC and LVS.

Stages 3 and 4 use a separate representative 480 × 255 µm supply grid with
wide metal9/metal10 trunks and via arrays. Stage 3 checks the grid at three
wire resistance corners. Stage 4 uses the grid's high-corner resistance
estimates and the kit's stand-alone extracted regulator layout at the high
wire RC corner.

The assembled die uses 0.14 µm minimum-width metal5/metal6 and single-cut vias
for its top-level supply wiring. The table compares high-resistance corner
estimates. The die column covers top-level routes only, including the 18
level-shifter pins on each core rail.

| Supply path | Routed die (Ω) | Representative grid (Ω) |
| --- | ---: | ---: |
| `VDD_ANALOG` from regulator output to comparator supply | ≈537 | 0.66 |
| `VDDC` core supply | 1,159–2,418 at block supply pins and 805–2,709 at level-shifter pins | 4.17 |
| `VSSC` core return | 1,047–2,310 at block supply pins and 791–2,599 at level-shifter pins | 3.07 |
| `VDDIO` IO supply | 936–2,110 at level-shifter pins | 2.87 |
| `VSSIO` IO return | 1,016–2,000 at level-shifter pins | 2.84 |

The routed die's supply paths are about 0.5 to 2.7 kΩ and are too resistive
to carry the assumed supply currents. The controller has the lowest-resistance
block supply and return paths, which give more than 2 V of calculated drop at
an illustrative 1 mA core load. No IR-drop or coupled-regulator result applies
to the routed die.

The grid's project-assumed peak currents are 5 mA core, 10 mA IO and 0.5 mA analog,
with respective IR-drop budgets of 50 mV, 90 mV and 10 mV. The coupled regulator
simulation uses a constant 5 mA core background load, a 20 mV DC error limit
at the comparator supply pin relative to local `VSS`, and a 200 pF external
output capacitor floor. The [coupled regulator check](../checks/top/v20_ldo_ir_signoff.py)
is predictive only. Manufacturing sign-off is outside its scope.

[Release 2.0 verification flow](release-notes.md#20)

## Pad openings

The supply pads, analog pad, corner and fillers are for a 1.0 V core.
The 40 µm pad opening, 2 µm metal10 enclosure and 10 µm minimum
opening spacing are placeholder project values. The analog pad uses
predictive clamp diode models. The voltage drop depends on current.
The library has no Liberty timing view. It carries no qualification
for bonding, probing or bumps, electrostatic discharge, or latch-up.

## Supply pad resistance

All four supply pads feed a metal1 core contact through wide metal and via arrays.
In `IO_VDD` and `IO_VSS` the plate also feeds the matching metal3 ring rail.
In `IO_CVDD` and `IO_CVSS` both ring rails are isolated from the plate.
Feed the ring with `IO_VDD` and `IO_VSS` even when the core has its own pads.
The resistance estimates use the drawn metal
and cuts, the nominal stack values and ideal contacts.
Tiles measure at most 0.5 µm on each side, or 0.15 µm on metal1.
Halving both sizes changes each estimate by less than 0.01 Ω.
The rail estimate ends at the rail inside the pad. The pads have no
current rating or electromigration qualification.
See the [supply pad resistance table](../generators/io/README.md#supply-path-resistance).

## IO signal pads

These pads share the 60 µm frame and power rails of the other
`zpdk45_io` cells. Use them for a 1.0 V core and 0–1.0 V logic signals.

| Cell | Connections and behavior |
| --- | --- |
| `IO_IN` | Two inverters buffer the signal from the plate `PAD` to the core output `Y`. |
| `IO_OUT` | A buffered output stage drives the plate `PAD` from the core input `A`. |
| `IO_BIDIR` | The core input `A` drives the plate `PAD` when `OE` is high. When `OE` is low, the output driver releases the plate. The core output `Y` reads `PAD` in both modes. |

Each plate has the same two clamp diodes and their contacted guard rings
as the analog pad. Both output devices have 32 fingers, each 0.20 µm wide.
The nMOS and pMOS wells connect through taps to VSS and VDD respectively.

### Functional Verilog

The library installs GDS, LEF, CDL and functional Verilog for these cells.
The Verilog models logic and high impedance without timing or power-state
behavior. The IO library has no Liberty timing data.

Load `libs.ref/zpdk45_io/verilog/zpdk45_io.v` from the installed kit to
use the signal-pad models. Put this instance inside your Verilog module.

```verilog
IO_BIDIR board_pad (
    .VSS(ground),
    .VDD(power),
    .PAD(board_io),
    .A(drive_data),
    .OE(drive_enable),
    .Y(readback)
);
```

Declare and connect these nets in your module.

- `ground` connects to ground.
- `power` connects to the positive supply.
- `board_io` is the shared wire to the board.
- `drive_data` carries the value to drive.
- `drive_enable` controls when the pad drives the wire.
- `readback` carries the value read from the shared wire.

When `OE` is low, the pad releases the wire and `Y` reads the value the
external driver puts on `PAD`. If both drivers release the wire, the
functional model shows `z` on `PAD` and `z` on `Y`. When `OE` is high,
the pad drives the value from `A` onto the wire and the external driver
should release it.

### Simulated signal-pad behavior

These are transistor-level observations at 1.0 V and 27 °C with ideal
wiring and the kit's MOS and typical diode models. The input edges are
100 ps from rail to rail, and the largest transient time step is 10 ps.
The 10 fF core load represents a few standard-cell inputs and their wire.
The 2 pF pad load represents a small external circuit and exercises the
output stage at a load well above the core load. Both loads, the test
currents and the resistances are project values.

Typical-corner driver timing uses 2 pF on the pad and, for `IO_BIDIR`,
10 fF on `Y`. The DC output levels use 100 µA into the pad for low and
100 µA out of the pad for high. Delays run from the 50% point of the input
to the 50% point of the output. Pad edge times span 10% to 90% on rising
edges and 90% to 10% on falling edges.

| Driver | Low / high (V) | Rising / falling delay from A (ns) | Rising / falling edge (ns) |
| --- | ---: | ---: | ---: |
| `IO_OUT` | 0.0062 / 0.9881 | 0.519 / 0.285 | 0.970 / 0.500 |
| `IO_BIDIR`, enabled | 0.0062 / 0.9881 | 0.529 / 0.298 | 0.971 / 0.504 |

At the typical corner, both receivers switch at 0.471 V. The switching
voltage is the rising DC pad voltage at which `Y` reaches 0.5 V. With a
10 fF load on `Y`, the rising and falling delays from the pad are 44.3 ps
and 45.9 ps respectively. The bidirectional driver is disabled in this test.

With `OE` low and either data value on `A`, forcing the bidirectional
pad to 0 V draws about 70.4 nA out of the pad. Forcing it to 1 V puts
about 64.8 nA into the pad. With 2 pF on the pad and a 5 kΩ pull to the
opposite rail, raising `OE` drives high in 0.540 ns or low in 0.297 ns
at typical, measured at the 50% points of `OE` and the pad. Across
the five corners, these delays span 0.503–0.582 ns for drive high and
0.279–0.318 ns for drive low.

To measure driver turn-off, an ideal voltage source holds the pad at
0 V with `A` high or at 1 V with `A` low. With 10 fF on `Y` and a
100 ps falling edge on `OE`, the delay from the 50% point of `OE` to
10% of the enabled pad current is 48.6 ps for the pull-up and 42.6 ps
for the pull-down at typical. Across the five corners, these times span
46.7–50.7 ps for the pull-up and 40.5–43.5 ps for the pull-down.
In the loaded test, the 5 kΩ pull and 2 pF load set the pad's 50%
return time after `OE` falls, which spans 6.76–6.90 ns.

With a source set to −0.5 V or 1.5 V through 10 kΩ, the following
values were observed at the typical corner. The output pad drives the
nearest rail, and the bidirectional output is disabled. Positive
source current flows into the pad. The diode current is the forward
current in the clamp for the rail being exceeded.

| Cell | Pad voltage below / above (V) | Source current below / above (µA) | Diode current below / above (nA) |
| --- | ---: | ---: | ---: |
| `IO_IN` | −0.4995 / 1.4995 | −0.0493 / +0.0524 | 48.8 / 48.7 |
| `IO_OUT` | −0.0031 / 1.0058 | −49.69 / +49.42 | <0.00001 / <0.00001 |
| `IO_BIDIR` | −0.3213 / 1.3407 | −17.87 / +15.93 | 0.0500 / 0.105 |

In `IO_IN`, the forward-biased clamp diode carries about 49 nA at either
rail with this setup. The typical-corner bench checks each diode against a
project band of 40–60 nA. In disabled `IO_BIDIR`, the clamp diodes carry
0.050 nA below the low rail and 0.105 nA above the high rail. The rest of the
pad current flows through the output transistors. That remainder includes
any channel and junction currents together.

At the four other MOS process corners (ss, ff, fs and sf) at the same voltage and temperature,
the receiver switching voltages spanned 0.443–0.498 V and the receiver
delays spanned 40.9–49.0 ps. Data-to-pad delays spanned 0.269–0.569 ns,
and the magnitude of disabled pad current was below 149 nA in these runs.

The drive, delay, switching voltage and clamp results are observations with
predictive models. The cells carry no qualification for electrostatic
discharge, latch-up, bonding, probing or bumps.

## MOS varactor

`zpdk45_varactor.lib` provides `var_nmos G NW` in tt, ff, ss, fs and sf.
W and L are per-finger dimensions in nm; NF is a whole finger count. All three
are required and checked against the referenced core-transistor contract.
The library defines no M parameter of its own. ngspice's instance multiplier
M=n gives n parallel devices. LVS compares separate drawn instances and does
not merge them into M. The
unchanged layout has n+ diffusions in an n-well, joined at NW, and an n+ gate.
Place the caller-owned well tap and connect it to NW.

The model uses the integrated one-dimensional Poisson solution for a uniform,
fully ionized well. Oxide capacitance is pMOS EPSROX times epsilon0 divided
by physical TOXP; well density is pMOS NDEP; n+ gate density is nMOS NGATE.
With u=psi/(kT/q), the integrated well charge is
Qg=sign(u)*sqrt(2*epsilonSi*q*Nd*(kT/q)*(exp(u)-u-1)). Gate voltage obeys
V=Vfb+psi+Qg/Cox+Vpoly; the pre-inversion capacitance is dQg/dV.
The gate depletes for positive gate charge. Its uniform depletion layer adds
Qg*abs(Qg)/(2*epsilonSi*q*NGATE) to the gate voltage; the accumulating gate is
ideal. The silicon permittivity is 11.7 epsilon0, a project value. The
nondegenerate work-function approximation gives Vfb=-kT/q*ln(NGATE/NDEP),
with common electron affinity and zero fixed/interface charge as project assumptions. There is no
alignment to the transistor capacitance curve.

The pMOS global-corner DELVTO adds directly to Vfb, shifting the curve in the
same gate-voltage direction. Oxide, well density and gate density are unchanged
by corner. Temperature enters kT/q and the Fermi levels through ni(T). The
accepted project values are ni(27 C)=1e10 /cm³ and constant Eg=1.12 eV, with
ni proportional to T^1.5 exp(-Eg/(2kT)); complete ionization is assumed.

The project validation interval is -2 to +1 V, chosen to include
strong-inversion onset. Temperatures outside -40 to 125 C are refused, with native
checks at -40, 27 and 125 C. The 1 MHz probe is a project setting, not a
validated operating-frequency band: majority carriers follow the signal and
minority carriers do not. There is no p+ hole reservoir, but thermal minority
carriers can form during a long hold. At psi=-2*phiF the equilibrium
high-frequency curve clamps to Cmin instead of continuing into deep depletion.

Transient checks use second-order Gear integration. The subcircuit integrates
that capacitance using one internal charge state
and copies its current between G and NW with a behavioral current source.
The sensed storage current already includes ngspice's instance multiplier;
the behavioral copy adds no further multiplier. Its charge is not the physical gate
charge in inversion; a slow drive at negative bias can see more capacitance
than this model gives. The well series resistance is zero, a project value.
No noise, mismatch, gate leakage, breakdown, quality factor, distributed
resistance, quantum centroid, degenerate statistics, nonuniform doping or
validated minimum-geometry accuracy is supplied. C/A uses drawn W*L*NF;
effective-area corrections and gate-end fringe are omitted.
No substrate terminal or well-to-substrate capacitance is supplied.

Each diffusion-facing edge contributes its nMOS CGSO or CGDO and resolved CF,
for total edge capacitance (CGSO+CGDO+2*CF)*W*NF. The simulator readback and
library identities are recorded in models/passive/varactor_cf.json before
library generation. It is not a fitted fringe parameter. No p+/well junction
capacitance is assigned to the n+/n-well contact.

| Electrical input | Value | Source |
| --- | ---: | --- |
| Physical oxide | 1.5 nm | pMOS TOXP |
| Oxide relative permittivity | 3.9 | pMOS EPSROX |
| Well donors | 1.540323687e+18 /cm³ | pMOS NDEP |
| Gate donors | 4.415358304e+19 /cm³ | nMOS NGATE |
| Overlap, each edge | 1.562349643e-12, 1.562349643e-12 F/m | nMOS CGSO, CGDO |
| Fringe, each edge | 1.14125725739e-10 F/m | Pinned ngspice resolved nMOS CF |

The sampled capacitance extrema below are per drawn gate area, without
the edge contribution. They come from the one-dimensional solution on
a 10 mV voltage grid, also including flat band and inversion onset.
The electrical check compares native C(V) against this solution within
1e-5 relative and requires each sine cycle to return its delivered charge within
4e-6 of absolute transferred charge. These are project numerical
allowances, not physical model accuracy claims.

| Corner | Temperature (°C) | Cmin (fF/µm²) | Cmax (fF/µm²) | Cmax/Cmin |
| --- | ---: | ---: | ---: | ---: |
| tt | -40 | 3.091083 | 17.460549 | 5.648683 |
| tt | 27 | 3.164917 | 16.910749 | 5.343189 |
| tt | 125 | 3.294787 | 16.256365 | 4.933965 |
| ff | -40 | 3.091083 | 17.460770 | 5.648755 |
| ff | 27 | 3.164917 | 16.911043 | 5.343282 |
| ff | 125 | 3.294787 | 16.256451 | 4.933992 |
| ss | -40 | 3.091083 | 17.460887 | 5.648793 |
| ss | 27 | 3.164917 | 16.911003 | 5.343270 |
| ss | 125 | 3.294787 | 16.256167 | 4.933905 |
| fs | -40 | 3.091083 | 17.460887 | 5.648793 |
| fs | 27 | 3.164917 | 16.911003 | 5.343270 |
| fs | 125 | 3.294787 | 16.256167 | 4.933905 |
| sf | -40 | 3.091083 | 17.460770 | 5.648755 |
| sf | 27 | 3.164917 | 16.911043 | 5.343282 |
| sf | 125 | 3.294787 | 16.256451 | 4.933992 |

Gate depletion makes the capacitance peak and then decrease on the
positive-bias side; strong accumulation need not reach the oxide limit.

### Comparison with pMOS gate capacitance

The transistor card's depletion capacitance is not consistent with its own doping parameter; the varactor follows the doping.
The following observation compares the varactor with the pMOS gate
capacitance after shifting the latter by the nondegenerate p+ minus n+
gate work-function difference (1.15362215 V at 27 °C).
Only pMOS samples above its reported inversion threshold are included.
Relative difference uses the one-dimensional varactor as denominator.
This comparison is an observation, not an acceptance requirement or fit.

| Corner | Worst difference | pMOS bias (V) | Shifted varactor bias (V) |
| --- | ---: | ---: | ---: |
| tt | 171.135355% | 0.770 | -0.383622150 |
| ff | 169.896295% | 0.800 | -0.353622150 |
| ss | 172.422995% | 0.740 | -0.413622150 |

At the worst points (pMOS +0.74 to +0.80 V), the card is close to
accumulation while the shifted varactor is still depleted. Most of that
difference is a flat-band offset between the card and the work-function
estimate, rather than a difference in the depletion level.

## Thick-oxide layout

Save thick-oxide layouts as one complete, well-formed GDS library with the kit’s 0.5 nm database unit. Close every shape and cell, define every cell you use, and use only zeros for any padding after the library ends. If you draw a thick-oxide polygon, box or path anywhere in the layout, the stricter gate check applies to every gate in the layout. Around IO devices, keep cells at their original size. You can mirror them or rotate them in quarter turns. Leave the absolute scale and angle flags off. Put array origins and pitches on the database grid. Do not use absolute path widths. Use zero or positive end extensions. Visit each path point only once and never turn back toward the previous point. Make each segment at least as long as the path is wide. Draw path sides, bends and ends exactly on that grid. The check refuses 45-degree paths. Keep text and labels on the text layer or a metal label purpose. If a drawing breaks these limits, the check reports that the drawing form cannot be used around IO devices.

## Version 2.1 typical-corner temperature models

The predictive high-threshold and thick-oxide model libraries are published
separately for version 2.1. The installed libraries for earlier releases
retain their existing operating limits.

`models/fit/v21_temp/zpdk45_hvt.lib` qualifies the bare `nfet_hvt` and
`pfet_hvt` models directly. The `_x` subcircuits in `models/lib/zpdk45_hvt_x.lib`
embed their own model cards and continue to use them even when the version 2.1
temperature library is loaded. The `nfet_thkox_x` and `pfet_thkox_x` subcircuits in
`models/fit/v21_temp/zpdk45_thkox.lib` use that library’s updated temperature cards.

All 4 devices passed the 11-point contract and diagnostic checks in
ngspice 44.2 using 6 fit temperatures and 4 held-out temperatures.
At 27 °C, the maximum relative change in on-current, off-current and
threshold voltage was 0.0. All 77 points from -40 to
125 °C converged. On-current and threshold magnitude decreased
and off-current increased at every step.

Current ratios use each device’s value at 27 °C.
The default ngspice minimum conductance (`gmin = 1e-12 S`) sets the
off-current floor for `nfet_thkox` and `pfet_thkox` at -40 °C.
The calculated saturation-velocity zero temperature is an extrapolation.

| Device | On -40 °C | On 125 °C | Off -40 °C | Off 125 °C | Vsat zero (°C) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `nfet_hvt` | 1.06112 | 0.913226 | 0.0474909 | 13.7185 | 1149.49 |
| `pfet_hvt` | 1.13346 | 0.872609 | 0.0655473 | 10.6944 | 769.117 |
| `nfet_thkox` | 1.37117 | 0.833697 | 0.283017 | 37.5317 | 464.195 |
| `pfet_thkox` | 1.46384 | 0.795241 | 0.179883 | 27.1342 | 415.049 |

The high-threshold inverter uses the bare devices. The thick-oxide inverter
uses the subcircuits in the published thick-oxide library. The switching voltage
is the point where the input and output voltages are equal.

| Family | Supply (V) | Temperature (°C) | Switching voltage (V) |
| --- | ---: | ---: | ---: |
| High-threshold | 1 | -40 | 0.481191237 |
| High-threshold | 1 | 27 | 0.48347318 |
| High-threshold | 1 | 125 | 0.486446765 |
| Thick-oxide | 1.8 | -40 | 0.788798108 |
| Thick-oxide | 1.8 | 27 | 0.781588231 |
| Thick-oxide | 1.8 | 125 | 0.771777646 |

These checks cover one nominal geometry per family at the typical corner.
The table below gives the drawn size and supply of the individual devices.

| Device | Length (nm) | Width (nm) | Supply (V) |
| --- | ---: | ---: | ---: |
| `nfet_hvt` | 50 | 1000 | 1 |
| `pfet_hvt` | 50 | 1000 | 1 |
| `nfet_thkox` | 180 | 1000 | 1.8 |
| `pfet_thkox` | 180 | 1000 | 1.8 |

[Model libraries and checksums](../models/fit/v21_temp/SHA256SUMS)

## Version 2.2 standalone OpenRCX rules limits

The [standalone rules generator](../tools/openrcx_rules.py) emits
`DIAGMODEL OFF`. Its OpenRCX 2.0 qualification covers isolated minimum-width
wires and 1×/1× minimum-width via routes with arms 128 wire widths long.

- For minimum-width wires above or below minimum-pitch parallel wires, total
  capacitance reads up to 56% low on adjacent layers and 14% to 31% low two
  layers apart against native extraction. On the responsive diagonal test pairs
  at the typical corner, it reads 8.5% to 44% low against the field-solver calculation.
- On other via routes, capacitance depends on which end drives the net and
  reads up to 22.5% low. Wider wires use the minimum-width resistance table.

Use native extraction for cross-layer nets, wider wires and
via routes outside the qualified geometry. The separate
[`DIAGMODEL ON` investigation](../tools/openrcx_diagmodel.py) failed
qualification because OpenRCX added mutual capacitance to the unchanged ground
capacitance. On the aligned coupon with a wider upper wire, `DIAGMODEL ON`
reads mutual capacitance 12.96% low against the field-solver calculation.

## Release 4.0 transistor library fit

The 52 of 56 target rows at the top of this page describe only the base
transistor libraries in `libs.tech/ngspice/`. The additional BSIM4.8 libraries
in `models/lib/v40/` were used to build the 4.0 Liberty files. The table shows
the measured fit for the nominal 4.0 models.

| Transistor family | Fit target rows passed | Largest relative error |
| --- | ---: | ---: |
| `nfet_core` | 27 of 36 | 1.0 |
| `pfet_core` | 28 of 36 | 1.0 |
| `nfet_hvt` | 25 of 29 | 1.0 |
| `pfet_hvt` | 21 of 29 | 1.0 |
| `nfet_thkox` | 158 of 491 | 3.09 |
| `pfet_thkox` | 104 of 491 | 2.19 |

For each core family, six unmeasured mismatch rows count as misses.
Short-channel saturation currents agree closely with the base library at the
compared points. Leakage and thick-oxide rows that test several quantities
account for most misses. The
[fit record](../models/lib/v40/m1_reseal_handoff.json) includes the SHA-256 hash of the nominal library.

## Release 4.0 routed timing

The three Liberty files under `liberty/v40/` each hold the same 53 `euler_v2`
cells, one file per corner (159 cell entries in all). The 47 cells with timing
arcs have measured seven-by-seven tables in every corner. The three fillers,
the tap cell and the two tie cells have none. The receipts in
`liberty/v40/spef_sta_3x3_summary.json` record 54 routed OpenSTA cases:
`sram_ctrl`, `ramp_ctrl` and `fracn`, each with three wire corners, three
process, voltage and temperature corners and two sequential pad-site
settings. All 54 cases have 0 router violations, no double counting and
positive setup slack. None passes the full gate: 0 of 54 pass and 54 fail.
The gate requires accepted extraction and four limits: extraction truncation
of at most 10%, hold slack of at least 0 ps, a transition of at most 120 ps
and a load of at most 128 fF. These limits are unchanged. Extraction is
accepted only if truncation stays within 10% and every per-net capacitance
estimate stays within its computed bounds; it was rejected in all 54 cases.
Each row covers 9 cases, and the ranges and maxima run over those cases.

| Design | Nets | Pad sites | Truncation | Setup slack (ps) | Hold slack (ps) | Largest transition (ps) | Largest load (fF) |
| --- | ---: | ---: | ---: | --- | --- | ---: | ---: |
| `sram_ctrl` | 43 | 0 | 38.039% | +1785.1 to +1902.9 | -50.3 to -24.4 | 101.0 | 7.3 |
| `sram_ctrl` | 43 | 4 | 25.805% | +1790.1 to +1905.5 | -45.4 to -22.5 | 99.8 | 6.8 |
| `ramp_ctrl` | 80 | 0 | 8.070% | +1503.1 to +1776.6 | +15.7 to +29.7 | 180.2 | 11.1 |
| `ramp_ctrl` | 80 | 4 | 14.830% | +1567.5 to +1804.8 | +21.5 to +40.8 | 160.4 | 9.9 |
| `fracn` | 2,966 | 0 | 32.662% | +159.9 to +2313.6 | +24.6 to +48.3 | 2098.9 | 135.7 |
| `fracn` | 2,966 | 4 | 40.419% | +345.9 to +2395.6 | +25.1 to +50.6 | 1998.9 | 129.5 |

- `sram_ctrl` fails the truncation and hold limits in all 18 cases and
  meets the transition and load limits.
- `ramp_ctrl` with 0 pad sites meets the truncation, hold and load limits in
  all 9 cases, yet extraction was rejected in all 9. Five of the 9 exceed the
  transition limit; the other four meet all four numeric limits and fail only
  because extraction was rejected. With 4 pad sites all 9 cases exceed the
  truncation limit and 3 also exceed the transition limit.
- `fracn` exceeds the truncation and transition limits in all 18 cases and the
  load limit in 6 of them. Its total negative slack is 0 ps in every case,
  and its smallest setup slack is +159.9 ps.

## Release 4.5 circuit benches

These are predictive pre-layout simulations in ngspice 44.2. The tables quote the sealed
records in `models/lib/v45_receipts/`; building this page does not rerun them.
The converter and SRAM benches use the base model libraries in `models/lib/`,
not the 4.0 libraries in `models/lib/v40/`.

### 10-bit SAR converter bench

| Corner | Supply, temperature | ENOB (bit) | SFDR (dB) | Max INL / DNL (LSB) | Held-input kickback (mV) | DAC supply droop (mV) | ENOB with fault (bit) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| tt | 1 V, 27 °C | 9.98 | 73.9 | 0.16 / 0.25 | 0.53 | 17.4 | 0.91 |
| ss | 0.9 V, 125 °C | 10.03 | 72.6 | 0.00 / 0.00 | 0.45 | 15.6 | 0.91 |
| ff | 1.1 V, -40 °C | 10.01 | 73.5 | 0.00 / 0.00 | 0.62 | 19.1 | 0.91 |

One conversion takes 56 ns. The input range is 0.44 times the supply, so one code is
0.39 to 0.47 mV. The kickback exceeds one code at every corner.
ENOB and SFDR come from one coherent record of 128 samples without noise or
mismatch. Values near or above 10 bits reflect that setup and are
not an achievable converter performance. The ramp takes four samples per code, so INL
and DNL are resolved in steps of about 0.25 LSB; 0.00 does not mean an ideal converter.
Switches, clocks, bit storage and conversion logic are idealized. The sampling
transistor, comparator transistors and capacitor models are simulated. The fault
control inverts the connection of the largest capacitor.

### Banked SRAM core probe

| Size (words × bits) | Row enable to far wordline (ps) | Row enable to read differential (ps) | Row enable to write crossing (ps) | Read noise margin (mV) | Standby leakage (µA) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 64 × 16 | 40.57 | 80.91 | 82.05 | 170.34 | 4.78 |
| 128 × 64 | 43.32 | 84.32 | 86.24 | 170.34 | 38.27 |

The probe covers the typical corner at 1.0 V and 27 °C. The read differential is 50 mV.
Address decoding, bank selection, precharge and write drivers are idealized, and the
core has no sense amplifier, layout, LEF or Liberty view. These delays are not a
memory access time. Leakage counts the cells, their bitlines and the row drivers.
Both sizes reject a tenfold wordline capacitance and a weakened write driver.

### Substrate isolation coupon

| Path | Minimum isolation, 10 MHz to 1 GHz (dB) | Peak switching disturbance (mV) |
| --- | ---: | ---: |
| p-substrate | 21.86 | 117.40 |
| Guard ring with Kelvin return | 38.74 | 18.40 |
| Deep n-well | 46.44 | 20.41 |

The table is at 0 V substrate and 1 V well bias.
Across 7 bias points, deep n-well isolation is 46.07 to 47.14 dB and its
switching peak is 19.67 to 20.85 mV. The guard ring has the smaller switching peak,
although the deep n-well has the higher AC isolation. Removing the deep n-well leaves
0.82 dB of gain, below the 12 dB minimum. Shorting the Kelvin return gives
-2.09 dB guard-ring gain. Both fault controls fail.
The coupon is a lumped circuit of project values. It is not extracted from a layout
and does not predict the isolation of a particular design.

## Release 5.0 compact standard cells

`make pdk` installs 56 standard cells with shared diffusion and one Liberty file per corner
(typical, slow and fast). There are no separate minimum and maximum files: each file holds an
arc for each input state, and the kit loads the same file for early and for late analysis.
Each timing value starts from a settled state without earlier input history. The values
are predictive simulations and give no lower bound for early (hold) timing. In a fast-corner
spot check, `XOR2_X1` was 3.0 ps (6%) faster than its table value. The 4.5 minimum libraries
cover [history-aware early timing](#liberty-characterization) for their cells.

**Timing model.** The 53 base cell tables come from the 4.0 tables in `liberty/v40/`,
converted to ns, pF and pJ. The 4.0 tables used the
[models from `models/lib/v40/`](#release-40-transistor-library-fit) in place of the default
`libs.tech/ngspice/` models, and none of the 54 [routed 4.0 timing cases](#release-40-routed-timing)
passed the full gate.

**Units.** The 5.0 files are in ns, pF, pJ and kohm. This matches the installed 4.5 files,
so a unitless constraint such as `create_clock -period 2.0` still means 2 ns. The archived
4.0 files in `liberty/v40/` are in ps and fF: do not read them with the same constraint files.
`make pdk`, and the flow when it selects an installed 5.0 kit, refuse a timing file with units
other than 1 ns, 1 pF and 1 V, with other table axes or with a cell area that differs from the
LEF.

**Power tables.** These input pins have no `internal_power` table of their own: `D`, `SI`,
`SE` and `RN` of `SDFFR_X1`, `A` of `CLKBUF_X4`, and `A`, `B` and `CI` of `FA_X1`. The files
hold the clock-pin power of `SDFFR_X1` and the output switching energy of all three cells.
A power estimate therefore leaves out what these pins draw while no output changes.

The standard-cell check covers the 56 cells with DRC and LVS beside a well tap, agreement of
GDS, LEF, CDL and Verilog, and routing of each signal cell between inverters. It does not
check timing or power; complete release 5.0 check results are recorded in docs/status.md.

## Release 5.0 evidence cards

The table quotes the records in `models/lib/v50_receipts/`; building this page does not
rerun them. Each routed path compares static timing arrivals with a transistor simulation.
A path passes if the simulated arrival lies between the early arrival less 10% and the
late arrival plus 10%. The static arrivals alone do not bound the simulation: a positive
difference means that the circuit was slower than the late arrival. The records do not
name the timing libraries behind the static arrivals, so they do not qualify the 5.0 files.

| Design | Result | Paths | Judged | Slower than late arrival | Simulated minus late (ps) | Smallest margin to the 10% upper bound (ps) |
| --- | --- | ---: | ---: | ---: | --- | ---: |
| `fracn` | PASS | 8 | 8 | 8 | -5.67 to +15.49 | 182.91 |
| `ramp_ctrl` | PASS | 8 | 8 | 3 | -17.94 to +0.92 | 28.95 |
| `sram_ctrl` | INCONCLUSIVE | 4 | 1 | 1 | -5.99 to +0.08 | 14.92 |

3 `sram_ctrl` paths cross the memory macro and have no
simulated arrival, so that design is not decided. These explanations remain open:

- Macro read arc when row_far: the macro answers like a read at the far end of the column
- Macro read arc when row_near: the macro answers like a read near the column periphery

Next measurement: Transient of the macro output pin after the clock edge for a read of the first and of the last row with the routed bit-line RC, against both Liberty arcs.

SHA-256 of the combined card: `c8e4c80198d7083dcf4a2c26d9ddc045024a4d2cdd65915962df2bdae685ebf2`.

## Release 5.5 evidence cards

Frozen v4.0 (`liberty/v40/`) and v5.0 (`liberty/v50/`) tables retain an internal-power settling-window artifact
at 128 fF (SS 0.90 V, 125 °C). The original calculation subtracted unfinished load charging as after-state leakage
in cells with long transistor stacks, such as `NOR4_X1` on a rising output. The characterizer measures static DC
leakage separately, extends settling and rejects unsettled arcs. Corrected tables are scheduled to be resealed in v6.0.

The tables quote the records in `models/lib/v55_receipts/`. Building this page checks
their form, verdict, body digest and negative controls, and that they kept no waveform data.
It does not rerun them or compare a source hash with its file. A verdict applies only to the
inputs of its record. No record is a foundry qualification or a release timing sign-off.

| Evidence card | Not covered or limited to |
| --- | --- |
| Common-centroid pair matching | DC offset from a linear threshold gradient only; random mismatch is not included. |
| Current mirror layout pair | Layout readback and DC at the typical corner and 27 °C; no design rule, LVS or extraction result. |
| Cascode layout pair | Layout readback and DC at the typical corner and 27 °C; no design rule, LVS or extraction result. |
| Mixed-signal fault robustness | The 20 faults of a calibration matrix; other faults are not covered. |
| Variation and crosstalk timing tables | The audit covers 1 routed-SI case (`metal1 L50 tt`) and 1 sequential LVF case (`DLH_X1 tt`). The current consumer excludes 71 of 106 LVF records, all combinational, including 4 with negative values tracked for 6.0. |

| Evidence card | Record | Verdict | Negative controls passed | Source SHA-256 |
| --- | --- | --- | ---: | --- |
| Common-centroid pair matching | `matching.json` | PASS | 1 | `795eb76fa0c6798f33c717d9619be936dc163aa5802c26b2441a16751baab224` |
| Current mirror layout pair | `mirror.json` | PASS | 1 | `5e52a59bb52ca274c125b66b02c5e7d3722027be38b50150103cd04a16d3a74c` |
| Cascode layout pair | `cascode.json` | PASS | 2 | `cba18ac576064664d8cfe51ac71ad2202447b4d22103b102f6108e46541a24e5` |
| Mixed-signal fault robustness | `robustness.json` | UNSUPPORTED | 7 | `a92a261fab7df5f9cef194d1f8b8452d57b94914c865e9a63698ea43d36e5258` |
| Variation and crosstalk timing tables | `timing.json` | PASS | 6 | `175b911fb509ff943e3b958879b14a501112533574be62cc72ed7adb0af8fe59` |

In the zero-margin leave-one-seed-out check, 240 of 4,320 trials exceeded their own fault’s `[min, max]` calibration interval across 120 corner–fault cells. Of those 240, 58 fell outside every fault’s interval and the other 182 fell inside another fault’s interval. The record’s verdict is UNSUPPORTED.
Detection was 98.66% (4,262/4,320), with zero false alarms and zero threshold misses. All 7 negative controls passed, as did Icarus Verilog cycle parity on all 1,024 codes. The current stimuli left 27 fault pairs indistinguishable.
Release 6.0 plans to correct the leave-one-seed-out margin and remeasure with stimuli that distinguish those pairs.

### Compact-model limits

Typical corner at 27 °C.

- The core fit lacks a reverse-body-bias monotonicity constraint. With the base cards at `W = 1 µm`,
  `L = 50 nm`, `NF = 1` and `|V_DS| = 1 V`, 0.36 V of reverse bias lowers the threshold magnitude.
  From `|V_SB|` = 0 to 1 V at `|V_GS| = 1 V`, `Ion` rises by 31% for nMOS and 63% for pMOS.
  Release 4.0 nMOS drive falls by 1.3% in that sweep. At `|V_GS| = 0.1 V`, base pMOS subthreshold
  drain current rises 5× from `|V_SB|` = 0 to 0.36 V. At `L = 1 µm` with the same width and drain bias,
  base pMOS threshold magnitude rises 4.2 mV from 0 to 0.5 V, then falls 0.8 mV from 0.75 to 1 V of reverse bias.
  This can affect stacked logic, cascodes and source followers. Release 7.0 plans a constrained refit and new Liberty and SRAM checks.
- At `L = 180 nm`, the release 1.3 thick-oxide AC cards have negative effective `pvag`
  (`pvag + lpvag / L_um` is about −0.10). At `W = 1 µm`, `V_SB = 0` and `|V_DS| = 1.8 V`, saturation current
  steepens near the top of the gate sweep. The nMOS `gm` rises 2.7× as `|V_GS|` goes from 1.0 to 1.8 V.
  Release 7.0 plans a refit that keeps effective `pvag` nonnegative and new IO checks.
- Before release 6.0, direct `nfet_hvt` and `pfet_hvt` omit `dmcg` and `dmci`, leaving zero default source and drain area.
  With the base cards at `W = 1 µm`, `L = 50 nm` and `NF = 1`, omitting `AS/AD/PS/PD` gives 43–44% lower zero-bias
  drain junction capacitance than in checked `*_hvt_x` instances. Release 6.0 fixes the direct defaults without changing DC.
- BSIM4 defaults `K3 = 80` and `W0 = 2.5 µm` (explicit in release 4.0) shift threshold and current per unit width.
  Core and high-threshold widths span 90 nm to 20 µm. Thick-oxide widths span 1–1.25 µm with one finger.
  For base `nfet_core` (`L = 50 nm`, `NF = 1`, `V_DS = 50 mV`, `V_SB = 0`), the linear threshold
  at `|I_S| = 100 nA × W/L` crosses below the `N-S-01` band near `W = 3.7 µm`. At the same length and body
  bias with `V_GS = 0`, `V_DS = 1 V` and 8 µm total width, `NF = 40` gives 0.33× the source leakage of `NF = 1`.
  Release 7.0 plans to calibrate the width effect of shallow trench isolation and refit.

### Additional simulation and layout limits

- **MOS body bias, capacitance and noise.** At `L = 50 nm`, base high-threshold MOS and optional `v40`
  `pfet_core` and `pfet_hvt` reverse the expected body-effect sign under reverse bias. Off-current rises
  5.6× for `pfet_hvt_x` and 23.7× for `v40` `pfet_core`. At the typical corner and 27 °C with
  `W = L = 1 µm`, `NF = 1`, `V_GS = V_DS = 1 V` and `V_SB = 0`, `v40` `nfet_core` (`k2 = +0.206`)
  gives `Cgb ≈ −0.22 × Cgg` at 1 MHz. `nfet_hvt` (`k2 = +0.0775`) gives `Cgb ≈ −0.087 × Cgg`.
  Both give `Cgs > Cgg` there. At `V_DS = 0` and `|V_GS| = 0.35 V`, `v40` drain noise is 12–16% above `4kT × Re(Ydd)`.
  The [default dominance ledger](../models/lib/v40/default_dominance_ledger.json) audits only `L = 1 µm`.
  Undeclared `drout = 0.56` has sensitivity 0.809 at 50 nm. Before 6.0, `length=1u` silently selects `L = 50 nm`.
  Release 6.0 plans audits at more lengths and rejection of unknown wrapper parameters. Release 7.0 plans a refit.
  The gm/Id lookup reports `ft = gm/(2πCgg)`, 12–15% below the short-circuit unity current-gain frequency.
- **Diode temperature and capacitance.** Before 6.0, level-3 `dio_np` and `dio_pn` use default `EG = 1.11 eV`
  and a different junction potential temperature law. The diode-to-BSIM4 drain junction ratio of saturation-current
  temperature multipliers from 27 °C is 0.41× at 125 °C and 2.4× at −40 °C. At zero bias, typical 10 µm square
  diodes have about 7% higher capacitance at 125 °C and 4% lower at −40 °C than the matched TT BSIM4 drain junction.
  Typical 1 µm square diodes at 27 °C match the small-signal capacitance of the matched TT BSIM4 source junction
  at ≤ 0 V and are 12% higher at +0.5 V. Release 6.0 plans to align the laws. The models omit contact series resistance.
- **Passive layouts and varactor.** Before 6.0, `res_poly` and `res_poly_hr` use one 65 × 65 nm corner contact, giving 2.45× and 2.07× the
  spreading resistance at `W = 5 µm`. The single midpoint capacitor omits differential capacitance of `C/12`. The typical two-finger M4–M5
  `cap_mom_v40` at `L = 280 nm` gives 24.93 aF differential, 33.0% below the 37.19 aF direct-gap lower bound, and 30.06 aF single-ended
  with the other terminal and substrate grounded. On M5 the 128-finger extrapolation drops common-mode capacitance by 0.16 fF. Equal
  sharing gives 5.83 Ω common-mode series resistance versus 8.26 Ω with per-finger loss. Release 6.0 plans passive updates. The intrinsic
  varactor omits poly-bridge RC (46.4% discrepancy at 1 MHz with `NF = 64` and 20 µm width), deferred to 7.0.
- **Macro and utility-cell abstracts.** Before 6.0, SRAM and IO LEFs omit core `ANTENNA*` properties and `IO_VDD` wide-metal spacing
  (`METAL1.9`). Euler v2 leaves `FA_X1`, `SDFFR_X1` and `CLKBUF_X4` out of `FINAL_CELLS`. Its `lef_text` omits utility cells and
  `SITE mirrored_70nm`, and `rcx/geometry.py` checks only `metal1` pins. `ICG_X2` is 41,040 dbu wide against the 40,000 dbu `tapcell.tcl`
  limit. `ICG_X*` internal metal3 overlaps `pdn.tcl` stripes without LEF abstracts. Release 6.0 plans platform updates. The `v40` Liberty
  omits Euler cells’ internal wire capacitance (+2.87 ps on `AND2_X1` output `Z` when included), with new characterization planned for 7.0.
- **Co-simulation latch delay and rail charge.** Before 6.0, `zpdk45_cosim` uses fixed latch delays with `xspice`. The `bsource_ks1`
  backend calibrates `zco_delay` over 0.70–1.00 V, clamps it above 1.0 V and holds near-aperture intermediate outputs (0.425 V) with the
  gate closed, without regeneration. The reduced Stage 0 `bsource_latch` draws 0 fC from the rail versus 813–1,010 fC in flat simulation.
  The reported charge residual covers only aggressor event packets.
- **DRC, LVS and F0 benchmark.** Before 6.0, `METALn.5–.9` Euclidean width and run checks miss narrow junctions and 2.5 nm jogs.
  `PRJ.WELL.TAP.1` counts uncontacted tap diffusion, and odd-dbu GDS `PATH` widths round outward before DRC (129 dbu, or 64.5 nm, becomes
  65 nm). Legacy LVS treats `res_poly_hr` as two-terminal `res_poly`, with three-terminal recognition deferred to 7.0. Before 6.0, the F0
  counterfactual shares one eight-way CDAC (15.5 mV), drives the package far plate with the positive droop magnitude `+Z*I`, labels a
  6-to-12 Ω increase in `Rreturn` `kelvin_return_shorted` and bypasses `Vdig` for SRAM bitlines. It samples 6-bit MSB attribution at 91.888
  ns while transparent (closure at 91.904 ns). At 8 and 16 banks, `|V_GS|` reaches 1.106 and 1.179 V, above 1.1 V. Banks 1–15 and SRAM
  slices lack direct drive to `asub` in `zpdk45_f0_die.py`. From 1 to 16 banks, `|S|` rises only 6.8% with isolation (TT, seed 1). The
  static `LEDGER` is unaudited, and `sample_ac_f` has no absolute magnitude bound.
- **Wire extraction.** Before 6.0, the `width > run` end-face cutoff underestimates near-square pad steps by 18% and gives zero
  facing-plate capacitance. A 2.5 nm M2/M3 shift cuts mutual capacitance by 45.4%. `SquareCounting` shorts transverse ports of square pads
  (0 Ω). The default `present` model underestimates dense M3 comb capacitance by 23.9% and drops differential capacitance from 0.6365 to
  0.6071 fF with an intervening floating M1 wire. Use `wire_model="complete"` for this case. `field_rc.compute()` lumps net capacitance at
  one node, giving 0.22×–2.0× the Elmore delay. The banked `IO_DOWN` resistance-only 200 µm `res_poly` omits about 14 fF of body
  capacitance, deferred to 7.0.
- **Standard-cell Liberty timing and power.** Before 6.0, the tables omit `min_pulse_width` and characterize `DFFR` clear only with `CLK`
  high. `DFFR_X1` `RN` fall capacitance is 0.437 fF at `D=0` and `Q=0`, 26% below 0.590 fF for a falling `Q`. `DLH_X1` slow-corner setup
  uses 4 fF (at 8 fF it loses data at 50 ps). `SDFF_X1` select setup uses ideal static drivers (`BUF_X1` fails at 56 ps). `DFF_X1` setup
  and hold uses 512 ps edge separation (joint 22/3 ps fails), and 10 flip-flops on a shared data net cause kickback with `BUF_X1`. Release
  6.0 plans guards for these cases and the `v40` power entries for returning data on `DFF_X1`, DC-start `NOR4_X2` (36× repeated-transition
  power), and `DFFR_X1` clear at `D=0` only (+18.5%). At the fast corner, the `DFFR_X1` state `!D & CLK & !RN` gives 3.720 nW in the 5–6 ns
  window, 54% above settled DC leakage of 2.422 nW. Release 7.0 plans new characterization.
- **Release 5.0 scan-input capacitance.** In `liberty/v50/`, the `SDFFR_X1` pin `SI` capacitance is about
  0.22 fF at all three corners with scan deselected (`SE=0`). With scan selected (`SE=1`), the load is about
  2.27 fF at the typical corner (`tt`). Release 7.0 plans new Liberty characterization.
- **Release 5.0 internal power.** The `liberty/v50/` `internal_power` tables for `CLKBUF_X4`, `FA_X1` and `SDFFR_X1`
  contain scattered negative entries, mainly at 2–20 ps input slews. The minima are -23.2 fJ (`tt`), -14.3 fJ (`ss`)
  and -49.6 fJ (`ff`). At `ff`, `CLKBUF_X4` `fall_power` differs by up to 10.5 fJ from `BUF_X4`, which uses the
  same netlist. The delay and transition tables match ngspice. Release 7.0 plans new Liberty characterization.
- **Release 4.5 filler abutment.** In the 53-cell library, 47 logic cells end their p-wells at 485 nm. The
  p-wells in `FILL_X1`, `FILL_X2`, `FILL_X4`, `TAPCELL_X1`, `INV_X1` and `NAND2_X1` extend to 520 nm.
  Placing one-site `FILL_X1` (190 nm wide) between two of the 47 logic cells leaves a 190 × 35 nm p-well tab
  below `WELL.4` (200 nm) for 2,209 of 2,809 ordered neighbour pairs. Use `FILL_X2` or `FILL_X4`, place
  `FILL_X1` next to `TAPCELL_X1`, `INV_X1`, `NAND2_X1` or another filler, or select the 56-cell library
  in release 5.0 or later, where all 56 cells have a 520 nm p-well top.
- **SAR CDAC extraction fixture.** The `sar_cdac` coupon in releases 5.0 and 5.5
  (`generators/mixed/mom_cdac_array.py`) is an extraction fixture that fails DRC under `tools/zpdk45_drc.py`.
  `VIA1.1` flags 128 merged cuts on `cap_mom` terminals. `METAL4.2` flags 18 riser gaps of 132.5 nm against
  a 140 nm minimum. `METAL5.6` reports 36 markers across 18 rail pairs spaced 200 nm apart against a 270 nm
  wide-metal spacing minimum.
  A DRC-clean re-layout and re-measurement of the fixture are scheduled for release 6.0.
- **SRAM timing, reduced paths and terminal voltages.** The shipped 4×2 Liberty assumes symmetric clock slews, 50% duty and separate setup
  and hold edges. Its early `cell_leakage_power` is 42% above the settled value at 55.75 ns. Release 6.0 plans a convergence check and 7.0
  plans new characterization. Before 6.0, `reduce_path` defaults to `extra=()`, dropping unselected active-row columns on 8×4. For column
  0, `pair_probe` omits columns 2–3 on `adj` and `far` and checks one `DOUT` bit. A constant-supply fast-corner read reaches pull-down and
  access `|V_GS|` peaks of 1.123, 1.108 and 1.126 V, above 1.1 V. Release 6.0 plans peak reporting.
- **Optional models and example operating limits.** The `v40` model discrepancies include a +14.88% deviation for `pfet_hvt` at 1 µm,
  `Css = −1.07 fF` for `nfet_hvt`, and `nfet_core` on-current rising 1.9–2.1% from 100 to 125 °C (refit planned for 7.0). Before 6.0, the
  `SAR10B` fast corner reaches `|V_GD| = 1.178 V` and the nominal input range from 0.52 to 0.96 times `VDD` covers codes 0–1022. The 0.75 V
  `single_die` comparator misses `VIN = 0.72 V`. `pnp_bandgap` startup requires a ramp of at most 1.3 ms. Adding asymmetric emitter M2/VIA1
  resistance omitted by the schematic corner shifts the error from 0.455% to 0.581%. The mirrored-row IR/EM probe taps `INV_X1` at x = 380
  nm. At the 310 nm stem, current density rises from 0.9988 to 1.0049 mA/µm. The mixed-converter `supply_budget` hashes omit
  `BENCH_SAMPLING["bias_a"]` and the models. Before 6.0, `TANK.gds` connects `cap_mom` through 175 nm `metal1` and 1×1 via stacks, adding
  98.51 Ω to the capacitor branch and overdamping it (Q falls from 1.80 to 0.32).
- **Optional v40 model cards and corners.** Before 6.0, `v40_m1_physics_closure.declare()` writes `igcmod=0` and `igbmod=0`
  to the optional `zpdk45_v40*.lib` cards, leaving fitted `aigc`, `bigc` and `cigc` unused. `v40_pipeline.Card` rejects these
  cards with `igbmod must be 1`, blocking `gm_id_lut.generate_lut()`. The cards omit `nfet_core_x`, `pfet_core_x`,
  `nfet_hvt_x` and `pfet_hvt_x`. Direct `M` cards omit `dmcg` and `dmci`. For `nfet_core` at `W = 1 µm` and `L = 50 nm`,
  zero-bias `Cdd` drops from 620.09 aF to 403.87 aF (-34.9%). `m2_liberty_reseal.py` applies ±0.030 V to `vth0` in
  `zpdk45_v40_corner.lib` without poly-depletion calibration. Shifts are +33.68/-33.88 mV for `pfet_core` (up to +12.9% in
  magnitude) and +32.56/-32.66 mV for `nfet_core`. Thick-oxide shifts of ±32 mV diverge from the published limits.
  Release 6.0 plans pipeline and corner generator fixes. Release 7.0 plans the library refit and reseal. [Thick-oxide limits](#thick-oxide-transistors)
- **Power-grid and circuit benches.** Before 6.0, `mirrored_flow_ir_em.py` leaves metal2 strap current density ungated (`m2_gated=False`).
  With `cuts=1`, the check passes 2.55–3.12 mA/µm, or 2.36×–2.90× the thickness-consistent 1.0769 mA/µm. `noise_transient_ir.py`
  uses a fixed 80 Ω loop feed with 0 nH, 267× the nominal [package loop resistance](../tech/package.json), masking a 6× increase in
  on-die mesh resistance. `Vin{i}` uses global ground `0` and gives 76.45 mV of droop versus 79.72 mV with local `{vss}`.
  `v45_sram_kib.py` hashes bundled `.dat` traces in `verify()` without replaying ngspice. `simulate` skips the generated
  `sram_bank` and `sram_<size>` subcircuits. In `array.spice`, `Brow` subtraction leaves 0.3 V at the selected row inverter input with
  `VDD = 1.1 V` and `EN = 0.8 V`. At `VDD = 0.45 V`, the fixed 0.5 V `bank_mux` threshold keeps both switches off, leaving bitlines floating.
  `v45_dnwell_sub.py` ties the guard ring directly to victim `body_g` after `Rspread` (`kelvin_return_shorted` gives 163.96 mV versus
  117.40 mV for bare `psub`). `Vdigital` uses global ground `0` even when `ref` shifts with `psub_v`. Release 6.0 plans fixes for all four benches.

The kit uses two-part `X.Y` release numbers. `X` advances for changes requiring re-signoff and `Y` for compatible changes.
[Release numbering policy](decisions.md#release-numbering)

---

**Release 6.0 scope**

**Standard-cell timing checks.** The six min/max views in `libs.ref/zpdk45_std/liberty_qualification/`
include minimum high and low clock pulse widths and `DLH_X1` setup and hold bounds from simulation.
Their characterization covers loads up to 16 fF. The digital flow loads the three Euler corner libraries
from `libs.ref/zpdk45_std/liberty/`. Those libraries extend to 128 fF and omit the pulse-width limits
and the measured `DLH_X1` capture bounds. Applying these checks in the digital flow requires separate
characterization on the Euler timing grid.

With the 6.0 controller, the 480 × 300 µm die has 24 top-level instances, including 14 pads.
Whole-die DRC found zero violations and 433 density warnings. Both LVS comparisons matched 730 MOSFETs and 24 clamp diodes.
VIN and VRAMP wire estimates are 2.563 and 2.640 fF. These are 1.453 and 1.376 fF below the
4.016 fF lower bound for each simulated pair of clamp junctions.
The [6.0 current record](../examples/mixed/converter/currents-v60.toml) uses the routed converter
with eight parallel cuts at each VDD via level and includes the output wire loads.

**High-threshold standard-cell placement.** The `*_HVT` cells use the 4.5 v1 layout with 140 nm power rails
and `metal1` signal pins. Direct abutment in 5.0 or 5.5 Euler v2 rows with mirrored 70 nm rails (`mirrored_70nm`)
and `metal2` signal pins triggers `METAL1.2` spacing violations. Use separate rows.
Euler v2 HVT layouts are deferred to a separate architecture update for release 6.0 or later.

**Wide-metal DRC.** Release 6.0 rules `METALn.5-.9` can miss short consecutive jogs that narrow below the
wide-metal width threshold and notches in the same polygon, both tracked for Release 7.0.

**Z-Probe commands.** The kit installs six commands in `bin/zprobe` — `match-audit`, `sta-audit`, `lut-size`,
`ms-check`, `view-audit` and `pex-audit`. All six run without importing `checks.*`, including
`checks.evidence_schema`. Stage 1 tests exercise all six probes on synthetic inputs for a foreign PDK
dialect. The `view-audit` fixtures use the supply names `VPWR`, `VGND`, `VPB` and `VNB`.
The `ota` and `sar` replays refuse unsupported foreign models. Porting to a real third-party PDK
remains unverified.

**Complete parasitic extraction.** Stage 2 qualification passed with zero stage failures across 707 corpus
layouts, 5,527 complete sections, 20,879 groupings and 12,202 preservation checks. The dense layout used
fallback extraction.

**3D parasitic extraction audit.** Native SPEF remains the canonical input for digital timing.
OpenRCX runs only as a comparison. The legacy 2D section-slicer in `tools/field_rc.py` and `generators/pex/` is frozen.
The `pex-audit` Python checks detect loss of mutual capacitance, a shift in coupling location at constant `C_total`,
and incorrect floating-shield reduction. They also check OpenRCX for `C_c == 0` at orthogonal crossings and
excess capacitance with `DIAGMODEL ON`. Rotated coupons check 90°-rotation anisotropy and collapse of distributed
capacitance onto a single node. The kit ships no 3D field-solver baseline. A 3D field solver and both extractors
have yet to run on the coupons. `PASS` requires a baseline from a 3D field solver. A clean synthetic run returns
`UNSUPPORTED`. A detected native fault or failed control returns `FAIL`. Synthetic tests show that the scorer
detects injected faults. Extractor accuracy on the coupons remains unverified.

**DC filament inductance.** `filament_inductance_h()` in `generators/inductor/filaments.py`
is an internal DC numerical kernel for estimating inductance. Callers must supply validated
Manhattan (axis-aligned) segments with positive length, width, and thickness. The `Segment`
class in `generators/inductor/geometry.py` enforces these requirements.

**Fixed-load OTA repair and thermal noise.** `generators/analog/ota5t_postpex.py` tests closed-loop repair of the
five-transistor OTA with fixed lumped RC parasitics and Pelgrom mismatch. The same supplied parasitics are used
through the repair loop. A GDS re-extraction loop is planned for release 7.0. A separate noise check measures
standard-threshold (SVT) white thermal noise at operating bias. It doubles `ntnoi` as a causal control and checks
that the thermal noise power spectral density doubles.

**Hierarchical physical SRAM.** The `64×32` macro holds 2,048 bits (256 B) and uses a `2 × 4` arrangement of
physical `32×8` tiles. The layout is placement only, with no top-level bank-select logic, output multiplexer,
or signal and supply wiring. The read and write checks simulate the netlist. Layout-versus-schematic is pending.
Keep this macro out of place-and-route and tape-out flows. The `256×32` macro is planned for release 8.0.
The single-bank `v45_sram_kib` runs provide RC-sensitivity baseline data only.

**Predictive timing variation and SAR write.** High-threshold (HVT) Liberty Variation Format (LVF) tables are absent
from the shipped libraries. The checks cover only arc 0 of `BUF_X8_HVT` and `INV_X1_HVT` at three slew/load points.
They apply only at the typical (TT) corner at 1.00 V and 27 °C. Eligible rows use one HVT-native formula verified
by the B1–B3 checks for provenance, device variation and timing readback. Other corners remain quarantined.
`generators/mixed/sar_write_closed_loop.py` enforces a machine-checked list of ideal and behavioral elements.
The `ideal_element_count` tracks progress toward zero in release 8.0.

**Thick-oxide layouts saved as OASIS.** The release 6.0 DRC deck also accepts OASIS, including gzip files with several members.
It checks only the drawing forms that survive conversion, such as magnified placements. It cannot see GDS-only flags such
as absolute scale or angle. Save as GDS when you need that check. A truncated or damaged archive is an unverifiable stream.

`sar_cdac` and all five layout fault variants pass `tools/zpdk45_drc.py` with zero violations.
