<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Nominal HVT nMOS fit

The input list in `inputs.toml` precedes optimization. Names are relative
to the repository, the installed tools prefix, the system root, or (for
the temporary-file adapter) the directory of the runtime preload.
The two wheel filenames are relative to the download cache. Their SHA-256
values match the tool lock. Before the run, the installed NumPy and SciPy
files on the list were checked byte-for-byte against those archives.
The HVT nMOS target is the sole source of electrical data. The target
checksum list also names the pMOS target, whose contents are outside this
run. No URLs were opened.

Run the pinned Python 3.12 interpreter with `-ISB` and the command
`models/fit/log/hvt/n/replay.py --polarity n` from a clean tree with
`TOOLS_PREFIX` set. The bootstrap and manifest are trusted read-only inputs.
The wrapper verifies file hashes, then installs a Linux Landlock allowlist
before importing NumPy, SciPy or any model, contract or measurement code.
It applies to ngspice subprocesses as well. The output directory is freshly
created under `build/model-fit/hvt/n/`. All decks use built-in BSIM4
and ngspice batch mode with user initialization disabled. The process keeps
one numerical worker. The run saves its successful Python file-read set,
the default deck, raw showmod, evaluation trace and per-start execution logs.

## Frozen search procedure

Use the sum of squares of the 25 residuals returned by the HVT scoring
module. Both static oxide rows are enforced and the four capacitance rows
are measured on each edge. Search from three starts with 400 total
objective calls and 2,700 seconds per start. The counter includes every
difference column, rejected trial and final evaluation. Each start completes
on solver convergence or the first accepted iterate meeting every absolute
row. A budget stop or execution failure disqualifies the entire start.
Choose the lowest finite final loss among completed starts, breaking exact
ties in start order. Re-evaluate all 23 rows twice, check both against
the fit measurement, run the physical benches and then qualify against the
unchanged criteria. A scratch copy with VTH0 increased by 120 mV must
newly fail at least one absolute threshold row.

## Starting values and bounds

Each vector derives from the fresh, unparameterized nMOS showmod. For the
first start, use the projected default for every free parameter except
VTH0 (long linear threshold centre), U0 (long mobility centre in SI) and
RDSW (access-resistance centre). These are starting estimates because
terminal extractions differ from internal BSIM4 parameters. For the two
other starts, independently perturb the same normalized vector uniformly
within ±0.04, clipping coordinates to [0.005, 0.995]. The seeds are 16901
and 16902. Initial TOXE is the projected runtime default. TOXM follows TOXE.
Initial NGATE is the lower limit of the audited finite poly-depletion
search interval. All free coordinates, their linear or logarithmic bounds
and the individual physical reasons are recorded with the starts.

Fix TOXP to the G-01 physical thickness and retain the G-01 permittivity
of 3.9. Enable gate-to-channel and gate-to-body tunnelling for N-P-01.
Use the N-P-02 to N-P-05 centres as symmetric zero-bias capacitance
coefficients after unit conversion. Assign the total overlap to CGSO/CGDO
with zero additional fringe CF. Both edges remain subject to AC verification.
Project default XJ and LPE0 to at most the short drawn gate length to
bound the junction and lateral pocket lengths in this single-bin search.
All other unlisted coefficients remain implicit simulator defaults.
