# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0

read_liberty fixture.lib
read_verilog top.v
link_design portless_top
puts "@PORTS"
foreach port [get_ports -quiet *] {puts [get_full_name $port]}
read_spef -coupling_reduction_factor 1.0 input.spef
puts "@ANNOTATION"
report_parasitic_annotation -report_unannotated
puts "@LINK_LOAD"
report_net -digits 6 link
puts "@END"
