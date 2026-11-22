<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# MOS varactor check

Run with the pinned tools and Python from the repository root:

```sh
python checks/models/varactor/check.py --out build/varactor-result.json
```

The model check and native LVS fixtures import the same geometry samples
from `samples.py`: declared corners, grid midpoints and twelve seeded points.
The sample generator does not import either check implementation.

The regenerated pMOS observation is compared to the stored observation with
1e-8 relative allowance on floating-point values (a project numerical value),
with no absolute allowance. This is based on the simulator's `reltol=1e-9`
and permits small arithmetic and simulator roundoff differences. Record
structure, input hashes, strings and `points` must agree exactly. The choice
of the worst sampled row must also agree. Switching rows changes the gate
bias by a full sweep step, outside the relative allowance. If roundoff
changes the count near the inversion threshold or switches the worst row,
the check reports the observation as stale. A control changes the
typical-corner observed capacitance by 1% and must fail with
`stale pMOS observation`. This allowance does not change the C(V) or
charge-return acceptance bounds, the models, or the physical observation.
