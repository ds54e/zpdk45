# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Run in a fresh fixture directory with the three input LEFs beside input.def.
set_thread_count 1
read_lef technology.lef
read_lef cells.lef
read_lef comparator.lef
read_def input.def
foreach layer [[[ord::get_db] getTech] getLayers] {
    if {[$layer getType] eq "ROUTING" && [$layer getName] ni {metal2 metal3}} {
        make_tracks [$layer getName]
    }
}
set_routing_layers -signal metal2-metal3 -clock metal2-metal3
global_route -guide_file route.guide
detailed_route -via_access_layer metal2 -via_in_pin_bottom_layer metal2 -via_in_pin_top_layer metal2 -output_drc route.drc -droute_end_iter 16
puts "ROUTE [detailed_route_num_drvs] [design_is_routed -verbose]"
write_def routed.def
write_db routed.odb
