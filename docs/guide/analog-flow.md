<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# OTA from schematic to post-layout simulation

The `ota5t` example is a five-transistor OTA with one extra device for bias.
Run these commands in order from the checkout root, in the shell set up during
[installation](install.md). Use the same AC bench before and after extraction.
To place and wire PCells yourself, follow the [custom layout exercise](own-layout.md).

## Netlist the installed schematic

Xschem writes per-user settings and recent files even in headless mode.
The command gives Xschem a writable home under `build/ota-flow/` for this run.

<!-- guide: netlist -->
```sh
mkdir -p build/ota-flow/schematic build/ota-flow/extracted build/ota-flow/home
sch="$PDK_ROOT/$PDK/examples/analog/schematic"
HOME="$PWD/build/ota-flow/home" xschem --rcfile "$sch/xschemrc" \
  --tcl 'set XSCHEM_TMP_DIR [file normalize build/ota-flow]' \
  -r -n -s -q -x -o build/ota-flow "$sch/OTA5T.sch"
```

Xschem writes `build/ota-flow/OTA5T.spice` with the `OTA5T` subcircuit and
the typical transistor and passive library selections.

## Simulate the schematic

Use the example bench generator to wrap the subcircuit in the AC bench. The
bench uses a 1 V supply, 10 µA bias and 10 fF load at 27 °C. The common-mode
input is 0.6 V. These are project bench values.
Both AC runs use `-n` to skip your ngspice startup file so its commands cannot
alter the bench.

You can use the installed `examples/analog/netlist/ota5t.spice` for this
bench and LVS. To choose it, run the `mkdir -p` command from the netlisting
block and replace the `ota_netlist` assignment below with
`ota_netlist="$PDK_ROOT/$PDK/examples/analog/netlist/ota5t.spice"`.

<!-- guide: schematic-ac -->
```sh
ota_bench() (
  bench_tmp=$(mktemp "$2/.bench.XXXXXX") || return
  trap 'rm -f -- "$bench_tmp"' EXIT
  python - "$1" "$PDK_ROOT/$PDK/libs.tech/ngspice" > "$bench_tmp" <<'PYTHON' || return
import sys
from pathlib import Path
from examples.analog.sim.benches import deck

circuit = Path(sys.argv[1]).read_text()
bench, _ = deck("ota5t_ac", circuit, library_dir=sys.argv[2])
print(bench, end="")
PYTHON
  mv -f -- "$bench_tmp" "$2/bench.cir" || return
  trap - EXIT
  cd "$2" && ngspice -n -b bench.cir
)
ota_netlist=build/ota-flow/OTA5T.spice
ota_bench "$ota_netlist" build/ota-flow/schematic
```

The schematic run writes `build/ota-flow/schematic/wave.dat`. It gives
frequency in Hz and the real and imaginary parts of the voltage gain.

## Write the layout GDS

<!-- guide: gds -->
```sh
python -m examples.analog.layout.build ota5t build/ota-flow/ota5t.gds
```

Open `build/ota-flow/ota5t.gds` in KLayout to inspect the `OTA5T` cell.

## Check the design rules

Run DRC and LVS from the checkout root. Both commands use the checkout's
`tech/` rules, and LVS also uses its `devices/` definitions to interpret the
schematic. The layout command above uses the checkout's technology files too.

<!-- guide: drc -->
```sh
python tools/zpdk45_drc.py --layout build/ota-flow/ota5t.gds --top OTA5T \
  --report build/ota-flow/ota5t.lyrdb
```

Expect `DRC: 0 violations, 30 warnings`. The warnings are metal density
markers. Open `build/ota-flow/ota5t.lyrdb` in KLayout with the GDS to see them.
With the pinned tools, DRC took about four seconds on the inverter example.
Use `--timeout SECONDS` to limit each tool invocation.

## Compare layout and schematic

LVS reads the netlist selected for the schematic simulation. It checks any
library names and sections in that netlist against
`libs.tech/klayout/lvs/library_selectors.json` in the selected kit.
Set both `PDK_ROOT` and `PDK` to select an installation, or leave both unset
to use the checkout's `build/pdk`. LVS compares the connections and drawn
devices without loading the simulation models. If LVS cannot read the list,
check the kit path it prints against your installation.
[LVS exit codes](exit-codes.md#lvs-exit-code-2)

<!-- guide: lvs -->
```sh
python tools/zpdk45_lvs.py --layout build/ota-flow/ota5t.gds --cell OTA5T \
  --netlist "$ota_netlist" --report build/ota-flow/ota5t.lvsdb
```

Expect `LVS: match (connectivity and drawn device parameters)`. The comparison writes
`build/ota-flow/ota5t.lvsdb`. KLayout performs this comparison for both
`--netlist` (SPICE) and `--reference` (JSON). For routed digital designs,
`--routed-netlist` uses netgen to compare MOS connectivity and exact W, L
and NF. Both modes exclude diffusion areas and perimeters. See the
[LVS limits](../limits.md#layout-versus-schematic-lvs).

For a top that wires a routed digital block to analog blocks or pad devices,
give KLayout the assembled GDS and one CDL file containing the top and its
block definitions. For a layout named `chip.gds`, run
`python tools/zpdk45_lvs.py --layout chip.gds --mixed-netlist chip.cdl --cell TOP --report chip.lvsdb`.
The block calls use positional pins. A bus bit such as `q[0]` keeps the spelling from the routed CDL.

In the layout top, label each top port and each net wired directly in the top,
including wires between blocks. Match the spelling and case in the top CDL.
LVS ignores other top labels. Labels on one net can repeat. Each required
name must identify exactly one physical net, and different top nets need
separate conductors. In a hierarchical GDS, labels
inside a child cell are local. In a flat GDS, use a top net's name only on
that net. Nets private to a block need no labels. The report uses the top net
names from your CDL. A missing or misplaced required label gives exit 1.
The net names appear only in the report file. Mixed LVS ignores `--netgen`
and `--netgen-setup`.

KLayout matches the private nets by their device connections. LVS checks the
terminal connections and exact drawn parameters together under that match.
It can detect a wire cut between blocks, a short into a block, or exchanged
pins that change the circuit. It cannot distinguish moves along one net,
a consistent rename in layout and CDL, exchanges of equivalent terminals
(such as MOS source and drain), or electrically identical unlabeled branches
whose exchange leaves every labeled top connection and device value the same.
Block boundaries and physical placement are outside this electrical comparison.

Count identical transistors in parallel on the same four nets across the
whole top, including those inside blocks. More than 100 in the mixed CDL
gives `OUT_OF_RANGE: M` (exit 2).

LVS took about four seconds on the inverter example with the pinned tools.
Use `--timeout SECONDS` to limit each tool invocation. A KLayout timeout
gives `KLayout application could not run` (exit 2).

In all LVS modes the p-substrate provides no electrical connection.
Separately drawn p-wells in two ground domains stay on separate nets
unless a conductor joins them.

## Extract parasitics

<!-- guide: extraction -->
```sh
python tools/zpdk45_pex.py --layout build/ota-flow/ota5t.gds \
  --design examples/analog/design/ota5t.json --output build/ota-flow/ota5t-extracted.spice
```

The command prints a JSON report with `refusals` equal to `0`. It writes the
extended subcircuit to `build/ota-flow/ota5t-extracted.spice` with metal and via
resistors and wire capacitors. The command has been checked on the inverter,
current mirror and OTA layouts and requires the matching design data. See the
[extraction limits](../limits.md#parasitic-extraction).

With two jobs and the pinned tools, extraction took about 27 seconds on
the inverter with a fresh set of section solves. Use `--timeout SECONDS`
to limit each tool invocation.

## Simulate the extracted circuit

The `ota_bench` function uses a Python helper from the checkout root to wrap
the extracted netlist, and there is no separate command for this step yet.

<!-- guide: extracted-ac -->
```sh
ota_bench build/ota-flow/ota5t-extracted.spice build/ota-flow/extracted
```

Compare `build/ota-flow/extracted/wave.dat` with the schematic waveform.
The gain in dB is 20 times the base-10 logarithm of the gain magnitude.
Unity-gain frequency is interpolated at the first downward 0 dB crossing on
a logarithmic frequency scale. The bench drives `INP` with `INN` AC-grounded.
For the schematic current-mirror OTA, the unity-feedback return loop through
`INN` gives a phase margin of 83.7 degrees when measured by series injection
at the loop break, as in the [regulator bench](ldo.md).

The “Phase margin” row reports the non-inverting forward-path transfer phase proxy
in both circuit views. It is 180 degrees plus the unwrapped phase at the
unity-gain crossing.

| Measurement | Schematic | Extracted | Absolute allowance |
| --- | ---: | ---: | ---: |
| Gain at 1 Hz (dB) | 35.69 | 35.67 | 0.01 |
| Unity-gain frequency (MHz) | 535 | 298 | 1 |
| Phase margin (degrees) | 58.40 | 58.47 | 0.02 |

Wire and via resistance slightly reduce the gain at 1 Hz. The extra capacitance
loads the OTA nodes and lowers the unity-gain frequency, while the phase proxy
stays close to 58 degrees. The allowances reflect the displayed precision of
these project measurements.

For the inverter and current mirror, use `INV.sch` or `MIRROR.sch` and the
`inv` or `mirror` layout. See the [analog examples](../../examples/analog/README.md)
for their DC and transient benches.

With kit 1.4, you can also compare an inverter schematic against wire RC
extracted from your own saved layout. [Run the same transient bench before and after extraction][transient-bench].
The [regulator example](ldo.md) compares the two circuit views at three
transistor and temperature points and three wire corners.

[transient-bench]: ../../generators/pex/layout_rc_USAGE.md#compare-the-schematic-and-extracted-waveforms
