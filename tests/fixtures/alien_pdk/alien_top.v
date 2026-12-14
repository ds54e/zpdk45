// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0
// Synthetic netlist: a registered two-stage lane beside a two-stage aggressor lane.
// The four supply and body rails are wires, not ports: they carry no parasitics in the SPEF.
module aln_stage (a, x, VPWR, VGND, VPB, VNB);
  input a, VPWR, VGND, VPB, VNB;
  output x;
  wire y;
  ALN_INV_X1 g_inv (.A(a), .Y(y), .VPWR(VPWR), .VGND(VGND), .VPB(VPB), .VNB(VNB));
  ALN_BUF_X2 g_buf (.A(y), .X(x), .VPWR(VPWR), .VGND(VGND), .VPB(VPB), .VNB(VNB));
endmodule

module alien_top (clk_alien, din_alien, agg_alien, dout_alien, agg_out_alien);
  input clk_alien, din_alien, agg_alien;
  output dout_alien, agg_out_alien;
  wire q_alien, VPWR, VGND, VPB, VNB;
  ALN_DFF_X1 u_aln_ff (.D(din_alien), .CK(clk_alien), .Q(q_alien), .VPWR(VPWR), .VGND(VGND), .VPB(VPB), .VNB(VNB));
  aln_stage u_aln_0 (.a(q_alien), .x(dout_alien), .VPWR(VPWR), .VGND(VGND), .VPB(VPB), .VNB(VNB));
  aln_stage u_aln_1 (.a(agg_alien), .x(agg_out_alien), .VPWR(VPWR), .VGND(VGND), .VPB(VPB), .VNB(VNB));
endmodule
