# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""OpenSTA setup and hold checks on the stitched scan counter."""
from math import isfinite
from subprocess import CompletedProcess

from checks.digital.scan_insertion.qualify import TOP
from checks.digital.tools.check import clean
from generators.digital.flow.scripts import quote, read_liberty
from generators.klayout.manifest import executable


PERIOD_NS = 2
INPUT_DELAY_NS = 0.2
TRANSITION_NS = 0.02
OUTPUT_LOAD_PF = 0.002
MODES = (('shift', 1, 'SI', 'D'), ('capture', 0, 'D', 'SI'))
BOUNDS = (('setup', 'max'), ('hold', 'min'))


def timing_queries(order):
    """Query both transitions on every active and inactive scan flop input."""
    lines, expected = [], {}
    for mode, enable, active, inactive in MODES:
        lines.append(f'set_case_analysis {enable} [get_ports scan_en]')
        for index, instance in enumerate(order):
            if index == 0:
                scan_source = ' -from [get_ports scan_in]'
            else:
                previous = order[index-1]
                scan_source = (f' -from [get_cells {quote(previous)}]'
                               f' -through [get_pins {quote(previous+"/Q")}]')
            for check, bound in BOUNDS:
                for pin in (active, inactive):
                    target = f'{instance}/{pin}'
                    source = scan_source if mode == 'shift' and pin == active else ''
                    for edge in ('rise', 'fall'):
                        label = f'{mode} {check} {target} {edge}'
                        expected[label] = (target, check) if pin == active else None
                        lines.append(f'probe {quote(label)} [get_pins {quote(target)}] '
                                     f'-{edge}_to [get_pins {quote(target)}] -path_delay {bound}{source}')
        lines.append('unset_case_analysis [get_ports scan_en]')
    return lines, expected


PROBE = r'''proc probe {label target args} {
    if {[llength $target] != 1} {error "Missing timing pin for $label"}
    set paths [find_timing_paths {*}$args -group_path_count 1 -endpoint_path_count 1]
    puts [join [list PROBE $label [llength $paths]] "\t"]
    foreach path $paths {
        if {![$path is_check]} {error "Missing timing check for $label"}
        puts [join [list PATH $label [get_full_name [$path pin]] [$path check_role] \
                    [sta::time_sta_ui [$path slack]]] "\t"]
    }
}
'''


def timing_results(log, expected):
    probes, paths = {}, {}
    for line in log.splitlines():
        fields = line.split('\t')
        if fields[0] == 'PROBE':
            _, label, count = fields
            if label in probes:
                raise ValueError(f'Duplicate OpenSTA probe {label}')
            probes[label] = count
        elif fields[0] == 'PATH':
            _, label, pin, role, slack = fields
            if label in paths:
                raise ValueError(f'Duplicate OpenSTA path {label}')
            paths[label] = pin, role, float(slack)
    if probes.keys() != expected.keys() or paths.keys() != {key for key, identity in expected.items() if identity}:
        raise ValueError('OpenSTA active or inactive path inventory differs')
    summary = {mode: {} for mode, *_ in MODES}
    for label, identity in expected.items():
        if probes[label] != str(int(identity is not None)):
            raise ValueError(f'Unexpected OpenSTA path count for {label}')
        if identity is None:
            continue
        pin, role, slack = paths[label]
        if (pin, role) != identity or not isfinite(slack) or slack < 0:
            raise ValueError(f'OpenSTA {label}: invalid check identity or failing slack ({pin}, {role}, {slack} ns)')
        mode, check, _, edge = label.split()
        previous = summary[mode].get(check)
        if previous is None or slack < previous['slack_ns']:
            summary[mode][check] = dict(slack_ns=slack, endpoint=pin, transition=edge)
    return summary


def check_timing(runner, libraries, netlist, order):
    lines, expected = timing_queries(order)
    script = runner.out/'stitched-timing.tcl'
    script.write_text(read_liberty(libraries) + f'''read_verilog {quote(netlist)}
link_design {TOP}
create_clock -name scan_clock -period {PERIOD_NS} [get_ports clk]
set_clock_transition {TRANSITION_NS} [get_clocks scan_clock]
set_input_transition {TRANSITION_NS} [get_ports {{scan_in step}}]
set_input_delay {INPUT_DELAY_NS} -clock scan_clock [get_ports {{scan_in step}}]
set_load {OUTPUT_LOAD_PF} [all_outputs]
''' + PROBE + '\n'.join([*lines, 'exit', '']))
    log = runner.stage('stitched-timing', [executable('sta'), '-exit', script],
                       [*libraries, netlist, script])
    if not clean(CompletedProcess([], 0, log, ''), allow_readline=True):
        raise ValueError('OpenSTA warning or error in stitched-timing.log')
    return timing_results(log, expected)
