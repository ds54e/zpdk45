<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# ZPDK45

**ZPDK45 — an open, predictive 45 nm CMOS PDK. Zero silicon.**

A process design kit for analog, digital and mixed-signal design with open-source tools
(ngspice, Xschem, KLayout, netgen, OpenROAD), for a predictive 45 nm planar
CMOS process at 1.0 V.

> **Predictive, not manufacturable.** There is no foundry, no silicon
> correlation, no shuttle and no sign-off claim. "Z" stands for zero silicon.

> **AI-generated models.** The compact models are authored by AI agents and
> fitted to 45 nm-generation targets starting from BSIM4 defaults. Of the
> 72 standard-threshold target rows, 31 have a roadmap, textbook, preprint or
> peer-reviewed paper classification. The other 41 are project values, with
> their reasons recorded where known. The high-threshold pair has 46 nominal
> project target rows, 16 paired comparison rows and 26 deferred rows.
> The thick-oxide pair has 13 rows per polarity with four fitted and one
> fixed project value, three roadmap entries, three project checks and two
> shape comparisons with a preprint.
> See the [model targets](models/targets/README.md) for source counts and
> the reasons for project values.
> <a name="model-training-data"></a>
> Contamination from training data cannot be excluded. The
> [fit logs](models/fit/README.md) record what the transistor model authors read.

> **Independent project.** ZPDK45 is written from scratch and is not derived
> from any commercial PDK. It is not affiliated with, or a version of, NC State's
> FreePDK45. Rule values and the metal stack follow the public FreePDK45
> documentation. Layer numbers follow the FreePDK45 layer map in the OpenRAM
> technology files. See [NOTICE](NOTICE) for attribution.
> Cell names and the installed folder layout follow common practice in
> open-source kits.

**Release 6.0, predictive only.** The kit includes six portable `zprobe`
commands, fixes for thick-oxide and IO parasitic extraction, and a
placement-only 64×32 SRAM example. See the [release notes](docs/release-notes.md#60),
[measurement limits](docs/limits.md) and [check results](docs/status.md).

Run `make kit-version VERSION=6.0` and then `make pdk` to build this kit.
To select an earlier kit, run
`make kit-version VERSION=4.5`, `make kit-version VERSION=5.0`, or
`make kit-version VERSION=5.5`, then rebuild with `make pdk`.

<details>
<summary>Release 5.0 preview notes</summary>

**Release 5.0 preview, predictive only.** `make pdk` installs 56 standard
cells with shared diffusion and their timing libraries, and the records of a
routed timing comparison. The complete check suite is recorded in
[Check results](docs/status.md), including three checks with known failures listed.
For the 4.5 kit, run
`make kit-version VERSION=4.5` and rebuild with `make pdk`;
`make kit-version VERSION=5.0` selects this release again.
[Release notes](docs/release-notes.md#50) · [Limits](docs/limits.md#release-50-compact-standard-cells) ·
[Check results](docs/status.md)

</details>

The published digital library has
56 standard cells and seven-by-seven timing tables. The kit installs three
Liberty files, one for each of the typical, slow and fast corners, in the
same units as 4.5 (ns, pF and pJ); see the
[limits](docs/limits.md#release-50-compact-standard-cells).

The IO library provides 1.0 V input, output and bidirectional pads, along
with supply and analog pads, corners and fillers.
[Signal pads](generators/io/README.logic.md) · [Supply and analog IO cells](generators/io/README.md)

The [top assembler](generators/top/README.md) joins routed digital and analog
blocks to an IO ring for whole-chip DRC and LVS. The mixed-signal example, a
[4-bit converter](examples/mixed/converter/README.md), is simulated at
transistor level before layout and its die is checked by DRC and LVS.

See the [ZPDK45 user guide](docs/guide/README.md) for installation and design
flows, the [Liberty loading commands](docs/guide/digital-flow.md#load-the-timing-libraries)
for OpenSTA and OpenROAD, and the [release notes](docs/release-notes.md) and
[roadmap](docs/roadmap.md) for release scope.

The [LibreLane guide](docs/guide/librelane.md) shows how to run the kit's
predictive core RTL-to-GDS flow on your own design.

Getting the tools (`make fetch`, `make tools`, `make image`, `make tools-check`
and `make check-in-container`) uses the host's `python3` from `PATH`, version
3.9 or later, regardless of `PYTHON`.

The kit's generators, checks, tests, model scripts, examples and user commands
require Python 3.12 or later.
`make pdk`, `make check`, `make check-fast` and `make check-full-tests` use
`TOOLS_PREFIX/bin/python` when it exists, otherwise `python3` from `PATH`;
set `PYTHON` to choose an interpreter explicitly. An older Python is refused
before work starts. Use the pinned tool prefix or the container described in
[env/README.md](env/README.md).

Run the fast suite in `tests/` with `make check-fast` using the pinned Python
3.12 at `TOOLS_PREFIX/bin/python` with the `klayout` wheel, NumPy and SciPy.
Put `TOOLS_PREFIX/bin` first on `PATH` so the installed command tests find
`python3` version 3.12 or later. The suite needs ngspice 44.2 at
`TOOLS_PREFIX/bin/ngspice`, the pinned KLayout application at
`TOOLS_PREFIX/bin/klayout` for batch DRC and LVS, and `tclsh` on `PATH` from
the system `tcl` package.
The suite needs the pinned `ngspice-44.2.tar.gz` source archive in
`TOOLS_CACHE` (default `build/cache`). To use an existing cache, run
`make check-fast TOOLS_CACHE=/path/to/cache`. The suite can run without
`openroad`, `sta`, `yosys`, `netgen` or a display.
When run on its own, the live resistor test looks for `ngspice` on `PATH`
and skips the measurement if the executable is missing.
`make check` runs the full checks in `checks/`, including the external EDA tools. Use
`make check-in-container` to run the full checks in the container.

## Layout

```text
tech/        layers, rules, stack: the single source for every view
devices/     device contracts: terminals, parameter ranges, model names
sources/     records of third-party facts (origin, licence, pinned identity)
models/      targets, fit scripts and logs, generated model libraries
generators/  PCells, symbols, rule decks, standard cells, flow files
examples/    analog, digital and mixed-signal reference designs
tools/       user commands (DRC, LVS, parasitic extraction, metal fill, digital flow, die assembly)
tests/       Python test suite, including the fast tests
checks/      full checks in the pinned tool environment
env/         recipe for the pinned tool environment
docs/        user documentation
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to contribute.

## Licence

Apache-2.0 (see [LICENSE](LICENSE)). Third-party facts keep their own
attribution in [NOTICE](NOTICE). EDA tools are run as commands or imported at
run time. The kit publishes the tool recipe in `env/` and distributes no
built tool image or tool binaries.
Every file carries an SPDX statement in the file or in `REUSE.toml`, and the
licence texts are in `LICENSES/`.
