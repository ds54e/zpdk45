# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Reopen a routed database and export its actual mask rectangles and pin boxes.
read_db $::env(ZPDK45_ROUTED_ODB)
write_def reopened.def
set block [ord::get_db_block]
set file [open geometry.tsv w]
proc row {args} {
    global file
    foreach word $args {
        if {[regexp {[\t\n\r]} $word]} {error "Unsupported name in routed database"}
    }
    puts $file [join $args \t]
}
proc box {tag shape dx dy} {
    set layer [$shape getTechLayer]
    row $tag [$layer getName] [expr {[$shape xMin]+$dx}] [expr {[$shape yMin]+$dy}] \
        [expr {[$shape xMax]+$dx}] [expr {[$shape yMax]+$dy}]
}
proc mask {shape special} {
    if {[$shape isVia]} {
        lassign [$shape getViaXY] x y
        set via [$shape getTechVia]
        if {$via eq "NULL"} {
            if {$special} {set via [$shape getBlockVia]} else {set via [$shape getVia]}
        }
        if {$via eq "NULL"} {error "Routed via without a definition"}
        row VIA [$via getName] $x $y
        foreach item [$via getBoxes] {box VBOX $item $x $y}
    } else {
        if {$special && [$shape getDirection] eq "OCT"} {error "Non-Manhattan special wire"}
        if {!$special && ![$shape isSegment]} {error "Unsupported detailed wire shape"}
        box METAL $shape 0 0
    }
}

row BLOCK [$block getName] [$block getDbUnitsPerMicron]
foreach inst [$block getInsts] {
    if {![$inst isPlaced]} {error "Unplaced routed instance"}
    row INST [$inst getName] [[$inst getMaster] getName] [$inst getOrient] {*}[$inst getOrigin]
}

set iterator [odb::new_dbWirePathItr]
set path [odb::new_dbWirePath]
set step [odb::new_dbWirePathShape]
foreach net [$block getNets] {
    row NET [$net getName] [$net getSigType]
    foreach pin [$net getITerms] {
        row PIN [[$pin getInst] getName] [[$pin getMTerm] getName] [$pin getIoType]
        foreach geometry [$pin getGeometries] {
            lassign $geometry layer rect
            row ACCESS [$layer getName] [odb::Rect_xMin $rect] [odb::Rect_yMin $rect] \
                [odb::Rect_xMax $rect] [odb::Rect_yMax $rect]
        }
    }
    foreach pin [$net getBTerms] {
        row PIN {} [$pin getName] [$pin getIoType]
        foreach physical [$pin getBPins] {
            foreach item [$physical getBoxes] {box ACCESS $item 0 0}
        }
    }
    foreach wire [$net getSWires] {
        foreach shape [$wire getWires] {mask $shape 1}
    }
    set wire [$net getWire]
    if {$wire eq "NULL"} {continue}
    $iterator begin $wire
    while {[$iterator getNextPath $path]} {
        if {[odb::dbWirePath_is_short_get $path]} {error "Virtual short in routed wire"}
        set point [odb::dbWirePath_point_get $path]
        set x [odb::Point_x $point]
        set y [odb::Point_y $point]
        while {[$iterator getNextShape $step]} {
            set point [odb::dbWirePathShape_point_get $step]
            set next_x [odb::Point_x $point]
            set next_y [odb::Point_y $point]
            set shape [odb::dbWirePathShape_shape_get $step]
            if {![$shape isVia] && (($x == $next_x) == ($y == $next_y))} {
                error "Non-Manhattan or zero-length detailed wire"
            }
            mask $shape 0
            set x $next_x
            set y $next_y
        }
    }
}
row END
close $file
