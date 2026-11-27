<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Nominal HVT pMOS fit

`starts.json` records the fresh BSIM4 defaults used in the three starts,
their recipes and bounds, and the fixed solver settings. The electrical
objective uses a 5% inward margin for one-sided and edge-centred aims.
`results.json` records convergence, budgets and endpoint losses.

`verification.json` records the selected endpoint's measurements, their
repeat and the threshold fault control. Eligibility requires convergence
within the budget. The frozen electrical criteria use zero margin in the
verifier and in `rows.tsv`. All 20 applicable nominal physical checks
contribute to both the objective and qualification, with gm/Is on the
zero-drain line excluded by W-141.

From the repository root with the pinned `TOOLS_PREFIX`, run
`models/fit/log/hvt/p/run.sh --polarity p fit` through a project slot
to run three fresh starts under `build/model-fit/hvt/p/`. Replace
`fit` with `verify` to remeasure the recorded selection using the
checked fields of the saved starts and results. The fast suite discovers the round 3
replay and both archived replay modules.

**2026-11-23.** The input inventory now pins the PCell sources
`generators/pcells/mos.py` and `generators/pcells/tapvia.py` from the
addition of the high-threshold devices and their layout rules. We called
the recorded verification routines directly with these PCells and the
recorded S0 parameters. The re-measurement used ngspice 44.2 (SHA-256
`7520ded0c32efd0e4c75cc840cd121f124e48e15db0d627a6c4567cf8d8294d3`)
and Python 3.12.15 (SHA-256
`ca1a7b1d1ff188ab0f198e519a250aee3da4d9a14cd1f52ffedbb617c9c5d74b`).
The simulator binary, interpreter and system libraries had different hashes
from those recorded for the original fit, which used Python 3.12.16. The
temporary-file shim also differed from the nMOS replay's pinned shim.
The original pMOS replay used a private `/tmp` mount. Across these builds,
both verification passes reproduced all 23 absolute rows and all recorded
fields of the 20 physical checks bit for bit. The threshold control also
matched exactly. Strict replay in the re-measurement prefix requires
refreshed runtime pins or restoration of the original runtime.

**2026-11-23.** The launcher disables bytecode reads from interpreter
startup and verifies the guard's source before running it. The guard
creates the private run directory using `os` and applies the file allowlist
before loading the command-line parser, fit code or numerical modules.

**2026-11-23.** The inventory now pins the current `tech/rules.json`, which
records both density rules as warnings and updates their provenance. We
called the recorded verification routine directly with the saved S0
parameters and the current tree. Both passes reproduced all 23 absolute
rows and all recorded fields of the 20 physical checks bit for bit. The
threshold control matched exactly, and the verification JSON and TSV
matched byte for byte. The re-measurement used ngspice 44.2 (SHA-256
`8d76da808e470f25bd2f419f59c387da03c82a55469809524c2d5eb380b66dbd`)
and Python 3.12.16 (SHA-256
`bf4b495e38e626bb77679a459fe370055bb1f93ff2417024db962066c22b2500`).
Both binaries and the inventoried tool-prefix and system files matched
the original fit's hashes. The direct verification used a locally built
temporary-file shim to redirect ngspice temporary files to the run
directory. Strict replay uses its own private `/tmp` mount.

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
Verification receives only the checked fields of the saved starts and
results, including the values needed to select the endpoint.

We called the recorded verification routines directly with the selected
S0 card, ngspice 44.2 (SHA-256
`7520ded0c32efd0e4c75cc840cd121f124e48e15db0d627a6c4567cf8d8294d3`),
Python 3.12.15 (SHA-256
`ca1a7b1d1ff188ab0f198e519a250aee3da4d9a14cd1f52ffedbb617c9c5d74b`)
and a locally compiled temporary-file adapter. Both passes reproduced all
23 frozen rows and every published field of the 20 physical checks exactly.
The threshold control also matched. The verification JSON and TSV matched byte for byte.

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
