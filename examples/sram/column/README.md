<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# A four-row SRAM bitline pair

Two writable 6T sites share one pair of metal2 bitlines. Row 0 is closest
to the periphery and row 3 is farthest. Each of the two middle rows loads
each line with one off access nMOS. Its gate is grounded and its cell-side
terminal is held at a rail. The two middle rows represent opposite data.
The active sites use the tapped tile's connections and isolated devices,
including the checked core models' default junction areas and perimeters.
[Tile](../tile/README.md) · [Bit cell](../bit/README.md)

## What loads the column

Each line spans four 3.360 µm row pitches and a 0.210 µm extension on each
end, for 13.860 µm of minimum-width metal2. The bench gets the pitch and
extension from the tile generator. It places a tap at the centre of each
row and divides the wire at the taps. Each segment has a series resistor
and half its wire capacitance to ground at each end.

The kit's nominal metal2 resistance is 3.5714 Ω/µm. Its isolated-wire
estimate over a metal1 plane is 0.07821 fF/µm. This gives **49.5 Ω and
1.084 fF of wire per bitline**, plus the bias-dependent terminal loads of
four access transistors and the near-end periphery. The estimate excludes
explicit neighbour coupling, contact and via resistance, and local routing
within the sites and periphery. [Wire model](../../../generators/digital/rcx/generate.py)

## Driving and sensing

All peripheral devices use the kit's checked core nMOS or pMOS subcircuits
with one 50 nm gate and one finger. Widths and phase durations are project
values. Two 360 nm pMOS devices precharge BL and BLB. A 180 nm pMOS shorts
the pair during precharge. Complementary 450 nm write drivers pull one line
up and the other down. Core CMOS inverters generate the active-low write
signals. The sense stage has a 225 nm nMOS differential input pair and a
450 nm clocked tail. A cross-coupled CMOS latch regenerates the difference
at two output nodes. The sense clock also controls the pMOS reset devices.
The bench drives the phase inputs directly and uses no standard cells.

Each 800 ps cycle selects one wordline from 300 to 600 ps, with 10 ps
edges. On writes, the drivers turn on 60 ps before selection and turn off
60 ps after release. Reads precharge from 25 to 255 ps with both wordlines
low. At 400 ps, just as the sense clock starts rising, the signed
differential must reach 50 mV at the peripheral pin and at both active
row taps. At 550 ps the latch must drive complementary levels beyond the
20% and 80% rail thresholds. The selected storage nodes must keep their
polarity during reads and recover to those rail levels after release.
An initialized, unselected row must stay within those levels for every
sample of its neighbour's operation.

The bench initializes through the write drivers, writes the near/far
patterns 0/1, 1/0 and 0/1, and reads both sites after each pair. This
exercises both reversal directions on each site. Three separate TT runs
short BL to BLB only during read evaluation, omit the precharge after
a write of opposite data, and leave the near wordline on through a far
write. The check records the measured cause for each refusal.

From the repository root, with the pinned tool prefix set, run

```sh
"$TOOLS_PREFIX/bin/python" checks/sram/column/check.py --out build/checks/sram/column.json
```

The JSON records each operation and fault. The sibling `column/` directory
contains the SPICE decks, sampled waveforms and ngspice logs.

This pre-layout experiment checks the column circuit. The addressed core
still needs four complete rows and two columns, placed and routed periphery,
taps and end connections, row decoding, phase generation and output hold.
Its layout must pass normal-rule DRC and LVS. Repeat the transistor-level
sequences with line loads from that layout and check the wordline-short
control before using the core for timing.
