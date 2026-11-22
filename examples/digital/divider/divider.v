// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0
// Predictive synthesis example. Hold n constant between resets for a fixed ratio.
module divider(
  input clk,
  input rst_n,
  input [3:0] n,
  output reg clk_out
);
  reg [3:0] count;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      count <= 4'b0000;
      clk_out <= 1'b0;
    end else if (count == n) begin
      count <= 4'b0000;
      clk_out <= ~clk_out;
    end else begin
      count <= count + 4'b0001;
    end
  end
endmodule
