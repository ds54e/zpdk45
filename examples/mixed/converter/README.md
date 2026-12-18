<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Four-bit single-slope converter

ZPDK45 is predictive and has no silicon validation.

The single-supply converter is described below. See the
[compact dual-domain die](#compact-dual-domain-die) for layout, extraction
and simulation of the dual-domain converter.

The comparator raises an internal signal when an external rising ramp passes
the input voltage. The controller samples that signal on the clock and
returns a four-bit count. The pin map gives the pad instance and plate for
every external pin, and the net at every pad and block terminal. The plate
and core contact of an analog or supply pad share one electrical terminal.
[Block and pad connections](connections.toml)

| External pins | Pad | Use |
| --- | --- | --- |
| `vdd`, `vss` | IO_VDD, IO_VSS | 1.0 V supply and ground |
| `vin`, `vramp` | IO_ANA | Held input voltage and external rising ramp |
| `ibias` | IO_ANA | External 10 µA current into the comparator bias pin |
| `clk`, `rst_n`, `start` | IO_IN | Running clock, active-low reset and conversion request |
| `ramp_en`, `done` | IO_OUT | Start the external ramp and signal completion |
| `data0` through `data3` | IO_OUT | Conversion result, least significant bit first |

Hold reset low across at least three rising edges. After release, allow two
rising edges before pulsing `start` for one rising edge while idle. Count
that start edge as edge 0. It clears the data and `done` and raises
`ramp_en`. A comparator rise just after edge *k* passes through two
sampling flip-flops and gives code *k* + 2. The controller lowers
`ramp_en` and raises `done` one edge after the returned count, up to the
timeout at edge 15. A comparator level already sampled high before start
gives code 0 at edge 1. Timeout gives code 15. The result holds until a
new start or reset. [Controller timing](../../digital/ramp_ctrl/README.md)

The simulation uses 0.55–0.95 V because the comparator produced one rising
trip and reached both logic rails across that range at typical, 27 °C.
Lower inputs have larger trip error. Higher inputs leave less headroom
below the 1 V ramp ceiling. [Comparator measurements](../../../docs/limits.md#analog-examples)

At typical, this ramp and clock can give codes 3 through 14 and
timeout code 15 (at or above range). The timeout region starts at about
0.92 V and includes the 0.95 V end point.

Each conversion uses ideal wires, installed transistor and pad netlists,
an ideal shared 1.0 V supply, 2 pF on each of the six output pads and an
ideal external ramp starting at 0.53 V. The ramp rises at 12.5 mV/ns with
`ramp_en` high. The 2.5 ns bench clock gives this ramp time to reach
0.95 V before the controller times out. The controller's timing constraints
use a 2 ns clock. These are project bench and design values. The simulator
takes steps of at most 10 ps.

The check requires the idle ramp to be within 1 µV of 0.53 V. It predicts
ramp equality from the time `ramp_en` crosses 50% at the pad plus the time
it takes the specified slope to go from 0.53 V to the input voltage. The
measured equality must be within 100 ps of that prediction, allowing for
the finite rise time of the loaded enable pad.

The predicted equality sets the earliest code. The comparator must trip
within one clock period after measured equality, which can shift the
code by one. The check reads the comparator's 50% crossing against the
buffered rising clock edge. It allows both capture cycles only from 40 ps
before through 10 ps after that edge. The typical DFF_X1 Liberty table gives
up to 36.5 ps of setup for rising data and negative hold times. The check
rounds up the setup window and allows one simulation step after the edge.
It reads the loaded output pads three quarters of a cycle after each edge.

In one typical simulation at the 0.8577 V input, the comparator tripped
about 11 ps before the buffered rising edge and exercised the two-code
allowance. The check uses the measured timing on each run to decide
whether to allow one code or two.

An idle-high comparator can indicate reversed inputs or a missing external
bias source. Both faults can produce the polarity diagnostic.

The full mixed check runs the conversions and the die checks together.
Run it from the checkout root with the pinned tools selected. It requires
the kit at the checkout's `build/pdk`, even if `PDK_ROOT` and `PDK` point
to a kit elsewhere.

```sh
make pdk
python checks/mixed/check.py --out build/mixed.json
```

The result records each conversion and the layout checks. Each run keeps
its assembler input (`die.json`), independent netlist (`schematic.cdl`),
layout (`die/top.gds`) and native reports under `build/checks/mixed/run-*/`.
The pre-layout transients give no linearity, noise, metastability or
speed specification.

## Slow and fast corners

The 2.5 ns clock and ramp settings were chosen at typical. A separate part
of the mixed check uses the same ten inputs, mapped circuit, ramp, clock,
2 pF output loads and 1.0 V supply at the slow transistor corner (125 °C)
and fast transistor corner (−40 °C).

The check reads the code and `done` on the pads three quarters of a cycle
after each buffered clock edge. The start edge is edge 0. Completion means
`done` asserted and the code could be read, including for code 15 at timeout.
The comparator delay runs from the first rising ramp crossing of the input
voltage to the first rising comparator output crossing of 0.5 V. A negative
delay means the comparator crossed first. A dash marks a missing observation.
The corner measurements are descriptive. This table uses the 4.5 library.
The [5.0 corner record](corners-v50.toml) gives the readings for the
5.0 library.

<!-- corner table -->
| Input (V) | Slow code | Slow done edge | Slow delay (ps) | Slow completed | Fast code | Fast done edge | Fast delay (ps) | Fast completed |
| ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | --- |
| 0.55 | 3 | 4 | 1609.6 | Yes | 3 | 4 | 1499.0 | Yes |
| 0.625 | 5 | 6 | 1296.1 | Yes | 5 | 6 | 1177.1 | Yes |
| 0.7 | 8 | 9 | 1036.8 | Yes | 8 | 9 | 985.7 | Yes |
| 0.775 | 10 | 11 | 798.8 | Yes | 10 | 11 | 843.5 | Yes |
| 0.85 | 12 | 13 | 511.7 | Yes | 12 | 13 | 693.6 | Yes |
| 0.8577 | 12 | 13 | 473.4 | Yes | 12 | 13 | 676.3 | Yes |
| 0.875 | 13 | 14 | 366.5 | Yes | 13 | 14 | 628.5 | Yes |
| 0.91 | 14 | 15 | 174.6 | Yes | 14 | 15 | 575.5 | Yes |
| 0.93 | 15 | 15 | 20.4 | Yes | 15 | 15 | 565.5 | Yes |
| 0.95 | 15 | 15 | -100.4 | Yes | 15 | 15 | 657.2 | Yes |
<!-- end corner table -->

The run directory contains `corner-measurements.json` and
`corner-measurements.md`. The mixed check requires all 20 corner conversions
to complete and match the record for the installed kit, with delay compared to one decimal
place in picoseconds. An incomplete conversion stays in the report with its
input, any readings available and the reason it failed to complete.
[Published corner record](corners.toml) · [Refresh the measurements](#refresh-the-measurement-records)

## Die layout

The 480 × 300 µm die has 24 top-level instances, including 14 pads.
The layout builder reads the comparator design. The conversion check uses
the mapped controller, and the layout uses the routed GDS and CDL from the
same public flow run.
The die description binds their pins using the nets in `connections.toml`.
Each analog and logic pad carries its external pin name on the metal10 plate.
The supply plates carry their rail names.
A logic pad's buffered core signal has a separate net name.
[Placement and routes](layout.py) · [Independent top schematic](schematic.cdl)

| Side | Direction from slot 0 | Pins in slot order |
| --- | --- | --- |
| West | Bottom to top | vin, vramp, vdd |
| North | Left to right | vss, clk, data0, data1, data2, data3 |
| South | Right to left | done, rst_n, start, ramp_en, filler, ibias |
| East | Top to bottom | filler, filler, filler |

### Build and check the die

From the checkout root, select the pinned tools and export `PDK_ROOT` as
the absolute parent of the installed kit and `PDK` as the kit's directory name.
[Build and select a kit](../../../docs/guide/install.md#build-the-kit)

The commands create a fresh work directory under `build/` and run only the
layout flow. Keep `flow/merged.gds` and `flow/routed.cdl` from the same
controller run. The die description reads both files along with the
[comparator package](../../analog/README.md#comparator-package) GDS and CDL
relative to `die.json`. The package build checks that its circuit matches
the installed comparator SPICE file used for the transient simulation.

<!-- guide: converter-die -->
```sh
(
set -eu
checkout=$(pwd -P)
mkdir -p "$checkout/build"
work=$(mktemp -d "$checkout/build/converter-die-XXXXXX")
cd "$work"

rtl="$checkout/examples/digital/ramp_ctrl"
python "$checkout/tools/zpdk45_flow.py" --pdk "$PDK_ROOT/$PDK" \
  --top ramp_ctrl --verilog "$rtl/ramp_ctrl.v" --sdc "$rtl/ramp_ctrl.sdc" \
  --hold-dont-touch reset_sample --hold-dont-touch cmp_sample --out flow

PYTHONPATH="$checkout" python -m examples.analog.comparator_package --kit "$PDK_ROOT/$PDK" --out .
PYTHONPATH="$checkout" python - <<'PY'
import os
from pathlib import Path

from checks.common import write_json
from checks.mixed.converter import connections
from examples.mixed.converter.layout import controller_access, description

kit = Path(os.environ['PDK_ROOT']) / os.environ['PDK']
ports = controller_access(Path.cwd(), kit)
write_json('die.json', description(connections(), controller_ports=ports))
PY

cat "$checkout/examples/mixed/converter/schematic.cdl" comparator.cdl flow/routed.cdl \
  "$PDK_ROOT/$PDK/libs.ref/zpdk45_io/cdl/zpdk45_io.cdl" > schematic.cdl
python "$checkout/tools/zpdk45_top.py" die.json --pdk "$PDK_ROOT/$PDK" \
  --out die --reference schematic.cdl
python "$checkout/tools/zpdk45_drc.py" --layout die/top.gds --top CONVERTER \
  --report die/drc.lyrdb
python "$checkout/tools/zpdk45_lvs.py" --layout die/top.gds --mixed-netlist die/top.cdl \
  --cell CONVERTER --report die/generated.lvsdb
printf 'Die files and reports are in %s\n' "$work"
)
```

The assembler compares the GDS with `schematic.cdl`, which starts with the
hand-written top schematic, and writes `die/top.lvsdb`. The last command
compares the same GDS with the assembler's `die/top.cdl`. Both comparisons
should report a match. DRC should report zero violations and list density
warnings separately in its summary and `die/drc.lyrdb`.

The full mixed check also compares each named pad's position and orientation
with the pin plan and reads back the instances from GDS.

With the 6.0 controller, the 480 × 300 µm die has 24 top-level instances, including 14 pads.
Whole-die DRC found zero violations and 433 density warnings. Both LVS
comparisons matched 730 MOSFETs and 24 clamp diodes.

With the 5.0 controller, the 480 × 300 µm die has 24 top-level instances, including 14 pads.
Whole-die DRC found zero violations and 433 density warnings. Both LVS
comparisons matched 722 MOSFETs and 24 clamp diodes.

With the 4.5 controller, whole-die DRC found zero violations and 433 density
warnings. Both LVS comparisons matched 672 MOSFETs and 24 clamp diodes.
The comparisons checked connectivity and drawn device
parameters against the hand-written top schematic and the assembler's CDL. The controller's
ten added signal and clock buffers account for the 40 extra MOSFETs
beyond the 632 in the simulation.

These wall times and peak resident memory figures were observed in one
four-process run on the project's machine. The comparison with the
hand-written schematic includes assembly.

| Whole-die operation | Wall time (s) | Peak RSS (KiB) |
| --- | ---: | ---: |
| DRC | 10.687 | 439024 |
| Assembly and LVS against the hand-written schematic | 4.764 | 436728 |
| LVS against the generated CDL | 4.595 | 436532 |

In one run, removing one via level on comparator VDD split its eight
transistor terminals from the other 581 on that rail. Rotating the
controller within its footprint disconnected its clock and comparator
signal. With the pads fixed, exchanging the routes to the comparator
inputs paired the physical input with the schematic ramp and vice versa.
In a separate layout, the
two routes were exchanged at the pad ends. The metal10 labels stayed at
their original slots. LVS paired port `vin` with `vramp` and vice versa,
and all devices still matched. All four changes failed LVS against the
hand-written schematic. Both exchanged layouts matched their own generated CDL.
The supply-pad count against the hand-written schematic rejected a second
power pad in the ground slot. Connectivity and devices still matched.

## Supply drop

A separate current measurement uses the routed controller CDL in the ten
typical converter decks. It adds one lumped capacitor on the comparator
output and one on each of the six controller outputs before the pad
buffer. Each capacitor sums the segment lengths multiplied by the nominal
capacitance per unit length of their metal layers. The external pad loads
remain in the decks. Zero-volt probes at the four block supply pins and
on the two pad-ring rails measure the magnitude of the time average and
the largest instantaneous magnitude over 0–60.5 ns. The table rounds the
largest reading of each kind up to a whole µA. Each rail has a separate
top wire from the supply pad's core contact to each block.

The [6.0 current record](currents-v60.toml) gives peak VDD current bounds of
100 µA at the comparator and 1,066 µA at the controller. With both peaks
coincident, the comparator VDD drop is 2.125 mV along the top route and
4.028 mV across the shared pad landing, for 6.153 mV from plate to block.

The table below uses the [4.5 current measurements and path resistances](currents.toml).
The [5.0 current record](currents-v50.toml) uses routed pins on the south and
west edges of the controller and the corresponding wire loads.

<!-- supply table -->
| Block and rail | Average / peak bound (µA) | Wire + via (Ω) | Top average / peak (mV) | Plate to block average / peak (mV) |
| --- | ---: | ---: | ---: | ---: |
| Comparator VDD | 11 / 123 | 14.246 + 9.3 | 0.259 / 2.900 | 0.360 / 5.930 |
| Comparator VSS | 21 / 57 | 32.023 + 11.0 | 0.903 / 2.452 | 1.037 / 5.759 |
| Controller VDD | 18 / 754 | 11.319 + 14.0 | 0.456 / 19.090 | 0.556 / 22.120 |
| Controller VSS | 16 / 862 | 17.465 + 21.0 | 0.615 / 33.157 | 0.749 / 36.464 |

The VDD/VSS resistances from plate to the full core contact are 3.240/3.140 Ω,
and from plate to ring rail they are 1.885/1.914 Ω.
The smaller route landings give shared resistance bounds of 3.454/3.598 Ω.

The supply drop budgets cover the block currents and are project values.
From the plate to each block, average drops and comparator peak drops stay
below 20% of a code (6.25 mV). Controller peak drops stay below 50 mV.
<!-- end supply table -->

VDD uses metal1 and metal7 at eight times their minimum widths (0.52
and 3.20 µm). Each via level has eight parallel cuts in 6.0 and six
in earlier releases. The controller's
VDD branch jogs above the controller to clear its metal1. VSS uses the
same layers at four times their minimum widths (0.26 and 1.60 µm), with
four parallel cuts at each level. The nominal minimum-width resistances
are 5.846154 Ω/µm on metal1 and 0.1875 Ω/µm on metal7. Single cuts on via1
through via6 are 6, 5, 5, 3, 3 and 3 Ω respectively. The check divides
the metal resistance by the width multiple and each via resistance by
the number of cuts. It sums the path resistances and multiplies the total
by the block current.

The plate-to-block columns include the wide metal9 strap and parallel
via cuts in each installed supply cell. Both top wires still land at
the centre of the 14.24 µm metal1 contact. The pad estimate uses the
metal1 overlap of each route with that contact and applies the larger
resistance on each rail to both blocks' current bounds, assuming
coincident peaks. The estimates use ideal-supply currents and treat each
plate as an ideal contact. The paths end at the supply pins of the two blocks.

<!-- io supply -->
Across the ten inputs, the pad cells draw up to
203/37 µA on average and 10560/4807 µA at peak (VDD/VSS), rounded up to whole µA. The peaks come mostly from the output pads charging
and discharging their 2 pF loads during the 60.5 ns run.
These currents apply only to this test bench.

For pad-cell currents, the resistance from each plate to the full core
contact bounds the transfer from the ring rail. The pad cells add up to
0.658/0.116 mV on average and 34.218/15.095 mV at peak.
For the block currents, the larger of the two route-landing resistances
on each rail bounds the shared drop. Adding both contributions gives
0.758/0.249 mV on average and 37.248/18.402 mV if the peaks coincide.
The bounds are shown to the nearest 0.001 mV.

The comparator and controller share the path from each plate to its core
contact, where their wires branch. Both see the added pad-cell drop at
their supplies on top of their plate-to-block drops. The budgets
above cover only the block currents. The pad-cell drops have no budget.
<!-- end io supply -->

### Refresh the measurement records

To repeat the current measurement, use the directory containing `die.json`,
`die/placement.json`, `comparator.cdl` and `flow/routed.cdl` from a mixed
check as `$run`. With the 5.0 kit, set the output to
`examples/mixed/converter/currents-v50.toml`. With 6.0, use
`examples/mixed/converter/currents-v60.toml`. These commands refresh the 4.5
record and the table above.

```sh
python -m examples.mixed.converter.measure_currents "$run" --out examples/mixed/converter/currents.toml
python -m examples.mixed.converter.supply_budget
```

To refresh the corner record, select the kit used for the run and use the
JSON written by the mixed check's `--out` option. The command accepts a
result that reported a difference from the published record. For 4.5, it
also refreshes the corner table above.

```sh
python -m examples.mixed.converter.refresh_corners build/mixed.json
```

After refreshing either record, regenerate the published limits.

```sh
python -m models.fit.limits
```

## Analog wire load

| Wire | M1 length (µm) | Other metal and length (µm) | Estimated wire load (fF) | Margin below pad load (fF) |
| --- | ---: | --- | ---: | ---: |
| VIN | 6.5025 | M5, 27.470 | 2.563 | 1.453 |
| VRAMP | 6.5025 | M6, 28.530 | 2.640 | 1.376 |

The isolated minimum-width wire estimates use 0.087324 fF/µm on M1 and
0.072632 fF/µm on M5 and M6. The two clamp junctions on each analog pad
already load the ideal voltage source in the simulation. Each junction
has 2 µm² area and 6 µm perimeter. Evaluating area and sidewall
capacitance at 1 V reverse bias for both junctions gives a lower bound
of 4.016 fF per pad throughout 0–1 V at 27 °C. Wire capacitance adds to
the device load. The simulation assigns no separate input-wire load.

Die-level post-layout simulation and top-wire extraction are outside the
scope of the 480 × 300 µm die. The cmp wire runs beside the ramp wire, and
the bias wire runs beside the input wire. The estimates omit this coupling
and via capacitance.
Density warnings remain. The example makes no ESD protection or bonding
qualification claim.

## Compact dual-domain die

The source tree also includes a 720 × 600 µm dual-domain die with a compact
two-row comparator, separate 1.0 V core and 1.8 V IO supplies and grounds,
and conditioned signal pads and level shifters. The source-tree tool checks
the layout, extracts die parasitics, checks controller timing and simulates
conversion with a behavioral ramp.

From the source-tree root with the pinned tools, build the kit and run the
recorded typical-RC slice at 0.550 V and 0.625 V. Use a new
output directory for each run.

```sh
make pdk
python tools/converter_closure.py run --pdk build/pdk --out build/converter-closure \
  --vin-slice 0/5 --pex-corners typ
python tools/converter_closure.py verify --closure build/converter-closure
```

Only 0.550 V and 0.625 V passed on the extracted die at the typical wire
corner (`typ`), returning codes 7 and 9, respectively. In the pre-layout
single-supply converter simulations, both slow and fast corners returned
codes 3 and 5 at the same inputs. The full ten-input sweep
(`--vin-slice 0/1 --pex-corners typ`) exited with status 1. At 0.70 V and
0.775 V the core reached codes 11 and 14, respectively, but `pad_done` had
an unsettled logic level at 65.5 ns. At 0.85, 0.8577, 0.875 and 0.91 V the
converter timed out at code 15 because the ramp started about 10.6 ns
after the start edge. At 0.93 V and 0.95 V the core reached code 15 and
`pad_done` failed the same logic-level check at 65.5 ns.
[Converter limits](../../../docs/limits.md)

## Substrate isolation floorplan

The comparator and the controller sit in one pwell tub inside a deep n-well
(GDS `34/0`, layer `dnwell_iso`) and an unbroken nwell ring. Their body taps carry the
core ground `VSSC`, as in `dual_domain_die.py`. The IO ring taps (`VSSIO`) stay
on the common substrate. A layout check traces each body tap through contacts
and metal to its net label. It merges the p-type regions from the geometry (the
pwell, the deep n-well interior that nwell leaves open, and the substrate just
outside each deep n-well edge) and fails when two ground names share one
region; two p-type regions inside one deep n-well (split by an nwell bar) are
separate regions. The layer and the rules `PRJ.DNW34.1` to `PRJ.DNW34.3` are
read from `tech/dnwell_erc.json`. Separate rules report a ring gap, a pwell over the ring, a pwell across
the deep n-well edge and a narrow deep n-well. A notch that leaves the ring
closed is a ring finding only. A cut through the whole ring is a ring finding
and a `VSSC`/`VSSIO` short. As controls the check also cuts the ring of the first
tub, clear of every other tub and its ring halo even where nwell rings are joined,
and removes the deep n-well. Each control must show exactly its expected findings, with
repeats and ring gap boxes kept, and one tub fewer must stay isolated; an extra finding fails it. Boxes are in
nanometres for any database unit, including the kit's 0.5 nm.
The script writes this floorplan and a second copy without the deep n-well,
which must fail with the `VSSC`/`VSSIO` short. The positions are project values
for a floorplan, not the routed die.

```sh
mkdir build/substrate-isolation
python examples/mixed/converter/substrate_isolation.py --out build/substrate-isolation
python examples/mixed/converter/substrate_isolation.py --out build/substrate-isolation \
  --gds my_layout.gds   # writes receipt.json for any saved layout
```

The deep n-well layer and its rules are in `tech/dnwell_erc.json`, a release 5.0
overlay. They are not part of the installed 4.5 kit.
