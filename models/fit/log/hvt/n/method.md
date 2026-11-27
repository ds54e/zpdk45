<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Nominal HVT nMOS refit

The sole electrical fit inputs are the frozen HVT nMOS targets. The frozen
criteria determine the absolute row verdicts. The fresh simulator defaults
and the frozen procedure below determine the starting vectors.

The initial fit and the first refit are under `round-1/` and `round-2/`.
Their original manifests identify the file paths used in those runs.
The replay tests resolve those paths into the archives and verify the
original shared scorer from the source block in `round-2/nominal-as-run.md`.
To rerun a historical native fit, restore the archived launcher, solver,
inventory and scorer to their original paths in a scratch checkout.

`inputs.toml` identifies the repository, tool-prefix, system and
temporary-file adapter inputs. Repository data entries hash the selected
fields described below. Code entries hash the file bytes. The installed NumPy and SciPy inputs match the previously
archive-verified hashes. The wheel table identifies the archives in the tool
lock. The ngspice binary, Python runtime and temporary-file adapter are
identified by the digests recorded for that fit. The replay checks the
simulator version before the default query.

**2026-11-23.** The original fit ran without access to the download cache
and opened no URLs.

From the repository root, invoke the pinned Python interpreter with
`-ISB -X pycache_prefix=/dev/null` and
`models/fit/log/hvt/n/replay.py --polarity n`. Set `TOOLS_PREFIX`
to the pinned tool prefix and `ZPDK45_TMPFILE_SHIM` to the inventoried
temporary-file adapter. The cache prefix prevents reads of cached bytecode
from interpreter startup onward. The launcher verifies its own hash and the code and runtime byte pins,
then installs the Linux Landlock file allowlist before importing the
command-line parser, fit code and numerical modules. Under confinement it
checks the data inputs and the two running tool versions before the first deck. The kernel rule applies to ngspice subprocesses.
Only their user-init-free batch decks and the separate run under
`build/model-fit/hvt/n/` are used.
The run uses one numerical worker and logs the fresh default deck, showmod,
input reads, simulator invocations, objectives and checkpoints.

**2026-11-23.** The launcher creates the private run directory using `os`
before installing Landlock. `reads.toml` lists the updated launcher and
inventory digests alongside the original fit's observed file opens.

**2026-11-23.** The input inventory now pins the PCell sources
`generators/pcells/mos.py` and `generators/pcells/tapvia.py` from the
addition of the high-threshold devices and their layout rules. We called
the recorded verification routines directly with these PCells and the
recorded S0 parameters. The re-measurement used ngspice 44.2 (SHA-256
`7520ded0c32efd0e4c75cc840cd121f124e48e15db0d627a6c4567cf8d8294d3`)
and Python 3.12.15 (SHA-256
`ca1a7b1d1ff188ab0f198e519a250aee3da4d9a14cd1f52ffedbb617c9c5d74b`).
The simulator binary, interpreter, temporary-file shim and system libraries
had different hashes from those recorded for the original fit, which used
Python 3.12.16. Across these builds, both verification passes reproduced
all 23 absolute rows and all recorded fields of the 20 physical checks
bit for bit. The threshold control also matched exactly. Strict replay in
the re-measurement prefix requires refreshed runtime pins or restoration of
the original runtime.

**2026-11-23.** The inventory now pins the current `tech/rules.json`, which
records both density rules as warnings and updates their provenance. We
called the recorded verification routines directly with the saved S0
parameters and the current tree. Both passes reproduced all 23 absolute
rows and all recorded fields of the 20 physical checks bit for bit. The
threshold control matched exactly. The re-measurement used ngspice 44.2
(SHA-256 `8d76da808e470f25bd2f419f59c387da03c82a55469809524c2d5eb380b66dbd`)
and Python 3.12.16 (SHA-256
`bf4b495e38e626bb77679a459fe370055bb1f93ff2417024db962066c22b2500`).
Both binaries and the inventoried tool-prefix and system files matched
the original fit's hashes. A locally built temporary-file shim redirected
ngspice temporary files to the run directory. Strict replay requires the
original inventoried shim.

**2026-11-23.** The current inventory hashes canonical JSON for the
technology, device and tool-lock fields consumed by the fit and replay.
This lets unrelated layers and rule annotations change independently.
The resolver also reads the inductor's public device name. It opens the
stack's row table without consulting any row value. The frozen electrical
target and the program sources retain their byte hashes. The read record
lists the JSON files opened during the direct re-measurement separately
from the original fit's opens.

The launcher uses the shared simulator adapter's `-n -Dno_spinit` for the
version query and every deck. Replay checks ngspice's exact version and
Python's major/minor version against the tool lock. The two executable
digests identify the original installation. The remaining runtime files
still have byte pins.

We called the recorded verification routines directly with the selected
S0 card, ngspice 44.2 (SHA-256
`7520ded0c32efd0e4c75cc840cd121f124e48e15db0d627a6c4567cf8d8294d3`),
Python 3.12.15 (SHA-256
`ca1a7b1d1ff188ab0f198e519a250aee3da4d9a14cd1f52ffedbb617c9c5d74b`)
and a locally compiled temporary-file adapter. Both passes reproduced all
23 frozen rows and every published field of the 20 physical checks exactly.
The threshold control also matched.

**2026-11-23.** The current inventory pins the merged MOS PCell, contract
resolver and marker-rule reader. The contract resolver uses `threshold_rules`
to read the thin-oxide marker names, rule scopes, dimensions, provenance
and coverage exception from `tech/hvt.json`. Only the layout reader opens
`tech/thkox.json`. The HVT defaults entry point now supplies its own list
of public contracts to the shared file-access guard. The read record lists
the JSON files opened during this verification.

We called the recorded verification routines directly with S0, ngspice
44.2 and Python 3.12.15 (the executable hashes given above for that pair)
and a local temporary-file adapter. Both passes reproduced all 23 frozen
rows and every recorded field of the 20 physical checks exactly. The
threshold perturbation reproduced the recorded failures and measurements.

## Frozen starts and search

Use the fresh showmod default for each free coordinate, projected to its
declared interval. Initialize VTH0 at the N-L-01 centre, U0 at the N-L-07
centre in SI units and RDSW at the N-S-09 centre as first estimates of the
internal parameters from terminal measurements. In S1 and S2, independently
add uniform normalized perturbations within ±0.04 using seeds 16901 and
16902, clipping to [0.005, 0.995]. The fit saves all three start vectors
before its first objective call.

Use the bounds and physical reasons in `models/fit/config.py` for the
shared coordinates, including PDIBLC1, PDIBLC2 and PIGCD. Write all three
explicitly on every card. Retain the round-one TOXE interval in
`models/fit/physical_oxide.py` for the frozen inversion thickness band
and its TOXM = TOXE relation. LNFACTOR has no config bound. Retain its
[0, 0.25] linear interval to allow up to five slope-factor units at 50 nm
with BINUNIT=1. The bound table preserves all reasons.

Fix TOXP to the G-01 thickness and retain its EPSROX = 3.9. Enable
gate-to-channel and gate-to-body tunnelling for N-P-01. Set symmetric
capacitance coefficients from the N-P-02 to N-P-05 centres in SI units.
Use CGSO/CGDO for the total overlap per edge with CF = 0 to avoid double
counting. Verify both edges independently. Cap default XJ and LPE0 at
the short drawn gate length to bound junction and pocket lengths. Other
unlisted coefficients remain implicit simulator defaults.

Use bounded trust-region reflective least squares in normalized coordinates.
Refresh the one-sided Jacobian every fourth accepted point with steps of
0.001. Use a rank-one secant correction between refreshes to keep
derivatives within the budget. Keep the round-one tolerances for direct
comparison on the same normalized scale. The relative cost and step
tolerances are each 0.0005, below the finite-difference step. The scaled
gradient tolerance is 0.001. Acceptance verdicts cannot terminate a start.

Each start has 2,700 seconds and at most 400 objective evaluations, including
numerical derivatives, rejected trials and any final measurement. Only a
solver-converged start can complete. Select the lowest finite final loss
among completed starts, breaking ties by start order. Failed and truncated
starts are ineligible. A completed start can miss criteria.

## Physical criteria and verification

Minimize the sum of squares of the 25 frozen-row residuals and 20 physical
residuals at unit weight. Apply a 5% margin to the electrical objective so
that an optimizer step has room before crossing an acceptance bound. Aim
upper limits at 95% of their bounds, reduce the allowed relative threshold
drop to 95%, and move an edge-centred band's aim inward by 5% of its width.
Keep the original residual scales. Evaluate per-row verdicts against the
frozen criteria at zero margin. Follow the SVT physical residual implementation
in `models/fit/scoring.py`: use zero inside the criterion and normalize
the excess by the applicable limit. Static oxide rows remain verdicts.
Keep GATE-1, both off-terminal checks, the injection velocity check and all
four lengths of monotonicity, gm-over-Is, derivative continuity and
zero-bias source/drain equality. Use the existing physical benches.

W-141 excludes gm-over-Is on Vds = 0. At that bias there is no channel
current and the source-terminal reading reflects gate current. Compute
gm-over-Is on every remaining line from 5 mV through 1 V with the same
current floor, central difference and thermal limit. All other physical
bench coverage stays as in round one. The temperature-coefficient checks
are outside the frozen nominal scope.

Independently measure the selected card twice and compare both absolute and
physical measurements to the optimizer result. Replay the objective score
at the fitted margin and record the verification residuals at zero margin.
The threshold negative
control changes only VTH0 by +120 mV on a scratch card and must newly fail
a frozen threshold row. Qualification requires all absolute and physical
verdicts, repeat agreement and the passing negative control.
