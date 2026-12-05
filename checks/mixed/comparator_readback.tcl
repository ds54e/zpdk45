# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Read the persisted database, with individual cut and enclosure rectangles.
proc geometry {box dx dy} {
    set layer [[$box getTechLayer] getName]
    return [list $layer [expr {[$box xMin]+$dx}] [expr {[$box yMin]+$dy}] \
                        [expr {[$box xMax]+$dx}] [expr {[$box yMax]+$dy}]]
}

proc emit_route {name shape} {
    if {![$shape isVia]} {
        puts "WIRE $name [geometry $shape 0 0]"
        return
    }
    lassign [$shape getViaXY] x y
    set via [$shape getTechVia]
    if {$via eq "NULL"} {set via [$shape getVia]}
    foreach box [$via getBoxes] {puts "WIRE $name [geometry $box $x $y]"}
}

set block [ord::get_db_block]
set dut [$block findInst dut]
puts "PLACEMENT [$block getDbUnitsPerMicron] [$dut getOrient] [$dut getPlacementStatus] [$dut getLocation] [$dut getOrigin]"
lassign [$dut getOrigin] dx dy
set itr [odb::new_dbWirePathItr]
set path [odb::new_dbWirePath]
set piece [odb::new_dbWirePathShape]
foreach net [$block getNets] {
    set name [$net getName]
    foreach iterm [$net getITerms] {
        if {[$iterm getInst] ne $dut} {error "Unexpected instance on $name"}
        set mterm [$iterm getMTerm]
        foreach pin [$mterm getMPins] {
            foreach box [$pin getGeometry] {
                puts "MACRO $name [$mterm getName] [geometry $box $dx $dy]"
            }
        }
    }
    foreach bterm [$net getBTerms] {
        foreach pin [$bterm getBPins] {
            foreach box [$pin getBoxes] {
                puts "TOP $name [$bterm getName] [geometry $box 0 0]"
            }
        }
    }
    foreach swire [$net getSWires] {
        foreach box [$swire getWires] {emit_route $name $box}
    }
    set wire [$net getWire]
    if {$wire eq "NULL"} {continue}
    $itr begin $wire
    while {[$itr getNextPath $path]} {
        while {[$itr getNextShape $piece]} {
            emit_route $name [odb::dbWirePathShape_shape_get $piece]
        }
    }
}
