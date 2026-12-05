// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0

module branch(input a, output y);
    BUF_X1 \stage.1  (.A(a), .Y(y));
endmodule

module portless_top;
    wire src, link, sink;
    BUF_X1 source_buf (.A(src), .Y(link));
    BUF_X1 load_buf (.A(link), .Y(sink));
endmodule

module routed_top(
    input [0:0] data,
    input clk, near, stub, vdd, vss,
    output [0:0] tap,
    output out, spur, clk_mon, clk_spur, near_mon
);
    BUF_X1 stage$0 (.A(data[0]), .Y(tap[0]));
    branch chain (.a(tap[0]), .y(out));
    assign spur = tap[0];
    assign clk_mon = clk;
    assign clk_spur = clk;
    assign near_mon = near;
endmodule
