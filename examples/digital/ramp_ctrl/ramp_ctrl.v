// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0
module ramp_ctrl (
    input wire clk,
    input wire rst_n,
    input wire start,
    input wire cmp,
    output reg ramp_en,
    output reg [3:0] data,
    output reg done
);
    reg reset_sample, running;
    reg cmp_sample, cmp_sync;
    always @(posedge clk) begin
        reset_sample <= rst_n;
        running <= reset_sample;
        cmp_sample <= cmp;
        cmp_sync <= cmp_sample;
    end

    reg cmp_at_start;
    reg [3:0] count;
    wire tripped = cmp_at_start || cmp_sync;
    wire [3:0] next_count = count + 4'd1;
    always @(posedge clk) begin
        if (!running) begin
            ramp_en <= 1'b0;
            data <= 4'd0;
            done <= 1'b0;
            cmp_at_start <= 1'b0;
            count <= 4'd0;
        end else if (ramp_en) begin
            if (tripped || count == 4'd14) begin
                // Count through the edge that raised cmp_sync, or use zero
                // if it was already high at acceptance. Timeout is this edge.
                data <= tripped ? count : next_count;
                ramp_en <= 1'b0;
                done <= 1'b1;
            end else begin
                count <= next_count;
            end
        end else if (start) begin
            ramp_en <= 1'b1;
            data <= 4'd0;
            done <= 1'b0;
            cmp_at_start <= cmp_sync;
            count <= 4'd0;
        end
    end
endmodule
