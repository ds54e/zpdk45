<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Banked IO library

Generate fixed cells in a private build directory with the kit's Python.

```sh
python -m generators.io.active --out build/io-banked
```

The output contains one GDS, LEF and CDL file per master under
`libs.ref/zpdk45_io_banked/`. The combined abstracts and netlists are in the
same library. Xschem symbols live under `libs.tech/xschem/zpdk45/`. The pad
and shifter Verilog models describe the settled logic for powered banks.

| Cells | Views and use |
| --- | --- |
| `IO_IN_C`, `IO_OUT_C`, `IO_BIDIR_C` | The installed 1.0 V signal pad drawings with `VSSC` and `VDDC` in place of the original rail labels. GDS, LEF, CDL, Xschem and functional Verilog. |
| `IO_IN_IO`, `IO_OUT_IO`, `IO_BIDIR_IO` | 1.8 V local signal pads. GDS, LEF, CDL, SPICE, Verilog and Xschem. |
| `IO_UP`, `IO_DOWN` | Non-inverting shifters. GDS, LEF, CDL, SPICE, Verilog and Xschem. |
| `IO_ANA_C`, `IO_ANA_IO`, `IO_VDDC`, `IO_VSSC`, `IO_VDDIO`, `IO_VSSIO` | Analog and supply pads. GDS, LEF, CDL and Xschem. |
| `IO_CORNER_*`, `IO_FILL_*`, `IO_BREAK_*`, `IO_RAIL_CLAMP_*` | Physical masters with GDS, LEF and empty CDL bodies with ordered rail ports. The rail-clamp cells reserve space with continuous rails. |

A high-bank pad's A, OE and Y use `VDDIO` and `VSSIO`. OE high enables
output drive. OE low releases PAD, and Y continues to read the level on PAD.
The high-bank pads have individual contacted wells for their thick-oxide
transistors. Each output polarity uses two single-finger units connected in
metal. In the bidirectional pad, parallel rail-tied transistors and a poly
resistor pull form each enable gate. Two inverters restore its voltage swing.
Each resistor pull uses four 100 nm by 50 µm segments in series and draws
static current when its switch network conducts. Each MOS source and body
connect to the appropriate local rail. The pad diodes are drawn and present in CDL as
local clamp placeholders. The high-bank transistor simulations omit the
clamp models.

Both shifters use CDL pin order `VSSC VDDC VSSIO VDDIO A Y`. The UP latch
receives a 1.0 V A and drives Y in the 1.8 V domain. DOWN uses a thick-oxide
switch to pull down a node in the 1.0 V domain, then a thin-oxide inverter to
restore the output. A single 100 nm by 200 µm `res_poly` in DOWN uses a
straight 200.29 µm poly strip. The resistor's footprint, including its
contacted ends and marker, is 200.35 µm by 0.25 µm. The complete master is
209.1675 µm by 7.77 µm, for a placement area of 1,625.231475 µm². It keeps
the circuit's original resistor geometry. The external VDDIO pin supplies
the driving domain for DOWN. It has its own metal contact on the master
and carries zero internal device load.

Metal3 rails run from edge to edge on the fillers and rail-clamp sites and
turn through each corner. Each breaker interrupts both tracks between its
left and right ports. The bank returns are separate in the drawn metal and
join at the external supply fixture. The device wells and taps do not
establish substrate isolation in a shared physical substrate.

A full rail swing above 1.8 V exceeds the signed thick-oxide gate-to-body
range. A released driver appears as high impedance in functional Verilog.
At transistor level the undriven pad voltage depends on leakage and loading.
Offset or missing returns, power sequencing, pad contention, load current
and ESD performance have no check; supply behaviour outside the characterized
conditions is unverified.

Banked IO has predictive post-layout timing characterization at 25 °C using
typical thick-oxide transistor models and the typical, low and high
wire RC corners. Starting with release 6.0, Liberty names the combined pad
and boundary-shifter timing cells `IO_IN_IO_COMPOSITE`, `IO_OUT_IO_COMPOSITE`
and `IO_BIDIR_IO_COMPOSITE`. Each timing cell has four supply pins. `PAD`
uses `VDDIO` and `VSSIO`, and `A`, `OE` and `Y`, where present, use `VDDC`
and `VSSC`. The physical and Verilog views use the local pad names in the
table above. `IO_UP` and `IO_DOWN` share their names across views. For release
6.0 and later, the Liberty generator checks the supply pins and signal
domains before writing the timing library.

Build Liberty views from the source tree with
[`generators/io/liberty_v16.py`](liberty_v16.py) and
[`tools/io_v16_pex_plan.py`](../../tools/io_v16_pex_plan.py). The release 1.6
closure check uses [`tools/banked_io_closure.py`](../../tools/banked_io_closure.py), which
uses synthetic analytic timing by default. Real extracted/STA timing needs
`--liberty`, `--characterization`, `--extracted` and `--sta`.

The base kit installed by `make pdk` includes the single-bank 1.0 V IO library.
Banked IO Liberty files are generated on demand.

The `checks/io/dual_domain_switching.py` script is an early schematic switching
prototype outside banked IO verification. It expects the 1.2 DC-only
thick-oxide model and does not run against a 1.3-or-later installed kit.
Its last recorded DC-only run failed the thin-oxide voltage-peak and
`IO_BIDIR_IO` pull-down drive checks. Its transient figures are unqualified
for timing sign-off.
