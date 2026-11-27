<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Round 2 optimizer inputs

The manifest here was enforced during the 1,200 optimization calls.
Its original logical paths for `fit.py` and `guard.py` point to the
adjacent archived copies. The launcher and every other intended input
are included in the manifest at their original paths.

The optimizer finished writing its three capped results. Its verifier
then raised on the empty set of eligible endpoints. The corrected
launcher supports a `verify` mode which admits the plan and results
recorded by the optimizer, pinned by `../verify-inputs.json`.
Verification remeasures the diagnostic point, repeats it and runs
the threshold fault control with no additional optimization calls.
