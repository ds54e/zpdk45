// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0
module CMP_NEIGHBOR(input A, input CLK, output reg Y);
    reg q;

    always @(posedge CLK) begin
        q <= A;
        Y <= q;
    end
endmodule
