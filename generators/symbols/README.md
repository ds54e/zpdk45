<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Schematic symbols and device benches

`make pdk` installs the Xschem symbols in
`build/pdk/libs.tech/xschem/zpdk45/`, model libraries in
`build/pdk/libs.tech/ngspice/`, and schematic and SPICE benches in
`build/pdk/libs.tech/ngspice/testbench/zpdk45/`.

The symbols are generated from `devices/`; bounds that refer to technology
rules are resolved from `tech/`. Library discovery reads section names and
public subcircuit interfaces, including pin order and parameter names. It
ignores private nested models and subcircuits.

## Transistors and library selection

`nfet_core.sym` and `pfet_core.sym` use the guarded `nfet_core_x` and
`pfet_core_x` subcircuits. The explicit `_x.sym` names are identical aliases.
The guards enforce ranges, the geometry grid and whole finger and multiplier
counts. Use these symbols for typical, global-corner and Monte Carlo runs.

| Library | Sections | Symbols |
| --- | --- | --- |
| `zpdk45_mc.lib` | `tt`, `tt_mc`, `ss_mc`, `ff_mc`, `fs_mc`, `sf_mc` | Guarded transistors |
| `zpdk45_corner.lib` | `ff`, `ss`, `fs`, `sf` | Guarded transistors |
| `zpdk45_passive.lib` | `typ`, `high`, `low` | Resistor, MOM capacitor, both diodes |
| `zpdk45.lib` | `tt` | Unchecked transistors |

The direct base-model forms are named `nfet_core_unchecked.sym` and
`pfet_core_unchecked.sym` and labelled **unchecked**. They bypass the
subcircuit's contract guards. The base models remain typical even alongside a
corner library; use the guarded symbols to select corners or mismatch. See
[checked transistor instances](../../docs/limits.md#checked-transistor-instances).

Each `model_selector_<library stem>_<section>.sym` has a fixed library and
section, with no editable section attribute. Choose one transistor selector
and, when needed, one passive selector. The installed `selector.tcl` helper
counts selector components during netlisting. Multiple transistor selectors,
including two copies of the same selector, print "ZPDK45 selector conflict:
select only one transistor section". The helper emits an invalid include with
the same message instead of library statements, so the simulator's first error
names the conflict. Multiple passive selectors are refused in the same way.
A repeat netlist operation recounts the components without retaining state.

Set `PDK_ROOT` to the installation parent and `PDK` to its directory name in
the environment inherited by Xschem. Add
`$env(PDK_ROOT)/$env(PDK)/libs.tech/xschem/zpdk45` to `XSCHEM_LIBRARY_PATH` in
your Xschem startup file. For the local build, the parent is `build` and the
directory name is `pdk`. Installation paths containing whitespace are not
supported. Keep `selector.tcl` with the generated symbols.

For headless runs in a restricted environment, set `XSCHEM_TMP_DIR` to a
writable scratch directory in the startup file. The native check provides
its own startup file and temporary home under `build/`. Use Xschem's `-r`
option when capturing headless output so diagnostics reach the calling process.

## Parameters

Transistor attributes `W` and `L` are in nm, `NF` is the finger count and `M`
is the multiplier. Netlists use total width `W*NF*1e-9` and length `L*1e-9` in
metres. Four serialized backslashes before each `*` preserve token delimiters
through the pinned Xschem's two decoding passes.

Passive parameters pass through in nm. `cap_mom` uses a numeric metal index
for `bottom`: `1` represents the contract enum `metal1`. `top` is already
numeric. Changing the layer pair can increase the minimum allowed length.
The schematic generator validates values and connections before writing
files; interactive edits are checked by the simulation subcircuits. The
`zpdk45_*_min`, `_max`, `_grid` and `_values` symbol properties document the
resolved contract and are verified against it; they do not change its limits.

The varactor symbol has G and NW pins and W, L and NF parameters in the
passive nm convention. Select one of tt, ff, ss, fs or sf from
`zpdk45_varactor.lib`. It has no M parameter. Tap, via stack and guard ring
have no electrical library interface, so they receive no schematic symbol.

## Benches and checks

The package contains 30 guarded typical transistor benches: both polarities,
five geometries and three DC sweeps. Geometry samples include the contract
minimum and maximum, short and long devices, and a two-finger device. The
passive benches cover both sizes of every electrical passive device in each
section. The capacitors use zero-bias AC capacitance; the resistor and diodes
use DC current sweeps. All run at 27 C. Bias grids and sampling choices are project
values. These checks include broad project response bounds; the separate model
checks cover transistor targets and the varactor's voltage and temperature response.

Run a packaged `.cir` bench with ngspice from the generated PDK directory,
using a separate working copy if retaining each waveform. Deck library paths
are relative to that directory. The `.sch` benches use the installed selectors
and the same generated device symbols as a user schematic.

`make check-fast` tests contract corners, interior grid points, seeded random
samples and invalid parameters without an EDA tool. `make check` netlists all
symbols in their applicable sections with pinned Xschem, checks exact device
and library lines, and simulates all schematic benches with pinned ngspice.
It retains the reference bias comparison tolerances (relative 1e-8 and absolute
1e-10, project values), finite nonnegative magnitudes and 101 points per
sweep. Each bench also checks the final sample of its strongest sweep against
the bound recorded in its manifest. Transistor drain current must be within a
factor of 100 (project bench bound) of the existing short/long on-current target
estimate for its geometry. The estimate interpolates inverse current per width
between the short and long lengths, scales inversely with length beyond the
long length, and scales with total width, multiplier and drain voltage relative
to 1 V. The family bench uses its 1 V gate sweep. This broad estimate checks
device operation without changing any model target or its tolerance.

Passive response must be within a factor of 10 (project bench bound) of the
contract formula: 1 V divided by section resistance, MOM sidewall capacitance,
or diode forward current at 1 V. Diode current uses the contract area and
perimeter, the shipped junction saturation densities and ideality, and the
Shockley equation at 27 C. These formulas reuse the passive library inputs.
Fault controls cover swapped drain/source pins, wrong sections, changed symbol
ranges, an unknown bench model, and transistor and resistor subcircuits
replaced by a dead 1e30 ohm resistor. Raw netlists, waveforms and diagnostics
remain in `build/`.
