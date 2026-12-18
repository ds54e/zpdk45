# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Detailed-route a standard cell between its inverter drivers and receiver."""

from checks.common import ROOT
from env.check_tools import guarded_command
from generators.digital.flow.scripts import quote
from generators.digital.platform.routing import pin_layers
from generators.digital.stdcells.generate import topology
from generators.klayout.manifest import executable


# The 180 s hang guard allows for 16-way `make check` contention. Wall time is not scored.
PIN_ACCESS_HANG_SECONDS = 180


def route(name, work, *, library=None, signals=None):
    work.mkdir(parents=True, exist_ok=True)
    pins, outputs = signals or (topology(name)[0][:-3], topology(name)[0][-3:-2])
    output = outputs[0]
    signals = {p: 'drive_'+p for p in pins}
    signals[output] = 'receive'
    signals.update({p: 'receive_'+p for p in outputs[1:]})
    sinks = [f'INV_X1 receiver_{p} (.A(receive_{p}), .Y(Z_{p}));' for p in outputs[1:]]
    more = ''.join(f', output Z_{p}' for p in outputs[1:])
    wires = ', '.join(signals.values())
    drivers = [f'INV_X1 i_{p} (.A({p}), .Y({signals[p]}));' for p in pins]
    connections = ', '.join(f'.{p}({n})' for p, n in signals.items())
    inputs = f'input {", ".join(pins)}, ' if pins else ''
    design = [f'module access({inputs}output Z{more});',
              f'wire {wires};', *drivers, f'{name} dut ({connections});',
              'INV_X1 receiver (.A(receive), .Y(Z));', *sinks, 'endmodule']
    (work/'access.v').write_text('\n'.join(design)+'\n')
    if library is None:
        library = ROOT/'build/pdk/libs.ref/zpdk45_std'
    platform = ROOT/'build/pdk/libs.tech/openroad'
    hor, ver = pin_layers()
    order = ' '.join(['tap_left', *('i_'+p for p in pins), 'dut', 'receiver',
                      *('receiver_'+p for p in outputs[1:]), 'tap_right'])
    nets = ' '.join(f'{p} {n}' for p, n in signals.items())
    script = f'''
set_thread_count 1
read_lef {quote(platform.parent/'lef/zpdk45.tech.lef')}
read_lef {quote(library/'lef/zpdk45_std.lef')}
read_verilog access.v
link_design access
source {quote(platform/'floorplan.tcl')}
source {quote(platform/'tracks.tcl')}
source {quote(platform/'rc.tcl')}
set block [ord::get_db_block]
set tap [[ord::get_db] findMaster TAPCELL_X1]
foreach inst {{tap_left tap_right}} {{odb::dbInst_create $block $tap $inst}}
set row [lindex [$block getRows] 0]
lassign [$row getOrigin] x y
foreach id {{{order}}} {{
    set inst [$block findInst $id]
    $inst setOrient [$row getOrient]
    $inst setLocation $x $y
    $inst setPlacementStatus FIRM
    incr x [[$inst getMaster] getWidth]
}}
place_pins -hor_layers {hor} -ver_layers {ver}
check_placement -verbose
source {quote(platform/'pdn.tcl')}
foreach net {{VDD VSS}} {{check_power_grid -net $net}}
global_route -guide_file route.guide
detailed_route -output_drc route.drc
if {{[detailed_route_num_drvs] != 0 || ![design_is_routed]}} {{error "Incomplete detailed route"}}
proc check_pins {{dut connections}} {{
    foreach {{pin expected}} $connections {{
        set net [[$dut findITerm $pin] getNet]
        if {{$net eq "NULL" || [$net getName] ne $expected}} {{error "Disconnected dut.$pin"}}
        if {{$pin in {{VDD VSS}}}} {{
            if {{![llength [$net getSWires]]}} {{error "Missing supply wire on $pin"}}
        }} elseif {{[$net getWire] eq "NULL"}} {{error "Missing signal wire on $pin"}}
    }}
}}
set dut [$block findInst dut]
set connections {{{nets} VDD VDD VSS VSS}}
check_pins $dut $connections
write_def routed.def
# Disconnect the output in memory after saving the good route.
[$dut findITerm {output}] disconnect
if {{![catch {{check_pins $dut $connections}} reason] || $reason ne "Disconnected dut.{output}"}} {{
    error "Disconnected-output control escaped"
}}
puts "CELL_ROUTE_OK"
'''
    (work/'access.tcl').write_text(script)
    outputs = tuple(work/name for name in ('route.drc', 'route.guide', 'routed.def'))
    result = guarded_command([executable('openroad'), '-exit', 'access.tcl'], work/'openroad.log',
                             cwd=work, operation=f'{name} pin access', timeout=PIN_ACCESS_HANG_SECONDS, fresh=outputs)
    assert 'CELL_ROUTE_OK' in result.stdout.splitlines()
    assert not (work/'route.drc').read_text().strip(), 'Nonempty detailed-route report'
    return dict(violations=0, pins=list(signals)+['VDD', 'VSS'], disconnected_output='detected')
