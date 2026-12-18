# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Clock period and transition, I/O delays and output load are project values.
create_clock -name clk -period 2.0 [get_ports clk]
set_clock_transition 0.04 [get_clocks clk]
set_input_transition 0.04 [get_ports clk]
set_false_path -from [get_ports {rst_n cmp}]
set_input_delay 0.0 -clock clk [get_ports start]
set_output_delay 0.0 -clock clk [all_outputs]
set_load 0.004 [all_outputs]
