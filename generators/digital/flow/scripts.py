# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fresh-process stage scripts using only installed layout files."""
import re
from generators.digital.platform.choices import SYNTH_DONT_USE
from generators.digital.platform.routing import ROUTED_ANTENNA_CHECK, antenna_repair
from generators.sram.timing.view_guard import guard_file
from . import choices
from .kit_select import lef_site_size


def quote(value):
    value = str(value)
    if any(c in value for c in '{}\n\r\\'):
        raise ValueError('Unsupported Tcl path or identifier')
    return '{'+value+'}'


def synthesis(top, sources, liberty, blackboxes=()):
    def q(value):
        value = str(value)
        if any(c in value for c in '\n\r"\\'):
            raise ValueError('Unsupported synthesis path')
        return '"'+value+'"'
    lib = q(liberty)
    source_commands = 'read_verilog '+' '.join(q(p) for p in sources)
    guard_file(liberty)
    exclusions = ''.join(f' -dont_use {name}' for name in SYNTH_DONT_USE)
    return '\n'.join([f'read_liberty -lib {lib}',
        *(f'read_verilog -lib {q(p)}' for p in blackboxes),
        source_commands,
        f'synth -top {top} -flatten -noabc',
        *(['delete t:$scopeinfo'] if blackboxes else []),
        f'dfflibmap -liberty {lib}{exclusions}',
        f'abc -liberty {lib}{exclusions}', 'clean', 'check -assert', 'rename -enumerate',
        'write_json synth.json', 'write_verilog -norename -noattr -noexpr synth.v', ''])


def read_liberty(libraries):
    if isinstance(libraries, tuple):
        # One file serving early and late is read once; OpenSTA warns on a second read.
        if len(libraries) == 2 and libraries[0] != libraries[1]:
            early, late = libraries
            for path in libraries:
                guard_file(path)
            return f'read_liberty -min {quote(early)}\nread_liberty -max {quote(late)}\n'
        libraries, = set(libraries)
    guard_file(libraries)
    return f'read_liberty {quote(libraries)}\n'


def read_sdc(sdc):
    return f'read_sdc {quote(sdc)}\nset_cmd_units -time ns\n'


def setup(pdk, liberty, sdc, database=None, macro=None):
    platform = pdk/'libs.tech/openroad'
    text = read_liberty(liberty)
    if macro:
        text += ''.join(read_liberty(pair) for pair in zip(macro['liberty_min'], macro['liberty_max']))
    if database:
        text += f'read_db {quote(database)}\n'
    else:
        text += f'read_lef {quote(pdk/"libs.tech/lef/zpdk45.tech.lef")}\n'
        text += f'read_lef {quote(pdk/"libs.ref/zpdk45_std/lef/zpdk45_std.lef")}\n'
        if macro:
            text += ''.join(f'read_lef {quote(path)}\n' for path in macro['lef'])
    if sdc:
        text += read_sdc(sdc)
    text += f'source {quote(platform/"rc.tcl")}\n'
    config = (platform/'config.mk').read_text()
    assignments = re.findall(r'^[ \t]*export[ \t]+MIN_ROUTING_LAYER[ \t]*=(.*)$', config, re.M)
    if len(assignments) != 1:
        raise ValueError('Expected exactly one MIN_ROUTING_LAYER assignment in config.mk')
    layer = assignments[0].strip()
    if not re.fullmatch(r'\w+', layer):
        raise ValueError('MIN_ROUTING_LAYER in config.mk must contain one layer token')
    if database:
        text += f'set_wire_rc -signal -layer {layer}\nset_wire_rc -clock -layer {layer}\n'
    return text


def floorplan(platform, lef):
    fixed = (platform/'floorplan.tcl').read_text()
    geometry = re.search(r'^initialize_floorplan -site (\w+) -die_area \{[^}]+\} '
                         r'-core_area \{([^}]+)\}', fixed, re.M)
    site, core = geometry.groups()
    orient = re.search(r'\[\$row getOrient\] ne "(\w+)"', fixed)[1]
    x, y = map(float, core.split()[:2])
    pitch, height = map(float, lef_site_size(lef, site).groups())
    return f'''
set block [ord::get_db_block]
set units [$block getDbUnitsPerMicron]
if {{round({pitch} * $units) <= 0 || round({height} * $units) <= 0}} {{error "SITE {site} is under one database unit"}}
set tap [[ord::get_db] findMaster {tap_master(platform)}]
set sdbu [expr {{round({pitch} * $units)}}]; set tap_sites [expr {{[$tap getWidth] / $sdbu}}]
lassign {{0 {{}} {{}}}} occupied sites named
foreach inst [$block getInsts] {{
 set master [$inst getMaster]
 set occupied [expr {{$occupied + ([$master getWidth] + [$tap getWidth]) * [$master getHeight]}}]
 lappend sites [expr {{([$master getWidth] + [$tap getWidth] + $sdbu - 1) / $sdbu}}]
 lappend named [list [$inst getName] [expr {{[$master getWidth] + [$tap getWidth]}}]]
}}
set occupied [expr {{double($occupied) / $units / $units}}]
set utilization {choices.TAPPED_UTILIZATION}
proc fits {{sites free}} {{
 foreach w [lsort -integer -decreasing $sites] {{
  for {{set i 0}} {{$i < [llength $free] && [lindex $free $i] < $w}} {{incr i}} {{}}
  if {{[catch {{lset free $i [expr {{[lindex $free $i] - $w}}]}}]}} {{return 0}}
 }}
 return 1
}}
# Mirror tapcell.tcl on the rows the fixed floorplan keeps: name order, next row, no revisits.
proc packs {{named guard}} {{
 set rows [lsort -command {{apply {{{{a b}} {{expr {{[lindex [$a getOrigin] 1] - [lindex [$b getOrigin] 1]}}}}}}}} [[ord::get_db_block] getRows]]
 set caps [lmap row $rows {{expr {{([$row getSiteCount] - $guard) * [[$row getSite] getWidth]}}}}]
 lappend caps -1 -1
 set i 0; set cursor 0
 foreach item [lsort -index 0 $named] {{
  set w [lindex $item 1]
  if {{$cursor + $w > [lindex $caps $i]}} {{incr i; set cursor 0}}
  if {{$w > [lindex $caps $i]}} {{return 0}}
  incr cursor $w
 }}
 return 1
}}
# A cell wider than the fixed core makes initialize_floorplan fail: scale instead of aborting.
set failed [catch {{source {quote(platform/'floorplan.tcl')}}} err]
if {{$failed && $err ne "IFP-0002"}} {{error $err}}
set avail 0
foreach row [$block getRows] {{
 set avail [expr {{$avail + [$row getSiteCount] * [[$row getSite] getWidth] * [[$row getSite] getHeight]}}]
}}
if {{$failed || $occupied > double($avail) / $units / $units * $utilization || ![packs $named 0] || ![packs $named $tap_sites]}} {{
 set side [expr {{sqrt(2 * $occupied / $utilization)}}]
 set wide [tcl::mathfunc::max {{*}}$sites]
 set cols [expr {{max(int(ceil($side / {pitch})), $wide + $tap_sites)}}]
 set rows [expr {{int(ceil($side / (2 * {height})))}}]
 while {{![fits $sites [lrepeat $rows [expr {{$cols - $tap_sites}}]]]}} {{
  if {{($rows + 1) * 2 * {height} <= ($cols + $wide) * {pitch}}} {{incr rows}} else {{incr cols $wide}}
 }}
 # OpenROAD snaps the core origin up to the site grid and drops partial rows: snap here, in DBU.
 set hdbu [expr {{round({height} * $units)}}]
 set ox [expr {{(round({x} * $units) + $sdbu - 1) / $sdbu * $sdbu}}]
 set oy [expr {{(round({y} * $units) + $hdbu - 1) / $hdbu * $hdbu}}]
 set width [expr {{double($cols * $sdbu) / $units}}]
 set height [expr {{double($rows * 2 * $hdbu) / $units}}]
 set ox [expr {{double($ox) / $units}}]; set oy [expr {{double($oy) / $units}}]
 set die [list 0 0 [expr {{$width + 2 * $ox}}] [expr {{$height + 2 * $oy}}]]
 set core [list $ox $oy [expr {{$width + $ox}}] [expr {{$height + $oy}}]]
 initialize_floorplan -site {site} -die_area $die -core_area $core
 foreach row [$block getRows] {{
  if {{[$row getOrient] ne {quote(orient)}}} {{odb::dbRow_destroy $row}}
 }}
 set report [open scaled-floorplan.tsv w]
 puts $report "$width\t$height\t$occupied\t$utilization"
 close $report
}}
'''


def scaled_placement(platform, *, initial=False, refine=False):
    text = f'''
set block [ord::get_db_block]
set tap_master [[ord::get_db] findMaster {tap_master(platform)}]
set row [lindex [$block getRows] 0]
set tap_sites [expr {{[$tap_master getWidth] / [[$row getSite] getWidth]}}]
'''
    if initial:
        text += 'global_placement -pad_right $tap_sites\n'
    text += '''
# Padding reserves space between movable cells. Reserve the row ends too.
set row_ends {}
foreach row [$block getRows] {
 lassign [$row getOrigin] x y
 set site_width [[$row getSite] getWidth]
 set last [expr {$x + ([$row getSiteCount] - $tap_sites) * $site_width}]
 set guard [odb::dbInst_create $block $tap_master "flow_row_end_[$row getName]"]
 $guard setOrient [$row getOrient]
 $guard setLocation $last $y
 $guard setPlacementStatus FIRM
 lappend row_ends $guard
}
set_placement_padding -global -right $tap_sites
'''
    if refine:
        # Keep the placed solution as the starting point and spread the
        # repair cells with tap padding before the legalizer assigns sites.
        text += 'global_placement -skip_initial_place -pad_right $tap_sites\n'
    text += '''
detailed_placement
set_placement_padding -global -right 0
foreach guard $row_ends {odb::dbInst_destroy $guard}
'''
    return text


def insert_taps(platform):
    installed = (platform/'tapcell.tcl').read_text()
    reach = re.search(r'\$width > (\d+)\b', installed)[1]
    return f'''
foreach inst [$block getInsts] {{
 if {{[[$inst getMaster] getType] eq "BLOCK"}} {{continue}}
 set width [[$inst getMaster] getWidth]
 if {{$width > {reach}}} {{error "Cell wider than tap-distance contract"}}
 lassign [$inst getLocation] x y
 set tap [odb::dbInst_create $block $tap_master "tap_[$inst getName]"]
 $tap setOrient [$inst getOrient]
 $tap setLocation [expr {{$x + $width}}] $y
 $tap setPlacementStatus FIRM
}}
'''


def buffer_choices(buffers):
    return '''
set excluded {}
foreach cell [get_lib_cells *] {
 if {[get_name $cell] ni '''+quote(' '.join(buffers))+'''} {lappend excluded $cell}
}
set_dont_use $excluded
'''


def repair_wires(command, report, *, append=False):
    mode = 'a' if append else 'w'
    return '''
 set block [ord::get_db_block]
 set originals [dict create]
 foreach inst [$block getInsts] {dict set originals [$inst getName] [$inst getMaster]}
 estimate_parasitics -placement
'''+buffer_choices(choices.WIRE_BUFFERS)+command+'\n'+f'''
 set placement_changed 0
 set report [open {report} {mode}]
 foreach inst [$block getInsts] {{
  set name [$inst getName]
  if {{![dict exists $originals $name]}} {{
   puts $report $name
   set placement_changed 1
  }} elseif {{[dict get $originals $name] ne [$inst getMaster]}} {{
   set placement_changed 1
  }}
 }}
 close $report
'''


def repair_design(platform, report, *, after_cts=False):
    margin = choices.ELECTRICAL_MARGIN_PERCENT
    command = f'repair_design -slew_margin {margin} -cap_margin {margin}'
    if not after_cts:
        command += f' -max_wire_length {choices.WIRE_REPAIR_LENGTH_UM}'
    return (repair_wires(command, report, append=after_cts)+
            'if {$placement_changed} {\n'+retap(platform, refine=after_cts)+'}\n')


def stages(pdk, top, liberty, sdc, *, slow_liberty=None, macro=None):
    platform = pdk/'libs.tech/openroad'
    def source(name):
        return f'source {quote(platform/(name+".tcl"))}\n'
    # Select pin layers from the same installed LEF and routing range as platform.
    tracks = (platform/'tracks.tcl').read_text()
    first, last = re.search(r'-signal (\w+)-(\w+)', tracks).groups()
    lef = (pdk/'libs.tech/lef/zpdk45.tech.lef').read_text()
    layers = re.findall(r'^LAYER (\w+)\n\s+TYPE ROUTING ;\n\s+DIRECTION (\w+) ;', lef, re.M)
    names = [n for n, _ in layers]
    selected = layers[names.index(first):names.index(last)+1]
    hor, ver = [next(n for n,d in selected if d == direction)
                for direction in ('HORIZONTAL', 'VERTICAL')]
    initial = setup(pdk, liberty, None, macro=macro)+f'read_verilog synth.v\nlink_design {quote(top)}\n'+'''
# Synthesis can preserve a name for an internal alias with no terminals.
foreach net [[ord::get_db_block] getNets] {
 if {![llength [$net getITerms]] && ![llength [$net getBTerms]]} {
  odb::dbNet_destroy $net
 }
}
'''
    if macro:
        initial += '''
# Preserve the public bit name when link_design selects an internal alias.
foreach port [[ord::get_db_block] getBTerms] {
 set net [$port getNet]
 set name [$port getName]
 if {[$net getName] ne $name && ![$net rename $name]} {
  error "Cannot preserve the public net name $name"
 }
}
'''
    initial += read_sdc(sdc)
    cell_lef = (pdk/'libs.ref/zpdk45_std/lef/zpdk45_std.lef').read_text()
    place = (f'source {quote(macro["floorplan"])}\n' if macro else floorplan(platform, cell_lef))
    if macro:
        names = ' '.join(quote(macro[key]) for key in ('instance', 'driver_instance'))
        place += f'''
set fixed [open fixed-placement.tsv w]
foreach name [list {names}] {{
 set inst [[ord::get_db_block] findInst $name]
 puts $fixed [join [list $name [$inst getOrient] [$inst getPlacementStatus] {{*}}[$inst getOrigin]] "\t"]
}}
close $fixed
'''
    tracks = source('tracks') + (f'source {quote(macro["tracks"])}\n' if macro else '')
    result = [('floorplan', initial+place+tracks+'write_db floorplan.odb\n')]
    pin_command = f'place_pins -hor_layers {hor} -ver_layers {ver}\n'
    placement_report = 'placement-buffers.txt' if slow_liberty is not None and not macro else 'design-buffers.txt'
    # Timing-driven repair needs characterized timing arcs on every endpoint.
    placement_repair = (f'close [open {placement_report} w]\n' if macro
                        else repair_design(platform, placement_report))
    result.append(('placement', setup(pdk,slow_liberty or liberty,sdc,'floorplan.odb',macro)+
        'if {![file exists scaled-floorplan.tsv]} {\n'+source('tapcell')+'}\n'+pin_command+
        'if {[file exists scaled-floorplan.tsv]} {\n'+
        scaled_placement(platform,initial=True)+insert_taps(platform)+'}\n'+
        placement_repair+'check_placement -verbose\nwrite_db placed.odb\n'))
    clock_nets = f' -clk_nets {quote(macro["top_clock"])}' if macro else ''
    result.append(('clock-tree', setup(pdk,liberty,sdc,'placed.odb',macro)+
        'clock_tree_synthesis -root_buf '+choices.CLOCK_ROOT+' -buf_list '+
        quote(' '.join(choices.CLOCK_BUFFERS))+' '+' '.join(choices.CTS_OPTIONS)+clock_nets+'\n'+
        'report_cts\n'+('' if macro else 'if {[file exists scaled-floorplan.tsv]} {\n'+
        repair_wires(f'repair_clock_nets -max_wire_length {choices.CLOCK_WIRE_REPAIR_LENGTH_UM}',
                     'clock-repair-buffers.txt')+'}\n')+retap(platform)+
        'check_placement -verbose\nwrite_db clock.odb\n'))
    power_input = 'clock.odb'
    if slow_liberty is not None and not macro:
        result.append(('post-clock-repair', post_clock_repair(pdk, slow_liberty, sdc)))
        power_input = 'electrical.odb'
    result.append(('power-grid', power_grid(pdk,liberty,sdc,power_input,macro)))
    result.append(('global-route', setup(pdk,liberty,sdc,'power.odb',macro)+tracks+
        'set_propagated_clock [all_clocks]\n'+
        f'global_route -guide_file route.guide -critical_nets_percentage {choices.CRITICAL_NETS_PERCENTAGE}\n'+
        antenna_repair()+
        'write_db global.odb\n'))
    # The database preserves jumper guides. Reloading the text guide loses
    # their jumper flags.
    verilog = (f'write_verilog -include_pwr_gnd -remove_cells {tap_master(platform)} routed.v\n'
               if macro else 'write_verilog routed.v\n')
    result.append(('detailed-route', setup(pdk,liberty,sdc,'global.odb',macro)+
        'detailed_route -output_drc route.drc -output_guide_coverage guide-coverage.rpt\n'+
        'puts "ROUTE_DRVS [detailed_route_num_drvs]"\n'+
        'if {[detailed_route_num_drvs] != 0} {error "Routing violations"}\n'+
        ROUTED_ANTENNA_CHECK+
        'write_def routed.def\nwrite_db routed.odb\n'+verilog+('' if macro else INVENTORY)))
    return result


def post_clock_repair(pdk, slow_liberty, sdc):
    # Clock-buffer legalization can lengthen signal nets. Refresh the RC after
    # each legalization and give a second pass a chance to repair those moves.
    # Keep the complete signal repair inventory for connectivity and hold checks.
    return (setup(pdk, slow_liberty, sdc, 'clock.odb')+'''
set_propagated_clock [all_clocks]
file copy placement-buffers.txt design-buffers.txt
for {set pass 0} {$pass < 2} {incr pass} {
'''+repair_design(pdk/'libs.tech/openroad', 'design-buffers.txt', after_cts=True)+'''
 if {!$placement_changed} {break}
}
check_placement -verbose
write_db electrical.odb
''')


def tap_master(platform):
    return re.search(r'^export TAP_CELL_NAME = (\w+)$',
                     (platform/'config.mk').read_text(), re.M)[1]


def retap(platform, *, refine=False):
    # New buffers need reserved tap space, just as synthesized cells do.
    return ('set block [ord::get_db_block]\n'
            'set taps {}\nforeach inst [$block getInsts] {\n'
            f' if {{[[$inst getMaster] getName] eq {quote(tap_master(platform))}}} {{lappend taps $inst}}\n'
            '}\nforeach inst $taps {odb::dbInst_destroy $inst}\n'
            'if {[file exists scaled-floorplan.tsv]} {\n'+scaled_placement(platform, refine=refine)+
            insert_taps(platform)+'} else {\n'+f'source {quote(platform/"tapcell.tcl")}\n'+'}\n')


HOLD_TIMING = '''
set_propagated_clock [all_clocks]
estimate_parasitics -placement

# Match each data pin to the sole driver of its net, using Liberty register pins.
proc direct_hold_pairs {} {
 set outputs {}
 foreach q [all_registers -edge_triggered -output_pins] {dict set outputs $q 1}
 set pairs {}
 foreach d [all_registers -edge_triggered -data_pins] {
  set net [$d net]
  if {$net eq "NULL"} {continue}
  set drivers [sta::net_driver_pins $net]
  if {[llength $drivers] != 1} {continue}
  set q [lindex $drivers 0]
  if {[dict exists $outputs $q]} {dict set pairs $d $q}
 }
 return $pairs
}

# Work on the exact hold paths, even if the driving net branches to logic.
proc exclude_direct_hold_paths {pairs} {
 dict for {d q} $pairs {
  set_false_path -hold -from [$q instance] -through $q -to $d
 }
}

proc worst_direct_hold {pairs} {
 set worst Inf
 set connection {}
 dict for {d q} $pairs {
  foreach path [find_timing_paths -path_delay min -from [$q instance] -through $q -to $d] {
   set slack [sta::time_sta_ui [$path slack]]
   if {$slack < $worst} {
    set worst $slack
    set connection [list $q $d]
   }
  }
 }
 return [list $worst $connection]
}

proc protected_hold_note {pins protected_names} {
 set names {}
 foreach pin $pins {
  set net [$pin net]
  if {$net eq "NULL"} {continue}
  set name [get_full_name $net]
  if {$name in $protected_names || [[sta::sta_to_db_net $net] isDoNotTouch]} {
   lappend names $name
  }
 }
 if {[llength $names] == 0} {return ""}
 return " (protected nets: [join [lsort -unique $names] {, }])"
}

proc other_hold_error {message protected_names} {
 set path [lindex [find_timing_paths -path_delay min -sort_by_slack] 0]
 if {$path eq ""} {error $message}
 set endpoint [get_full_name [$path pin]]
 set slack [sta::time_sta_ui [$path slack]]
 set note [protected_hold_note [[$path path] pins] $protected_names]
 error "$message: $endpoint ($slack ns)$note"
}
'''


def hold_repair(pdk, fast_liberty, sdc, dont_touch=(), *, database='clock.odb'):
    nets = ' '.join(map(quote,dont_touch))
    return (setup(pdk,fast_liberty,sdc,database)+HOLD_TIMING+
            f'set margin {choices.HOLD_MARGIN_NS}\nset direct_margin {choices.DIRECT_HOLD_MARGIN_NS}\n'+
            f'set input_db {quote(database)}\n'+
            f'set protected_names [list {nets}]\n'+'''
set protected {}
foreach name $protected_names {
 set net [sta::find_net $name]
 if {$net eq "NULL"} {error "Unknown hold repair net: $name"}
 if {![[sta::sta_to_db_net $net] isDoNotTouch]} {
  set_dont_touch $net
  lappend protected $net
 }
 puts "HOLD_PROTECTED_NET $name"
}
puts HOLD_BEFORE
report_worst_slack -min -digits 9
'''+buffer_choices(choices.HOLD_BUFFERS)+'''
set block [ord::get_db_block]
set before [llength [$block getInsts]]
lassign [worst_direct_hold [direct_hold_pairs]] direct_before
if {$direct_before < $direct_margin} {
 puts "HOLD_DIRECT_REPAIR_BEFORE $direct_before"
 repair_timing -hold -hold_margin $direct_margin
}
# A connection that gained a buffer now needs the ordinary hold margin.
exclude_direct_hold_paths [direct_hold_pairs]
puts HOLD_REPAIR_BEFORE
report_worst_slack -min -digits 9
if {[sta::worst_slack -min] < $margin} {
 set before_other [llength [$block getInsts]]
 repair_timing -hold -hold_margin $margin
 if {[llength [$block getInsts]] <= $before_other} {
  other_hold_error "Hold repair inserted no buffers below the hold margin" $protected_names
 }
}
set added [expr {[llength [$block getInsts]] - $before}]
if {$added == 0} {
 puts "HOLD_BUFFERS 0"
 file copy $input_db hold.odb
 exit
}
'''+retap(pdk/'libs.tech/openroad')+'''
check_placement -verbose
foreach net $protected {unset_dont_touch $net}
puts "HOLD_BUFFERS $added"
write_db hold.odb
''')


def hold_check(pdk, fast_liberty, sdc, dont_touch=()):
    # A fresh STA session checks the resulting topology with the original SDC.
    nets = ' '.join(map(quote,dont_touch))
    return (setup(pdk,fast_liberty,sdc,'hold.odb')+HOLD_TIMING+
            f'set margin {choices.HOLD_MARGIN_NS}\nset direct_margin {choices.DIRECT_HOLD_MARGIN_NS}\n'+
            f'set protected_names [list {nets}]\n'+'''
puts HOLD_AFTER
report_worst_slack -min -digits 9
set pairs [direct_hold_pairs]
lassign [worst_direct_hold $pairs] worst connection
if {$connection eq {}} {
 puts "HOLD_DIRECT none"
} else {
 lassign $connection q d
 set source [get_full_name $q]
 set sink [get_full_name $d]
 puts "HOLD_DIRECT $worst [list $source $sink]"
 if {$worst < $direct_margin} {
  set note [protected_hold_note [list $d] $protected_names]
  error "Direct hold slack below $direct_margin ns after legalization: $source -> $sink ($worst ns)$note"
 }
}
exclude_direct_hold_paths $pairs
puts HOLD_OTHER
report_worst_slack -min -digits 9
if {[sta::worst_slack -min] < $margin} {
 other_hold_error "Hold slack is below the margin after legalizing hold repair" $protected_names
}
''')


def power_grid(pdk, liberty, sdc, database, macro=None):
    platform = pdk/'libs.tech/openroad'
    pdn = (platform/'pdn.tcl').read_text()
    scaled = re.sub(r'(-pitch )([\d.]+)',
                    lambda match: match[1]+format(float(match[2])*choices.SCALED_STRAP_PITCH_MULTIPLIER, 'g'),
                    pdn)
    pdn_script = f'source {quote(macro["power_grid"])}\n' if macro else '''
if {[file exists scaled-floorplan.tsv]} {
'''+scaled+'} else {\n'+f'source {quote(platform/"pdn.tcl")}\n'+'''}
'''
    return setup(pdk,liberty,sdc,database,macro)+pdn_script+POWER_CHECK+'''
write_db power.odb
'''


POWER_CHECK = '''
foreach net {VDD VSS} {
 check_power_grid -net $net -error_file power-$net.rpt
 puts "POWER_GRID_OK $net"
}
'''


def macro_readback(pdk, liberty, sdc, macro):
    return (setup(pdk, liberty, sdc, 'routed.odb', macro)+POWER_CHECK+INVENTORY+
            f'report_wire_length -detailed_route -verbose -net [get_nets {quote(macro["driver_net"])}] '
            '-file clock-route.rpt\n'+'''
write_def readback.def
set f [open placements.tsv w]
set boxes [open terminal-boxes.tsv w]
foreach inst [$block getInsts] {
 set name [$inst getName]
 set bbox [$inst getBBox]
 puts $f [join [list $name [$inst getOrient] [$inst getPlacementStatus] {*}[$inst getOrigin] \
     [$bbox xMin] [$bbox yMin] [$bbox xMax] [$bbox yMax]] "\t"]
 foreach pin [$inst getITerms] {
  set term [[$pin getMTerm] getName]
  foreach geometry [$pin getGeometries] {
   lassign $geometry layer box
   puts $boxes [join [list $name $term [$layer getName] [odb::Rect_xMin $box] \
       [odb::Rect_yMin $box] [odb::Rect_xMax $box] [odb::Rect_yMax $box]] "\t"]
  }
 }
}
close $f
close $boxes
''')


INVENTORY = '''
set block [ord::get_db_block]
set f [open inventory.tsv w]
puts $f "UNITS\t[$block getDbUnitsPerMicron]"
foreach inst [$block getInsts] {
 puts $f "CELL\t[$inst getName]\t[[$inst getMaster] getName]"
 foreach pin [$inst getITerms] {
  set net [$pin getNet]
  if {$net ne "NULL"} {
   puts $f "PIN\t[$inst getName]\t[[$pin getMTerm] getName]\t[$net getName]"
  }
 }
}
foreach term [$block getBTerms] {
 foreach pin [$term getBPins] {
  foreach box [$pin getBoxes] {
   puts $f "PORT\t[$term getName]\t[[$box getTechLayer] getName]\t[$box xMin]\t[$box yMin]\t[$box xMax]\t[$box yMax]"
  }
 }
}
set unwired 0
foreach net [$block getNets] {
 if {[$net getSigType] in {POWER GROUND}} {continue}
 if {[$net getWire] eq "NULL"} {incr unwired}
}
puts $f "NETS\t[llength [$block getNets]]"
puts $f "UNWIRED\t$unwired"
close $f
if {$unwired != 0} {error "Unwired signal nets"}
'''


def parasitics(pdk, liberty, sdc):
    return setup(pdk,liberty,sdc,'routed.odb')+(
        'set_propagated_clock [all_clocks]\n'
        'estimate_parasitics -placement -spef_file nominal.spef\n')


def timing_setup(pdk, liberty, sdc, parasitics='nominal.spef'):
    return (setup(pdk,liberty,sdc,'routed.odb')+'set_propagated_clock [all_clocks]\n'+
            f'read_spef {quote(parasitics)}\n')


def timing(pdk, liberty, sdc, parasitics='nominal.spef'):
    return timing_setup(pdk,liberty,sdc,parasitics)+'''
foreach mode {max min} {
 puts "SUMMARY $mode"
 report_worst_slack -$mode -digits 9
 report_tns -$mode -digits 9
 report_checks -path_delay $mode -format full_clock_expanded -digits 9
}
# Include passing checks so the receipts can record the largest measured
# value even when every check passes. Request at least one row per pin.
set limit_count [expr {[llength [get_pins -hierarchical *]] + [llength [get_ports *]]}]
puts LIMIT_SLEW_BEGIN
report_check_types -max_slew -max_count $limit_count -digits 9 -no_line_splits
puts LIMIT_SLEW_END
puts LIMIT_CAPACITANCE_BEGIN
report_check_types -max_capacitance -max_count $limit_count -digits 9 -no_line_splits
puts LIMIT_CAPACITANCE_END
report_clock_skew -setup -digits 9
report_clock_skew -hold -digits 9
puts TIMING_COMPLETE
'''
