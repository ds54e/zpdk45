<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Command exit codes

These are the exit codes of the kit's Python commands in `tools/`. Every
command also returns 0 for `--help`. A dash means that the command has no
documented outcome for that code.

| Command | 0 | 1 | 2 |
| --- | --- | --- | --- |
| `zpdk45_drc.py` | No violations, possibly with density warnings | Rule violations | Invalid input or tool or report error |
| `zpdk45_fill.py` | All selected density windows meet the limits | Output written with density windows still outside the limits | Input refused or resource or tool failure |
| `zpdk45_flow.py` | Flow completed | — | Invalid input or flow failure |
| `zpdk45_lvs.py` | Layout matches the reference | Comparison found a mismatch | Invalid input or tool error |
| `zpdk45_pex.py` | Extracted SPICE written | — | Input refused or tool or output error |
| `zpdk45_top.py` | Assembly completed and any requested LVS passed | Requested LVS or supply pad counts did not match | Invalid input or assembly or LVS error |
