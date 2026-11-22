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

From the checkout root, use the shell where you
[built the kit](install.md#build-the-kit) with the full set of tools.
The command uses Yosys to prepare the controller and runs one ngspice
simulation. Set `--vin` in volts. If you omit it, the command uses 0.625 V.

<!-- guide: converter -->
```sh
python examples/mixed/converter/simulate.py --vin 0.625
```

The command first prints `synthesis: complete`, then reports the decimal code,
the rising clock edge on which `done` went high and the path to the waveform
file. Each run writes its own directory under `build/converter/`. In
`converter.dat`, time in seconds comes first, followed by voltages in the
order listed on the `wrdata` line in `converter.cir` beside it.

## Read the code

For a quick estimate, find the first rising clock edge after the ramp
would reach the input if it started at edge 0, add one to that edge number
and cap the result at 15. The controller and enable pad delay the ramp,
and the comparator takes time to switch.

The ramp starts at 0.53 V and rises at 12.5 mV/ns with `ramp_en` high.
At 0.625 V, the ramp takes about (0.625 − 0.53) V ÷ 0.0125 V/ns = 7.6 ns
to reach the input at that slope. In the simulated waveform, the `ramp_en`
pad reaches 0.5 V about 0.57 ns after edge 0. The loaded output pad alone
has a measured rising delay of about 0.52 ns.
[Simulated signal-pad behavior](../limits.md#simulated-signal-pad-behavior)

Measured from edge 0, the ramp reaches the input at 8.23 ns, about 0.63 ns
later than the estimate. The comparator output reaches 0.5 V at 9.48 ns.
Both fall before edge 4 at about 10 ns with the 2.5 ns clock. Add one to
edge 4 to get the code shown below. The result is ready one edge later.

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
