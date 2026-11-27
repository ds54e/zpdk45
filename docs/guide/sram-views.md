<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Work with the installed SRAM views

Run these commands from the checkout root with the pinned tools on `PATH`.
Keep `TOOLS_PREFIX`, `PDK_ROOT` and `PDK` set as described in the
[installation guide](install.md#build-the-kit). If you move or rename the kit,
update `PDK_ROOT` to its absolute parent path and `PDK` to its directory name.
Save `sram_example.v` and `sram_timing.tcl` from the
[SRAM instance example](digital-flow.md#use-an-explicit-sram-instance) in
`build/sram-example`.

## Simulate stored words

The stimulus changes the inputs on the falling edge and the wrapper samples
them on the rising edge. The functional model starts with unknown contents
and output. The Yosys command leaves out `-zinit` so those unknowns appear
in the waveform.

```sh
cat > build/sram-example/sram_stimulus.v <<'VERILOG'
module sram_stimulus(input clk, output [1:0] dout);
  reg [3:0] step = 0;
  reg cs, we;
  reg [1:0] addr, din;

  sram_example dut (
    .clk(clk), .cs(cs), .we(we), .addr(addr), .din(din), .dout(dout),
    .VDD(1'b1), .VSS(1'b0)
  );

  always @(negedge clk) step <= step + 1;
  always @* begin
    case (step)
      4'd0:  {cs, we, addr, din} = 6'b1_1_00_10;
      4'd1:  {cs, we, addr, din} = 6'b1_1_01_00;
      4'd2:  {cs, we, addr, din} = 6'b1_1_10_11;
      4'd3:  {cs, we, addr, din} = 6'b1_1_11_01;
      4'd4:  {cs, we, addr, din} = 6'b1_0_00_00;
      4'd5:  {cs, we, addr, din} = 6'b1_0_01_00;
      4'd6:  {cs, we, addr, din} = 6'b1_0_10_00;
      4'd7:  {cs, we, addr, din} = 6'b1_0_11_00;
      4'd8:  {cs, we, addr, din} = 6'b1_1_01_10;
      4'd9:  {cs, we, addr, din} = 6'b0_0_10_00;
      4'd10: {cs, we, addr, din} = 6'b1_0_01_00;
      default: {cs, we, addr, din} = 6'b0_0_00_00;
    endcase
  end
endmodule
VERILOG

yosys -p "read_verilog \"$PDK_ROOT/$PDK/libs.ref/zpdk45_sram/verilog/ZPDK45_SRAM_4X2.v\";
  read_verilog build/sram-example/sram_example.v build/sram-example/sram_stimulus.v;
  hierarchy -check -top sram_stimulus;
  proc; flatten; opt_clean; memory_map;
  sim -clock clk -n 11 -vcd build/sram-example/sram.vcd sram_stimulus"
```

In `build/sram-example/sram.vcd`, `dout` starts at `xx` and changes as shown
below. Read the values just after each rising edge of `clk`.

| Rising edge | Operation | `dout` |
| --- | --- | --- |
| 1–4 | Write `10`, `00`, `11`, `01` to addresses `00` through `11` | `xx` |
| 5–8 | Read addresses `00` through `11` | `10`, `00`, `11`, `01` |
| 9 | Write `10` to address `01` | `01` |
| 10 | Deselect with address `10` | `01` |
| 11 | Read address `01` | `10` |

## Preserve the macro in synthesis

Use the installed black box with the same wrapper. The selection assertion
requires exactly one SRAM instance in `sram_example`. Yosys lists it as
`sram_example/mem` and writes the netlist to `build/sram-example/sram_synth.v`.

```sh
yosys -p "read_verilog \"$PDK_ROOT/$PDK/libs.ref/zpdk45_sram/verilog/ZPDK45_SRAM_4X2_blackbox.v\";
  read_verilog build/sram-example/sram_example.v;
  synth -top sram_example -flatten;
  check -assert;
  select -assert-count 1 sram_example/t:ZPDK45_SRAM_4X2;
  select -list sram_example/t:ZPDK45_SRAM_4X2;
  write_verilog build/sram-example/sram_synth.v"
```

## Time the read path

The installed loader needs `sha256sum` on `PATH` to verify each selected
Liberty file against its recorded digest before loading it. Use these
commands for TT, then change `zpdk45::load_sram tt` in `sram_timing.tcl` to
`zpdk45::load_sram ss` or `zpdk45::load_sram ff` and rerun the block for each
corner. Each command starts a fresh process.

```sh
(
  cd build/sram-example &&
  export ZPDK45_KIT="$PDK_ROOT/$PDK" &&
  sta -exit sram_timing.tcl &&
  openroad -exit sram_timing.tcl
)
```

OpenSTA may print `Failed to load tclreadline.tcl` at startup. That optional
script provides interactive command-line editing, and the batch run can
still load the libraries and report timing. Look for `Path Type: min` and
`Path Type: max`. Both reports follow the rising edge of `sram_clk` through
`mem/DOUT[0]` to `dout[0]` with an ideal clock. OpenROAD should also report
loading `ZPDK45_SRAM_4X2.lef`.

## Check the installed layout

Run DRC on the installed GDS and write the report to the example directory.
Look for `DRC: 0 violations` in the summary. The macro has density warnings.

```sh
python tools/zpdk45_drc.py \
  --layout "$PDK_ROOT/$PDK/libs.ref/zpdk45_sram/gds/ZPDK45_SRAM_4X2.gds" \
  --top ZPDK45_SRAM_4X2 --report build/sram-example/sram-drc.lyrdb
```

Use mixed LVS to compare the same GDS with the installed CDL. Look for
`LVS: match` and matching pins in the report. Routed LVS reports a pin
mismatch for this pair because it also treats internal labels such as
`CS_Q` as layout pins.

```sh
python tools/zpdk45_lvs.py \
  --layout "$PDK_ROOT/$PDK/libs.ref/zpdk45_sram/gds/ZPDK45_SRAM_4X2.gds" \
  --mixed-netlist "$PDK_ROOT/$PDK/libs.ref/zpdk45_sram/cdl/ZPDK45_SRAM_4X2.cdl" \
  --cell ZPDK45_SRAM_4X2 --report build/sram-example/sram-lvs.lvsdb
```
