<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Contributing to ZPDK45

Start with the [README](README.md) for the tree layout and the
[tool environment instructions](env/README.md) for the pinned tools.
Include tests with every change. Run `make check-fast` for the fast suite
in `tests/` with the pinned Python 3.12 interpreter at `TOOLS_PREFIX/bin/python`
and its `klayout` wheel, NumPy and SciPy. Put `TOOLS_PREFIX/bin` first on `PATH`
so the installed command tests find `python3` version 3.12 or later. The suite
needs ngspice 44.2 at `TOOLS_PREFIX/bin/ngspice`, the pinned KLayout application
at `TOOLS_PREFIX/bin/klayout` for batch DRC and LVS, and `tclsh` on `PATH` from
the system `tcl` package. Put the pinned `ngspice-44.2.tar.gz` source archive in
`TOOLS_CACHE` (default `build/cache`). Run `make check` for the full checks in
`checks/`, including the external EDA tools, or use `make check-in-container`.
The full checks regenerate the [results table](docs/status.md).
Fix or report failures, and never skip or weaken a test.
Write “not run” for each check you did not run.
Copy the two SPDX header lines from a neighbouring file of the same kind, or
use `REUSE.toml` if the new file cannot carry a header.

## Product rules

### 1. Single source

Define layers, design rules and the metal stack only in `tech/`. Define
device terminals and parameter ranges only in `devices/`. Generate all
other views from these definitions and never copy views by hand. This rule
applies to all kit files, including PCells, symbols, netlists, rule decks,
LEF, Liberty and documentation tables. This keeps all views of the same
design in agreement.

### 2. Fail closed

Reject parameter values outside the declared range in every view so an
invalid value cannot silently simulate the wrong device. This applies to
generators and model libraries. Test generators over the whole declared
range using corners, grid points and random points drawn with a fixed seed.
A single point is insufficient.

### 3. Negative controls

Every new checker and every check under `checks/` must include a deliberate
failure, such as a rule violation, a swapped net or an out-of-range parameter.
The check must detect that failure to show that it catches the fault it tests.

### 4. Clean-room models

The shipped transistor models come from a fit made in the project's private
predecessor repository under this rule, with the breaches that the
[fit records](models/fit/README.md) describe, and imported without a refit
or a parameter change. In any change, never open, copy or compare against
third-party compact-model cards from PTM, FreePDK45, OpenRAM or any other
source, or any fit artefact from earlier private work, including result rows,
unless this tree shipped that artefact before the change. What this tree
shipped of the fit before the change (its records in `models/fit/log/shipped/`
and the libraries made from them) may be read; the rule's second paragraph
still forbids carrying values from them into a new fit.
Third-party cards cannot be redistributed. Keeping earlier fits and
third-party cards out of the work keeps the model's inputs clear.

For any change to model parameters, fit only to the targets in `models/targets/`
and start from BSIM4 defaults. List the fitting inputs before starting. Use
only those inputs and never carry over parameters from an earlier fit.
Include a fit log of every file and URL read so others can see how the model
was made.

### 5. Targets stay put

Keep the targets in `models/targets/` and the tolerances in `checks/` fixed
when fixing a failed check so results remain meaningful. If a target or
tolerance needs to change, make that a separate change and record the reason
in [the decisions log](docs/decisions.md).

### 6. Sources

Before using a third-party number, rule, passage or file, add a
[source record](sources/README.md) with its origin, a pinned commit or capture,
and its licence.
Credit it in [NOTICE](NOTICE). Use only material obtained without bypassing
paywalls, access controls or copy protection. Label any unsourced value
“project value” wherever it appears. This makes it possible to check each
source and respect its licence.

### 7. Claims

Describe the kit as predictive. Make no silicon, manufacturing, shuttle or
sign-off claim and no claim of equivalence with another PDK. This rule applies
to documentation, the README, release notes and commit messages. It keeps the
claims within what the project can verify.

### 8. Privacy

Keep machine-specific paths, host names, addresses, account names, chat links
and personal data out of repository files and commit messages.
This protects contributors and their working environments. `make check-fast`
scans repository text for private details.

### 9. Tools are not redistributed

Use the recipe in `env/` to obtain and build the EDA tools. Run the tools as
external commands. Python in the tool environment imports the KLayout
module, as described in [NOTICE](NOTICE). Distribute only the recipe and kit
files. This keeps the tool binaries, modules, dependencies and built images
outside the kit and avoids taking on their redistribution obligations.
