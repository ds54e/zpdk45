# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Project timing and load values for the two-register comparator neighbor.
create_clock -name CLK -period 2.0 [get_ports CLK]
set_clock_transition 0.04 [get_clocks CLK]
set_input_transition 0.04 [get_ports A]
set_load 0.004 [all_outputs]
