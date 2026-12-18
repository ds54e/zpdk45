# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Dump routed centerlines, drawn wire bounds and pin access boxes from OpenDB.
set block [ord::get_db_block]
set file [open geometry.tsv w]
puts $file "DBU\t[$block getDbUnitsPerMicron]"
set iterator [odb::new_dbWirePathItr]
set path [odb::new_dbWirePath]
set step [odb::new_dbWirePathShape]
foreach net [$block getNets] {
    set type [$net getSigType]
    if {$type in {POWER GROUND}} {continue}
    set wire [$net getWire]
    puts $file "NET\t[$net getName]\t$type\t[expr {$wire ne "NULL"}]"
    foreach pin [$net getITerms] {
        set master [[[$pin getInst] getMaster] getName]
        puts $file "PIN\t[$pin getName]\t[$pin getIoType]\t$master"
        foreach geometry [$pin getGeometries] {
            lassign $geometry layer box
            puts $file "BOX\t[$layer getName]\t[odb::Rect_xMin $box]\t[odb::Rect_yMin $box]\t[odb::Rect_xMax $box]\t[odb::Rect_yMax $box]"
        }
    }
    foreach port [$net getBTerms] {
        puts $file "PIN\t[$port getName]\t[$port getIoType]\t"
        foreach pin [$port getBPins] {
            foreach box [$pin getBoxes] {
                puts $file "BOX\t[[$box getTechLayer] getName]\t[$box xMin]\t[$box yMin]\t[$box xMax]\t[$box yMax]"
            }
        }
    }
    if {$wire eq "NULL"} {continue}
    odb::dbWirePathItr_begin $iterator $wire
    while {[odb::dbWirePathItr_getNextPath $iterator $path]} {
        if {[odb::dbWirePath_is_short_get $path]} {
            error "Virtual short in routed net [$net getName]"
        }
        set point [odb::dbWirePath_point_get $path]
        set x [odb::Point_x $point]
        set y [odb::Point_y $point]
        while {[odb::dbWirePathItr_getNextShape $iterator $step]} {
            set point [odb::dbWirePathShape_point_get $step]
            set next_x [odb::Point_x $point]
            set next_y [odb::Point_y $point]
            set shape [odb::dbWirePathShape_shape_get $step]
            if {[odb::dbShape_isVia $shape]} {
                set via [odb::dbShape_getTechVia $shape]
                if {$via eq "NULL"} {set via [odb::dbShape_getVia $shape]}
                set lower [[$via getBottomLayer] getName]
                set upper [[$via getTopLayer] getName]
                puts $file "VIA\t$lower\t$upper\t$next_x\t$next_y"
                foreach box [$via getBoxes] {
                    set layer [$box getTechLayer]
                    puts $file "VBOX\t[$layer getName]\t[$layer getType]\t[$box xMin]\t[$box yMin]\t[$box xMax]\t[$box yMax]"
                }
            } elseif {[odb::dbShape_isSegment $shape]} {
                set layer [odb::dbShape_getTechLayer $shape]
                if {$x == $next_x && $y != $next_y} {
                    set width [odb::dbShape_getDX $shape]
                } elseif {$y == $next_y && $x != $next_x} {
                    set width [odb::dbShape_getDY $shape]
                } else {
                    error "Invalid routed segment on [$net getName]"
                }
                set bounds [list [odb::dbShape_xMin $shape] [odb::dbShape_yMin $shape] \
                                 [odb::dbShape_xMax $shape] [odb::dbShape_yMax $shape]]
                puts $file "SEG\t[$layer getName]\t$width\t$x\t$y\t$next_x\t$next_y\t[join $bounds \t]"
            } else {
                error "Unsupported wire shape on [$net getName]"
            }
            set x $next_x
            set y $next_y
        }
    }
}
close $file
