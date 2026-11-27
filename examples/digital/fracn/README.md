<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Fractional-N divider controller

The example uses the published digital library. Timing results are predictive.

The controller divides `clk` by a sequence of integer moduli. On completion
of each division it pulses `tick` for one `clk` cycle and updates
`modulus_used[18:0]` with the modulus for the completed division. The next
modulus loads at that same edge and stays in effect for the whole division.
Use `tick` as a clock enable.

The 19-bit fractional word represents a fraction with denominator 2¹⁹.
The modulator has three 19-bit accumulators. Each supplies its new residue to
the next when the divider ticks. If the carries are `c1`, `c2` and `c3`,
third-order mode adds `c1 + (c2 − c2_previous) +
(c3 − 2 × c3_previous + c3_older)` to the integer modulus. The first difference
of the second carry and the second difference of the third carry cancel the
earlier stages' quantization errors. First-order mode uses `c1` and
second-order mode uses `c1 + (c2 − c2_previous)`. The signed correction
averages to the programmed fraction over a repeating sequence.

## Serial registers

Use `serial_cs_n` low for one frame. Send an eight-bit command, most
significant bit first, followed by a 19-bit word, also most significant bit
first. The high command bit selects read (1) or write (0). The other seven
bits are the address. The controller samples `serial_in` on the synchronized
rising edge of `serial_clk` and advances `serial_out` after each such edge.
For a read, sample `serial_out` on the 19 data-phase rising edges. The word is
captured when the controller receives the last command bit. A write takes
effect when it receives the last data bit. Extra clocks after the word are
ignored until chip select goes high. The serial clock, data in and chip
select are each sampled through two flops in the `clk` domain. Allow at least
four `clk` periods in each high and low phase of `serial_clk`. Set data and
chip select during the low phase and allow chip select four `clk` periods to
settle before the first rising edge and between frames.

Once the synchronized chip select is high, `serial_out` drives logic zero.
This happens on the second rising edge of `clk` after `serial_cs_n` goes
high. Keep the full four `clk` periods between frames.
For several peripherals sharing one receiver, connect each return wire to a
separate multiplexer input and select the active peripheral's return. If you
tie the outputs together, the deselected controller drives low while another
peripheral may drive high, causing contention.

| Address | Register | Reset | Use |
| --- | --- | --- | --- |
| 0 | Integer modulus | 8 | Accepts 4 through 524283, leaving room for the signed correction. |
| 1 | Fractional word | 0 | Accepts the full 19-bit range. A write clears the modulator state. |
| 2 | Mode | 0 | Bit 0 enables modulation. Bits 2:1 select orders 0 through 3. Order 0 uses the integer modulus. A write clears the modulator state. |
| 3 | Measurement gate | 64 | Number of `clk` cycles per measurement. Accepts 1 through 524287. A new length loads at the next gate boundary. |
| 4 | Status | 0 | Read-only number of ticks in the last completed gate, including any tick on its final edge. |

Invalid writes leave the previous value in place. Unknown addresses read as
zero. An integer or mode change affects the next division that loads after
the write. Disabled modulation uses the integer modulus and clears the
modulator state.

## Constraints and commands

`rst_n` is active low. Hold it low across at least three `clk` edges. Only
the first of two synchronous reset flops sees the pin. The second drives the
internal reset and the reset takes effect on the following `clk` edge.
Assertion and release both require a running clock.
The flow protects `reset_sample`, the wire between the two reset flip-flops,
from hold repair to preserve the time available for metastability to resolve.

The SDC uses a 4.0 ns period, 0.04 ns clock transition, 0.0 ns output delay
against `clk`, and 0.004 pF load on each output, all project values. It
excludes paths from the asynchronous input pins to their first synchronizer
stages. Paths between synchronizer stages and the paths from the second
stages into the design are timed. These constraints model the synchronous
design and its output loads. The serial interface relies on the sampling
intervals above and has no separate timing or metastability analysis.

Follow the [installation guide](../../../docs/guide/install.md) to build
the kit and set the tool and kit paths. Run these commands from the
checkout root.

```sh
ZPDK45_JOBS=2 prlimit --as=4294967296 -- python tools/zpdk45_flow.py \
  --pdk "$PDK_ROOT/$PDK" --top fracn --verilog examples/digital/fracn/fracn.v \
  --sdc examples/digital/fracn/fracn.sdc --hold-dont-touch reset_sample \
  --out build/fracn
prlimit --as=4294967296 -- python tools/zpdk45_drc.py \
  --layout build/fracn/merged.gds --report build/fracn/drc.lyrdb
prlimit --as=4294967296 -- python tools/zpdk45_lvs.py --layout build/fracn/merged.gds \
  --routed-netlist build/fracn/routed.cdl --cell fracn \
  --netgen-setup "$PDK_ROOT/$PDK/libs.tech/klayout/lvs/zpdk45_setup.tcl" \
  --report build/fracn/lvs.rpt
```

To run the example check, use a kit built at `build/pdk`.

```sh
ZPDK45_JOBS=2 python checks/digital/fracn/check.py --out build/fracn-check.json
```

The flow output directory must be empty or absent. The example check
runs the flow in a fresh directory and compares Yosys simulation
with a Python model for serial transactions, divider intervals, the
measurement count, repeating modulus sequences and finite-window means
for low-bit fractional words with long periods. With modulation enabled,
the wide-divider test alternates between 4,097 and 4,098 clock cycles.
Yosys must also prove the mapped netlist equivalent to the RTL.

The check requires non-negative setup and hold slack and zero total
negative slack at all three Liberty corners, using the same
placement-based wire resistance and capacitance. Typical timing also
requires zero slew and capacitance violations and setup slack of at least
10% of the period, a project value. Read `timing-tt.log`, `timing-ss.log`
and `timing-ff.log` for the reports. The check records the largest slew
and capacitance and the violation counts at all three corners.

With the 75 µm signal and 60 µm clock targets and post-clock global
placement, the worst register hold slack was 21.485 ps at typical and
16.433 ps at fast. SPICE measured 20.985 ps and 14.933 ps respectively
with side inputs held. See the
[routed hold comparison](../../../checks/digital/paths/README.md#hold-measurements).

The check requires peak resident memory of at most 3 GB per process. The
flow, DRC and LVS commands above and the registered check cap each tool
process at 4 GiB of address space. Both limits are project values. The
controller synthesizes to 2,907 cells with the published libraries.
Routed LVS matched its CDL with 17,846 grouped MOS devices per side
(20,132 transistors counting parallel copies). The registered check
used up to 1.01 GB of resident memory per process with eight jobs.

For the floorplan, power grid and hold margin, see the
[digital flow documentation](../../../generators/digital/README.md).
