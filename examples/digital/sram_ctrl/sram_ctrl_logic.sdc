# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Project values in ns and pF.
create_clock -name clk -period 2.0 -waveform {0.0 1.0} [get_ports clk]
set_clock_transition 0.04 [get_clocks clk]
set_input_transition 0.04 [get_ports clk]
set_input_delay -clock clk 0.0 [get_ports {reset request write_enable address* write_data*}]
set_output_delay -clock clk 0.0 [get_ports {readback*}]
set_load 0.004 [get_ports {readback*}]

# Project boundary values for the 4x2 SRAM. The read arrival bounds round
# out the Liberty clock-to-DOUT delays across corners up to 4 fF DOUT load.
set_input_delay -clock clk -min 0.26 [get_ports macro_read_data*]
set_input_delay -clock clk -max 0.58 [get_ports macro_read_data*]

# The command limits cover SRAM input setup and hold. Use negative hold
# for the minimum output delay and round the largest input load up to 3 fF.
set macro_commands [get_ports {macro_request macro_write_enable macro_address* macro_write_data*}]
set_output_delay -clock clk -min -0.012 $macro_commands
set_output_delay -clock clk -max 0.060 $macro_commands
set_load 0.003 $macro_commands
