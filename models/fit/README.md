<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Shipped transistor models

The project-authored nMOS and pMOS BSIM4 vectors were fitted independently
from BSIM4 defaults to the [frozen targets](../targets/README.md).
The [method read log](log/shipped/method-read-log.md) and
[fit read log](log/shipped/read-log.md) list no third-party model card among
the files and resources read.
See the [statement on training data](../../README.md#model-training-data).

The work to develop the method and the subsequent work to fit the shipped
models both took place in the project's private predecessor repository.
The only date the logs give for this work is 2026-11-08: the fit work resumed
on that day, and both fit batches are recorded after the resumption.
They do not date the method work or the fit task's first session, which ran
J0 only. The method log lists the oxide source record as read; that record
was admitted on 2026-11-07.
The original import brought the selected checkpoints, starts and logs into
this tree without a refit or a parameter change. The shipped library applies
the two named post-fit steps in the [provenance record](log/shipped/provenance.json).

“The earlier fit,” “the earlier fixed-input fit” and “the historical card”
refer to the fit that the shipped fit replaced in that same repository.
The earlier fit was made under the same clean-room rule (start from BSIM4
defaults; open no PTM, FreePDK45 or OpenRAM model card). Its read log is
outside the public tree, so the tree holds no record of what its authors
read. The records do not say whether the pilot described in the target
specification was that fit or another trial, or whether any target changed
and in which direction.

[Rule 4](../../CONTRIBUTING.md#4-clean-room-models) reads:

> In any change, never open, copy or compare against third-party compact-model
> cards from PTM, FreePDK45, OpenRAM or any other source, or any fit artefact
> from earlier private work, including result rows, unless this tree shipped
> that artefact before the change. What this tree shipped of the fit before
> the change (its records in `models/fit/log/shipped/` and the libraries made
> from them) may be read; the rule's second paragraph still forbids carrying
> values from them into a new fit.

The J0 comparison and the reads described below breached that rule.

The method task ran J0 before any fitting to check whether the new fitting
machinery reproduced the earlier fixed-input result. The fit task ran the
same check before fitting and repeated it on 2026-11-08, replacing its
earlier job records. The controller transferred the library as opaque bytes
and identified it by its SHA-256 hash. Only the J0 worker parsed it, to
compare result rows. The author saw neither the library body nor its
parameter vector. The library supplied no start vector, fitting input or
basis for selecting the shipped fit.

The authors read the earlier fit's result rows and hash in
`historical-baseline-rows.json` (not part of the public tree) and read back
their own J0 job records. A directory inventory in the method task also listed
file names from the earlier fit, and the fit author read the method task's
run record and read log. The fit log lists the earlier rows and the J0 of
record with its budget as inputs to J0b, which measured execution capacity.
It also lists the J0 and J0b job records as inputs to G2 and J8.
The logs record no other use of those rows or job records.

`physical_oxide.py` contains the shipped fitting method. It uses the shared
measurement, scoring and start-vector helpers in this directory. Physical
oxide thickness TOXP is fixed at 1.5 nm and EPSROX at 3.9. Electrical thickness
TOXE is fitted over 1.5–2.25 nm, with TOXM following TOXE and DTOX implicit.
G-01 and G-03 use physical thickness, following the admitted oxide definitions.
Bounds and flavour departures are project values unless tied to a target.

Three independent default-derived starts were evaluated per polarity, with
400 objective evaluations per start, including finite-difference probes.
Minimum completed loss selected S2 for both polarities. `log/shipped/` retains
those two checkpoints, their default-derived starts, tool versions, read logs
and import identities. Other attempts' fit checkpoints are not retained.
No fitting or parameter change was performed during the original import.
The provenance record also retains the final losses of all six completed
fits so the minimum-loss selection can be inspected.

The read inventories retain historical job labels to describe the original read
scopes: J0 is the opaque baseline identity check, J0b measures execution capacity,
J1 is the prerequisite oxide evaluation, G1 and G2 are independent fit batches,
C0 is the oxide control evaluation, and J8 evaluates the selected candidate.
Historical repository paths in these inventories identify what was read; they
are not reproduction commands or additional fitting inputs.
The predecessor’s clean-room instructions correspond to rule 4 in
[CONTRIBUTING.md](../../CONTRIBUTING.md).
The frozen target files and pinned checkpoints retain historical names such
as U2 (the target specification), R1 (the global fitting method), S0–S2
(independent starts) and stage labels (measurement and solver phases).
These names identify the original inputs and execution, not current tasks.

The selected checkpoint files and starts remain byte-for-byte unchanged; their
content pins in `log/shipped/provenance.json` still apply. The provenance
record has been extended with the six final losses. The Markdown read
inventories and corner calibration record were redacted further to remove
historical revision and decision identifiers. Those files have no file-content
pins; their measurement values and content digests are unchanged.
The shipped card now applies the named `symmetric_channel_capacitances` step
after checkpoint selection: `cgso`, `cjs`, `cjsws` and `cjswgs` take the
corresponding drain-side values. The provenance record lists each old value,
new value and reason. The second step, `drawn_junction_geometry`, adds
`dmcg` and `dmci` to the card. Neither step refits the model.
Regenerate the card and its provenance with `python3 -m models.fit.shipped`,
then run the corner, mismatch and passive generators. The calibration and
sensitivity records retain their DC measurements and original waveform
digests; their card identities track this capacitance-only revision.
The import also added `widths_nm` to the native sensitivity record to state
the measured widths explicitly; its recorded measurements are unchanged.

To evaluate the shipped card with the installed ngspice 44.2 environment and
NumPy/SciPy available to Python, run from the repository root:

```sh
python3 checks/models/tt_targets.py
python3 checks/models/tt_targets.py --negative-control
python3 checks/models/tt_targets.py --asymmetry-control
```

Set `TOOLS_PREFIX` to the installed tool prefix first. The normal check must
exit zero, reproduce the same 52 passing and four failing target rows, and
match every recorded value within 1e-6 relative. The negative control shifts
both VTH0 parameters by +50 mV in a build copy. It succeeds (exit 0) only when
comparison fails with a differing threshold measurement. Normal mode exits 0
for a match or 1 for comparison differences. Either mode exits 2 when it cannot
run; the negative control also exits 2 if the mutation is not detected in a
threshold measurement. Results and simulator logs go under `build/models/`.
P-02 through P-05 retain separate drain and source measurements, and both
must meet the frozen target row. The source measurement exchanges transistor
terminals and diffusion geometry in the same circuit position. The asymmetry
control restores only the previous source capacitances; it must produce a
per-edge target failure, not merely a changed recorded value.

The four misses are stated in [the model limits](../../docs/limits.md).
These are predictive models with no silicon validation.

Select one transistor subcircuit section and one passive section per run
when both are needed. Duplicate transistor subcircuits retain the first
definition; pinned ngspice exits zero and prints
`Warning: redefinition of .subckt …, ignored`. Look for that line.
The base library may supply direct instances alongside typical or global
corner subcircuits. Direct instances, including digital cells, always stay
at typical conditions without a warning about mixing corners.
Typical, global-corner and mismatch subcircuits work beside top-level
MOS, diode, switch and resistor models, before or after the instance, and
beside the base library in either loading order. Instantiated user
subcircuits with models beside the devices that use them and passive
devices also work. A user's nested MOS subcircuit whose model is defined
only in an enclosing subcircuit fails with `could not find a valid modelname`
when a mismatch section is loaded. The base library or any top-level model
already causes the same error. Keep that model beside its MOS device.
See [model limits](../../docs/limits.md).
Direct instances of `nfet_core` and `pfet_core` can accept width or length up
to about 1 nm below the minimum or above the maximum. They do not check the
geometry grid, whole counts or maximum finger and multiplier counts.
Use `nfet_core_x` and `pfet_core_x` in the corner and Monte Carlo libraries
for the checked interface, including typical `tt` in `zpdk45_mc.lib`.
See [model limits](../../docs/limits.md) for count-expression rounding and
model-copy load costs.

Run `python3 checks/models/libraries.py` with the same tool environment to
exercise every shipped section and its range refusals. It writes
`build/models/libraries.json`, returns 0 on success, 1 on a check failure,
and 2 when it cannot run. Simulator decks and logs stay under `build/models/`.

The second named post-fit step, `drawn_junction_geometry`, derives contact
centre distances from the existing transistor PCell. The card uses these for
unchecked direct instances. The checked subcircuits additionally receive
explicit source/drain areas and full perimeters, generated from the same
geometry, including contact lobes and shared diffusion. No symbol parameter
is added. Regenerate the card and its post-fit record with
`python3 -m models.fit.shipped`, then the corner and mismatch libraries with
the commands in their READMEs.

`checks/models/junction/check.py` integrates the actual drawn polygons and
compares both terminal capacitances for both polarities, nine widths and six
finger counts. Its committed facts describe the narrow-width shortfall of
unchecked direct instances, not a relaxation for the checked subcircuits.
The historical corner calibration and mismatch sensitivity records retain
their original card identities; generation verifies the exact predecessor
obtained by removing only the generated geometry step. The junction check
compares DC sweeps before and after this step, with junction-current removal
to isolate the cause of any difference.

The checked subcircuits accept optional `as`, `ad`, `ps` and `pd` in every
section. Areas are in square metres; perimeters are in metres and include
the gate edge. These are totals for the whole instance across all fingers;
`m` applies on top (each independent mismatch copy receives the same totals).
All four negative means compute the existing stand-alone transistor layout
geometry; each defaults to -1 (a project sentinel). All four zero or positive
means use the supplied values, including zero. Any mixed negative/nonnegative
combination is refused as `zpdk45_refuse_junction_geometry_partial` through
the existing missing-model guard mechanism. Give all four or none when the
diffusions differ from the stand-alone layout, for example inside a standard
cell. The kit does not check supplied values against any layout. Width,
length, grid and count guards still apply. Schematic symbols retain the
computed defaults.

A subcircuit of your own that passes these terms on must not exchange them
under the same names (`as={ad} ad={as}`): the simulator substitutes them one
after another, so both end up with one value and no message is printed. Use
other parameter names in the calling subcircuit when source and drain are
exchanged.
