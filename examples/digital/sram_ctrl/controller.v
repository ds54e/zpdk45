// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0

module sram_ctrl_logic #(
  parameter ADDRESS_WIDTH = 2,
  parameter DATA_WIDTH = 2
)(
  input wire clk,
  input wire reset,
  input wire request,
  input wire write_enable,
  input wire [ADDRESS_WIDTH-1:0] address,
  input wire [DATA_WIDTH-1:0] write_data,
  input wire [DATA_WIDTH-1:0] macro_read_data,
  output wire macro_request,
  output reg macro_write_enable,
  output reg [ADDRESS_WIDTH-1:0] macro_address,
  output reg [DATA_WIDTH-1:0] macro_write_data,
  output reg [DATA_WIDTH-1:0] readback
);
  reg request_q;
  reg read_pending;

  // A reset sampled by the macro must discard any command in flight.
  assign macro_request = request_q & ~reset;

  always @(posedge clk) begin
    if (reset) begin
      request_q <= 1'b0;
      macro_write_enable <= 1'b0;
      macro_address <= 0;
      macro_write_data <= 0;
      read_pending <= 1'b0;
      readback <= 0;
    end else begin
      request_q <= request;
      macro_write_enable <= write_enable;
      macro_address <= address;
      macro_write_data <= write_data;

      // The SRAM presents the read after its sampling edge. Capture it on
      // the next edge, including when the following command is deselected.
      read_pending <= macro_request & ~macro_write_enable;
      if (read_pending)
        readback <= macro_read_data;
    end
  end
endmodule
