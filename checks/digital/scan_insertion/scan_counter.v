// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0
module scan_counter(input clk, step, output [3:0] q);
  reg [3:0] state;
  always @(posedge clk)
    state <= state + {3'b000, step};

  // Give OpenROAD a separate scan-out terminal and keep parallel observation.
  assign q = ~state;
endmodule
