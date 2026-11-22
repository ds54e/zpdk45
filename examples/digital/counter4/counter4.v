// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0
// Predictive synchronous binary counter; initial state is unspecified.
module counter4(input clk, output reg [3:0] q);
  always @(posedge clk)
    q <= q + 4'b0001;
endmodule
