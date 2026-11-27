<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# A six-transistor SRAM bit

This pre-layout simulation asks whether one predictive ZPDK45 SRAM bit
can store, write and read both states with ordinary core devices. The
bench covers the kit's three timing conditions. Its result applies to
one bit at the stated column load with ideal controls and drivers.

## Devices and load

| Device pair | Per-device W/L (nm) |
| --- | ---: |
| nMOS pull-down | 225/50 |
| nMOS access | 90/50 |
| pMOS pull-up | 90/50 |

Each device has one finger and multiplier one. The minimum channel
dimensions follow `ACTIVE.1` and `POLY.1`. All sizes use the `GRID.1`
manufacturing grid and the core device contracts. The 2.5:1 geometric
cell ratio, (W/L) of pull-down over (W/L) of access, helps keep the low
storage node down when the word line connects it to a charged bitline.
The geometric pull-up ratio, (W/L) of pull-up over (W/L) of access, is
1:1. The pMOS uses the minimum width so the access nMOS can pull the
node down against it. These are geometry ratios. Drive strengths also
depend on the models and biases. [Rules](../../../tech/rules.json) ·
[nMOS](../../../devices/nfet_core.json) · [pMOS](../../../devices/pfet_core.json)

The checked core model subcircuits supply individual-device junction
parasitics for their stand-alone geometries. nMOS bodies connect to
ground and pMOS bodies to the supply. The lumped load is 5 fF per
bitline. This project value represents a short column of roughly 32
cells, with about 0.1 fF per unselected tap and the remaining allowance
for wire and terminal loading. A placed column would need its own
extracted load. [Terminal capacitances](../../../docs/limits.md#terminal-capacitances)

## Stimulus and measurements

- The write driver connects complementary ideal rail sources to the
  bitlines through voltage-controlled switches with 1 Ω on-resistance.
  Separate switches connect both bitlines to the supply for precharge.
  Control edges take 10 ps and times below refer to their 50% crossings.
- An initial write sets Q to 1. The bench then writes 0, holds, reads 0,
  writes 1, holds and reads 1. Each write selects the cell for 300 ps,
  with the driver enabled 50 ps before and disabled 50 ps after
  selection. The word line stays low for 2 ns between write and read.
  Hold samples start 100 ps after write deselection, allowing the
  driver to disconnect and nodes to settle.
- Precharge starts 200 ps before read selection and releases 50 ps
  before it. Both bitlines float through the 300 ps read. The bench
  samples BL − BLB 100 ps after selection. It checks that each write
  starts from the opposite bit, that the hold interval and recovery
  end meet 20% low and 80% high rail thresholds, and that Q − QB keeps
  its sign through read and recovery.
- Hold and read static noise margin (SNM) use 1 mV DC sweeps of both
  inverter transfer curves with both bitlines fixed at the supply.
  The hold sweep keeps the word line low. The read sweep drives it high,
  capturing the static load of fully precharged lines. The butterfly
  plot uses one transfer curve and the other with its axes swapped.
  Linear interpolation along the square diagonal gives the largest
  square in each enclosed lobe. SNM is the smaller side length.
- Write-trip margin is the residual driven-low bitline voltage above
  ground when Q and QB cross. For each polarity, the cross-coupled
  cell starts in the opposite state, with WL and both bitlines at the
  supply. A 1 mV descending DC sweep varies the bitline that will go
  low while the other is fixed at the supply. The bench interpolates
  the first storage-node crossing and requires the written polarity
  to persist through the rest of the sweep.

The following project values set the judgment limits for this experiment.
They represent modest headroom for a later circuit to tolerate static
disturbance, a write driver with finite pull-down strength, and an offset
in differential sensing.

| Measurement | Minimum | Reason |
| --- | ---: | --- |
| Hold SNM | 100 mV | Keep a tenth of the nominal rail as static disturbance headroom in standby. |
| Read SNM | 50 mV | Allow for the reduced static headroom during selection while still requiring a finite margin. |
| Write-trip margin, each direction | 50 mV | Leave 50 mV of low-line headroom above ground. |
| Correct-polarity read differential at 100 ps, each state | 50 mV | Require a measurable differential within the chosen read window. The light 5 fF bitline is mostly discharged at 100 ps, so this differential measures bitline discharge and leaves sense margin unmeasured, and the SS sweep falls below 50 mV above about 67.65 fF per bitline. |

A word-line inhibit during write 0 must leave Q at 1 and return 1
at the next read. In a separate control, increasing only the Q-side
pull-down length to 1 µm must preserve the written 0 while WL is low
and cause it to flip during read selection. The 1 µm length is a fault
injection project value.

## Results

At each corner the cell accepted writes of both values, held them and
read them back without an upset in ngspice 44.2. All measured margins
exceeded the judgment limits.

The six transistors use nominal models and are identical within each
pair, leaving mismatch tolerance, yield and minimum operating voltage
unquantified.

| Corner (supply, temperature) | Hold SNM (mV) | Read SNM (mV) | Write-trip margin 0 / 1 (mV) | BL − BLB at 100 ps, storing 0 / 1 (mV) |
| --- | ---: | ---: | ---: | ---: |
| TT (1.0 V, 27 °C) | 339.7 | 168.1 | 417.6 / 417.6 | −807.8 / +807.8 |
| SS (0.9 V, 125 °C) | 302.2 | 143.6 | 356.6 / 356.6 | −571.9 / +571.9 |
| FF (1.1 V, −40 °C) | 363.1 | 185.8 | 466.7 / 466.7 | −1004.8 / +1004.8 |

In separate 5 fF runs at all three supply and temperature pairs above,
FS and SF both wrote, read and held both values, with minima of 274.8 mV
hold SNM, 116.4 mV read SNM, 325.7 mV write-trip margin and 571.8 mV
read differential magnitude at 100 ps.

Both controls were detected at TT. Inhibiting WL for write 0 produced
a +807.9 mV differential and read back the original 1. With the weak
pull-down, the read still produced a −319.6 mV differential at 100 ps,
but the storage nodes crossed during selection and recovered to 1.

## Run the bench

Run this command from the repository root with the pinned ngspice on
`PATH` or `TOOLS_PREFIX` set to its install prefix. [Tool environment](../../../env/README.md)

```sh
python3.12 -B -m examples.sram.bit.bench
```

The command prints its output directory under `build/`, containing the
generated SPICE decks, simulator logs, sampled waveforms and
`result.json`. A failed operation, missed margin limit or undetected
control gives a failing exit status. `make check` also runs this bench.
