<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# IO signal pads

These pads share the 60 µm frame and power rails of the other
`zpdk45_io` cells. Use them for a 1.0 V core and 0–1.0 V logic signals.

| Cell | Connections and behavior |
| --- | --- |
| `IO_IN` | Two inverters buffer the signal from the plate `PAD` to the core output `Y`. |
| `IO_OUT` | A buffered output stage drives the plate `PAD` from the core input `A`. |
| `IO_BIDIR` | The core input `A` drives the plate `PAD` when `OE` is high. When `OE` is low, the output driver releases the plate. The core output `Y` reads `PAD` in both modes. |

Each plate has the same two clamp diodes and their contacted guard rings
as the analog pad. Both output devices have 32 fingers, each 0.20 µm wide.
The nMOS and pMOS wells connect through taps to VSS and VDD respectively.

## Functional Verilog

The library installs GDS, LEF, CDL and functional Verilog for these cells.
The Verilog models logic and high impedance without timing or power-state
behavior. The IO library has no Liberty timing data.

Load `libs.ref/zpdk45_io/verilog/zpdk45_io.v` from the installed kit to
use the signal-pad models. Put this instance inside your Verilog module.

```verilog
IO_BIDIR board_pad (
    .VSS(ground),
    .VDD(power),
    .PAD(board_io),
    .A(drive_data),
    .OE(drive_enable),
    .Y(readback)
);
```

Declare and connect these nets in your module.

- `ground` connects to ground.
- `power` connects to the positive supply.
- `board_io` is the shared wire to the board.
- `drive_data` carries the value to drive.
- `drive_enable` controls when the pad drives the wire.
- `readback` carries the value read from the shared wire.

When `OE` is low, the pad releases the wire and `Y` reads the value the
external driver puts on `PAD`. If both drivers release the wire, the
functional model shows `z` on `PAD` and `z` on `Y`. When `OE` is high,
the pad drives the value from `A` onto the wire and the external driver
should release it.

## Simulated signal-pad behavior

These are transistor-level observations at 1.0 V and 27 °C with ideal
wiring and the kit's MOS and typical diode models. The input edges are
100 ps from rail to rail, and the largest transient time step is 10 ps.
The 10 fF core load represents a few standard-cell inputs and their wire.
The 2 pF pad load represents a small external circuit and exercises the
output stage at a load well above the core load. Both loads, the test
currents and the resistances are project values.

Typical-corner driver timing uses 2 pF on the pad and, for `IO_BIDIR`,
10 fF on `Y`. The DC output levels use 100 µA into the pad for low and
100 µA out of the pad for high. Delays run from the 50% point of the input
to the 50% point of the output. Pad edge times span 10% to 90% on rising
edges and 90% to 10% on falling edges.

| Driver | Low / high (V) | Rising / falling delay from A (ns) | Rising / falling edge (ns) |
| --- | ---: | ---: | ---: |
| `IO_OUT` | 0.0062 / 0.9881 | 0.519 / 0.285 | 0.970 / 0.500 |
| `IO_BIDIR`, enabled | 0.0062 / 0.9881 | 0.529 / 0.298 | 0.971 / 0.504 |

At the typical corner, both receivers switch at 0.471 V. The switching
voltage is the rising DC pad voltage at which `Y` reaches 0.5 V. With a
10 fF load on `Y`, the rising and falling delays from the pad are 44.3 ps
and 45.9 ps respectively. The bidirectional driver is disabled in this test.

With `OE` low and either data value on `A`, forcing the bidirectional
pad to 0 V draws about 70.4 nA out of the pad. Forcing it to 1 V puts
about 64.8 nA into the pad. With 2 pF on the pad and a 5 kΩ pull to the
opposite rail, raising `OE` drives high in 0.540 ns or low in 0.297 ns
at typical, measured at the 50% points of `OE` and the pad. Across
the five corners, these delays span 0.503–0.582 ns for drive high and
0.279–0.318 ns for drive low.

To measure driver turn-off, an ideal voltage source holds the pad at
0 V with `A` high or at 1 V with `A` low. With 10 fF on `Y` and a
100 ps falling edge on `OE`, the delay from the 50% point of `OE` to
10% of the enabled pad current is 48.6 ps for the pull-up and 42.6 ps
for the pull-down at typical. Across the five corners, these times span
46.7–50.7 ps for the pull-up and 40.5–43.5 ps for the pull-down.
In the loaded test, the 5 kΩ pull and 2 pF load set the pad's 50%
return time after `OE` falls, which spans 6.76–6.90 ns.

With a source set to −0.5 V or 1.5 V through 10 kΩ, the following
values were observed at the typical corner. The output pad drives the
nearest rail, and the bidirectional output is disabled. Positive
source current flows into the pad. The diode current is the forward
current in the clamp for the rail being exceeded.

| Cell | Pad voltage below / above (V) | Source current below / above (µA) | Diode current below / above (nA) |
| --- | ---: | ---: | ---: |
| `IO_IN` | −0.4995 / 1.4995 | −0.0493 / +0.0524 | 48.8 / 48.7 |
| `IO_OUT` | −0.0031 / 1.0058 | −49.69 / +49.42 | <0.00001 / <0.00001 |
| `IO_BIDIR` | −0.3213 / 1.3407 | −17.87 / +15.93 | 0.0500 / 0.105 |

In `IO_IN`, the forward-biased clamp diode carries about 49 nA at either
rail with this setup. The typical-corner bench checks each diode against a
project band of 40–60 nA. In disabled `IO_BIDIR`, the clamp diodes carry
0.050 nA below the low rail and 0.105 nA above the high rail. The rest of the
pad current flows through the output transistors. That remainder includes
any channel and junction currents together.

At the four other MOS process corners (ss, ff, fs and sf) at the same voltage and temperature,
the receiver switching voltages spanned 0.443–0.498 V and the receiver
delays spanned 40.9–49.0 ps. Data-to-pad delays spanned 0.269–0.569 ns,
and the magnitude of disabled pad current was below 149 nA in these runs.

The drive, delay, switching voltage and clamp results are observations with
predictive models. The cells carry no qualification for electrostatic
discharge, latch-up, bonding, probing or bumps.
