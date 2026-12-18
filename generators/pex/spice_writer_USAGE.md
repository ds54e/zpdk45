<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Flat analog SPICE writer

`spice_writer.write(design, gds, destination)` runs in the pinned KLayout
application. Use [the extraction command](README.md) from ordinary Python.

## Inverter example

From the checkout root, with `TOOLS_PREFIX` exported, build `build/pex/inv.gds`
using the layout command in the [extraction instructions](README.md).
Save this script as `build/pex/write_inv.py`.

```python
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path.cwd()))
from generators.pex import spice_writer

design_path = Path("examples/analog/design/inv.json")
design = json.loads(design_path.read_text(encoding="utf-8"))
gds = Path("build/pex/inv.gds")
destination = Path("build/pex/inv.spice")
result = spice_writer.write(design, gds, destination)
print(result["capacitance_report"])
```

Run the script from the checkout root with the pinned KLayout application.

```sh
"$TOOLS_PREFIX/bin/klayout" -b -r build/pex/write_inv.py
```

The script writes `build/pex/inv.spice` with the header
`.subckt INV VDD VSS IN OUT` and prints its capacitance report.

## Writer options and conventions

The optional Python argument `wire_model="complete"` selects finite parallel sections.
The default is `"present"`. See [complete parallel sections](README.md#experimental-complete-parallel-sections).
The matching design JSON supplies device identities and parameters; the
writer checks complete MOS and local-tap rectangles in each placement column.
It supports the flat analog example layouts and their single-landing
terminals, not general device recognition.

Connectivity is recovered natively. Each connected net needs exactly one
metal2 label matching a design net. Unknown layer/purpose pairs, wrong pins,
missing or ambiguous device rectangles and disconnected ports are errors.
Device lines come from the symbol generator's guarded instance formatter.
The subcircuit name and pin order match the generated analog circuit.

Zero-ohm edges are contracted; all other edges become finite positive
resistors with deterministic node names. Area, fringe, lateral and field-substrate
capacitances connect net pin nodes. Internal nets use their metal2 label
point. All intermediate conductors on all nets shield plate overlaps.
Same-net capacitors are omitted. The substrate endpoint is the single net
shared by every nMOS body in the matching design; any other body convention
is refused. Drawn poly attaches through contacts to exactly one labelled metal
net and remains a shield. Substrate emission is excluded over drawn active
regions; device-model capacitances remain responsible for those regions.

Terminal nodes sit at metal1 landing centres; body nodes sit at local-tap
metal1 access centres. Pin ports are one manufacturing-grid square at the
text point. Landing resistance up to the drop is included, up to half a
landing in squares. No port correction is applied. No poly, contact, active
or well resistance below the terminal ports is extracted. Circuit resistance
checks cover metal1, metal2 and via1; capacitance also includes connected poly.
Mapped upper layers are not qualified by these circuit layouts.

All validation and extraction finish before the destination is opened.
The writer refuses netlists of 1,000,000 bytes or more (a project limit) for both wire models.
Native checks compare every written pin-to-terminal resistance with a
separate two-port extraction at 1e-9 relative tolerance (a project value),
check plate capacitances including omissions, short parasitics to compare
device connectivity, and require identical repeated output bytes.
Area-only and new netlists also run the unchanged analog benches; measurements
are observations, not performance targets.

The digital flow (`openroad/rc.tcl` and `librelane/config.tcl`) uses the kit
field solver's area and fringe capacitance per length for a minimum-width
isolated wire over a full plane at the next conductor below, open above.

The native writer invokes the pinned Python for numerical solves. Its optional
`section_limit` argument defaults to 5,000; the user command exposes it as
`--section-limit`. The returned `capacitance_report` gives solve/time counts,
clamps, net totals and extrapolation notices. `area_only=True` is retained for
comparison checks. It does not change the command-line default. All numerical
settings and approximation limits are described in [the README](README.md).
