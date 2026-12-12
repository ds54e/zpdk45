# Times are in library units (ps).
create_clock -name clk -period 600 [get_ports clk]
set_clock_uncertainty 20 [get_clocks clk]
set_output_delay 25 -clock clk [get_ports dout]
