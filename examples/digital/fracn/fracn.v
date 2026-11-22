// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0
module fracn (
    input wire clk,
    input wire rst_n,
    input wire serial_clk,
    input wire serial_in,
    input wire serial_cs_n,
    output wire serial_out,
    output reg tick,
    output reg [18:0] modulus_used
);
    // Synchronous assertion and release, each through two clocked stages.
    reg reset_sample, running;
    always @(posedge clk) begin
        reset_sample <= rst_n;
        running <= reset_sample;
    end

    reg sclk_sample, sclk_sync, sclk_previous;
    reg mosi_sample, mosi_sync;
    reg cs_sample, cs_sync;
    always @(posedge clk) begin
        sclk_sample <= serial_clk;
        sclk_sync <= sclk_sample;
        mosi_sample <= serial_in;
        mosi_sync <= mosi_sample;
        cs_sample <= serial_cs_n;
        cs_sync <= cs_sample;
        sclk_previous <= sclk_sync;
    end

    localparam [6:0] INTEGER = 0, FRACTION = 1, MODE = 2, GATE = 3, STATUS = 4;
    reg [18:0] integer_word, fraction_word, gate_word, status_word;
    reg enabled;
    reg [1:0] order;
    reg [4:0] bit_count;
    reg [7:0] command;
    reg [18:0] data_in, data_out;
    wire serial_edge = !cs_sync && sclk_sync && !sclk_previous;
    wire [6:0] address_in = {command[5:0], mosi_sync};
    wire [18:0] write_word = {data_in[17:0], mosi_sync};
    wire write_config = serial_edge && (bit_count == 26) && !command[7];
    assign serial_out = !cs_sync && (bit_count >= 8) && (bit_count < 27) && data_out[18];

    always @(posedge clk) begin
        if (!running) begin
            bit_count <= 0;
            command <= 0;
            data_in <= 0;
            data_out <= 0;
            integer_word <= 19'd8;
            fraction_word <= 0;
            enabled <= 0;
            order <= 0;
            gate_word <= 19'd64;
        end else if (cs_sync) begin
            bit_count <= 0;
        end else if (serial_edge && bit_count < 27) begin
            bit_count <= bit_count + 1'b1;
            if (bit_count < 8) begin
                command <= {command[6:0], mosi_sync};
                if (bit_count == 7) begin
                    case (address_in)
                        INTEGER:  data_out <= integer_word;
                        FRACTION: data_out <= fraction_word;
                        MODE:     data_out <= {16'b0, order, enabled};
                        GATE:     data_out <= gate_word;
                        STATUS:   data_out <= status_word;
                        default:  data_out <= 0;
                    endcase
                end
            end else begin
                data_in <= write_word;
                data_out <= {data_out[17:0], 1'b0};
                if (write_config) begin
                    case (command[6:0])
                        INTEGER: if (write_word >= 4 && write_word <= 19'h7fffb)
                                     integer_word <= write_word;
                        FRACTION: fraction_word <= write_word;
                        MODE:     {order, enabled} <= write_word[2:0];
                        GATE:     if (write_word != 0) gate_word <= write_word;
                        default: ;
                    endcase
                end
            end
        end
    end

    // Three first-order sections. Each feeds its new residue to the next.
    reg [18:0] residue1, residue2, residue3;
    wire [19:0] sum1 = {1'b0, residue1} + {1'b0, fraction_word};
    wire [19:0] sum2 = {1'b0, residue2} + {1'b0, sum1[18:0]};
    wire [19:0] sum3 = {1'b0, residue3} + {1'b0, sum2[18:0]};
    reg carry2_previous, carry3_previous, carry3_older;
    wire signed [3:0] first = $signed({3'b0, sum1[19]});
    wire signed [3:0] second = first + $signed({3'b0, sum2[19]})
                              - $signed({3'b0, carry2_previous});
    wire signed [3:0] third = second + $signed({3'b0, sum3[19]})
                             - $signed({2'b0, carry3_previous, 1'b0})
                             + $signed({3'b0, carry3_older});
    reg signed [3:0] step;
    always @* begin
        case (order)
            2'd1: step = first;
            2'd2: step = second;
            2'd3: step = third;
            default: step = 0;
        endcase
    end

    reg [18:0] active_modulus, divider_left, gate_left, measured_ticks;
    wire divide_done = divider_left == 1;
    wire gate_done = gate_left == 1;
    wire recfg_mash = write_config &&
                      (command[6:0] == FRACTION || command[6:0] == MODE);
    wire [18:0] adjusted = integer_word + {{15{step[3]}}, step};

    always @(posedge clk) begin
        if (!running || !enabled || recfg_mash) begin
            residue1 <= 0;
            residue2 <= 0;
            residue3 <= 0;
            carry2_previous <= 0;
            carry3_previous <= 0;
            carry3_older <= 0;
        end else if (divide_done) begin
            residue1 <= sum1[18:0];
            residue2 <= sum2[18:0];
            residue3 <= sum3[18:0];
            carry2_previous <= sum2[19];
            carry3_previous <= sum3[19];
            carry3_older <= carry3_previous;
        end
    end

    always @(posedge clk) begin
        if (!running) begin
            divider_left <= 19'd8;
            active_modulus <= 19'd8;
            modulus_used <= 19'd8;
            tick <= 0;
        end else begin
            tick <= divide_done;
            if (divide_done) begin
                modulus_used <= active_modulus;
                if (enabled && !recfg_mash) begin
                    active_modulus <= adjusted;
                    divider_left <= adjusted;
                end else begin
                    active_modulus <= integer_word;
                    divider_left <= integer_word;
                end
            end else begin
                divider_left <= divider_left - 1'b1;
            end
        end
    end

    always @(posedge clk) begin
        if (!running) begin
            gate_left <= 19'd64;
            measured_ticks <= 0;
            status_word <= 0;
        end else if (gate_done) begin
            status_word <= measured_ticks + divide_done;
            gate_left <= gate_word;
            measured_ticks <= 0;
        end else begin
            gate_left <= gate_left - 1'b1;
            measured_ticks <= measured_ticks + divide_done;
        end
    end
endmodule
