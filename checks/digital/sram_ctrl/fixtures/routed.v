// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0
// Private fixture, with synthetic project values in the paired views.
module ctrl_fixture(input clk, data_in, addr_in, cs_in, we_in,
                    output qread, qctrl, fixed);
  wire cclk, wd, addr, cs, we, rd;
  FBUF clockbuf (.A(clk), .Y(cclk));
  FREG launch_d (.CLK(cclk), .D(data_in), .Q(wd));
  FREG launch_a (.CLK(cclk), .D(addr_in), .Q(addr));
  FREG launch_cs (.CLK(cclk), .D(cs_in), .Q(cs));
  FREG launch_we (.CLK(cclk), .D(we_in), .Q(we));
  FMEM memory (.CLK(cclk), .WD(wd), .A(addr), .CS(cs), .WE(we), .Q(rd));
  FREG capture_r (.CLK(cclk), .D(rd), .Q(qread));
  FREG capture_c (.CLK(cclk), .D(addr), .Q(qctrl));
  assign fixed = 1'b0;
endmodule
