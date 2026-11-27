<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Nominal HVT nMOS refit

The sole electrical fit inputs are the frozen HVT nMOS targets. The frozen
criteria determine the absolute row verdicts. The fresh simulator defaults
and the frozen procedure below determine the starting vectors.

`inputs.toml` lists file SHA-256 values fixed before the run. Names are
relative to the repository, tool prefix, system root or temporary-file
adapter directory. The installed NumPy and SciPy inputs match the previously
archive-verified hashes. The wheel table identifies the archives in the tool
lock. This workspace does not expose the download cache. The pinned ngspice
binary, Python runtime and temporary-file adapter are identified by their
current digests. The simulator version is checked before the default query.
No URLs were opened.

From the repository root, invoke the pinned Python interpreter with `-ISB`
and `models/fit/log/hvt/n/replay.py --polarity n`. Set `TOOLS_PREFIX`
to the pinned tool prefix and `ZPDK45_TMPFILE_SHIM` to the inventoried
temporary-file adapter. The replay launcher runs the interpreter version
guard, verifies the input hashes and installs a Linux Landlock file allowlist
before importing the fit and numerical modules. The as-run bootstrap called
the version guard under confinement. Its exact source and inventory identity
are recorded in `replay-as-run.md` and `reads.toml`. The kernel rule
applies to ngspice subprocesses. Only their user-init-free
batch decks and the separate run under `build/model-fit/hvt/n/` are used.
The run uses one numerical worker and logs the fresh default deck, showmod,
input reads, simulator invocations, objectives and checkpoints.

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
residuals at unit weight. Follow the SVT physical residual implementation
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
physical measurements to the optimizer result. The threshold negative
control changes only VTH0 by +120 mV on a scratch card and must newly fail
a frozen threshold row. Qualification requires all absolute and physical
verdicts, repeat agreement and the passing negative control.
