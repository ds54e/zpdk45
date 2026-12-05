# Analog examples

The inverter, NMOS current mirror, five-transistor OTA and comparator each
have a design file in the source checkout's `examples/analog/design/`. The OTA
also has a diode-connected bias transistor, for six devices in total. Sizes,
supply, stimuli and acceptance bounds are project values. These predictive
examples have no silicon comparison or manufacturing or sign-off use.

`make pdk` installs the generated Xschem schematics, guarded transistor
netlists, simulation decks and canonical layout geometry in the kit's
`examples/analog/` directory.
The layouts compose the kit's MOS, tap and via PCells. Every device
has one finger and one drawn copy. The spacious routing is intended for
inspection, with no area or matching-performance claim. Net labels and pins
attach to metal2 buses using the layer purposes in `tech/`.

Use the pinned tool environment for GDS output, for example:

```sh
"$TOOLS_PREFIX/bin/python" -m examples.analog.layout.build inv build/inv.gds
```

Replace `inv` with `mirror`, `ota5t` or `comparator` for the other designs.
The top cells in GDS are `INV`, `MIRROR`, `OTA5T` and `COMPARATOR`. The
layout JSON records the geometry. Generating GDS requires the pinned KLayout
Python package. `make check` writes and checks all four GDS layouts under
`build/checks/examples/`.

Set `PDK_ROOT` to the absolute parent directory of the installed kit and
`PDK` to the kit's directory name. Use its new parent and name if you move
or rename it. To netlist a generated schematic, run Xschem with
`$PDK_ROOT/$PDK/examples/analog/schematic/xschemrc`. That configuration selects
a subcircuit top level and finds the example port symbol and the installed
device symbols. Device symbols use the guarded `nfet_core_x` and
`pfet_core_x` subcircuits. Exactly one transistor selector and one passive
selector are present. The typical transistor section is `tt` in
`zpdk45_mc.lib`. Shifted corners use `zpdk45_corner.lib`. Passive selection
stays `typ`.

Start in a writable directory outside the installed kit. The following
commands run the installed inverter DC deck in a new directory there.
The `-n` option skips your ngspice startup file so its commands cannot alter
the deck.

```sh
(
  kit_dir=$(cd -P -- "$PDK_ROOT/$PDK" && pwd -P) || exit
  work_dir=$(pwd -P) || exit
  case "$work_dir/" in
    "${kit_dir%/}/"*)
      printf '%s\n' 'Start in a writable directory outside the installed kit.' >&2
      exit 1
      ;;
  esac

  bench=inv_dc
  mkdir -p build/analog-runs &&
  run_dir=$(mktemp -d "$work_dir/build/analog-runs/$bench.XXXXXX") &&
  sim_dir="$run_dir/examples/analog/sim" &&
  mkdir -p "$sim_dir" &&
  cd "$sim_dir" &&
  printf 'Run directory: %s\n' "$sim_dir" &&
  "$TOOLS_PREFIX/bin/ngspice" -n -b "$kit_dir/examples/analog/sim/$bench.cir"
)
```

Set `bench` to another installed deck's filename without the `.cir` suffix
to run that deck. The pinned ngspice checks relative library paths from its
working directory first, then from the installed deck's directory. The
`examples/analog/sim` subdirectory keeps the first lookup inside the new
run, so ngspice loads the selected kit's libraries. A copy of just `sim/`
loses the path from the deck to `libs.tech/ngspice`. Each invocation writes
its own `wave.dat` in the printed directory, so concurrent runs keep
separate waveforms.

The native check compares the installed netlists with the Xschem output.
It verifies that each installed deck contains its netlist unchanged and runs
every installed deck at the typical corner and 27 °C. Every measurement
from the two simulation paths must agree within 1e-9 relative. The check
runs DRC and LVS and reports density warnings separately. It detects
deliberate spacing, open, swapped-connection, changed-size and wrong
expected-current faults. It also catches exchanged comparator inputs, a
removed restoring inverter and lost bias. Its report is in `docs/status.md`.

## Simulation conditions and limits

All benches use a 1 V supply with the following project sampling choices.

| Bench | Conditions |
| --- | --- |
| Inverter DC | Input 0–1 V, 5 mV steps |
| Inverter transient | 20 ps pulse edges, 2 ns period, 8 ns observation, 10 fF ideal load, maximum step 5 ps |
| Mirror DC | 10 µA bias current, output 0–1 V, 5 mV steps |
| OTA operating point | 10 µA bias, 0.6 V input, DC unity feedback |
| OTA AC | 1 Hz–100 GHz, 20 points per decade, 10 fF ideal load; DC feedback through an ideal 1 GH inductor and AC grounding through an ideal 1 F capacitor |
| OTA DC | Positive input 0–1 V, 5 mV steps; negative input 0.6 V, bias 10 µA, load 10 fF |

At the typical corner and 27 °C, the project bounds require inverter
outputs of at least 0.9 V at low input and at most 0.1 V at high input,
strictly non-increasing DC output, positive mirror current at 0.5 V, and
OTA operating-point nodes within −1 mV to 1.001 V. Finite data and the
sampling grids are checked in every bench.

The inverter's strict DC monotonicity criterion has a known failure near the
rails. The checker retains that criterion without a numerical allowance;
`checks/examples/expected.json` records its outcome and measured upturn.
A change from pass to fail or fail to pass makes the typical check fail.
See `docs/limits.md` for the generated user-facing limitation.

Switching voltage, individual and mean 50% propagation delays, mirror current
ratio, OTA node voltages, gain at 1 Hz, first downward unity-gain crossing and
phase margin are descriptive measurements. No performance bounds are added;
an absent crossing is reported as unavailable.

A separate set covers tt, ss, ff, fs and sf at −40, 27 and 125 °C. It reports
the same criteria and all measurements in
`build/checks/examples/measurements.json`. The project bounds apply
only at the typical corner and 27 °C; the additional conditions do not claim corner qualification.
The set includes the comparator ramp benches. The comparator DC sweeps
run at the typical corner and 27 °C.
Post-layout extraction and simulation are outside these examples' current
checks. Ideal bench components do not validate passive device models.

## Comparator

<!-- Begin generated comparator measurements -->

The comparator raises a logic signal as a rising ramp passes the input in a
4-bit single-slope converter. It has no hysteresis, offset trim or silicon
comparison.

The chosen input range is 0.55–0.95 V at a 1 V supply. The example is accepted
at the typical corner and 27 °C only. With a 6.2 fF load, the ramp crossed
that range in 32 ns. All 41 inputs sampled at 10 mV intervals produced one
rising transition and reached valid logic levels.

The chosen range leaves margin at both ends. In the same ramp bench with 1 mV
input steps, the total trip error rose from 24.98 mV at 0.494 V to 25.10 mV at
0.493 V, beyond the 25 mV bound. At the high end, the output reached 0.913 V
at 0.987 V. At 0.988 V, the ramp ceiling of 1 V left too little headroom for a
valid high, and the output reached only 0.881 V.

The DC sweep used 0.1 mV ramp voltage steps and measured static offsets of
−0.61, +0.13, +3.05 mV at inputs of 0.55, 0.75, 0.95 V, respectively. The
static offset is the ramp voltage minus the input voltage at the output
midpoint in the DC sweep.

During the ramp, the voltage difference at the output midpoint includes static
offset and lag. At this slope of 12.5 mV/ns, the total equals the delay from
input equality multiplied by the slope. Across the chosen range, the total was
7.04–20.16 mV with a spread of 13.12 mV. The delay was 0.56–1.61 ns, with the
longest delay taking most of the controller’s 2 ns timing constraint. Lag
contributed 4.65–20.76 mV at the three DC test inputs.

The project limits require one rising transition, output levels within 10% of
each supply rail, and the magnitude and spread of the total trip error (static
offset plus lag) each within 25 mV (the ramp rise over the controller’s 2 ns
timing constraint).

The other corner and temperature runs recorded these cases.

- slow-slow (ss), −40 °C, input 0.55 V had total trip error +27.2 mV, beyond
  the 25 mV bound.
- fast-fast (ff), 125 °C, input 0.95 V had total trip error −38.6 mV, beyond
  the 25 mV bound.
- fast-slow (fs), −40 °C, input 0.95 V had no transition and the output stayed
  low (0.023 V at the end).
- fast-slow (fs), 125 °C, input 0.95 V had total trip error −39.1 mV, beyond
  the 25 mV bound.
- slow-fast (sf), −40 °C, input 0.55 V had total trip error +26.9 mV, beyond
  the 25 mV bound.

Apply the 10 µA bias current into `IBIAS` as for the OTA. The open-loop OTA
senses `VRAMP` and `VIN`, and two CMOS inverters drive `CMP`. The load
represents the `DFF_X1` data input and its wiring. The transient maximum time
step is 5 ps. Mean supply current includes the bias and is averaged over the
full ramp and both holds.

| VIN (V) | Total trip error (mV) | Delay (ns) | CMP low (µV) | CMP high (V) | Mean supply current (µA) |
| --- | --- | --- | --- | --- | --- |
| 0.55 | 20.16 | 1.61 | 10.75 | 0.999996 | 14.65 |
| 0.75 | 12.11 | 0.97 | 10.75 | 0.999996 | 14.90 |
| 0.95 | 7.70 | 0.62 | 10.75 | 0.999996 | 16.36 |

<!-- End generated comparator measurements -->

The full input sweep, boundary measurements and corner observations are in
`build/checks/examples/measurements.json`.

### Comparator package

From the source checkout, use the pinned tools and a selected installed kit.

```sh
"$TOOLS_PREFIX/bin/python" -m examples.analog.comparator_package \
  --kit "$PDK_ROOT/$PDK" --out build/comparator-package
```

Use `comparator.gds` for the drawn `COMPARATOR` cell, `comparator.lef` for
routing, and `comparator.cdl` for mixed LVS. To simulate, include
`comparator.spice` and load the selected kit model sections listed in
`manifest.json`. The CDL and SPICE files share the same positional
subcircuit, with terminals `VDD VSS VRAMP VIN IBIAS CMP`. Connect the rising
ramp to `VRAMP` and the held voltage to `VIN`.

Place the LEF macro in orientation N. Its placement point is the lower-left
corner of the boundary. Apply the LEF `ORIGIN` offset when placing the GDS
cell at that point. The six metal2 access windows admit a via to a
westbound metal3 track. Align the boundary to the track phases in
`manifest.json`. Routing obstructions cover occupied metal and cuts
outside the windows and carry the drawn widths where spacing depends on
width. The package adds no separate analog keepout because the example
has no characterized isolation distance.

The converter die recipe in the source checkout
(`examples/mixed/converter/README.md`) uses the package GDS and CDL.

To check the package with the pinned tools, run the comparator check in a fresh
directory.

```sh
mkdir -p build
work=$(mktemp -d build/comparator-check-XXXXXX)
"$TOOLS_PREFIX/bin/python" -m checks.mixed.check comparator-package \
  --kit "$PDK_ROOT/$PDK" --out "$work"
```
