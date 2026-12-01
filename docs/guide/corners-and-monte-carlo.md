<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Simulate corners, temperature and Monte Carlo mismatch

Sweep the input of a CMOS inverter from 0 to 1 V with a 1 V supply.
Measure the input voltage where the falling output crosses the input.
The table labels this loaded circuit's crossing as its switching point.
The nMOS and pMOS have widths of 400 nm and 800 nm and lengths of
100 nm. A poly resistor loads the output to ground. The transistor
netlist uses SPICE units. Enter the resistor's width and length in nm.
All dimensions are project values chosen for this exercise.

Run the commands in order in Bash from the checkout root after
[building the kit](install.md#build-the-kit).

## Select the model libraries

Use one transistor subcircuit section in each circuit. The checked
`nfet_core_x` and `pfet_core_x` instances use `tt` from `zpdk45_mc.lib`
for a typical run, or `ss`, `ff`, `fs` or `sf` from
`zpdk45_corner.lib` for a shifted corner. The first letter describes
the nMOS and the second the pMOS. The letters `s` and `f` mean slow
and fast.

If the circuit uses passives such as the poly resistor, also select one
section of `zpdk45_passive.lib`. The `measure.sh` script below sets the
passive section to `typ`. To compare passive sections, edit the script's
`.lib` line to replace `typ` with `low` or `high` and keep the transistor
section fixed. The passive sections vary the poly resistance by project
values. The resistor model also varies resistance with temperature.
For other devices, use the [model library table](reference/models.md) for
the kit version you selected.

When two transistor sections define the same subcircuit, ngspice keeps
the first definition and can still exit successfully. Check the log for
`Warning: redefinition of .subckt …, ignored`.

In this inverter, if you select both `typ` and `high`, ngspice warns and
uses the first section's resistor definition. The crossing matches that
section's single-section run. Look in `build/inverter-variation/<run>.log`
for `Warning: redefinition of .subckt res_poly, ignored`. Use one passive
section per run so the crossing comes from the section you intended.

Direct `nfet_core` and `pfet_core` model instances from `zpdk45.lib`
always stay at typical, including when loaded alongside shifted
subcircuits. See the [library selection rules](../limits.md#library-section-selection)
for how ngspice handles model definitions.

## Sweep global corners and temperature

The helper below writes a circuit and runs ngspice in batch mode.
It holds the supply at 1 V, uses `.temp` in degrees Celsius and measures
the crossing in a DC sweep with 1 mV steps. The loop prints one crossing
in volts per corner and temperature. A valid crossing is strictly between
0 and 1 V. If the crossing is missing, invalid or repeated, the sweep stops
and points to the run's log in `build/inverter-variation/`.

<!-- guide: inverter-corners -->
```sh
out=build/inverter-variation
mkdir -p "$out"
cat > "$out/inverter.spice" <<'SPICE'
VDD VDD 0 1
VIN IN 0 0
XN OUT IN 0 0 nfet_core_x w=400n l=100n nf=1 m=1
XP OUT IN VDD VDD pfet_core_x w=800n l=100n nf=1 m=1
XLOAD OUT 0 res_poly W=100 L=200000
SPICE

cat > "$out/measure.sh" <<'SH'
set -euo pipefail
library=$1
section=$2
temperature=$3
name=$4
seed=$5
models="$PDK_ROOT/$PDK/libs.tech/ngspice"
run="build/inverter-variation/$name"
cat > "$run.cir" <<SPICE
Resistively loaded CMOS inverter
.lib "$models/$library" $section
.lib "$models/zpdk45_passive.lib" typ
.include "$PWD/build/inverter-variation/inverter.spice"
.temp $temperature
.end
SPICE
cat > "$run-driver.cir" <<SPICE
Measure the inverter switching point
.control
setseed $seed
source $run.cir
dc VIN 0 1 0.001
meas dc trip_v WHEN v(out)=v(in) FALL=1
quit
.endc
.end
SPICE
if ! ngspice -n -b "$run-driver.cir" > "$run.log" 2>&1; then
  printf 'ngspice failed for %s (see %s)\n' "$name" "$run.log" >&2
  cat "$run.log" >&2
  exit 1
fi
LC_ALL=C awk '
  /^[[:space:]]*trip_v[[:space:]]*=/ {
    count++
    sub(/^[^=]*=[[:space:]]*/, "")
    sub(/[[:space:]]*$/, "")
    if ($0 ~ /^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?$/) {
      trip = $0
      volts = trip + 0
    }
  }
  END {
    if (count != 1 || !(volts > 0 && volts < 1)) exit 1
    print trip
  }
' "$run.log" || {
  printf 'Expected one switching point strictly between 0 and 1 V for %s (see %s)\n' \
    "$name" "$run.log" >&2
  exit 1
}
SH

(
  printf 'corner\ttemperature_c\ttrip_v\n'
  for corner in tt ss ff fs sf; do
    library=zpdk45_corner.lib
    if [ "$corner" = tt ]; then library=zpdk45_mc.lib; fi
    for temperature in -40 27 125; do
      trip=$(bash "$out/measure.sh" "$library" "$corner" "$temperature" \
        "$corner-$temperature" 1) || exit 1
      printf '%s\t%s\t%s\n' "$corner" "$temperature" "$trip"
    done
  done
)
```

Compare columns at a fixed corner for the effect of temperature.
Compare rows at a fixed temperature for the effect of changing the
transistor corner. The load's temperature coefficient also contributes
to the shifts across temperature. The table rounds the switching points
to the nearest millivolt.

| Corner | Switching point at −40 °C (mV) | At 27 °C (mV) | At 125 °C (mV) |
| --- | ---: | ---: | ---: |
| `tt` | 329 | 353 | 384 |
| `ss` | 306 | 330 | 364 |
| `ff` | 352 | 375 | 401 |
| `fs` | 306 | 330 | 360 |
| `sf` | 352 | 376 | 408 |

The crossing rises with temperature at each corner. At 27 °C, the poly
resistor load sets the crossing where the pMOS current nearly equals the
resistor current. A fast pMOS moves the crossing higher (`ff` and `sf`),
while changing the nMOS corner barely moves it. The table applies to this
loaded circuit only. An unloaded inverter needs its own sweep to find its
switching point.

The transistor corners shift thresholds by project values, with no
corner shifts in mobility, oxide thickness or resistance and no measured
process spread to support qualifying performance across corners.

Starting with kit 1.4, the inverter check runs the installed `inv_dc` bench at
15 project verification points. The corner letters refer to nMOS first and pMOS
second. These points exercise the two core threshold shifts at a fixed 1.0 V
supply with the passive library set to `typ`. Each run
records the actual simulated temperature, signed probe currents and inverter
sweep together. Run `python checks/examples/conditions/check.py --out
build/circuit-conditions.json` to find the results in that file. The verification
points use fixed shifts. The seeded mismatch recipe below draws random
offsets. The [regulator example](ldo.md) uses its own acceptance bands.

## Sample local mismatch

Select `tt_mc` from `zpdk45_mc.lib` in place of `tt` to add random
device-to-device offsets around the typical corner. For mismatch at a
shifted corner, use the corresponding `ss_mc`, `ff_mc`, `fs_mc` or
`sf_mc` section from the same library. Keep a single section selected
and hold the corner, temperature and passive section fixed while
changing the seed.

The helper sets the ngspice seed before it sources the circuit.
Keep the same seed and circuit to reproduce a draw. The example runs 16
seeds at 27 °C and writes the switching points in volts to
`build/inverter-variation/mismatch.tsv`.

In a mismatch section, `m=2` gives two parallel copies of the transistor
with independent mismatch draws. Their currents add, so doubling the
current from `m=1` can give a different result even with the same seed.
Changing `m` changes the number of copies in one circuit. Changing the
seed between runs draws new offsets for the same circuit.

For example, a single `nfet_core_x` with `w=400n`, `l=100n` and `nf=1`
was simulated at 27 °C with the drain and gate at 1 V and the source and
body grounded. With seed 1 set before sourcing each circuit, the drain
current in `tt` went from about 128.5 µA at `m=1` to 257.0 µA at `m=2`.
In `tt_mc`, it went from about 98.5 µA to 254.2 µA. Doubling the first
`tt_mc` current would give about 197.1 µA. These currents illustrate one
seed. See the [mismatch model notes](../../models/mc/README.md).

<!-- guide: inverter-mismatch -->
```sh
out=build/inverter-variation
(
  printf 'seed\ttrip_v\n'
  for seed in {1..16}; do
    trip=$(bash "$out/measure.sh" zpdk45_mc.lib tt_mc 27 "mc-$seed" "$seed") || exit 1
    printf '%s\t%s\n' "$seed" "$trip"
  done
) > "$out/mismatch.tsv" &&
python - <<'PYTHON'
import csv
from pathlib import Path
from statistics import mean, stdev

with Path("build/inverter-variation/mismatch.tsv").open() as samples:
    mv = [1000 * float(row["trip_v"]) for row in csv.DictReader(samples, delimiter="\t")]
print(f"Switching point (mV): mean {mean(mv):.1f}, sample standard deviation {stdev(mv):.1f}")
print(f"Sample range (mV): {min(mv):.1f} to {max(mv):.1f}")
PYTHON
```

| Samples | Mean (mV) | Sample standard deviation (mV) | Minimum (mV) | Maximum (mV) |
| ---: | ---: | ---: | ---: | ---: |
| 16 | 350.2 | 7.5 | 335.2 | 362.7 |

Compare the mean to the `tt` value at 27 °C. The sample standard
deviation describes the spread around that mean. The minimum and
maximum describe the range observed in these runs, which depends
on both the seeds and the number of samples. Use these results to
explore how sensitive the simulated circuit is to the kit's assumptions.

The mismatch coefficients have no temperature dependence and have
yet to be validated against measured statistics. Changing `.temp`
still changes the simulated circuit response through the device models.
Predictions of manufacturing yield, failure rates or statistical bounds
over temperature require measured and validated statistics.
