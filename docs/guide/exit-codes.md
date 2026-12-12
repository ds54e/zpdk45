<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Command exit codes

These are the exit codes of the kit's Python commands in `tools/`. Every
command also returns 0 for `--help`. A dash means that the command has no
documented outcome for that code.

| Command | 0 | 1 | 2 | 3 |
| --- | --- | --- | --- | --- |
| `zpdk45_assume.py` | Assumption audit passed | Invalid audit input, evaluator failure or an undeclared dominant default | Invalid command arguments | — |
| `zpdk45_cli.py` | Budget, registry, receipt or bundle check passed | Budget exceeded, registry mismatch or bundle refused | Invalid command arguments or receipt | Input missing or unreadable |
| `zpdk45_cosim.py` | Simulation or comparison result written | — | Invalid input or simulation error | — |
| `zpdk45_drc.py` | No violations, possibly with density warnings | Rule violations | Invalid input or tool or report error | — |
| `zpdk45_f0_die.py` | Experiment receipt written or verified | — | Invalid input, simulation failure or invalid receipt | — |
| `zpdk45_fill.py` | All selected density windows meet the limits | Output written with density windows still outside the limits | Input refused or resource or tool failure | — |
| `zpdk45_flow.py` | All stages completed. Post-route slack can be negative | — | Invalid input or flow failure | — |
| `zpdk45_lvs.py` | Layout matches the reference | Comparison found a mismatch | Invalid input or tool error | — |
| `zpdk45_mc.py` | Monte Carlo samples written | — | Invalid input or simulation error | — |
| `zpdk45_pdn_synth.py` | Supply network sized or verified | Invalid current budget, network report or output | Invalid command arguments | — |
| `zpdk45_pex.py` | Extracted SPICE written | — | Input refused or tool or output error | — |
| `zpdk45_top.py` | Assembly completed and any requested LVS passed | Requested LVS or supply pad counts did not match | Invalid input or assembly or LVS error | — |

## Kit check subcommands

Run `python tools/zpdk45_cli.py --help` to list the subcommands of
`zpdk45_cli.py`. `budget` reports the source line counts. With `--enforce` and
`--stage`, it returns 1 when that stage's limits are exceeded. The top-level
`prod_loc`, `verif_loc` and `ratio` describe the selected stage. Without
`--stage` they are the `stage0` counts; `stage_counts` lists every stage.

`capabilities` prints
[the capability registry](../../models/capabilities.json). With `--check`, it
returns 1 when the registry and the section headings of the
[model limits](../limits.md) disagree.

`validate-receipt` reads a result record in JSON. Its verdict is `PASS`,
`FAIL`, `UNSUPPORTED` or `INCONCLUSIVE`. The command returns 2 for a record
that breaks the [record rules](../../checks/evidence_schema.py).

`verify-bundle` copies a directory into a private temporary directory and runs
the copy's `verify.py` there, with an empty `PYTHONPATH`. The files must total
less than 51,200 bytes and include no links. The copy is removed afterwards, so
files that the verifier writes next to itself are not kept. The command runs the
bundle's code with your permissions, so use it only on bundles you trust.

`validate-receipt` and `verify-bundle` return 3 for a supplied path that
contains `..` or passes through a symbolic link. Give the real path.

## Digital flow exit code 0

Run this from the checkout root after the
[four-bit counter example](../../examples/digital/counter4/README.md). It shows
timing summaries for the typical (`tt`), slow (`ss`) and fast (`ff`) corners.
If you used a different `--out` directory, substitute it for `build/counter4`.

<!-- guide: counter-timing-summary -->
```sh
grep -H -E '^(SUMMARY|worst slack|tns) (max|min)( |$)' \
  build/counter4/timing-tt.log build/counter4/timing-ss.log build/counter4/timing-ff.log
```

In each file, `max` is setup and `min` is hold. Worst slack is the smallest
timing margin in ns. A negative value means a path missed its timing
requirement. Total negative slack (`tns`) adds the worst negative slack at
each failing endpoint, also in ns. Look for nonnegative worst slack and zero
total negative slack for both setup and hold at every corner. For electrical
limits and output files, see
[RTL to routed layout](../../generators/digital/README.md#rtl-to-routed-layout).

## LVS exit code 2

`MISSING_LIBRARY_SELECTOR_INVENTORY` means LVS could not read the kit's
`libs.tech/klayout/lvs/library_selectors.json` file. Check the path in the
error. Set `PDK_ROOT` to the parent directory and `PDK` to the directory
name of your complete kit. With both variables unset, LVS looks in the
checkout's `build/pdk`. To rebuild that copy, run `make pdk` from the checkout
root.

LVS uses the list to check `.lib` lines inside a SPICE subcircuit.
`UNSUPPORTED_LIBRARY_SELECTOR` means the line is malformed or names a
library or section outside the list. The comparison uses the checkout's
`tech/` rules and `devices/` definitions.
