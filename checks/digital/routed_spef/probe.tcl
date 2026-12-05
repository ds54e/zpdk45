# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0

read_liberty fixture.lib
read_verilog top.v
link_design routed_top

puts "@UNITS"
report_units

set top_ports {}
foreach port [get_ports *] {
    lappend top_ports [get_full_name $port]
}
puts "@PORTS"
foreach name [lsort $top_ports] {
    puts $name
}
puts "@NETLIST"
set seen {}
foreach net [get_nets -hierarchical *] {
    set net [sta::Net_highest_connected_net $net]
    set name [get_full_name $net]
    if {$name in $seen} {continue}
    lappend seen $name
    foreach pin [sta::net_connected_pins_sorted $net] {
        set endpoint [get_full_name $pin]
        set direction [get_property $pin direction]
        if {$endpoint in $top_ports} {
            puts "P $name $endpoint $direction"
        } elseif {[sta::Pin_is_leaf $pin]} {
            set master [get_property [sta::Pin_instance $pin] ref_name]
            puts "P $name $endpoint $direction $master"
        }
    }
    foreach pin [sta::net_driver_pins $net] {
        puts "D $name [get_full_name $pin]"
    }
}

create_clock -name timing_reference -period 2
create_clock -period 2 [get_ports clk]
set_input_delay -clock timing_reference 0 [get_ports {data[0]}]
set_output_delay -clock timing_reference 0.1 [get_ports {out tap[0] spur}]
set_input_transition 0.020 [get_ports {data[0]}]
set_load 0.003 [get_ports {tap[0]}]
set_load 0.004 [get_ports spur]
set_load 0.004 [get_ports near_mon]

read_spef -coupling_reduction_factor 1.0 input.spef
puts "@ANNOTATION"
report_parasitic_annotation -report_unannotated
puts "@TAP_LOAD"
report_net -digits 6 {tap[0]}
puts "@NEAR_LOAD"
report_net -digits 6 near
puts "@TIMED_PATH"
report_checks -from [get_ports {data[0]}] -to [get_ports out] -path_delay max -fields {cap slew input net} -digits 9
puts "@ALIAS_PATH"
report_checks -from [get_ports {data[0]}] -to [get_ports {tap[0]}] -path_delay max -fields {cap slew input net} -digits 9
puts "@SPUR_PATH"
report_checks -from [get_ports {data[0]}] -to [get_ports spur] -path_delay max -fields {cap slew input net} -digits 9
puts "@END"
