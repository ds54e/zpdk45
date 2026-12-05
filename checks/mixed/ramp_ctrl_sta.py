# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure predictive ramp controller timing after routing and CTS."""
import argparse
from dataclasses import asdict, dataclass
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from checks.common import ROOT, write_json
from checks.digital.ramp.check import HOLD_NETS, SYNCHRONIZERS
from checks.mixed.converter import PERIOD_PS
from env.lock import load_lock
from generators.digital.flow.run import sha
from generators.digital.flow.scripts import quote, read_liberty
from generators.digital.flow.validate import timing, timing_met
from generators.digital.library import CORNERS, LIBERTY_PATH, read
from generators.klayout.manifest import executable

BUILD = ROOT/'build'
EXAMPLE = ROOT/'examples/digital/ramp_ctrl'
OUTPUT_PORTS = 'ramp_en done data[0] data[1] data[2] data[3]'
NUMBER = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
PULSE_WIDTH_ARC = re.compile(
    r'\btiming_type\s*:\s*"?min_pulse_width"?\s*;|'
    r'\bmin_pulse_width(?:_high|_low)?\s*[:(]')
PROPAGATE_CLOCK = 'set_propagated_clock [all_clocks]'


@dataclass(frozen=True)
class Boundary:
    # Project values for IO_DOWN, COMPARATOR and IO_UP.
    period_ns: float = PERIOD_PS / 1000
    io_down_ps: float = 80
    comparator_ps: float = 150
    output_load_ff: float = 8


def boundary_sdc(boundary):
    return f'''create_clock -name clk -period {boundary.period_ns} [get_ports clk]
set_clock_transition {boundary.io_down_ps / 1000} [get_clocks clk]
set_input_transition {boundary.io_down_ps / 1000} [get_ports {{clk rst_n start}}]
set_input_transition {boundary.comparator_ps / 1000} [get_ports cmp]
set_false_path -from [get_ports {{rst_n cmp}}]
set_input_delay 0 -clock clk [get_ports start]
set_output_delay 0 -clock clk [all_outputs]
set_load {boundary.output_load_ff / 1000} [get_ports {{{OUTPUT_PORTS}}}]
'''


def signoff_sdc(boundary):
    return boundary_sdc(boundary) + PROPAGATE_CLOCK + '\n'


def tool_env():
    env = os.environ.copy()
    for name in ('OMP_THREAD_LIMIT', 'OMP_NUM_THREADS'):
        env.pop(name, None)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


def route_controller(work, pdk):
    # Fix the routed design at the nominal boundary so post-route sweeps and
    # negative controls change only the signoff constraints.
    sdc = work/'route.sdc'
    sdc.write_text(boundary_sdc(Boundary()))
    flow = work/'flow'
    command = [sys.executable, str(ROOT/'tools/zpdk45_flow.py'), '--top', 'ramp_ctrl',
               '--verilog', str(EXAMPLE/'ramp_ctrl.v'), '--sdc', str(sdc),
               '--out', str(flow), '--pdk', str(pdk)]
    for net in HOLD_NETS:
        command.extend(('--hold-dont-touch', net))
    with (work/'flow.log').open('w') as log:
        subprocess.run(command, cwd=work, env=tool_env(), stdout=log,
                       stderr=subprocess.STDOUT, check=True)
    return flow


def sta_tcl(flow, pdk, libraries, sdc):
    synchronizers = ' '.join(' '.join(sync) for sync in SYNCHRONIZERS)
    return read_liberty(libraries) + f'''read_lef {quote(pdk/'libs.tech/lef/zpdk45.tech.lef')}
read_lef {quote(pdk/'libs.ref/zpdk45_std/lef/zpdk45_std.lef')}
read_verilog {quote(flow/'routed.v')}
link_design ramp_ctrl
read_spef {quote(flow/'nominal.spef')}
set_cmd_units -time ns -capacitance pF
read_sdc {quote(sdc)}
set synchronizers {{{synchronizers}}}
set expected_outputs {{{OUTPUT_PORTS}}}
''' + r'''
puts "OPENSTA_VERSION [sta::version]"
set clocks [all_clocks]
if {[llength $clocks] != 1 || [get_full_name [lindex $clocks 0]] ne "clk"} {
    error "Expected exactly the ramp controller clock"
}
set clock [lindex $clocks 0]
if {![$clock is_propagated]} {
    puts PROPAGATED_CLOCK_REJECTED
    exit 3
}
puts PROPAGATED_CLOCK_VERIFIED
report_parasitic_annotation

foreach mode {max min} {
    puts "SUMMARY $mode"
    report_worst_slack -$mode -digits 9
    report_tns -$mode -digits 9
    puts "WORST_PATH_$mode"
    report_checks -path_delay $mode -sort_by_slack -format full_clock_expanded -digits 9
    puts "WORST_PATH_END"
}
set register_d_pins [all_registers -data_pins]
set register_q_pins [all_registers -edge_triggered -output_pins]
set async_endpoints {}
foreach {input launch capture} $synchronizers {
    set launch_net [sta::find_net $launch]
    set launch_q [sta::net_driver_pins $launch_net]
    set capture_q [sta::net_driver_pins [sta::find_net $capture]]
    if {[llength $launch_q] != 1 || [llength $capture_q] != 1
        || [lindex $launch_q 0] ni $register_q_pins || [lindex $capture_q 0] ni $register_q_pins} {
        error "Expected single register drivers for $launch and $capture"
    }
    set launch_q [lindex $launch_q 0]
    set launch_reg [$launch_q instance]
    set capture_reg [[lindex $capture_q 0] instance]
    set launch_d [get_pins [get_full_name $launch_reg]/D]
    set capture_d [get_pins [get_full_name $capture_reg]/D]
    if {[llength $capture_d] != 1 || [lindex $capture_d 0] ni $register_d_pins
        || [[lindex $capture_d 0] net] ne $launch_net} {
        error "Missing direct synchronizer connection from $launch to $capture"
    }
    if {[llength $launch_d] != 1 || [lindex $launch_d 0] ni $register_d_pins
        || [lmap pin [get_fanin -to $launch_d -flat -startpoints_only] {get_full_name $pin}] ne [list $input]} {
        error "Expected $input to feed the first-stage register for $launch"
    }
    dict set async_endpoints $input [lindex $launch_d 0]
    set capture_d [lindex $capture_d 0]
    puts "SYNC_PATH_BEGIN $launch"
    puts "SYNC_PINS [get_full_name $launch_q] [get_full_name $capture_d]"
    report_checks -path_delay min -from $launch_reg -through $launch_q -to $capture_d \
        -format full_clock_expanded -digits 9 -no_line_splits
    puts "SYNC_PATH_END $launch"
}
# Include passing pins in the measurement as well as the violators-only report.
set count [expr {[llength [get_pins -hierarchical *]] + [llength [get_ports *]]}]
foreach kind {slew capacitance} {
    puts "LIMIT_[string toupper $kind]_BEGIN"
    report_check_types -max_$kind -max_count $count -digits 9 -no_line_splits
    puts "LIMIT_[string toupper $kind]_END"
    report_check_types -max_$kind -violators -max_count $count -digits 9 -no_line_splits > $kind.rpt
}
puts "VIOLATORS [sta::max_slew_violation_count] [sta::max_capacitance_violation_count]"
report_clock_skew -setup -digits 9
report_clock_skew -hold -digits 9
report_clock_min_period
# The native summary displays only two decimals. Use its underlying
# OpenSTA query at higher precision for the actual threshold comparison.
puts "MIN_PERIOD [sta::format_time [sta::find_clk_min_period $clock 0] 9]"
report_check_types -min_pulse_width -max_count $count -verbose -digits 9 > pulse-width.rpt

proc require_constrained_path {mode direction pin} {
    set paths [find_timing_paths -path_delay $mode $direction $pin]
    if {[llength $paths] == 0 || [[lindex $paths 0] is_unconstrained]} {
        error "Missing constrained $mode path for [get_full_name $pin]"
    }
}

if {[catch {
    set expected_inputs [concat {clk start} [dict keys $async_endpoints]]
    set inputs [lmap port [all_inputs] {get_full_name $port}]
    set outputs [lmap port [all_outputs] {get_full_name $port}]
    if {[lsort $inputs] ne [lsort $expected_inputs] || [lsort $outputs] ne [lsort $expected_outputs]} {
        error "Unexpected ramp controller ports"
    }
    foreach mode {max min} {
        require_constrained_path $mode -from [lindex [get_ports start] 0]
        foreach pin [concat [all_outputs] $register_d_pins] {
            if {$pin ni [dict values $async_endpoints]} {
                require_constrained_path $mode -to $pin
            }
        }
    }
    # Probe the two async inputs after measuring timing. With a temporary input
    # delay, an absent false path would expose the path to the first-stage DFF.
    foreach input [dict keys $async_endpoints] {
        set port [get_ports $input]
        set_input_delay 0 -clock $clock $port
        foreach mode {max min} {
            if {[llength [find_timing_paths -path_delay $mode -from $port]] != 0} {
                error "Expected a false path from asynchronous input $input for $mode timing"
            }
        }
    }
} detail]} {
    puts "ENDPOINT_COVERAGE_REJECTED $detail"
    exit 4
}
puts ENDPOINT_COVERAGE_VERIFIED
puts TIMING_COMPLETE
exit
'''


def single(pattern, report, label, flags=re.M):
    rows = re.findall(pattern, report, flags)
    if len(rows) != 1:
        raise ValueError(f'Expected one OpenSTA result for {label}')
    return rows[0]


def finite(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError('Nonfinite OpenSTA measurement')
    return value


def reported_slack(path, mode, label):
    single(rf'^Path Type: {mode}$', path, f'{label} path type')
    return finite(single(rf'^[ \t]*({NUMBER})[ \t]+slack \((?:MET|VIOLATED)\)$', path, label))


def path_slack(report, begin, end, mode):
    path = single(rf'^{begin}\n(.*?)^{end}$', report, begin, re.M | re.S)
    return reported_slack(path, mode, begin)


def sync_hold_slacks(report):
    sections = re.split(r'^(SYNC_PATH_[^\n]*)$', report, flags=re.M)
    expected = [f'SYNC_PATH_{marker} {launch}' for _, launch, _ in SYNCHRONIZERS for marker in ('BEGIN', 'END')]
    if sections[1::2] != expected:
        raise ValueError('Expected one ordered begin/end marker pair per OpenSTA synchronizer query')

    slacks = {}
    for (_, launch, capture), path in zip(SYNCHRONIZERS, sections[2::4], strict=True):
        label = f'{launch}->{capture}'
        if re.search(r'no paths found|unconstrained', path, re.I):
            raise ValueError(f'No constrained OpenSTA synchronizer path for {label}')
        launch_q, capture_d = single(r'^SYNC_PINS (\S+) (\S+)$', path, f'{label} pin names')
        for pin, field, port in ((launch_q, 'Startpoint', 'Q'), (capture_d, 'Endpoint', 'D')):
            instance, _, terminal = pin.rpartition('/')
            reported_instance = single(rf'^{field}: (\S+) \(.*\)$', path, f'{label} {field.lower()}')
            if terminal != port or instance != reported_instance:
                raise ValueError(f'Unexpected OpenSTA {field.lower()} for {label}: {reported_instance}')
            row = rf'^[ \t]+{NUMBER}[ \t]+{NUMBER}[ \t]+[v^][ \t]+{re.escape(pin)} \(\S+\)$'
            single(row, path, f'{label} pin {pin}')
        slacks[label] = reported_slack(path, 'min', label)
    return slacks


def audit_liberty(path):
    liberty = re.sub(r'/\*.*?\*/|//[^\n]*', '', path.read_text(), flags=re.S)
    return bool(PULSE_WIDTH_ARC.search(liberty))


def parse_corner(log, work, pulse_width_arcs):
    single(r'^PROPAGATED_CLOCK_VERIFIED$', log, 'clock propagation')
    single(r'^ENDPOINT_COVERAGE_VERIFIED$', log, 'endpoint constraint coverage')
    for kind in ('unannotated', 'partially unannotated'):
        single(rf'^Found 0 {kind} drivers\.$', log, f'{kind} parasitics')
    measurements = timing(log)
    for label, mode in (('setup', 'max'), ('hold', 'min')):
        slack = path_slack(log, f'WORST_PATH_{mode}', 'WORST_PATH_END', mode)
        if slack != measurements[f'{label}_slack_ns']:
            raise ValueError(f'OpenSTA worst {label} path disagrees with its summary')
        measurements[f'{label}_skew_ns'] = finite(single(
            rf'^({NUMBER}) {label} skew$', log, f'{label} clock skew'))
    measurements['sync_hold_slack_ns'] = sync_hold_slacks(log)
    counts = single(r'^VIOLATORS (\d+) (\d+)$', log, 'electrical violation counts')
    for kind, unit, count in zip(('slew', 'capacitance'), ('ps', 'ff'), counts, strict=True):
        violators = (work/f'{kind}.rpt').read_text()
        if (measurements[f'max_{kind}_{unit}'] is None
                or int(count) != measurements[f'{kind}_violations']
                or int(count) != violators.count('(VIOLATED)')):
            raise ValueError(f'Missing or inconsistent OpenSTA {kind} checks')
    single(rf'^clk period_min = {NUMBER} fmax = {NUMBER}$', log, 'clock minimum period report')
    period = finite(single(rf'^MIN_PERIOD ({NUMBER})$', log, 'clock minimum period'))
    if period <= 0:
        raise ValueError('Missing positive minimum clock period')
    pulse_report = (work/'pulse-width.rpt').read_text().strip()
    if pulse_width_arcs != bool(pulse_report):
        raise ValueError('OpenSTA pulse-width report disagrees with the Liberty audit')
    measurements.update(propagated_clock=True, min_period_ns=period,
                        min_pulse_width_status='checked' if pulse_width_arcs else 'absent_in_liberty',
                        min_pulse_width_violations=pulse_report.count('(VIOLATED)'))
    return measurements


def meets_requirements(metrics, period_ns):
    return (timing_met(metrics)
            and metrics['setup_slack_ns'] > 0 and metrics['hold_slack_ns'] > 0
            and all(slack > 0 for slack in metrics['sync_hold_slack_ns'].values())
            and metrics['min_period_ns'] < period_ns
            and metrics['min_pulse_width_violations'] == 0)


def measure_corner(flow, pdk, libraries, sdc, work, versions, pulse_width_arcs):
    work.mkdir()
    script = work/'timing.tcl'
    script.write_text(sta_tcl(flow, pdk, libraries, sdc))
    log_path = work/'openroad.log'
    with log_path.open('w') as log:
        result = subprocess.run([executable('openroad'), '-exit', '-threads', '1', str(script)],
                                cwd=work, env=tool_env(), stdout=log, stderr=subprocess.STDOUT,
                                timeout=None)
    report = log_path.read_text()
    actual = {
        'openroad': single(r'^OpenROAD (\S+)[ \t]*$', report, 'OpenROAD version'),
        'opensta': single(r'^OPENSTA_VERSION (\S+)$', report, 'OpenSTA version'),
    }
    if actual != versions:
        raise ValueError(f'Pinned tool version mismatch: {actual}')
    if result.returncode == 3 and 'PROPAGATED_CLOCK_REJECTED' in report.splitlines():
        return dict(status='fail', propagated_clock=False, error='Clock clk is not propagated')
    if result.returncode == 4:
        detail = single(r'^ENDPOINT_COVERAGE_REJECTED (.+)$', report, 'endpoint constraint error')
        raise ValueError(detail)
    result.check_returncode()
    return parse_corner(report, work, pulse_width_arcs)


def run(work, pdk, flow, boundary):
    libraries = read(pdk/LIBERTY_PATH)
    if libraries.record['views'] != ['min', 'max']:
        raise ValueError('Expected the six shipped early and late Liberty views')
    liberty_digests = {}
    pulse_width = {}
    for corner in CORNERS:
        paths = libraries.timing(corner)
        for path in paths:
            digest = sha(path)
            if digest != libraries.record['files'][path.name]['sha256']:
                raise ValueError(f'Liberty digest does not match the installed release: {path.name}')
            liberty_digests[path.name] = digest
        pulse_width[corner] = any(audit_liberty(path) for path in paths)
    pins = next(pin['components'] for pin in load_lock() if pin['name'] == 'openroad')
    versions = {name: pins[name]['version'] for name in ('openroad', 'opensta')}

    if flow is None:
        flow = route_controller(work, pdk)
    for name in ('routed.odb', 'routed.v', 'nominal.spef'):
        path = flow/name
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f'Missing routed flow artifact {name}')
    digests = {name: sha(flow/name) for name in ('routed.v', 'nominal.spef')}
    sdc = work/'signoff.sdc'
    sdc.write_text(signoff_sdc(boundary))

    corners = {}
    for corner in CORNERS:
        try:
            metrics = measure_corner(flow, pdk, libraries.timing(corner), sdc, work/corner,
                                     versions, pulse_width[corner])
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise ValueError(f'{corner} timing failed: {error}') from error
        if metrics['propagated_clock']:
            metrics['status'] = 'pass' if meets_requirements(metrics, boundary.period_ns) else 'fail'
        corners[corner] = metrics
    status = 'pass' if all(metrics['status'] == 'pass' for metrics in corners.values()) else 'fail'
    return dict(schema_version=1, status=status, tool_versions=versions, boundary=asdict(boundary),
                sha256=digests, liberty_sha256=liberty_digests, corners=corners)


def positive(value):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError('expected a positive finite value')
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--flow-dir', type=Path)
    parser.add_argument('--period-ns', type=positive, default=Boundary.period_ns)
    parser.add_argument('--io-down-ps', type=positive, default=Boundary.io_down_ps)
    parser.add_argument('--comparator-ps', type=positive, default=Boundary.comparator_ps)
    parser.add_argument('--output-load-ff', type=positive, default=Boundary.output_load_ff)
    if argv is None:
        argv = sys.argv[1:]
        if argv[:1] == ['--']:
            argv = argv[1:]
    args = parser.parse_args(argv)
    boundary = Boundary(args.period_ns, args.io_down_ps, args.comparator_ps, args.output_load_ff)
    BUILD.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='ramp-ctrl-sta-', dir=BUILD))
    try:
        result = run(work, BUILD/'pdk', args.flow_dir.resolve() if args.flow_dir else None, boundary)
        write_json(args.out, result)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'ramp_ctrl timing error: {error}. Logs: {work}', file=sys.stderr)
        return 2
    print(f"ramp_ctrl timing {result['status']}. Receipt: {args.out}. Logs: {work}")
    return 0 if result['status'] == 'pass' else 1
