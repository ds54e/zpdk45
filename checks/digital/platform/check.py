#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native placement, power construction, routing, layout DRC and nominal RC."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

import importlib.metadata
import os
import re
import shutil
import subprocess
from env.check_tools import guarded_command
from checks.common import ROOT, main, command, job_budget, CheckFailure, write_json
from checks.digital.tools.check import diagnostics, clean, DIAGNOSTIC
from checks.digital.platform import fixture, rc, physical
from generators.klayout.manifest import executable, validate_manifest, check_python, check_version
from generators.digital.library import LIBERTY_PATH, read
from generators.pcells.tapvia import Inputs


# The KLayout application version probe took 0.130 s.
KLAYOUT_VERSION_HANG_SECONDS = 60


def route_diagnostics(result):
    """Both tool connectivity checks must pass, with no new diagnostics."""
    text = diagnostics(result)
    lines = text.splitlines()
    passed = 0
    for net in ('VDD', 'VSS'):
        assert lines.count('POWER_GRID_OK '+net) == 1, 'Missing power-grid result'
        # The script's own line is printed after the call; the tool's line shows the call ran and passed.
        assert lines.count(f'[INFO PSM-0040] All shapes on net {net} are connected.') == 1, 'Missing power-grid check'
        passed += 1
    assert result.returncode == 0 and not DIAGNOSTIC.search('\n'.join(lines)), 'Unexpected OpenROAD diagnostic'
    return passed


def power_grid_readback(pdk, source):
    """The clean baseline and removed-via control use the same DEF reader."""
    return f'''read_lef {{{pdk}/libs.tech/lef/zpdk45.tech.lef}}
read_lef {{{pdk}/libs.ref/zpdk45_std/lef/zpdk45_std.lef}}
read_def {source}
foreach net {{VDD VSS}} {{
    if {{[catch {{check_power_grid -net $net -error_file readback-$net.rpt}} message]}} {{
        puts "DISCONNECTED $net $message"
    }} else {{puts "POWER_GRID_OK $net"}}
}}
'''


def power_grid_control(out, pdk, counts):
    # Remove the same via1 connections from the actual power-grid database
    # (through DEF), then ask the tool to check both supplies independently.
    source = (out/'pdn.def').read_text()
    baseline = native(out, 'power-baseline', power_grid_readback(pdk, 'pdn.def'), allow_failure=True)
    counts['power_grid_readback_checks_passed'] = route_diagnostics(baseline)
    before, special = source.split('SPECIALNETS ', 1)
    special, after = special.split('END SPECIALNETS', 1)
    special, removed = re.subn(
        r'(?m)^ +NEW metal1 0 \+ SHAPE STRIPE \( [^\n]+ \) VIA1_\w+', '', special)
    assert removed > 0, 'No supply via1 instances removed'
    (out/'disconnected.def').write_text(before+'SPECIALNETS '+special+'END SPECIALNETS'+after)
    result = native(out, 'power-control', power_grid_readback(pdk, 'disconnected.def'), allow_failure=True)
    assert result.returncode == 0, 'Disconnected-grid control did not finish'
    lines = result.stdout.splitlines() + result.stderr.splitlines()
    for net in ('VDD', 'VSS'):
        for verdict in (f'[INFO PSM-0040] All shapes on net {net} are connected.',
                        f'POWER_GRID_OK {net}'):
            assert verdict not in lines, f'{net} has a conflicting connected verdict ({verdict})'
        for verdict in (f'[ERROR PSM-0069] Check connectivity failed on {net}.',
                        f'DISCONNECTED {net} PSM-0069'):
            count = lines.count(verdict)
            assert count > 0, f'{net} is missing a disconnection verdict ({verdict})'
            assert count == 1, f'{net} has a repeated disconnection verdict ({verdict})'
    counts['power_grid_disconnection_controls'] = 2
    counts['removed_power_via1_instances'] = removed


def routing_coverage(counts):
    """Pin the limits to the routing layers observed in the persisted GDS."""
    for key, expected in fixture.routing_layers().items():
        assert counts[key] == expected, 'Documented routing coverage differs: '+key


def native(out, name, text, *, allow_failure=False):
    script = out/(name+'.tcl')
    script.write_text(f'set_thread_count {job_budget()}\n'+text+'\nexit\n')
    # The entire platform fixture took 70.473 s, including both OpenROAD cases.
    if allow_failure:
        result = subprocess.run([executable('openroad'), '-exit', script.name],
                                cwd=out, timeout=240, capture_output=True, text=True)
        (out/(name+'.log')).write_text(result.stdout+'\n'+result.stderr)
        return result
    return command([executable('openroad'), '-exit', script.name], out/(name+'.log'),
                   cwd=out, timeout=240)


def antenna_readback_control(out, route):
    """Exercise the installed read-back with an exported non-default rule."""
    (out/'antenna-readback.lef').write_text('''VERSION 5.8 ;
LAYER metal2
  TYPE ROUTING ;
  DIRECTION HORIZONTAL ;
  PITCH 0.1 ;
  WIDTH 0.05 ;
  ANTENNAAREARATIO 300 ;
  ANTENNADIFFAREARATIO 30 ;
END metal2
NONDEFAULTRULE WIDE
  LAYER metal2
    WIDTH 0.1 ;
    SPACING 0.1 ;
  END metal2
END WIDE
END LIBRARY
''')
    _, opening, repair = route.partition('\napply {{} {\n')
    readback, end, _ = repair.partition('\n    set saved {}')
    assert opening and end, 'Missing installed antenna read-back'
    result = native(out, 'antenna-readback-control',
                    'read_lef -tech antenna-readback.lef'+opening+readback+'\n}}\n',
                    allow_failure=True)
    assert result.returncode != 0 and (
        'Cannot read antenna ratios from technology LEF with a non-default rule'
        in diagnostics(result)), 'Antenna read-back accepted a non-default rule'


def routing_violations_control(out, route):
    """Run the installed post-route commands with one reported violation."""
    detailed_route = re.search(r'^detailed_route .*\n', route, re.M)
    assert detailed_route, 'Missing installed detailed routing command'
    control = out/'routing-violations-control'
    control.mkdir(exist_ok=True)
    outputs = [control/name for name in ('routed.def', 'routed.odb')]
    for path in outputs:
        path.unlink(missing_ok=True)
    result = native(control, 'route', 'read_db ../routed.odb\n'
                    'proc detailed_route_num_drvs {} {return 1}\n'
                    + route[detailed_route.end():], allow_failure=True)
    log = diagnostics(result)
    assert result.returncode != 0 and 'ROUTE_DRVS 1' in log.splitlines() and (
        'Detailed routing violations: 1 (route.drc)' in log), 'Routing violation control escaped'
    assert not any(path.exists() for path in outputs), 'Routing violation control wrote routed files'


COUNTS = '''set block [ord::get_db_block]
set unwired 0
set signal_nets 0
set vias 0
foreach net [$block getNets] {
    foreach swire [$net getSWires] {
        foreach box [$swire getWires] {if {[$box isVia]} {incr vias}}
    }
    if {[$net getSigType] in {POWER GROUND}} {continue}
    incr signal_nets
    if {[$net getWire] eq "NULL"} {incr unwired}
}
puts "COUNTS [llength [$block getInsts]] [llength [$block getRows]] $signal_nets $vias $unwired"
puts "TOTAL_NETS [llength [$block getNets]]"
check_placement -verbose
puts PLACEMENT_LEGAL
'''


def wrong_tracks(text):
    """Keep an off-grid offset instead of make_tracks' automatic grid snapping."""
    return text+'''
# Deliberate fault: retain a one-database-unit wrong offset on every track.
set block [ord::get_db_block]
set grids [$block getTrackGrids]
foreach grid $grids {
    set layer [$grid getTechLayer]
    set xs {}
    set ys {}
    for {set n 0} {$n < [$grid getNumGridPatternsX]} {incr n} {
        lappend xs [$grid getGridPatternX $n]
    }
    for {set n 0} {$n < [$grid getNumGridPatternsY]} {incr n} {
        lappend ys [$grid getGridPatternY $n]
    }
    odb::dbTrackGrid_destroy $grid
    set grid [odb::dbTrackGrid_create $block $layer]
    foreach pattern $xs {
        lassign $pattern origin count step
        $grid addGridPatternX [expr {$origin+1}] $count $step
    }
    foreach pattern $ys {
        lassign $pattern origin count step
        $grid addGridPatternY [expr {$origin+1}] $count $step
    }
}
'''


def run(out):
    pdk = ROOT/'build/pdk'
    platform = pdk/'libs.tech/openroad'
    if not (platform/'rc.tcl').is_file():
        raise FileNotFoundError('Missing installed platform RC; run make pdk')
    typical = read(pdk/LIBERTY_PATH).path('tt')
    for tool in ('openroad', 'sta', 'yosys'):
        if not os.access(executable(tool), os.X_OK):
            raise FileNotFoundError('missing digital tool: '+tool)
    sys.path.insert(0, str(ROOT/'env'))
    from check_tools import check_digital, digital_pins
    from lock import load_lock
    pins = load_lock()
    assert check_digital(Path(executable('openroad')).parent.parent, pins), 'Digital tool identity mismatch'
    versions = {k:v['version'] for k,v in digital_pins(pins).items()}
    manifest = validate_manifest()
    check_python(manifest)
    versions['klayout'] = importlib.metadata.version('klayout')
    check_version(versions['klayout'], manifest['tools']['klayout']['version'])
    klayout_version = guarded_command([executable('klayout'), '-b', '-v'], out/'klayout-version.log',
                                      timeout=KLAYOUT_VERSION_HANG_SECONDS)
    assert klayout_version.stdout.strip() == 'KLayout '+versions['klayout'], 'KLayout application identity mismatch'
    counts = run_fixture(out, pdk, platform, typical, fixture.BATCHES[0], versions)
    counts['extended_fixture'] = run_fixture(
        out/'extended', pdk, platform, typical, fixture.BATCHES[1], versions)
    counts['logic_masters_covered'] = sum(map(len, fixture.BATCHES))
    return dict(counts=counts, tool_versions=versions, limits=[
        'Deterministic tapped placement; this check itself includes no clock tree, '
        'timing repair, fill or routed LVS.',
        'Nominal RC uses field-solved area and fringe capacitance. '
        'No explicit neighbour coupling, routed extraction or wire RC corners.',
        'Power-grid connectivity passes for VDD and VSS; voltage drop and current capacity are not analysed (no activity or source model).'])


def run_fixture(out, pdk, platform, typical, names, versions):
    out.mkdir(parents=True, exist_ok=True)
    (out/'fixture.v').write_text(fixture.generate(names))
    (out/'pdn-failed-vias.rpt').write_text('')
    setup = 'set zpdk45_netlist fixture.v\nset zpdk45_top route_fixture\n'
    result = native(out, 'route', setup+f'source {{{platform}/route.tcl}}\n'+COUNTS+rc.READ_BACK)
    text = diagnostics(result)
    power_checks = route_diagnostics(result)
    (out/'diagnostics.txt').write_text(text)
    counts = {}
    matches = re.findall(r'^COUNTS (\d+) (\d+) (\d+) (\d+) (\d+)$', text, re.M)
    assert len(matches) == 1, 'Missing placement/routing counts'
    counts.update(zip(('cells', 'rows', 'signal_nets', 'power_vias', 'unwired_nets'), map(int,matches[0])))
    counts['logic_cells'] = len(names)
    assert text.splitlines().count('PLACEMENT_LEGAL') == 1, 'Missing legal placement receipt'
    totals = re.findall(r'^TOTAL_NETS (\d+)$',text,re.M)
    assert len(totals) == 1, 'Missing net count'
    counts['nets'] = int(totals[0])
    counts['taps'] = counts['cells']-counts['logic_cells']
    assert counts['taps'] == counts['logic_cells'], 'Missing abutting taps'
    assert counts['unwired_nets'] == 0 and counts['power_vias'] > 0, 'Missing wires or power vias'
    assert re.findall(r'^ROUTE_DRVS (\d+)$',text,re.M) == ['0'], 'Detailed routing violations'
    counts['routing_violations'] = 0
    assert re.findall(r'^ROUTED_ANTENNA_VIOLATIONS (\d+)$',text,re.M) == ['0'], 'Routed antenna check failed'
    assert (out/'antennas.rpt').is_file(), 'Missing routed antenna report'
    counts['routed_antenna_violations'] = 0
    counts['routed_wire_length_um_rounded'] = int(re.findall(r'^Total wire length = (\d+) um\.$',text,re.M)[-1])
    counts['signal_vias'] = int(re.findall(r'^Total number of vias = (\d+)\.$',text,re.M)[-1])
    assert not (out/'pdn-failed-vias.rpt').read_text().strip(), 'Power grid failed vias'
    counts['failed_power_vias'] = 0
    expected_rc = rc.expected()
    assert not rc.compare(text, expected_rc), 'Nominal RC read-back mismatch'
    counts['rc_values'] = len(expected_rc)
    inventory = physical.merge(out/'routed.def', out/'routed.gds', pdk)
    assert set(names) <= inventory.keys(), 'Missing logic masters in routed GDS'
    markers, violations = physical.drc(out/'routed.gds',out/'routed.lyrdb',pdk)
    counts['DRC_violations'] = sum(violations.values())
    if violations:
        counts['DRC_violations_by_rule'] = violations
    counts['density_markers_by_rule'] = {k:v for k,v in markers.items() if k not in violations}
    counts.update(physical.power_connectivity(out/'routed.gds',out/'routed.def'))
    counts.update(physical.used_routing_layers(out/'routed.gds'))
    routing_coverage(counts)
    counts['power_grid_checks_passed'] = power_checks
    write_json(out/'observations.json', counts)
    if violations:
        raise CheckFailure(['Routed DRC violations: '+str(violations)], counts, versions)
    # New connectivity checker must detect the deliberate loss of via connectivity.
    try:
        physical.power_connectivity(out/'routed.gds',out/'routed.def',omit_vias=True)
    except AssertionError as exc:
        assert str(exc) == 'Disconnected supply rails or cell pins'
    else:
        raise AssertionError('Disconnected supply control escaped')
    power_grid_control(out, pdk, counts)
    route = (platform/'route.tcl').read_text()
    antenna_readback_control(out, route)
    routing_violations_control(out, route)
    counts['negative_controls'] = 3
    result = native(out, 'no-taps', '''read_db routed.odb
set block [ord::get_db_block]
set taps {}
foreach inst [$block getInsts] {
    if {[[$inst getMaster] getName] eq "TAPCELL_X1"} {lappend taps $inst}
}
foreach inst $taps {odb::dbInst_destroy $inst}
puts "REMOVED_TAPS [llength $taps]"
write_def no-taps.def
''')
    assert clean(result), 'Tap control command failed'
    assert f'REMOVED_TAPS {counts["taps"]}' in result.stdout.splitlines(), 'Tap removal incomplete'
    physical.merge(out/'no-taps.def',out/'no-taps.gds',pdk)
    tap_markers, _ = physical.drc(out/'no-taps.gds',out/'no-taps.lyrdb',pdk)
    assert tap_markers.get('PRJ.WELL.TAP.1',0) > 0 and tap_markers.get('PRJ.WELL.TAP.2',0) > 0, 'Tap control escaped'
    counts['tap_control_markers'] = tap_markers
    counts['negative_controls'] += 1
    missing_units = '\n'.join(line for line in (platform/'rc.tcl').read_text().splitlines()
                              if not line.startswith('set_cmd_units '))+'\n'
    (out/'rc-no-units.tcl').write_text(missing_units)
    # State the command units the fault starts from; a library's own units differ between releases.
    result = native(out, 'rc-unit-control', f'read_db routed.odb\nread_liberty {{{typical}}}\n'
                    'set_cmd_units -resistance kohm -capacitance pF\nsource rc-no-units.tcl\n'+rc.READ_BACK)
    assert clean(result), 'RC unit control command failed'
    resistances = [f'{layer}.{kind}' for layer, kind in expected_rc if kind == 'R']
    assert rc.compare(result.stdout, expected_rc) == resistances, 'Missing RC unit control escaped'
    for layer, kind, value in re.findall(r'^RC_VALUE (\w+) (R) (\S+)$', result.stdout, re.M):
        assert abs(float(value)/expected_rc[layer,kind]-1000) <= 1000*rc.RELATIVE_TOLERANCE
    counts['rc_unit_control_resistance_scale'] = 1000
    counts['negative_controls'] += 1
    nominal_rc = (platform/'rc.tcl').read_text()
    for option, kind in (('resistance', 'R'), ('capacitance', 'C')):
        wrong_rc, replacements = re.subn(r'(^set_layer_rc -layer metal3 .*?-'+option+r' )\S+',
                                        lambda m: m[1]+str(expected_rc['metal3',kind]*2),
                                        nominal_rc, flags=re.M)
        assert replacements == 1, f'Metal3 {option} control did not change one setting'
        source = f'wrong-{option}.tcl'
        (out/source).write_text(wrong_rc)
        result = native(out, f'rc-{option}-control',
                        f'read_db routed.odb\nread_liberty {{{typical}}}\n'
                        f'source {source}\n'+rc.READ_BACK)
        assert clean(result), f'RC {option} control command failed'
        assert rc.compare(result.stdout, expected_rc) == [f'metal3.{kind}'], f'Wrong {option} control escaped'
        counts['negative_controls'] += 1
    control = out/'track-control'
    control.mkdir(exist_ok=True)
    control_pdk = control/'pdk'
    control_platform = control_pdk/'libs.tech/openroad'
    shutil.copytree(platform,control_platform,dirs_exist_ok=True)
    for destination, target in ((control_pdk/'libs.ref',pdk/'libs.ref'),
                                (control_pdk/'libs.tech/lef',pdk/'libs.tech/lef')):
        if not destination.exists():
            destination.symlink_to(target, target_is_directory=True)
    tracks = control_platform/'tracks.tcl'
    # The fault is smaller than one manufacturing grid step, and affects the
    # track database only: no routed shape or DRC report is altered by the check.
    assert Inputs().grid > 1
    tracks.write_text(wrong_tracks(tracks.read_text()))
    (control/'fixture.v').write_text(fixture.generate(names))
    (control/'pdn-failed-vias.rpt').write_text('')
    (control/'placed.def').unlink(missing_ok=True)
    result = native(control, 'route', setup+f'source {{{control_platform}/route.tcl}}\n',allow_failure=True)
    assert result.returncode != 0 and re.search(
        r'\[ERROR DRT-0416\] Term \S+ contains offgrid pin shape\.', diagnostics(result)), 'Wrong-track offset not rejected by router'
    # The router refuses the off-grid I/O shapes before routing. Independently
    # check the written placement geometry with the kit's grid rule.
    physical.merge(control/'placed.def', control/'placed.gds',pdk)
    track_markers, _ = physical.drc(control/'placed.gds',control/'placed.lyrdb',pdk)
    assert track_markers.get('GRID.1',0) > 0, 'Wrong-track offset control escaped'
    counts['track_control_off_grid_markers'] = track_markers['GRID.1']
    counts['negative_controls'] += 1
    write_json(out/'observations.json',counts)
    return counts


if __name__ == '__main__':
    raise SystemExit(main('digital/platform', run))
