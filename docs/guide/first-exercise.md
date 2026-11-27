<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# First exercise

After [installation](install.md), start in the checkout root. In a new native
shell, use the same `TOOLS_PREFIX` you used to build the kit. The container
sets it when you open a shell. If you moved the kit, export its parent and
directory name as shown on the installation page before running this block.

Sweep the gate of a core nMOS from 0 to 1 V with its drain at 1 V and its body
and source at ground. The width is 1 µm and the length is 200 nm. These are
project values for this exercise. The bench uses the installed typical section
at 27 °C.

<!-- guide: id-vg -->
```sh
export TOOLS_PREFIX="${TOOLS_PREFIX:-$PWD/build/tools}"
export PATH="$TOOLS_PREFIX/bin:$PATH"
export PDK_ROOT="${PDK_ROOT:-$PWD/build}" PDK="${PDK:-pdk}"
(
mkdir -p build/first-exercise &&
cd ./build/first-exercise &&
ngspice -n -b "$PDK_ROOT/$PDK/examples/first-exercise/id-vg.cir"
)
```

The block leaves you in the checkout root and returns ngspice's exit status.

The pinned tool installation includes the ngspice executable without its
system startup file, `spinit`. ngspice prints this warning when it looks for
the file.

```text
Warning: can't find the initialization file spinit.
```

The sweep runs without that file. A completed run prints
`No. of Data Rows : 101` and writes two fresh files. Open
`build/first-exercise/id-vg.dat` for gate voltage in volts and drain current
in µA. `build/first-exercise/id-vg.ps` shows the same curve and is created
without a display. The current starts near zero and rises as the transistor
turns on. If ngspice reports a missing deck, check `PDK_ROOT` and `PDK`.

| Gate voltage (V) | Drain current (µA) | Absolute allowance (µA) |
| ---: | ---: | ---: |
| 0.60 | 23 | 0.5 |

The allowance accounts for rounding the displayed project measurement.
