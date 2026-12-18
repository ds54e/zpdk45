# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Project values in ns and pF.
create_clock -name clk -period 2.0 -waveform {0.0 1.0} [get_ports clk]
set_clock_transition 0.04 [get_clocks clk]
set_input_transition 0.04 [get_ports clk]
set_input_delay -clock clk 0.0 [get_ports {reset request write_enable address* write_data*}]
set_output_delay -clock clk 0.0 [get_ports {readback*}]
set_load 0.004 [get_ports {readback*}]
