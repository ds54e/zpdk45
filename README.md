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

**Release 3.0, predictive only.** `make pdk` installs the same base 650-file
kit as in 2.2, and `make check` runs 60 core checks. Separate tools in the
source tree compare reduced and full SRAM timing simulations and compile
tiled SRAM blocks. A metal-fill tool recomputes the resistance-capacitance
network of a built-in 100 µm, three-wire test structure using two-dimensional
slices. A bandgap simulation uses an unfitted stand-alone vertical PNP model
and a behavioral amplifier. Other tools estimate yield sensitivity to
mismatch and process variation, check noise models, and simulate supply
droop from simultaneous switching.
[Identify your installed release](docs/guide/versions.md#which-release-am-i-using) ·
[Release notes](docs/release-notes.md#30) · [Check results](docs/status.md)

The published digital library has
53 standard cells and seven-by-seven timing tables. The kit installs six
Liberty files, a minimum library for early timing and a maximum library for
late timing at each of the typical, slow and fast corners. The OpenROAD flow
loads the pairs for timing reports. The scan flip-flop is available for
explicit instances.
Automatic synthesis mapping excludes it, and the libraries omit the `test_cell`
group needed for tool-driven scan insertion.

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

## Layout

```text
tech/        layers, rules, stack: the single source for every view
devices/     device contracts: terminals, parameter ranges, model names
sources/     records of third-party facts (origin, licence, pinned identity)
models/      targets, fit scripts and logs, generated model libraries
generators/  PCells, symbols, rule decks, standard cells, flow files
examples/    analog, digital and mixed-signal reference designs
tools/       user commands (DRC, LVS, parasitic extraction, metal fill, digital flow, die assembly)
tests/       fast tests that need no EDA tool
checks/      checks that run the EDA tools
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
