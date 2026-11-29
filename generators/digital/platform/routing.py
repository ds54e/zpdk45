# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Rule-derived routing configuration and deterministic tapped placement."""
import json
from pathlib import Path
import re
from generators.pcells.tapvia import Inputs, ROOT


ANTENNA_REPAIR_MARGIN_PERCENT = 20


def layer_map(lef, *, root=ROOT):
    """Map every referenced LEF layer; never let a reader invent GDS layers."""
    layers = json.loads((Path(root) / 'tech/layers.json').read_text())['layers']
    by_name = {r['name']: r for r in layers}
    if len(by_name) != len(layers):
        raise ValueError('Duplicate tech layer')
    names = set()
    for line in lef.splitlines():
        statement = line.partition('#')[0].strip()
        match = re.fullmatch(r'LAYER\s+([^\s;]+)\s*;?', statement)
        if match:
            names.add(match[1])
    if not names:
        raise ValueError('No LEF layers')
    missing = names - by_name.keys()
    if missing:
        raise ValueError('LEF layer missing from tech/: ' + ', '.join(sorted(missing)))
    return {n: {'layer': by_name[n]['gds_layer'],
                'datatype': by_name[n]['purposes']['drawing']} for n in sorted(names)}


def nominal_rc(root=ROOT):
    from generators.digital.rcx.generate import generate
    return generate(Path(root)/'tech')


def signal_layers(root=ROOT):
    from generators.digital.platform.choices import SIGNAL_METAL_INDICES
    metals = [r['layer'] for r in Inputs(root).stack
              if r.get('layer', '').startswith('metal')]
    if len(metals) != 10:
        raise ValueError('Expected ten routing layers')
    first, last = SIGNAL_METAL_INDICES
    return metals[first:last+1]


def pin_layers(root=ROOT):
    """First signal layer in each direction, as declared in technology LEF."""
    from generators.digital.techlef.generate import generate
    lef = generate(Path(root)/'tech')
    directions = dict(re.findall(
        r'^LAYER (\w+)\n\s+TYPE ROUTING ;\n\s+DIRECTION (\w+) ;', lef, re.M))
    return tuple(next(layer for layer in signal_layers(root)
                      if directions[layer] == direction)
                 for direction in ('HORIZONTAL', 'VERTICAL'))


def antenna_repair():
    # The pinned Tcl bindings expose setDiffPAR but no getter. Read back the
    # current technology LEF before editing any of its antenna rules.
    return r'''apply {{} {
    set tech [ord::get_db_tech]
    set snapshot [file tempfile path [file join [pwd] antenna-tech-XXXXXX.lef]]
    try {
        close $snapshot
        if {![odb::write_tech_lef $tech $path]} {error "Cannot read back antenna rules"}
        set snapshot [open $path r]
        try {
            set lef [read $snapshot]
        } finally {
            close $snapshot
        }
    } finally {
        file delete $path
    }
    if {[regexp -lineanchor {^NONDEFAULTRULE } $lef]} {
        error "Cannot read antenna ratios from technology LEF with a non-default rule"
    }
    set original {}
    foreach {section name} [regexp -all -inline -lineanchor {^LAYER (\S+)\n.*?^END \1$} $lef] {
        # OpenDB omits the statement when the diffusion ratio is disabled.
        set ratio 0.0
        if {[regexp -line {^\s*ANTENNADIFFAREARATIO (.+) ;$} $section -> value]} {
            if {![string is double -strict $value]} {
                error "Expected a scalar antenna diffusion ratio on $name"
            }
            set ratio $value
        }
        dict set original $name $ratio
    }

    # A detailed wire can reach the driver on a different layer than its guide.
    # Remove the diffusion exemption for the guide check and restore it after repair.
    set saved {}
    try {
        foreach layer [$tech getLayers] {
            if {[$layer getType] ne "ROUTING"} {continue}
            set rule [$layer getDefaultAntennaRule]
            if {$rule eq "NULL"} {continue}
            dict set saved $rule [dict get $original [$layer getName]]
            $rule setDiffPAR [$rule getPAR]
        }
        # The pinned router requires a single-pin diffusion reference for jumps.
        repair_antennas TIELO -jumper_only -iterations 5 -ratio_margin MARGIN
    } finally {
        dict for {rule ratio} $saved {$rule setDiffPAR $ratio}
    }
}}
write_guides route.guide
'''.replace('MARGIN', str(ANTENNA_REPAIR_MARGIN_PERCENT))


ROUTED_ANTENNA_CHECK = '''set zpdk45_antenna_violations [check_antennas -report_file antennas.rpt]
puts "ROUTED_ANTENNA_VIOLATIONS $zpdk45_antenna_violations"
'''


def scripts(typical_library, *, root=ROOT):
    from decimal import Decimal
    from generators.digital.platform import choices as c
    from generators.digital.stdcells.architecture import load
    from generators.digital.stdcells.lef import SITE
    from generators.digital.stdcells.rail import rail_width
    i, arch = Inputs(root), load(root)
    metals = [r['layer'] for r in i.stack if r.get('layer', '').startswith('metal')]
    if len(metals) != 10:
        raise ValueError('Expected ten routing layers')
    signals = signal_layers(root)
    def um(nm):
        return format(Decimal(str(float(nm)))/1000, 'f')
    def rule(key):
        return i.rule(key)*i.dbu_nm
    pitch, height = arch['site_pitch_nm'], arch['row_height_nm']
    x, y = c.MARGIN_SITES*pitch, c.MARGIN_ROWS*height
    width, rows = c.CORE_SITES*pitch, c.CORE_ROWS*height
    normal = 'R'+'0'
    floorplan = (f'initialize_floorplan -site {SITE} '
        f'-die_area {{0 0 {um(width+2*x)} {um(rows+2*y)}}} '
        f'-core_area {{{um(x)} {um(y)} {um(x+width)} {um(y+rows)}}}\n'
        '# Project choice: separated unmirrored rows.\n'
        'foreach row [[ord::get_db_block] getRows] {\n'
        f'    if {{[$row getOrient] ne "{normal}"}} {{odb::dbRow_destroy $row}}\n'
        '}\n'
        f'if {{[llength [[ord::get_db_block] getRows]] != {c.usable_rows()}}} '
        '{error "Unexpected usable row count"}\n')
    # Pack adjacent logic/tap pairs in site order. No filler geometry is needed:
    # each well island receives a tap, including islands separated by whitespace.
    placement = '''# Project choice: deterministic row packing with one abutting tap per cell.
set block [ord::get_db_block]
set tap_master [[ord::get_db] findMaster TAP_MASTER]
set tap_width [$tap_master getWidth]
set rows [lsort -command {apply {{a b} {
    expr {[lindex [$a getOrigin] 1] - [lindex [$b getOrigin] 1]}
}}} [$block getRows]]
set row_index 0
set cursor [lindex [[lindex $rows 0] getOrigin] 0]
set originals [lsort -command {apply {{a b} {
    string compare [$a getName] [$b getName]
}}} [$block getInsts]]
foreach inst $originals {
    set master [$inst getMaster]
    set width [$master getWidth]
    if {$width > TAP_DISTANCE} {error "Cell wider than tap-distance contract"}
    set row [lindex $rows $row_index]
    set origin [$row getOrigin]
    set end [expr {[lindex $origin 0]+[$row getSiteCount]*[[$row getSite] getWidth]}]
    if {$cursor+$width+$tap_width > $end} {
        incr row_index
        if {$row_index >= [llength $rows]} {error "Design does not fit tapped rows"}
        set row [lindex $rows $row_index]
        set origin [$row getOrigin]
        set cursor [lindex $origin 0]
        set end [expr {$cursor+[$row getSiteCount]*[[$row getSite] getWidth]}]
    }
    if {$cursor+$width+$tap_width > $end} {error "Cell and tap exceed row width"}
    $inst setOrient [$row getOrient]
    $inst setLocation $cursor [lindex $origin 1]
    $inst setPlacementStatus PLACED
    incr cursor $width
    set tap [odb::dbInst_create $block $tap_master "tap_[$inst getName]"]
    $tap setOrient [$row getOrient]
    $tap setLocation $cursor [lindex $origin 1]
    $tap setPlacementStatus FIRM
    incr cursor $tap_width
}
'''.replace('TAP_MASTER', c.TAP_MASTER).replace('TAP_DISTANCE', str(int(i.rule('PRJ.WELL.TAP.1'))))
    tracks = ('# Project offset in grid steps; pitch comes from technology LEF.\n'
              'foreach layer [[[ord::get_db] getTech] getLayers] {\n'
              '    if {[$layer getType] eq "ROUTING"} {\n'
              f'        make_tracks [$layer getName] -x_offset {um(c.TRACK_OFFSET_GRID_STEPS*i.grid*i.dbu_nm)} '
              f'-y_offset {um(c.TRACK_OFFSET_GRID_STEPS*i.grid*i.dbu_nm)}\n'
              '    }\n}\n'
              f'set_routing_layers -signal {signals[0]}-{signals[-1]} -clock {signals[0]}-{signals[-1]}\n')
    lower, upper = [metals[n] for n in c.STRAP_METAL_INDICES]
    pdn = ('# Project strap choices are multiples of row height and minimum width.\n'
           'add_global_connection -net VDD -pin_pattern {^VDD$} -power\n'
           'add_global_connection -net VSS -pin_pattern {^VSS$} -ground\n'
           'global_connect\n'
           'set_voltage_domain -name CORE -power VDD -ground VSS\n'
           f'define_pdn_grid -name core -voltage_domains {{CORE}} -pins {{{upper}}}\n'
           f'add_pdn_stripe -grid core -layer {metals[0]} -width {um(rail_width(root=root)*i.dbu_nm)} -followpins\n')
    for layer, offset in zip((lower, upper), c.STRAP_OFFSET_ROWS):
        pdn += (f'add_pdn_stripe -grid core -layer {layer} '
                f'-width {um(c.STRAP_WIDTHS*rule(layer.upper()+".1"))} '
                f'-pitch {um(c.STRAP_PITCH_ROWS*height)} '
                f'-spacing {um(c.STRAP_SPACING_ROWS*height)} -offset {um(offset*height)}\n')
    pdn += (f'add_pdn_connect -grid core -layers {{{metals[0]} {upper}}}\n'
            f'add_pdn_connect -grid core -layers {{{lower} {upper}}}\n'
            'pdngen -failed_via_report pdn-failed-vias.rpt\n')
    flow = '''# Set zpdk45_netlist and zpdk45_top before sourcing this script.
set zpdk45_platform [file dirname [file normalize [info script]]]
read_lef [file join $zpdk45_platform ../lef/zpdk45.tech.lef]
read_lef [file join $zpdk45_platform ../../libs.ref/zpdk45_std/lef/zpdk45_std.lef]
read_liberty [file join $zpdk45_platform ../../libs.ref/zpdk45_std/liberty/TYPICAL]
read_verilog $zpdk45_netlist
link_design $zpdk45_top
source [file join $zpdk45_platform floorplan.tcl]
source [file join $zpdk45_platform tracks.tcl]
source [file join $zpdk45_platform rc.tcl]
source [file join $zpdk45_platform tapcell.tcl]
place_pins -hor_layers HOR_LAYER -ver_layers VER_LAYER
check_placement -verbose
write_def placed.def
write_db placed.odb
source [file join $zpdk45_platform pdn.tcl]
write_def pdn.def
write_db pdn.odb
foreach net {VDD VSS} {
    check_power_grid -net $net -error_file power-$net.rpt
    puts "POWER_GRID_OK $net"
}
global_route -guide_file route.guide -critical_nets_percentage CRITICAL_NETS_PERCENTAGE
'''.replace('TYPICAL', typical_library).replace('HOR_LAYER', pin_layers(root)[0]).replace('VER_LAYER', pin_layers(root)[1]).replace('CRITICAL_NETS_PERCENTAGE', str(c.CRITICAL_NETS_PERCENTAGE))
    flow += antenna_repair()+'''\
detailed_route -output_drc route.drc -output_guide_coverage guide-coverage.rpt
set zpdk45_route_drvs [detailed_route_num_drvs]
puts "ROUTE_DRVS $zpdk45_route_drvs"
if {$zpdk45_route_drvs != 0} {
    error "Detailed routing violations: $zpdk45_route_drvs (route.drc)"
}
'''+ROUTED_ANTENNA_CHECK+'''\
if {$zpdk45_antenna_violations != 0} {
    error "Routed antenna violations: $zpdk45_antenna_violations (antennas.rpt)"
}
write_def routed.def
write_db routed.odb
'''
    return {'floorplan.tcl': floorplan, 'tapcell.tcl': placement, 'tracks.tcl': tracks,
            'pdn.tcl': pdn, 'rc.tcl': nominal_rc(root), 'route.tcl': flow}
