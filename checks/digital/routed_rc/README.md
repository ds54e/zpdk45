<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Extract resistance and capacitance from a saved digital route

Build the default kit (kit 1.4 or later), then complete the digital flow
with the pinned OpenROAD and KLayout tools. Pass the directory containing
`flow.json`, the routed database, and the merged GDS to the extractor.

```sh
python -m generators.digital.rcx.routed --pdk build/pdk \
  --flow-dir build/controller --rc-corner typ --out build/controller-rc/typ
```

The selectors are `low`, `typ`, and `high`. The output directory contains
`routed.spef` and `extraction.json` when all checks succeed. A new extraction
clears an earlier pair in the same directory. Keep other files outside that
directory.

This reader supports the Manhattan routes demonstrated by the standard-cell
counter. It reopens the OpenDB database and checks its DEF and metal and
cut masks against the saved layout. Each connected pin must match the
routed Verilog, the transformed LEF access and the corresponding GDS
conductor. Multiple contacts to a pin may share its electrical node when
the verified pin conductor joins them.

The resistance solver uses the route metal through metal3 and cuts through
via2, including enclosure geometry and pin contacts. It keeps nodes at
the saved wire segment midpoints. Standard-cell resistance and capacitance
stay in Liberty. Capacitance includes the top-level power and ground
metal and their enclosure shapes through metal4. The model treats both
supplies as AC reference and omits other metal inside the cells. Ground
and mutual values receive the same wire corner factor once.

The field solver returns capacitance totals by conductor pair. The reader
assigns same-layer contributions by the length of facing wire intervals
and vertical contributions by projected overlap area. It places each
share at the native wire node nearest the overlap midpoint, preferring
nodes on the contributing layer. This node placement is an approximation.
The receipt lists the original pair totals and resulting ground and
mutual terms. Read the SPEF in OpenSTA with coupling reduction factor 1.0.

The independent check saves the straight extensions, parallel cut arrays,
layer transitions, shield comparisons and two-span coupling coupon as GDS.
The straight-wire bound is 1% for the measured resistance change. The 15%
capacitance bound applies to the delivered isolated metal1 lead. For the
three broad adjacent-layer plates, the area term must agree with the stack
equation to relative error of 1e-9, and the complete mutual is allowed up to
10% difference for fringe on those plates. The check runs the public flat
extractor on a guarded inverter and compares the effective resistance and
capacitance by endpoint pair to relative error of 1e-9 in all three corners.
It also verifies the counter's complete annotation in pinned OpenSTA.

```sh
python checks/digital/routed_rc/check.py --out build/digital-routed-rc.json
```
