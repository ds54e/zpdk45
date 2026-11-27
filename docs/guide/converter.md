<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Simulate the four-bit converter

The converter measures an input voltage by timing how long a rising ramp
takes to reach it. A comparator sees when the ramp passes the input, and a
digital controller uses the clock to turn that time into a four-bit count.

| Pins | What they do |
| --- | --- |
| `vdd`, `vss` | 1.0 V supply and ground |
| `vin`, `vramp` | Held input voltage and external rising ramp |
| `ibias` | External 10 µA current into the comparator bias pin |
| `clk`, `rst_n`, `start` | Running clock, reset (active low) and conversion request |
| `ramp_en`, `done` | Tell the ramp to start and signal that the result is ready |
| `data0` through `data3` | Result bits, with `data0` the least significant bit |

Keep `rst_n` low for at least three rising clock edges. After releasing
reset, wait for two rising edges, then hold `start` high for one rising
edge while the converter is idle. Call that rising edge 0. The controller
clears `done` and the result and raises `ramp_en`. After the ramp crosses
the input, two clocked steps carry the comparator signal through the
controller to set the count. It lowers `ramp_en` and raises `done` one edge
after the returned count, or at edge 15 if it times out. The result holds
until the next start or reset.

The simulation accepts **0.55 to 0.95 V**, including both endpoints.
With this ramp and clock, codes 3 through 14 report a crossing and code
15 means timeout. The timeout region starts at about 0.92 V and includes
0.95 V.

## Run one conversion

From the checkout root, use the full set of tools and select your
[installed kit](install.md#build-the-kit) by setting both `PDK_ROOT` and `PDK`.
With both variables unset, the command uses the checkout's `build/pdk`.
The selected kit supplies the Liberty timing files, the standard-cell and
pad netlists, the comparator netlist and the ngspice models. The controller
Verilog, circuit wiring and test bench settings come from the checkout.
The command also uses the checkout's standard-cell definitions to check the
kit's list of timing files.

The command uses Yosys to prepare the controller and runs one ngspice
simulation. Set `--vin` in volts. If you omit it, the command uses 0.625 V.

<!-- guide: converter -->
```sh
python examples/mixed/converter/simulate.py --vin 0.625
```

The command first prints `synthesis: complete`, then reports the decimal code,
the rising clock edge on which `done` went high and the path to the waveform
file. Each run writes its own directory under `build/converter/`. The
waveform, its deck and its ngspice log are `spice/converter.dat`,
`spice/converter.cir` and `spice/converter.log` in that run directory.

To assemble and check the die separately, follow the
[layout recipe](../../examples/mixed/converter/README.md#build-and-check-the-die).

If the command reports missing Liberty files or a problem with the list of
timing files, check the kit path in the error. Set `PDK_ROOT` to the parent
directory and `PDK` to the name of a kit built with the digital libraries.

## Read the code

For a quick estimate, find the first rising clock edge after the ramp
would reach the input if it started at edge 0, add one to that edge number
and cap the result at 15. The controller and enable pad delay the ramp,
and the comparator takes time to switch.

The ramp starts at 0.53 V and rises at 12.5 mV/ns with `ramp_en` high.
At 0.625 V, the ramp takes about (0.625 − 0.53) V ÷ 0.0125 V/ns = 7.6 ns
to reach the input at that slope. The loaded output pad alone has a
measured rising delay of about 0.52 ns.
[Simulated signal-pad behavior](../limits.md#simulated-signal-pad-behavior)

In the run's `converter.cir`, find the voltage source for `pad_start`.
Its `PWL` time and voltage pairs give the start pulse across the source
line and its `+` continuation. The `p` suffix means picoseconds. The
rising and falling 0.5 V points at `14250p` and `16750p` put the start
window between 14.25 ns and 16.75 ns.

The deck's `set wr_singlescale` gives `converter.dat` a single time
column in seconds, followed by one voltage column per vector in the
order listed on the `wrdata converter.dat` line. Edge 0 is the rising
0.5 V crossing of the buffered clock `v(clk)` within the start window.
For a rising crossing, find two adjacent rows with the voltage below
the threshold in the earlier row and at or above it in the later row.
Interpolate in time using the fraction (threshold − earlier voltage) ÷
(later voltage − earlier voltage) of the interval between the rows.

Find the first rising crossing after edge 0 for each voltage below.
Subtract the time of edge 0 from each interpolated crossing time and
multiply by 10⁹ to convert the difference from seconds to nanoseconds.

| Voltage | Rising threshold (V) | Time after edge 0 (ns) |
| --- | ---: | ---: |
| `v(pad_ramp_en)` | 0.5 | 0.57 |
| `v(ramp)` | 0.625 | 8.23 |
| `v(cmp)` | 0.5 | 9.48 |

The ramp reaches the input about 0.63 ns later than the estimate. The
ramp and comparator crossings occur before edge 4 at about 10 ns with
the 2.5 ns clock. Add one to edge 4 to get the code shown below. The result
is ready one edge later.

The checkout path and run directory name vary.

```text
synthesis: complete
Code: 5
Done edge: 6
Waveform: /path/to/zpdk45/build/converter/run-example/spice/converter.dat
```

Here the comparator switches about 1.9 ns after the estimated crossing
(9.48 ns − 7.6 ns). If the estimate is below 15, it is one too low whenever
the estimated crossing falls less than about 1.9 ns before the next rising
edge. With a 2.5 ns clock period, that covers most input voltages.

## Simulation limits

The simulation uses the circuit before layout, at the typical process
corner and 27 °C, with an ideal 1.0 V supply. It leaves out the effects
of drawn wiring, other process corners and temperatures, and supply
variation. See the [four-bit converter simulation limits](../limits.md#four-bit-converter-simulation).
