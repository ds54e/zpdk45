<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# First exercise

After [installation](install.md), start in the checkout root. In a new native
shell, use the same `TOOLS_PREFIX` you used to build the kit. The container
sets it when you open a shell.

Sweep the gate of a core nMOS from 0 to 1 V with its drain at 1 V and its body
and source at ground. The width is 1 µm and the length is 200 nm. These are
project values for this exercise. The bench uses the installed typical section
at 27 °C.

<!-- guide: id-vg -->
```sh
export TOOLS_PREFIX="${TOOLS_PREFIX:-$PWD/build/tools}"
export PATH="$TOOLS_PREFIX/bin:$PATH"
export PDK_ROOT="$PWD/build" PDK=pdk
mkdir -p build/first-exercise
cd build/first-exercise
ngspice -n -b "$PDK_ROOT/$PDK/examples/first-exercise/id-vg.cir"
cd ../..
```

Open `build/first-exercise/id-vg.dat` for gate voltage in volts and drain
current in µA. `build/first-exercise/id-vg.ps` shows the same curve and is
created without a display. The current starts near zero and rises as the
transistor turns on.

| Gate voltage (V) | Drain current (µA) | Absolute allowance (µA) |
| ---: | ---: | ---: |
| 0.60 | 23 | 0.5 |

The allowance accounts for rounding the displayed project measurement.
