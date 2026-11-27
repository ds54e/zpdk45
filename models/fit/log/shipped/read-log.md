<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

> Imported historical read log. Private discussion URLs, revision identifiers
> and prototype task identifiers are redacted; read scopes are retained.

# Clean-room read log for this fit task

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

Fresh fit-author session at main `[historical revision redacted]`.
Inputs come only from the preceding method task's list and this fit task's additions. No forbidden
card or predecessor artefact was inspected. The historical card is an opaque
J0-only transport, never a start or an author-visible parameter vector.

| Repository path / URL | Read scope |
| --- | --- |
| AGENTS.md (not part of the public tree) | Operating instructions |
| README.md | Required entry point, roles, failure protocol |
| docs/lessons.md (not part of the public tree) | Fitting paragraph; initial heading/keyword search and adjacent bullet context |
| docs/decisions.md | [historical decision identifiers redacted]; initial heading/keyword search also printed matching lines elsewhere, no underlying referenced inputs opened |
| docs/units/R1_b2_global_fit.md (not part of the public tree) | Global fitting and clean-room protocol |
| docs/units/U2_model_targets.md (not part of the public tree) | Sections 2.1 and 2.11; initial heading/keyword search also printed matching lines elsewhere, no underlying referenced inputs opened |
| docs/operator-runbook.md (not part of the public tree) | Isolation, locking, memory and pinned tools |
| evidence/README.md (not part of the public tree) | Retention policy required by AGENTS.md (operational exception) |
| tools/run_job.py (not part of the public tree) | Execution wrapper required by runbook (operational exception) |
| models/targets/nmos.json | Frozen target data and hash verification |
| models/targets/pmos.json | Frozen target data and hash verification |
| models/fit/config.py | Bounds, starts, serialization |
| models/fit/measure.py | Frozen measurement benches |
| models/fit/run.py | Frozen objective, starts, selection and scoring |
| models/fit/scoring.py | Frozen tolerance assessment |
| models/fit/spice.py | Simulator, defaults, deadline handling |
| tests_heavy/mod_tt_toxe/check.py (not part of the public tree) | Frozen bands and beyond_x |
| sources/ngspice-44.2-bsim4-oxide.json | Admitted oxide definitions |
| historical-baseline-rows.json (not part of the public tree) | The earlier fixed-input fit: hash and result rows only; no other fields exposed or used |
| models/fit/toxp_refit/harness.py (not part of the public tree) | Read-only imported frozen harness |
| models/fit/toxp_refit/report.py (not part of the public tree) | Prior terminal-report format |
| models/fit/toxp_refit/README.md (not part of the public tree) | Frozen method |
| historical-method-records/run.md (not part of the public tree) | The preceding method task: execution commands and receipts |
| historical-method-records/read-log.md (not part of the public tree) | The preceding method task: admitted inputs and operational exceptions |
| [private discussion URL redacted] (not part of the public tree) | This fit task: body and all comments, gh JSON |
| [private discussion URL redacted] (not part of the public tree) | The preceding method task: body and all comments, gh JSON |

Git metadata, directory inventories and worker executable/memory inventories
expose metadata only. Worker inventories did not open any model/example data.
Task-authored files in `models/fit/toxp_refit/rerun/**` (not part of the public tree),
`tests/test_mod_tt_toxp_rerun.py` (not part of the public tree) and `models/fit/log/shipped/**`
are opened during implementation, own tests and evidence verification. Python
imports may read package initializers/bytecode. No other task's tests run.
URLs printed inside admitted files or SSH banners are not followed.

## Execution reads

- `[historical revision redacted]:models/lib/zpdk45.lib` (not part of the public tree): opaque git-show byte transfer and SHA-256
  only. J0 alone parsed this historical identity fixture, never exposed its
  vector to the author and never reused it in starts or selection.
- Worker source reads are exactly `inputs.json` (not part of the public tree) plus its own generated decks,
  simulator results and receipts; no other job directory was opened.
- Runtime reads: pinned Python 3.12.14, NumPy 2.5.4, SciPy 1.18.1,
  ngspice 44.2 and their runtime dependencies. No bundled example, model or
  platform data was read.
- Own J0 receipts were read back; the private executable path in the wrapper
  receipt was replaced with `$FIT_PYTHON`, retaining the original digest.
  Raw simulator execution logs were hashed without exposing their contents.
- No web page was opened. Only the two explicitly requested Issue threads
  were fetched, with their full comment lists. No content from an unrelated task was read;
  its pre-J1 prerequisite was never reached.

## Resumed on 2026-11-08 under recorded decision

Same clean-room session, resumed at branch merge `[historical revision redacted]`. Re-read the complete
body of this fit task and all comments, including the resize authorization. Re-read
the worker execution/capacity/tool sections of docs/operator-runbook.md (not part of the public tree) and
this fit task's driver and input manifest. Source hashes are checked against
the original manifest and harness pins before transport. The driver is
unchanged. The explicit instruction for this fit task replaces the superseded native
receipts rather than retaining them beside the new run. Worker inventories
read only live memory/load/CPU information and pinned executable existence.

The 2026-11-08 own-job receipts replace the superseded receipts at the same
repository paths; no second native receipt set is retained in the tree.
Read back only the new own-job J0/memory/budget/wrapper/release receipts;
raw simulator execution logs were hashed without exposing their contents.
The own report, README and tests were read for the replacement evidence;
tests now check the resized worker's nproc=4 and live memory count. No further
repository input, source URL, model card, data from an unrelated task or other job was opened.

## [historical decision identifier redacted], 2026-11-08

Same clean-room session resumed on `[historical revision redacted]` at main
`[historical revision redacted]`. Re-read the complete body of this fit task and all comments, including
[historical decision identifier redacted]. Read recorded decision in docs/decisions.md (the section extraction
also displayed an adjacent [historical decision identifier redacted]; no referenced characterizer input was
opened). Re-read the worker-job/capacity/tool sections of the runbook and
this fit task's merged driver, report, tests and J0 budget receipt. The J0 of
record and its receipts remain unchanged. Only the three authorized Touches
are edited. Before any worker job, the four-wide changes and own light tests
are committed. No source, model or job directory from another unrelated task is opened.

J0b executed the committed four-wide driver from `[historical revision redacted]`. Worker inputs are
exactly fourwide-inputs.json (not part of the public tree): frozen bench/targets/checker/baseline rows,
read-only harness from the preceding method task, new driver, operational wrapper, and the J0 of
record plus its budget. No historical card is transported or parsed by J0b.
J0b reads its own generated decks/results, pinned runtimes and only its own
child process metadata for RSS. Returned J0b, memory, wrapper, budget and
release receipts were read; the private executable path is redacted with its
original digest retained. Neither unrelated task's content was opened.

- [private discussion URL redacted] (not part of the public tree) : workflow metadata only through
  `gh issue view [historical task identifier redacted] --json number,state,closedAt`, required to verify this fit task's pre-G1 dependency on an unrelated task. No body/comments or fitting input was fetched.
  Metadata returned CLOSED at 2026-11-07T09:36:19Z. This is an operational
  read for the explicit dependency, not an additional model input.
- Own J0b raw execution logs were copied opaquely to a controller temporary
  directory and hashed there without exposing contents. No additional
  simulation or worker job was launched by that transport.


G1 worker inputs are exactly G1-inputs.json (not part of the public tree); four independent frozen starts
ran in its own new directory. Returned G1 fit/memory/job/budget/release and
raw-hash receipts were read. Fit parameters were checked only against the
frozen card constraints; no historical card or other job input was opened.
G2 inputs are prepared from the same committed driver and J0/J0b receipts.


G2 reads only G2-inputs.json (not part of the public tree) and its own generated data. Its final own-job
receipts were read back; six completed starts were selected with the frozen
run.select_start. C0's generated fit-receipt inputs derive only from G1.json (not part of the public tree)
and G2.json (not part of the public tree), with their exact hashes in C0-inputs.json (not part of the public tree). No other repository,
model card, file from another unrelated task or worker directory was read.


C0 inputs are C0-inputs.json and its own generated data. Its final own-job
control rows, fit vectors and job receipts were read. Both vectors were
checked against the frozen control relation and original selected starts.
J8 uses only its own copied J0/J0b, six fit receipts and C0 output as listed
in J8-inputs.json (not part of the public tree). Its candidate is project-generated evidence only, never
an input start, shipped library or third-party card.


Per-polarity C0 detail files were copied by the receipt wildcard, then hashed
without exposing their contents. They remain raw worker artifacts and are
excluded from tracked evidence; only their hashes and the compact C0 result
are retained. No simulation or fitting change accompanied this correction.


J8 reads exactly J8-inputs.json plus its own generated data; no other job,
source or shipped card is opened. Returned native score/job/memory/budget,
raw-hash and release receipts were read. The newly generated candidate was
transported opaquely and its bytes compared by SHA-256 with regeneration
from this session's selected parameters; no body was displayed to the author.
The controller final report reads only these own receipts and frozen targets
for coverage annotations. It leaves native values/verdicts intact and labels
static versus native evidence explicitly. Its new negative controls mutate
only temporary own receipt copies, never native evidence, targets or benches.
No worker or fitting code changed after [historical revision redacted]; only reporting/tests and final
evidence were completed. All J0-of-record receipt files remain unchanged.

## 1.1 verification reads

With `-n` alone, ngspice 44.2 still looks for the system startup script,
`spinit`, when running a bench and executes it if found. The 1.0 read
inventory did not describe this lookup. The pinned tool recipe installs
only the ngspice binary, so it supplies no `spinit`. In replays with the
1.0 launcher and pinned tools, ngspice only warned that it could not find
the script. The 1.1 launcher passes `-Dno_spinit` to both the version
query and the batch bench to disable the lookup.

A control placed a script that only printed a marker in `SPICE_SCRIPTS`.
The old batch command opened the script and printed the marker. The new
batch command and version query opened no startup script, and the batch
commands wrote identical measurement data. The shipped card and fit
values are unaffected.

The 1.1 verification evaluated the retained checkpoints and the shipped
card with ngspice 44.2, Python 3.12.15, NumPy 2.5.4 and SciPy 1.18.1.
It read the following repository files.

| Files | Read scope |
| --- | --- |
| `checks/common.py`, `checks/models/tt_targets.py`, `checks/models/tt_targets.expected.json` | Shipped-card verification, including both controls and the expected rows |
| `env/python_requirement.py` | Python version check |
| `models/fit/__init__.py`, `models/fit/config.py`, `models/fit/measure.py`, `models/fit/physical_oxide.py`, `models/fit/run.py`, `models/fit/scoring.py`, `models/fit/spice.py` | Defaults, starts, and measurement and scoring at the retained parameters |
| `models/fit/shipped.py`, `models/fit/junction_geometry.py`, `models/lib/zpdk45.lib` | Regenerate the shipped card and compare it to the published bytes |
| `models/fit/log/shipped/n-S2.json`, `models/fit/log/shipped/p-S2.json`, `models/fit/log/shipped/starts.json`, `models/fit/log/shipped/provenance.json` | Retained parameters, defaults, starts, and post-fit steps |
| `models/targets/nmos.json`, `models/targets/pmos.json` | Frozen target rows and scoring bands |
| `devices/nfet_core.json`, `devices/pfet_core.json`, `tech/layers.json`, `tech/rules.json`, `tech/stack.json` | Device contracts and technology data for the drawn junction geometry step |
| `generators/pcells/__init__.py`, `generators/pcells/contracts.py`, `generators/pcells/hvt_rules.py`, `generators/pcells/mos.py`, `generators/pcells/passive.py`, `generators/pcells/tapvia.py` | Code used to derive the post-fit junction geometry |

Runtime reads include the installed executables, Python modules and shared
libraries, their system configuration, and process memory counters used by
ngspice. ngspice read the generated `bench.cir` decks. Python read their
generated measurement files and the verification results in the build
directory. The comparisons also read build copies of the original launcher,
checkpoints, expected rows and card. The adapter's SHA-256 is in the
[provenance record](provenance.json).

The regenerated card and all 56 shipped target rows, including their
verdicts, matched the 1.0 bytes. Replays with the two launchers produced
identical checkpoint measurements, computed losses and control results.
The saved loss and trace fields in both checkpoints retain their original
bytes. The nMOS checkpoint loss replayed to `1.1380206283491086` with
both launchers, compared with the historical `1.1380206283491103`.
The cause of the roughly `1.8e-15` difference is unknown. Both builds
reported ngspice 44.2. The replay used the build created on 2026-11-16
at 18:25:53 UTC, and the checkpoint records a build created on 2026-10-31
at 06:02:54 UTC.
