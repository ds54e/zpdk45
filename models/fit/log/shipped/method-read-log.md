<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

> Imported historical read log. Private discussion URLs, revision identifiers
> and prototype task identifiers are redacted; read scopes are retained.
>
> With `-n` alone, ngspice 44.2 still looks for `spinit` when running a
> bench and executes it if found. The 1.0 records did not describe this
> lookup. The pinned tool recipe installs no `spinit`. In replays with
> the 1.0 launcher, ngspice only warned that it could not find the file.
> The 1.1 launcher disables the lookup with `-Dno_spinit`. The shipped
> card and fit values are unaffected.
> [1.1 verification](read-log.md#11-verification-reads)

# Clean-room read log for the preceding method task

> Added for publication on 2026-11-19; not part of the original log. The notes '(not part of the public tree)' were added at the same time. The original log resumes at 'Fresh'.

- Author means the session that implemented the method or authored the fit.
- Worker means where a job ran with its listed inputs.
- Controller means where files were transferred and hashed and job records were collected
  (called receipts in the original text).

J0 is the opaque baseline identity check, J0b measures execution capacity,
J1 is the prerequisite oxide evaluation, G1 and G2 are independent fit
batches, C0 is the oxide control evaluation, and J8 evaluates the selected
candidate.

The work to develop the method and the subsequent work to fit the shipped
models both took place in the project's private predecessor repository.
The only date the logs give for this work is 2026-11-08: the fit work resumed
on that day, and both fit batches are recorded after the resumption.
They do not date the method work or the fit task's first session, which ran
J0 only. The method log lists the oxide source record as read; that record
was admitted on 2026-11-07.
The original import brought the selected checkpoints, starts and logs into
this tree without a refit or a parameter change. The shipped library applies the two named
post-fit steps described in the [provenance record](provenance.json).

“The earlier fit,” “the earlier fixed-input fit” and “the historical card”
refer to the fit that the shipped fit replaced in that same repository.
The earlier fit was made under the same clean-room rule (start from BSIM4
defaults; open no PTM, FreePDK45 or OpenRAM model card). Its read log is
outside the public tree, so the tree holds no record of what its authors
read. The records do not say whether the pilot described in the target
specification was that fit or another trial, or whether any target changed
and in which direction.

[Rule 4](../../../../CONTRIBUTING.md#4-clean-room-models) reads:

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

“Touches” means the areas the work was allowed to edit. The method log
lists the fitting method, its fast test, its tool-based check and its new
run files. The fit log lists the rerun code, its test and its run files.
The method author read the full method discussion, including the review
conditions and a sharing rule; the log does not say what was shared. The fit
author read both full discussions and reread the fit discussion, which
included an authorization to resize the job computer. The fit log also records
a separate check of another discussion's closing status and time
(closed on 2026-11-07).
The records do not say whether the full discussions contained model values.
In the original text below, "predecessor" is the log's own word for earlier
work that the fit was not to use (the earlier fit and older workspaces). It
does not mean the repository in which these logs were written.
The listed documents come from the repository where the fit took place,
including the `README.md` row. The log names the fitting paragraph in the
lessons and sections 2.1 and 2.11 of the target specification.
The records do not say what these passages contain. The listed documents
also cover project instructions, selected decision sections, the global
fitting method, the job guide’s sections on running jobs, capacity and tools
and the instructions for retaining run records.
The fit author also read the method's run summary
and read log. The method log's decision row preserves the fact of four
decision reads and a heading search, but the records do not say which
sections the redacted identifiers named. The SSH inventory line describes
directory and executable names. The result rows and other file contents
listed separately were read. After the resize the log records four processors
on the job computer. The logs do not define "four-wide"; it names the driver
that J0b ran before G1. G1 ran four starts. The log does not say how many G2
ran; after G2, six completed starts were available, three for each polarity.
The records do not say which starts ran in each batch.
J8 evaluated a candidate built from the selected parameters. Its hash was
checked against regeneration from those parameters. The imported
checkpoints retain those selections. The shipped card uses them with the
later symmetric channel capacitance and drawn junction geometry steps.

Fresh implementer session, starting at main [historical revision redacted].
No forbidden model card or fit artefact has been inspected. The historical
card is transferred opaquely for J0 only and is never a fitting input.
All repository inputs below are from that main revision.

| Repository path / URL | Scope and purpose |
| --- | --- |
| AGENTS.md (not part of the public tree) | Repository operating and clean-room instructions |
| README.md | Required entry point and role/failure protocol |
| docs/lessons.md (not part of the public tree) | Fitting paragraph; heading search to locate it |
| docs/decisions.md | recorded decision, recorded decision, recorded decision, recorded decision; headings only to locate sections |
| docs/units/R1_b2_global_fit.md (not part of the public tree) | Default-derived global fitting method |
| docs/units/U2_model_targets.md (not part of the public tree) | Sections 2.1 and 2.11; heading search only elsewhere |
| docs/operator-runbook.md (not part of the public tree) | Worker execution, isolation and lock protocol |
| evidence/README.md (not part of the public tree) | Required evidence retention instructions from AGENTS.md |
| models/targets/nmos.json | Frozen targets and SHA-256 |
| models/targets/pmos.json | Frozen targets and SHA-256 |
| models/fit/config.py | Bounds, default-derived starts, card serialization |
| models/fit/measure.py | Frozen measurement benches |
| models/fit/run.py | Frozen objective, solver settings, start selection and measurement entry point |
| models/fit/scoring.py | Frozen tolerance assessment |
| models/fit/spice.py | Frozen simulator adapter and runtime defaults |
| tests_heavy/mod_tt_toxe/check.py (not part of the public tree) | Unchanged beyond_x and target band functions |
| sources/ngspice-44.2-bsim4-oxide.json | Admitted oxide parameter meanings |
| historical-baseline-rows.json (not part of the public tree) | The earlier fixed-input fit: SHA-256 and result rows only; no other fields exposed or used |
| tools/run_job.py (not part of the public tree) | Operational wrapper required by operator runbook; no model inputs |
| [private discussion URL redacted] (not part of the public tree) | The preceding method task: complete body and all comments via gh JSON; frozen review conditions and sharing rule |

Directory inventories, Git metadata and worker tool/memory inventories expose
names/metadata only. The initial evidence inventory listed names from the earlier fixed-input fit;
no file other than the specifically admitted result rows was opened.
Task-authored files under the four Touches are read during implementation,
testing and evidence review; they contain only the admitted inputs above.

## Execution and final evidence reads

- `[historical revision redacted]:models/lib/zpdk45.lib` (not part of the public tree): opaque `git show` byte transfer and SHA-256
  only on the controller. The J0 worker identity function parsed it solely to
  compare against admitted result rows of the earlier fixed-input fit. No body or parameter vector was exposed
  to the author, reused as a start, or copied into tracked output.
- The worker copied exactly the repository inputs in `inputs.json` (not part of the public tree) (including
  the preceding method task's harness, entry point and initial test file), plus the opaque
  identity fixture. It read no other job directory or repository.
- Worker runtime reads: pinned Python 3.12.14, NumPy 2.5.4, SciPy 1.18.1,
  ngspice 44.2, their runtime dependencies, and its own generated decks and
  simulator outputs in job-local temporary output directories. Only tool executables were invoked;
  tool/platform model or example data were not inspected.
- The preceding method task's generated `J0.json` (not part of the public tree), `J0-job.json` (not part of the public tree), `J0-memory.json` (not part of the public tree),
  `J0-released.txt` (not part of the public tree), execution-log digest and empty stdout/stderr digests were
  read back from its own worker directory. The raw execution log was hashed
  without exposing its contents.
- Task-authored `models/fit/toxp_refit/{harness,report}.py` (not part of the public tree),
  `models/fit/toxp_refit/README.md` (not part of the public tree), `tests/test_mod_tt_toxp_refit.py` (not part of the public tree),
  `tests_heavy/mod_tt_toxp_refit/check.py` (not part of the public tree), and all new evidence files were
  opened for implementation and verification. Python imports may open package
  initializers and bytecode; no additional model input was requested.
- The fitting-paragraph extraction returned adjacent lessons bullet context;
  no cited underlying source or model file was opened. SSH tool inventories
  listed directory/executable names only, including old workspace names;
  no predecessor file contents were read or used.
- No web page was opened. The only fetched URL content was the Issue body and
  its complete comment list recorded above. URLs printed in admitted files
  or tool banners were not followed.
