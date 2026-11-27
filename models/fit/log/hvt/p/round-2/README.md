<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Round 2 pMOS fit

All three starts reached their 400-call cap. The verification record
remeasures the lowest-loss objective point for diagnosis under rule 5.
The historical manifests retain the paths used for the run. The shared
nominal scorer from those inputs is preserved at `as-run/nominal.py`
for the digest checks of rounds 1 and 2. Both archived replays use the
current scorer's unchanged zero-margin behavior.

Run the archived replays with the pinned Python in
`tests.test_hvt_fit_p_round_1` and `tests.test_hvt_fit_p_round_2`.
The fast suite discovers both. For native round 2 remeasurement,
restore these files to their original manifest paths in a scratch copy,
including the archived scorer, then use `run.sh --polarity p verify`.
