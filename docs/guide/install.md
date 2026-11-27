<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Install ZPDK45

Start with a source checkout of ZPDK45. Use a checkout path without spaces so
Xschem can load the model libraries.

The digital flow uses Yosys for synthesis and simulation, OpenROAD for
placement and routing, and OpenSTA for static timing analysis. The pinned
OpenROAD image supplies all three tools and Yosys's ABC helper. The download
is about 1.6 GB, the sum of the compressed layer sizes in the manifest
identified by the digest in the OpenROAD image record.
[OpenROAD image record](../../sources/openroad-orfs-26Q2.json)

See the [tool environment instructions](../../env/README.md#tool-environment)
for the download and installation steps.

The LibreLane example check installs LibreLane offline from the wheels in
`$TOOLS_PREFIX/share/zpdk45/librelane-wheels/`. The native tool installation
and the container build both supply these wheels. To add them to an existing
tool installation, follow the wheels-only update in the
[tool environment instructions](../../env/README.md#tool-environment).

## Tool container

Build the `zpdk45-tools` image using the [tool environment instructions](../../env/README.md#tool-environment).
That page covers fetching tools and preparing an offline cache. Open a shell in
the image from the root of your checkout.

```sh
podman run --pull=never --rm -it --network=none --userns=keep-id \
  -v "$PWD:/work:Z" -w /work --env HOME=/work/build zpdk45-tools bash
```

The `:Z` option relabels the mounted checkout for the container's private
SELinux label, so mount a disposable copy to preserve the original labels.

The container sets `TOOLS_PREFIX`. Keep this shell open for the build and exercises.

## Native tools

Follow the [tool environment instructions](../../env/README.md#tool-environment)
to install the pinned tools. Open a shell in the root of your checkout.
The commands below use `build/tools` by default. If you installed the tools
elsewhere, set `TOOLS_PREFIX` to the absolute path of that prefix.

## Build the kit

Run this from the checkout root in either shell. `make tools-check`
checks the installed tools against the pinned versions before you build
the kit. If you installed only the analog tools, export `TOOLS_DIGITAL=omit`
before running these commands.

<!-- guide: install -->
```sh
export TOOLS_PREFIX="${TOOLS_PREFIX:-$PWD/build/tools}"
export PATH="$TOOLS_PREFIX/bin:$PATH"
(
make tools-check
) && (
make pdk
) &&
export PDK_ROOT="$PWD/build" PDK=pdk
```

A successful build writes `build/pdk`. The commands then set `PDK_ROOT` to its
parent directory and `PDK` to its directory name. Xschem uses both to find
symbols and simulation libraries.
Keep the source checkout for the layout and verification commands.

If you move or rename the kit, set `PDK_ROOT` to the absolute path of its
new parent and `PDK` to the kit directory's name. For example, for a kit
at `/path/to/kits/zpdk45`, run
`export PDK_ROOT=/path/to/kits PDK=zpdk45`. Use a path without spaces so
Xschem can load the models. Keep those exports when you run the exercises
from the checkout root, or set them again in a new shell.
