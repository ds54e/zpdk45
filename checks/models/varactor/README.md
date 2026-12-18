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

## Distributed gate response

The intrinsic C(V) check treats the entire `var_nmos` gate as one node. The
drawn multi-finger PCell contacts the first finger and connects adjacent
fingers with 215 nm × 75 nm poly bridges. At the 7.8 Ω/square poly sheet
resistance declared in [stack.json](../../../tech/stack.json), each bridge
contributes 22.36 Ω.

The diagnostic connects one intrinsic varactor slice per finger, with a
resistor between each pair of adjacent gate nodes and a common well node.
It drives the first finger and calculates the effective capacitance from
the imaginary gate current, `-imag(i(Vg)) / (2*pi*f)`, for a 1 V AC drive.
At TT, 27 °C and 1 MHz with the gate and well both biased at 0.2 V, the
largest validated device (64 fingers, each with W = L = 20 µm) gives
391.3 pF lumped and 181.7 pF through the bridges, or 46.4% of the lumped
value. A single finger has no inter-finger bridge and gives the same
capacitance in both circuits.

These are simulated values for the stated geometry, frequency, bias and
sheet resistance. The ladder models only inter-finger poly resistance.
Use the lumped C(V) result for the intrinsic model and the ladder result
to see how the drawn gate connection can affect terminal capacitance.
The output JSON reports the comparison under
`measurements.distributed_gate_bridge` as a diagnostic observation.
