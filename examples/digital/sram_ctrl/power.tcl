# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Project strap widths and pitch are multiples of kit routing dimensions.
set block [ord::get_db_block]
set units [$block getDbUnitsPerMicron]
set core [$block getCoreArea]
set row_area [odb::new_Rect [odb::Rect_xMin $core] [odb::Rect_yMin $core] \
    [odb::Rect_xMax $core] [expr {round(29.4 * $units)}]]
$block setCoreArea $row_area
add_global_connection -net VDD -pin_pattern {^VDD$} -power
add_global_connection -net VSS -pin_pattern {^VSS$} -ground
global_connect
set_voltage_domain -name CORE -power VDD -ground VSS
define_pdn_grid -name core -voltage_domains {CORE} -pins {metal4}
add_pdn_stripe -grid core -layer metal1 -width 0.14 -followpins
add_pdn_stripe -grid core -layer metal3 -width 0.14 -pitch 5.6 -spacing 1.4 -offset 0.7
add_pdn_stripe -grid core -layer metal4 -width 0.28 -pitch 7 -spacing 2.1 -offset 1.4

# Place one narrow metal4 stripe directly below each SRAM rail. The routing
# lead crosses the space between the row grid and macro boundary on metal4.
set sram [$block findInst sram]
set core_left [odb::Rect_xMin [$block getCoreArea]]
set centers {}
foreach supply {VDD VSS} {
    set iterm [$sram findITerm $supply]
    set shapes [$iterm getGeometries]
    if {[llength $shapes] != 1} {error "Expected one SRAM $supply access rectangle"}
    lassign [lindex $shapes 0] layer rect
    if {[$layer getName] ne "metal4"} {error "Expected metal4 SRAM power access"}
    lappend centers [odb::Rect_xCenter $rect]
}
lassign $centers power_x ground_x
set offset [expr {double($power_x - $core_left) / $units}]
set spacing [expr {double($ground_x - $power_x) / $units - 0.14}]
add_pdn_stripe -grid core -layer metal4 -nets {VDD VSS} -starts_with POWER \
    -number_of_straps 1 -width 0.14 -pitch 5.6 -spacing $spacing -offset $offset
add_pdn_connect -grid core -layers {metal1 metal4}
add_pdn_connect -grid core -layers {metal3 metal4}
pdngen -failed_via_report pdn-failed-vias.rpt
foreach supply {VDD VSS} {
    set iterm [$sram findITerm $supply]
    lassign [lindex [$iterm getGeometries] 0] layer rect
    set low [odb::Rect_xMin $rect]
    set high [odb::Rect_xMax $rect]
    set bottom [odb::Rect_yMin $rect]
    set net [$block findNet $supply]
    set stripe_end -1
    foreach swire [$net getSWires] {
        foreach box [$swire getWires] {
            if {![$box isVia] && [$box getTechLayer] eq $layer &&
                [$box xMin] == $low && [$box xMax] == $high} {
                set stripe_end [expr {max($stripe_end, [$box yMax])}]
            }
        }
    }
    if {$stripe_end < 0 || $stripe_end >= $bottom} {error "Missing dedicated $supply stripe"}
    set extension [odb::dbSWire_create $net ROUTED]
    odb::dbSBox_create $extension $layer $low [expr {$stripe_end - ($high - $low)}] \
        $high [odb::Rect_yMax $rect] STRIPE
}
$block setCoreArea $core
