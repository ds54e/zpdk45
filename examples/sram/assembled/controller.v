// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0

module sram_controller(
  input wire clk,
  input wire reset,
  input wire [1:0] sram_dout,
  output wire sram_cs,
  output wire sram_we,
  output wire [1:0] sram_addr,
  output wire [1:0] sram_din,
  output reg [1:0] readback
);
  reg [2:0] phase;
  reg read_pending;

  // Write 01, 10, 11, 00 to addresses 0 through 3, then read all four.
  assign sram_cs = ~reset;
  assign sram_we = ~phase[2];
  assign sram_addr = phase[1:0];
  assign sram_din = {phase[1] ^ phase[0], ~phase[0]};

  always @(posedge clk) begin
    if (reset) begin
      phase <= 3'b000;
      read_pending <= 1'b0;
      readback <= 2'b00;
    end else begin
      phase <= phase + 3'd1;
      // The SRAM updates DOUT after the read edge. Capture it on the next edge.
      read_pending <= ~sram_we;
      if (read_pending)
        readback <= sram_dout;
    end
  end
endmodule
