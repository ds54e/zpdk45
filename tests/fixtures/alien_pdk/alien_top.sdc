# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Synthetic constraints for alien_top (supplies VPWR and VGND, clock clk_alien).
create_clock -name clk_alien -period 2.0 [get_ports clk_alien]
set_input_delay 0.1 -clock clk_alien [get_ports {din_alien agg_alien}]
set_output_delay 0.1 -clock clk_alien [get_ports {dout_alien agg_out_alien}]
set_load 0.002 [get_ports {dout_alien agg_out_alien}]
