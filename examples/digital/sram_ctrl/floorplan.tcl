# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Project dimensions in micrometres. The rows end below the SRAM access edge.
initialize_floorplan -site zpdk45_core -die_area {0 0 77 103} -core_area {3.8 4.2 70.3 99.4}
set block [ord::get_db_block]
set units [$block getDbUnitsPerMicron]
foreach row [$block getRows] {
    if {[$row getOrient] ne "R0" || [lindex [$row getOrigin] 1] >= round(29.4 * $units)} {
        odb::dbRow_destroy $row
    }
}
set sram [$block findInst sram]
$sram setOrient R0
$sram setLocation [expr {round(8.4 * $units)}] [expr {round(31.5 * $units)}]
set bound [$sram getBBox]
set die [$block getDieArea]
if {[$bound xMax] > [odb::Rect_xMax $die] || [$bound yMax] > [odb::Rect_yMax $die]} {
    error "SRAM exceeds the die outline"
}
$sram setPlacementStatus FIRM
set driver [$block findInst sram_clock]
$driver setOrient R0
$driver setLocation [expr {round(4.94 * $units)}] [expr {round(26.6 * $units)}]
$driver setPlacementStatus FIRM
set_dont_touch [get_cells sram]
set_dont_touch [get_nets sram_clk]

# Use the flow's tapped placement on the row region.
close [open scaled-floorplan.tsv w]
