<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Routed timing paths against SPICE

Set `TOOLS_PREFIX` to the pinned tool installation. From the kit root:

```sh
export ZPDK45_JOBS=4
make pdk
sh checks/digital/paths/compare.sh --out build/path-comparison
```

The comparison routes the counter and divider into the new output directory.
It takes the worst typical register setup path from each flow report, then
requests a detailed report for the same pins and edges on the same database.
If the path has no reachable transition with stable side inputs, it measures
the worst path that has one and records both paths.
`--design` selects a single design. `--flow-root` can reuse a directory with
fresh flow outputs in per-design subdirectories. Use `--design fracn` for
the longer controller path with ideal pin clocks. That experiment checks
combinational consistency and records separately whether the state has
been shown reachable.

Open `counter4/comparison.md` and `divider/comparison.md` under the output
directory for the measurements. The controller writes `fracn/comparison.md`.
The adjacent JSON includes the side-state
proof, input digests, setup brackets, and the load ledger for each net.
The output also includes the STA reports, SPICE decks and logs, transient
samples, and a command ledger.

With the published Liberty pair, the same path and edge sequence is timed
with the minimum view for early arrival and the maximum view for late
arrival. The distributed SPICE arrival must lie within that interval
after widening each end by 10% of its STA arrival. This is a gross bound
for agreement with the routed model. At the typical corner, individual
delay entries differ by up to 11.15 ps between the libraries. The report
gives SPICE minus early and late minus SPICE in picoseconds, along with
the lumped-wire diagnostic.

The slice includes the launch and capture flip-flops, timed gates, and
placement RC. Each retained receiver on a timed net contributes its real
transistor load. Each omitted receiver contributes the Liberty capacitance
for the transitioning edge. The SDC port loads stay on their own nodes.
When a feedback pin must be held constant, its gate is detached and its
Liberty capacitance remains on the original net. Clock nets absent from
placement SPEF are ideal wires with their receiver loads present.

The ideal-clock experiment drives the two clock pins at their reported slews
and latencies. The simulated-clock experiment drives the shared clock tree
from its root. SPICE represents a zero STA slew with a 0.01 ps ramp. Each
experiment records arrivals with the capture clock high and low. The
high-phase pulse stays high through the expected data transition. The
low-phase pulse leaves room for the routed clock ramps. With the clock tree
simulated, the shared low-phase pulse also gives the launch flip-flop
time to switch before the falling edge. The launch and capture rising
edge times and slews at the sources stay the same. The measurement
window ends at the actual next capture rise and checks the capture clock
level throughout the 20–80% D transition. The slew thresholds bracket a
single 50% crossing, so a later excursion through only a slew threshold
does not count as a second edge.

Each setup sweep replays the D edge from its own phase and the clock edge
at capture, with the routed Q load. The sweep uses a 512 ps partner margin,
checks that Q settles correctly, and finds where clock-to-Q delay increases
by 20%. The isolated setup comparison uses the Liberty bench's 4 fF load
and STA's D and clock slew coordinates. The setup budget adds setup to
D arrival and subtracts capture clock latency before clock reconvergence
correction. The high-phase capture setup, budget and slack are marked as
mixed phases because they use a D waveform from the closed master latch
and replay it near capture with the latch open. The low-phase rows use a
D waveform measured with the latch open.

The residual split compares isolated cell simulations with the sensitizing
Liberty tables at STA's effective capacitance and input slew. The wire term
compares distributed RC with the same wire and receiver capacitances lumped
at each driver. The Liberty arc-sense term is the delay change from using
the sensitizing condition's table at those same STA coordinates. The
libraries give each conditional XOR, XNOR and multiplexer arc its own
sense. This excludes impossible edge pairings.

A separate experiment traced the controller's arrival table term to
interpolation error in the v0.5 preview's three-by-three Liberty delay tables,
with slew points at 10, 40 and 160 ps and load points at 1, 4 and 16 fF.
The experiment simulated each of the 42 isolated arcs at its four grid
corners. The corner simulations reproduced the preview tables with a summed
difference of 0.000 ps. At the actual lookup points, isolated SPICE delays
exceeded the interpolated values by +10.281 ps in total. The 32 in-grid
arcs contributed +10.36 ps and the 10 extrapolated arcs contributed
−0.08 ps. SPICE was slower than the table on 34 of 42 arcs. The mean
arrival table error with ideal clocks was +0.24 ps per arc on the
controller, +0.22 ps on the counter and +0.19 ps on the divider.

That positive error makes STA optimistic for setup. The grid-corner
simulations are outside the saved comparison outputs. They establish the
size of the interpolation error at the lookup points used in that experiment.
As arc delays and output slews change, downstream cells can move to
different slew and load coordinates. The experiment covers these paths at
the typical corner.

Separate v0.5 preview flip-flop measurements put the D-pin load at about
0.235 fF with the capture clock high and the master latch closed. With the
latch open the load was about 1.144 fF.

### Results with the published libraries

The routed divider's worst setup path has no reachable launch with stable
side inputs. The next eligible path has 1.657 ns of setup slack, compared
with 1.634 ns on the worst path. Its launch occurs on edge 5 at modulus 5.
The 49-arc fractional-N path uses one stable value per cut side net in
a forced slice. The full routed cone had no solution with only the
launch bit changing. Sequential reachability remains unverified.

| Example | Clocks | Capture phase | STA early (ps) | STA late (ps) | SPICE arrival (ps) | SPICE − early (ps) | Late − SPICE (ps) |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| Counter | ideal clocks | high | 230.095 | 236.600 | 227.109 | -2.986 | +9.491 |
| Counter | ideal clocks | low | 230.095 | 236.600 | 238.743 | +8.648 | -2.143 |
| Counter | simulated clock branch | high | 230.095 | 236.600 | 227.276 | -2.820 | +9.325 |
| Counter | simulated clock branch | low | 230.095 | 236.600 | 237.072 | +6.977 | -0.472 |
| Divider | ideal clocks | high | 365.083 | 369.668 | 372.044 | +6.961 | -2.376 |
| Divider | ideal clocks | low | 365.083 | 369.668 | 373.228 | +8.145 | -3.559 |
| Divider | simulated clock branch | high | 365.083 | 369.668 | 372.896 | +7.813 | -3.228 |
| Divider | simulated clock branch | low | 365.083 | 369.668 | 374.081 | +8.998 | -4.413 |
| Fractional-N | ideal clocks | high | 2157.580 | 2299.945 | 2311.467 | +153.887 | -11.522 |
| Fractional-N | ideal clocks | low | 2157.580 | 2299.945 | 2321.641 | +164.061 | -21.696 |

| Example | Early-to-late interval width (ps) | Early-end allowance (ps) | Late-end allowance (ps) |
| --- | ---: | ---: | ---: |
| Counter | 6.5 | 23.0 | 23.7 |
| Divider | 4.6 | 36.5 | 37.0 |
| Fractional-N | 142.4 | 215.8 | 230.0 |

With the capture clock low, all five SPICE arrivals exceeded the STA late
arrival by 0.2% to 1.2% of that arrival. The counter and divider were
0.5 to 4.4 ps later and the fractional-N slice was 21.7 ps later.
The maximum library gives measured extremes, and setup arrivals can
exceed its prediction. The project guidance is to keep setup slack of
at least 2% of the data arrival.

The high-phase ideal-clock delay of the last arc minus its isolated delay
at the STA lookup coordinates was -9.348 ps for the counter,
-0.967 ps for the divider and -10.604 ps for the fractional-N
controller. The ideal-clock last arc was 11.6 ps faster with a high capture
clock on the counter (`XNOR2_X1`) and 10.1 ps faster on the fractional-N
controller (`AOI31_X1`). The fractional-N slice uses one stable assignment
per cut side net. Its sequential reachability was not established.
The reports also give the low-phase and lumped-wire results.

All three comparisons met the widened arrival criterion and detected the
added-load, blocked-transition and exchanged-library controls.

The load control adds the same 4 fF capacitor at the same driver in STA
and SPICE with the capture clock low at arrival. Both arrival shifts must
be positive, and the difference must be within 10% of the STA shift. The
10% tolerance is a project value that allows for the different waveform
and load models while checking the size of the perturbation. The blocked
control forces a side input and fails if the blocked gate or capture D
still crosses 50%. These are predictive measurements of selected setup
paths with modeled placement wires, held side inputs and replayed edges.
This setup comparison leaves hold, simultaneous switching, full-chip
minimum period and silicon behavior unmeasured.

## Hold measurements

Reuse a fresh routed flow for both corners, or omit `--flow-root` to
route the examples once. The hold comparison defaults to all three
examples and the typical corner.

```sh
sh checks/digital/paths/compare.sh --hold --corner tt --corner ff \
  --out build/hold-comparison
sh checks/digital/paths/compare.sh --cells --out build/hold-cells
```

The path command writes `hold.md` and `hold.json` per design and corner.
The isolated command writes the combined table to `cells.md` and the
case records and explanations of excluded cells to `cells.json`.

If you ran the setup comparison above, keep the same kit installation and
reuse its counter route to measure hold at the typical (`tt`) and fast
(`ff`) corners. Use a fresh output directory.

```sh
sh checks/digital/paths/compare.sh --hold --design counter4 --corner tt --corner ff \
  --flow-root build/path-comparison/flow --out build/counter-hold-reuse
```

The command appends `counter4` to the supplied flow directory and reads
`build/path-comparison/flow/counter4/routed.odb` for both corners. Open
`counter4/tt/hold.md` and `counter4/ff/hold.md` under `build/counter-hold-reuse`.

Each hold result records the worst register-to-register check and the
worst overall synchronous minimum path. The overall path can start at
an input delay or end at an output delay. An output boundary compares
arrival with the external requirement. A register boundary moves the
capture clock on the same launch edge and reruns the whole transient at
every offset. The capture margin brackets the last correct capture with
at most 20% clock-to-Q push-out and the first failing offset, to within
1 ps. Separate copies of a self-capturing flip-flop let the launch edge
stay fixed and the capture edge move, while keeping the real capture D
load in the feedback net and the routed Q load on both copies.

Nominal launch and capture clocks use the reported latencies and slews
at their pins. Switching side gates retain their changing input cones
back to routed launch flops or equally constrained ports. Retained side
flops use their clock branches from the routed netlist. The counter and
divider exercise the finite state cycles. Divider modulus changes are
reported separately from the constant-modulus use. The controller
exercises reset, serial frames and configured operation. For up to
twelve distinct electrical cases in each group the comparison sweeps
them all. Larger groups sample eight cases, favoring agreement with the
reported STA edges and distinct sets of moving side inputs. Held-input
runs use a logically sensitizing cut. Switching runs use the endpoint
bit from the functional state and can capture a transient even when it
returns to its original value. For these pulses the comparison scans
with 6 ps spacing around the observed disturbance and refines the
first sampled failure to a 1 ps bracket.
The report distinguishes paths with no side gate, start edges absent
from the functional trace, and observed start edges with no moving side
input. A side input can reach the endpoint through its own arc while
a held side pin blocks the timed launch. The report gives the margin
for that separate launch.

The hold residual uses SPICE minus STA. The table contribution includes
isolated propagation and the isolated hold constraint at the reported
lookup coordinates. The isolated XOR2 B-rising arc with A held low starts
with an internal node discharged. The whole slice starts the test edge
with the charge left by its stimulus. An earlier high on B can leave the
node charged and make the arc faster. The charged state determines the
minimum delay for that transition. The arc-sense contribution corrects
the selected conditional delay at the same lookup coordinates. The wire
contribution lumps the same capacitances. The capture-phase contribution
substitutes the Liberty capacitance and uses an unloaded voltage copy of
D for the flip-flop that measures capture. Both runs still sweep the clock.
For register paths, the wire and capture-load terms each subtract two
1 ps brackets. The report shows these terms in whole picoseconds.
The remainder includes differences in in-path waveform shape, slew and
loads, and interactions between the diagnostic substitutions.

The controls capture the wrong bit with a deliberately late clock, reject
a requested transition on a held input, and compare the margin shift
from adding 4 fF to the same counter net in STA and SPICE.

The following margins were measured with the published libraries at the
75 µm signal and 60 µm clock wire targets. The fractional-N route uses
post-clock global placement. Side inputs were held stable. All figures
are in ps.

| Example | Path | Typical STA | Typical SPICE | Fast STA | Fast SPICE |
| --- | --- | ---: | ---: | ---: | ---: |
| Counter | Register and overall | 88.580 | 88.080 | 67.400 | 66.900 |
| Divider | Register | 91.240 | 92.740 | 69.616 | 71.116 |
| Divider | Overall input port | 43.452 | 45.952 | 32.268 | 33.768 |
| Fractional-N | Register and overall | 21.485 | 20.985 | 16.433 | 14.933 |
| Fractional-N | Side load | 156.770 | 157.270 | 120.712 | 119.212 |

The fastest sampled changes to the divider modulus gave margins of
32.024 ps at typical and 24.183 ps at fast on the overall input-port
path. The divider expects a fixed modulus between resets.

The isolated cell table minimizes across initial states and input
orders for each output direction, process corner, slew and load. Two
inputs qualify when each input alone and both together cause the same
settled output transition from a common state. The all-input result uses
the largest cooperating set for that output direction. For skewed pairs
the first input's 50% crossing is the reference. The case records
identify the winning state and input order for each reported value.

## Clock wires

The figures below were measured on routes built with a 20 ps hold repair
margin, area-only capacitance on signal and reset wires, and no clock wire
resistance or capacitance in the placement estimate. The present flow
propagates the clock before estimating wire parasitics and uses field-solved
area and fringe capacitance. The command below gives comparison figures for
the present flow. [Digital flow](../../../generators/digital/README.md#rtl-to-routed-layout)

On five sampled nets, the kit's extraction gave 4 to 7 times the capacitance
per length used for placement, clock-tree synthesis and hold repair in
those runs.

`--clock-wires` compares placement estimates with three uses of routed
geometry. Adding routed clock RC alone keeps the placement estimate
for data wires. The two all-net models use the same routed resistance
and split each segment's isolated-wire ground capacitance between its ends.
One assumes a full plane of the next lower metal (120 nm below metal2 and
metal3) and no coupling. The other uses only the substrate plane, a lower bound on
wire capacitance. The fast-corner SPICE sweep holds side inputs fixed
and moves the capture branch's source edge independently.

On those routes, setup and hold slack stayed positive in all three examples
at all corners with either all-net model. The controller's worst fast-corner
hold slack fell from 23.2 ps with placement estimates to 15.6–21.4 ps
with routed wires. The present flow repairs direct flip-flop connections to
14 ps and other paths to 25 ps with estimated wires. With the next
lower metal model, the limiting path had 11.1 ps of simulated hold margin and
captured the expected bit.

```sh
sh checks/digital/paths/compare.sh --clock-wires --out build/clock-wires
```

Pass `--flow-root` to reuse saved routes. Each design directory contains
the routed SPEFs, timing reports with register clock arrivals, and
`clock-wires.md` with all four results and a data-wire comparison.
