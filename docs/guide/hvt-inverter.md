<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Compare standard- and high-threshold inverters

Run `make pdk` as shown in [Install ZPDK45](install.md). Run the commands
below from the root of the source checkout. By default they use
`build/pdk`. For a kit in another location, set `PDK_ROOT` to the absolute
path of its parent and `PDK` to its directory name. Use a path without
spaces so Xschem can load the models.

The two inverters use the same drawn dimensions and wiring. They differ
only in their threshold markers. Each layout has a GDS file and an
independent CDL reference for layout-versus-schematic comparison.

## Netlist the schematics

Both schematics use `model_selector_mixed_tt.sym`. It adds the `tt`
sections of `zpdk45_mc.lib` and `zpdk45_hvt_x.lib` to the netlist.
In your own mixed-threshold schematic, use this as the only transistor
selector. Use the guarded standard-threshold symbols `nfet_core_x.sym`
and `pfet_core_x.sym` and high-threshold symbols `nfet_hvt_x.sym`
and `pfet_hvt_x.sym`.

Xschem writes per-user settings and recent files even in headless mode.
Give each Xschem command a writable home under `build/hvt-inverter/`.

<!-- guide: hvt-inverter-netlist -->
```sh
export PDK_ROOT="${PDK_ROOT:-$PWD/build}"
export PDK="${PDK:-pdk}"
example="$PDK_ROOT/$PDK/examples/analog/hvt_inverter"
mkdir -p build/hvt-inverter/home
for cell in INV_SVT INV_HVT; do
    HOME="$PWD/build/hvt-inverter/home" xschem --rcfile "$example/schematic/xschemrc" \
        --tcl 'set XSCHEM_TMP_DIR [file normalize build/hvt-inverter]' \
        -r -n -s -q -x -o build/hvt-inverter "$example/schematic/$cell.sch"
done
```

## Simulate both inverters

Pass each installed deck by absolute path so ngspice can find its libraries
relative to the deck. Run ngspice in the writable `build/hvt-inverter/`
directory because it writes waveforms in its working directory.
Each bench simulates both inverters at 1.0 V and 27 °C with a 5 fF output
load. Each run writes `wave1.dat` for the standard-threshold inverter and
`wave2.dat` for the high-threshold inverter. Rename these files after each
run to keep all six waveforms.

<!-- guide: hvt-inverter-simulate -->
```sh
(
    sim=$(CDPATH= cd "$example/sim" && pwd) || exit
    cd "$PWD/build/hvt-inverter" || exit
    for analysis in leakage_in_0 leakage_in_1 delay; do
        ngspice -n -b "$sim/$analysis.cir" &&
        mv wave1.dat "$analysis-svt.dat" &&
        mv wave2.dat "$analysis-hvt.dat" || exit
    done
)
```

The DC benches report supply current in amperes. At either input rail,
the high-threshold inverter draws less current. The delay bench reports
input and output voltages over time. Measure each delay from the input
crossing 0.5 V to the opposite output crossing 0.5 V. Both delays are
longer for the high-threshold inverter.

## Check the layouts

Run the DRC and LVS commands on the installed GDS and CDL. Expect zero
DRC violations, metal density warnings and an LVS match for each layout.

<!-- guide: hvt-inverter-layout -->
```sh
for cell in INV_SVT INV_HVT; do
    name=$(printf '%s' "$cell" | tr '[:upper:]' '[:lower:]')
    python tools/zpdk45_drc.py --layout "$example/layout/$name.gds" \
        --report "build/hvt-inverter/$name.lyrdb"
    python tools/zpdk45_lvs.py --layout "$example/layout/$name.gds" --cell "$cell" \
        --netlist "$example/netlist/$name.cdl" --report "build/hvt-inverter/$name.lvsdb"
done
```
