# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Synthetic project values.
create_clock -name core -period 0.22 -waveform {0 0.08} [get_ports clk]
set_input_transition -min 0.025 [all_inputs]
set_input_transition -max 0.040 [all_inputs]
set_input_delay -clock core -min 0.15 [get_ports {data_in addr_in cs_in we_in}]
set_input_delay -clock core -max 0.25 [get_ports {data_in addr_in cs_in we_in}]
set_output_delay -clock core -min -0.02 [all_outputs]
set_output_delay -clock core -max 0.08 [all_outputs]
set_load 0.004 [all_outputs]
