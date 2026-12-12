<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Standalone reproduction bundles

Each folder holds a small case that can be checked on any machine with
Python 3.12. A bundle contains raw input files, a `case.json` that records the
expected verdicts and numbers, and a `verify.py` that imports only the Python
standard library. A bundle needs no checkout of this kit and no EDA tool, and
it holds no waveform. Copy one folder anywhere and run:

```sh
cd <copied folder>
PYTHONPATH="" python3 verify.py
```

or, from a checkout, `python3 tools/zpdk45_cli.py verify-bundle <folder>`.

The exit status of `verify.py` is 0 when every digest, verdict, control and
recorded number agrees, 1 when a verdict, a control or a recorded number
disagrees, and 2 when a file is missing, unreadable or changed. The case
records list the capability limits that apply to the verdict.

| Folder | Bytes | Shows |
| --- | --- | --- |
| `sta_false_optimism_guard` | 11 KB | A routed stage passes when the SPICE arrival lies inside the STA interval widened by 10%. A wire resistance 1.3 times the extracted one fails. Re-extracting the resistance restores the pass. |
| `pex_coupling_drop` | 8 KB | Two minimum-pitch metal2 wires, drawn in a plain-text geometry file, keep the coupling of the field solver. Removing the coupling fails the conservation check. Restoring it passes again. |
| `sram_ctrl_inconclusive_boundary` | 9 KB | The macro read arc depends on the addressed row and the constraints do not select a row, so the slack changes sign and the verdict is INCONCLUSIVE. Claiming a pass without the discriminating probe fails. |

The sizes are rounded file totals. Each folder stays far below 50 KB.

The STA bundle solves the RC ladder of `path.spice` with its own small
solver. The solver agrees with ngspice 44.2 on the stored baseline arrival to
better than 1%. The coupling values of the PEX bundle come from the project
field solver at the time the bundle was written. The macro numbers of the
third bundle are synthetic values for the check, not measurements.
