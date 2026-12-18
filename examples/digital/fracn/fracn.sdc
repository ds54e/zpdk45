# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Clock period, transition, I/O delays and output load are project values.
create_clock -name clk -period 4.0 [get_ports clk]
set_clock_transition 0.04 [get_clocks clk]
set_input_transition 0.04 [get_ports clk]
set_false_path -from [get_ports {rst_n serial_clk serial_in serial_cs_n}]
set_load 0.004 [all_outputs]
set_output_delay 0.0 -clock clk [all_outputs]
