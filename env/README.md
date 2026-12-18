<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Tool environment

ZPDK45 publishes the tool image recipe and distributes no built image or tool
binaries. If you build and redistribute an image, you are responsible for
meeting the licences of the tools and dependencies in it.
Fetch the downloads with `make fetch` before building the image locally with
`make image`. The recipe is for AlmaLinux 9 on x86_64. Tool versions and
download identities come from `tools.lock.json`. Python follows the distribution's 3.12 patch
updates. The simulator, schematic editor, LVS tool, layout application and
Python wheels have exact versions. OpenROAD, OpenSTA and Yosys are installed
from the pinned upstream OpenROAD image as native commands, without a
container runtime.

Getting the tools (`make fetch`, `make tools`, `make image`, `make tools-check`
and `make check-in-container`, and the scripts under `env/` that they run)
uses the host's `python3` from `PATH`, version 3.9 or later. These commands
ignore `PYTHON` and do not apply the kit's interpreter requirement, so a host
with only Python 3.9 can install the pinned tools or use the container.

The kit's generators, checks, tests, model scripts, examples and user commands
require Python 3.12 or later.
`make pdk`, `make check`, `make check-fast` and `make check-full-tests` use
`TOOLS_PREFIX/bin/python` when it exists, otherwise `python3` from `PATH`.
Set `TOOLS_PREFIX` to the installed tool prefix, or set `PYTHON` to choose an
interpreter explicitly. An older Python is refused before work starts.
Without a native tool installation, use the container below.

Keep scripts loaded by KLayout compatible with its embedded Python 3.9 on
AlmaLinux 9 ([compatibility test](../tests/test_klayout_python.py)), and run
`make pdk`, `make check`, `make check-fast` and `make check-full-tests` as a
non-root user, using root only for OS package installation via
`sudo ./env/install-tools.sh --system-packages`.

First install the OS prerequisites, explicitly as root:

```sh
sudo ./env/install-tools.sh --system-packages
```

This uses DNF with signature checking and the two package lists. It can access
the configured distribution repositories. The script does not change repository
configuration. Package names are distribution dependencies, not a frozen copy
of one machine's RPM database. `qt5-qttools-devel` is required by the signed
KLayout RPM even for runtime use.

For an offline native installation, first run the fetch command on a
connected machine.

```sh
make fetch TOOLS_CACHE=build/cache
```

Copy that cache to the offline machine. Run the installation and verification
commands once the OS prerequisites are installed.

```sh
make tools TOOLS_CACHE=build/cache TOOLS_PREFIX=build/tools
make tools-check TOOLS_PREFIX=build/tools
```

The fetch host needs Python 3.9 or later, Bash, curl and, for images, skopeo.
Skopeo preserves the registry manifest and blob bytes; the fetch helper packs
those into an OCI archive without converting Docker manifests. Verification
checks the digest, every referenced blob and its size. These utilities are not
redistributed.
Distribution Python is supplied by the explicit package step rather than
downloaded separately. `fetch.sh` is the network boundary for downloads and
explicit system provisioning. Native installation never invokes it.

For a native-only cache, omit the two large image downloads:

```sh
./env/fetch.sh build/cache --files-only
make tools TOOLS_CACHE=build/cache TOOLS_PREFIX=build/tools TOOLS_DIGITAL=omit
make tools-check TOOLS_PREFIX=build/tools TOOLS_DIGITAL=omit
```

`TOOLS_DIGITAL=omit` explicitly selects an analog-only prefix and reports the
digital tools as absent while still checking every analog tool. Use a separate
prefix if digital tools are already installed. The default, `required`, requires
the digital archive and all four digital executables; a missing program or
wrong version is an error. Direct installer and version-checker calls accept
`--digital omit` or `--digital required`. `make image` always requires them.

`make tools` uses no network. It verifies all cached file hashes before making
any installation changes, verifies the KLayout RPM signature using only the
hash-pinned key in a private database, installs wheels with pip hash checking
and no index, and builds ngspice, Xschem and netgen. The digital archive
manifest digest and every blob are verified before the prefix is touched.
Build scratch is under `build/`; `JOBS` defaults to two. Repeating installation verifies inputs and
rebuilds the tools. Partial builds remain available for diagnosis.
Xschem's documentation tree is removed after installation, including its example
circuits and any copies left by an earlier installation into the same prefix.
The version checker rejects a prefix that still contains that tree.

`make fetch` uses both `env/tools.lock.json` and `env/librelane.lock.json` in
the same cache. The LibreLane lock pins 28 of the 29 PyPI wheels listed in the
[LibreLane 3.0.17 source record](../sources/librelane-3.0.17.json), including
the LibreLane wheel itself. The tool lock pins the shared KLayout wheel.
For an offline install, transfer the cache fetched on a connected machine as
shown above. `make tools` copies the 29 verified wheels to
`$TOOLS_PREFIX/share/zpdk45/librelane-wheels/` for use in a separate Python
environment. `make tools-check` verifies every wheel against the locks and the
source record. LibreLane uses `tkinter` to evaluate the PDK's Tcl configuration.
The `python3.12-tkinter` system package supplies it. `make tools-check` uses
the prefix's Python to start a Tcl interpreter and verify the result of a
simple expression without a display, then reports the Tk version.

To update an existing prefix, fetch or copy the refreshed cache and run the
wheel-only installer. It verifies and copies the bundle offline without
rebuilding the tools.

```sh
./env/install-tools.sh --librelane-wheels-only --cache build/cache --prefix build/tools
make tools-check TOOLS_PREFIX=build/tools
```

KLayout's signed RPM payload is extracted into the prefix; no root RPM install
or host key import is needed. Its launcher supplies the private library path.
Every RPM verification command runs under `setpriv --no-new-privs` (from the
declared util-linux prerequisite). This prevents RPM's SELinux domain
transition from denying access to the private database in a working copy or
home directory. It also works in processes that already disable privilege
transitions. Signature checking still requires the hash-pinned key and a valid
RPM signature; neither host trust settings nor SELinux policy are changed.
The system packages provide Qt, Ruby and the Python 3.9 runtime required by
the RPM. The separate wheel uses Python 3.12. All tools are selected from
`TOOLS_PREFIX/bin`, including the Python virtual environment. A missing tool
is an error; the version check never falls back to a different tool on `PATH`.
`make check-fast` runs the fast suite in `tests/` using the pinned Python 3.12
interpreter at `TOOLS_PREFIX/bin/python` with the `klayout` wheel, NumPy and
SciPy. Put `TOOLS_PREFIX/bin` first on `PATH` so the installed command tests
find `python3` version 3.12 or later. The suite needs ngspice 44.2 at
`TOOLS_PREFIX/bin/ngspice`, the pinned KLayout application at
`TOOLS_PREFIX/bin/klayout` for batch DRC and LVS, and `tclsh` on `PATH` from
the system `tcl` package. Put the pinned `ngspice-44.2.tar.gz` source archive
in `TOOLS_CACHE` (default `build/cache`). The suite can run without `openroad`,
`sta`, `yosys`, `netgen` or a display.
`make check` runs the full checks in `checks/`, including the external EDA
tools. Use `make check-in-container` for the full checks in the container.
The check runner uses its own interpreter for every check and the Python
suite. The result table records the suite's Python version.
In the result table, "pass" means the kit meets the check; "fail" means the
kit does not meet it. "Could not run" means the check did not complete,
whatever the cause: a missing tool, a time limit, or a tool or script that
stopped with an error. "Not run" means a check was never started. `make check`
fails for all three unsuccessful outcomes. A failure reason shows the first
error and the number of further errors, with the full list in the named log.
Version probes run with temporary per-process configuration under `build/`;
Xschem does not initialize the caller's real user configuration.

The digital installer applies OCI layers in order in private build scratch,
including whiteouts, without ownership or device nodes. It rejects absolute
member names, parent traversal and installed links outside the selected runtime.
Only these image paths are selected (full details are in
`sources/openroad-orfs-26Q2.json`):

- `OpenROAD-flow-scripts/tools/install/OpenROAD/bin`: `openroad` and `sta`.
- `OpenROAD-flow-scripts/tools/install/yosys/bin`: `yosys` and `yosys-abc`.
- `OpenROAD-flow-scripts/tools/install/yosys/share/yosys`: tool runtime data.
- `usr/lib/x86_64-linux-gnu`, `usr/local/lib`, `opt/or-tools/lib`: top-level
  `.so` and `.so.*` files, whether or not a program loads them, including
  LLVM, clang and WebKit libraries. Only these aliases into trees that are
  not installed are excluded:
  `libclang-cpp.so.14`, `libiomp5.so`, `libomp.so.5` and `libomp5.so`.
- `usr/share/tcltk`: Tcl runtime data. The optional Tcl readline script package
  under `usr/lib/tcltk/x86_64-linux-gnu/tclreadline2.3.8` is omitted.
  `libtclreadline-2.3.8.so` and its alias remain in the library directory:
  OpenROAD and OpenSTA link that unmodified library even in batch use.

Bundled platforms, PDKs, cell libraries, designs, examples and ORFS flow scripts
are never extracted or installed. Headers, static archives, Python packages,
package metadata and development tools are omitted too. Tool runtime data in
Yosys's own share tree is retained. The kit distributes none of these tools or
dependencies. The recorded component licences are OpenROAD BSD-3-Clause,
OpenSTA GPL-3.0-or-later and Yosys ISC; ORFS scripts are BSD-3-Clause but are
excluded. Runtime dependencies retain their own licences; no blanket licence
is asserted for the image. See the source record and `NOTICE`.

Digital launchers in `bin/` resolve symlinks and locate `libexec/digital/`
relative to themselves. They work from any working directory and after the
prefix is moved or copied as a whole. Image library links are made relative.
The image loader is copied beside the programs so Yosys can find its share
files and its wrapped ABC helper. All programs and data files taken from the
image are unmodified. `libexec/digital/image-files.json` records every installed
image file's archive path and SHA-256 from the verified extraction, including
loader copies and the contents of recreated symbolic links. It also records
the pinned image digest. Project launchers and the inventory itself are not
image files. `make tools-check` checks all four programs and every loader copy
against that inventory before running digital version probes; a changed or
missing file is an error. This detects file changes against the installation
record; the record is not an independent signature.

The pinned OpenSTA has no advertised batch option to disable its Tcl readline
initialization. Without that optional script package it prints exactly this line:

```text
Failed to load tclreadline.tcl
```

The readline lookup uses an absolute path compiled into the program. If that
path exists on the host, OpenSTA reads the host file instead. Batch commands
still run. OpenROAD batch use does not print this notice.
Interactive OpenROAD and OpenSTA use without line editing is acceptable;
line editing is not provided by this installation.

The launchers clear `LD_LIBRARY_PATH`, `LD_PRELOAD`, `LD_AUDIT` and Tcl library
variables, select the image's Tcl 8.6, disable OpenROAD and
OpenSTA initialization files and ABC's startup file, and check ELF dependencies
before execution. Missing library directories or dependencies resolving outside
the runtime are errors, rather than a fallback to host libraries. They disable
the host loader cache. Explicit scripts, plugins and user-supplied command
options can still request external files; this is environment isolation, not a
security sandbox. Tcl retains its compiled default package search directories
after the selected Tcl runtime path, and optional GUI/Python modes are not covered
by the smoke check. The launchers do not neutralize shell startup variables
(such as `BASH_ENV` for non-interactive Bash), Python path variables
(`PYTHONPATH` and `PYTHONHOME`), or loader tuning variables (such as
`GLIBC_TUNABLES` and `LD_HWCAP_MASK`). Host kernel services and external
utilities invoked by tools remain host services. These wrappers cover the four digital commands; the
analog tools retain their existing launch behavior.

The registered digital smoke check generates technology and cell LEF, maps a
small counter, reads timing and links the netlist in OpenROAD. Its six-cell
Liberty file is a project fixture with invented timing. ABC emits
informational warnings for scalar tables and its
combinational partition. The check allows one exact OpenSTA readline notice
as shown above; every other warning or error from OpenSTA or OpenROAD fails
the check.
The check uses a relative temporary directory under its build output because
long absolute command paths can stall the pinned Yosys/ABC interactive link.
It also checks deliberately invalid inputs and a missing runtime
library directory. It makes no timing-accuracy claim.

For the container, provide a full fetched cache and a working podman setup:

```sh
make image TOOLS_CACHE=build/cache TOOLS_PREFIX=/opt/zpdk45/tools
podman run --pull=never --rm zpdk45-tools make tools-check
```

Run `make check-in-container` from a Git working tree to run `make pdk` and
`make check` without a native tool installation. Supply the ngspice source
archive in `TOOLS_CACHE` (default `build/cache`). The runner verifies its
filename and SHA-256 against the tool lock in the snapshot. It streams the
current tracked files and that one archive into the container. The checks
and the final version switch use the archive from the container's own
`build/cache`. The run uses the image's tool prefix, an unprivileged user
and disabled networking. Reports are copied to `build/container/checks/`,
`build/container/status.md`, `build/container/status.inputs.toml` and
`build/container/limits.md`, including after a
check failure; that directory is cleared before each attempt, including a
refusal. The script `python3 env/check_in_container.py` returns 0 for passing
checks, 1 when the build or checks ran and failed, and 2 when it could not run
or collect passing results. It writes `pass`, `fail` or `could-not-run` to
`build/container/outcome`; a missing outcome means there is no result. GNU make
returns 2 for any failed recipe, so automation should call the script directly
or read that outcome file to
distinguish a check failure from a run error. The image
tag `zpdk45-tools` must carry the SHA-256 of this tree's `env/tools.lock.json`
and `env/librelane.lock.json` in its `org.zpdk45.tools-lock-sha256` and
`org.zpdk45.librelane-lock-sha256` labels, respectively. Rebuild with
`make image` if the image or either label is missing or stale. New source
files must be added to Git before use.
Optional `ZPDK45_PODMAN_ARGS` supplies shell-quoted arguments to `podman run`
before the image, for example `ZPDK45_PODMAN_ARGS='--memory=8g'`; no shell
expansion is performed. The host needs Python 3.9 or later, Git and Podman.
Source files and the reports in `docs/` on the host are left untouched.
The runner disables pulling and networking before these extra arguments and
checks that the container used the inspected image. A stray unquoted word
that selects another local image is a run error. On termination the runner
removes its named container.

The image target verifies the file inputs and both OCI archives, loads the base,
then builds with `--pull=never`. OS provisioning can access distribution
repositories; the tool installer uses only the local cache. A temporary build
context and a read-only build volume keep tool archives out of image layers.
The cache files and digital OCI archive are copied into that disposable
context, then mounted with Podman's `:ro,Z` options. SELinux privately relabels only these temporary copies;
the user's original cache keeps its labels and permissions. Successful installs
use the installer's `--clean-build` option to remove only that installation's
extracted sources and build scratch in the same image layer, preserving the
prefix even when it is under `build/`. Native builds and failed installations
retain their scratch for diagnosis.
The Containerfile calls the native installer; it has no separate tool recipe.
An absolute `TOOLS_PREFIX` is used as given inside the container. A relative
one is resolved below `/opt/zpdk45`.

The default cache and prefix live under `build/` and are ignored by Git. Never
add downloaded tool sources, binaries, wheels or images to a release archive.
Versions describe predictive design tooling only.

`make check` and `make check-fast` share the `ZPDK45_JOBS` process budget.
Set it to a whole number from 1 to 64, for example `ZPDK45_JOBS=6 make check`.
Leading zeros are read as decimal (`007` is 7). When unset, it uses the
processors available to the process, capped at 12. Empty or invalid values
are errors. Standalone Python test runs use the full budget for their process
pool. The complete run starts up to 12 checks at once and gives each check a
share of the budget. At budgets of two or more, an initial share is at most
half the budget, rounded down. Initial shares at 16, 20 and 24 slots:

| Check | 16 | 20 | 24 |
| --- | --- | --- | --- |
| `sram/timing`, `full-tests` | 8 | 10 | 12 |
| `liberty`, `pex/complete` | 8 | 10 | 10 |
| `pex`, `pex/field` | 6 | 6 | 6 |
| `pex/io`, `pex/layout_ports`, `pex/layout_rc`, `pex/post_sim` | 1 | 1 | 1 |

`sram/timing` and `full-tests` follow the half-budget rule up to 12 slots;
`liberty` and `pex/complete` are capped at 10, and `pex` and `pex/field` at 6.
The runner starts the longest waiting checks that fit
and frees their slots when they finish.
`sram/timing` and `full-tests` are the elastic checks. Their initial shares
can fill the whole budget, so a waiting check may have to wait for slots to
free up. Extra slots are granted only from idle slots, one at a time, to the
elastic check holding fewer slots (ties go to `full-tests`). Before granting,
the runner subtracts the largest waiting share from the budget and grants
extras only while the two elastic checks together hold fewer slots than that
limit. Initial shares that already exceed the limit stay in place. Extras can
reach the total budget once nothing is waiting, and
they stay in place until that check finishes. The result
table records the process budget beside the total wall time.
