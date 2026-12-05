# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""OpenSTA commands and verdicts for routed SRAM controller timing."""

from decimal import Decimal
import re

from checks.digital.paths.clock_wires import annotation_counts
from checks.digital.paths.physical import checked_wire, read_spef
from checks.digital.paths.timing import NUMBER, POINT, report_command, scalar
from checks.digital.tools.check import READLINE_NOTICE
from generators.digital.flow.scripts import quote

DIGITS = 15
NS = Decimal('1e9')
PF = Decimal('1e12')
# The native path object uses seconds, and OpenSTA's report converts through a
# single-precision value in library units. This only reconciles the two views.
PATH_REPORT_ROUNDING_NS = Decimal('0.000002')
DIAGNOSTIC = re.compile(r'^\s*(?:(?:warning|error)(?: \d+)?:|\[(?:warn|error)\]|failed to )', re.I)


class Rejected(ValueError):
    def __init__(self, category, message):
        super().__init__(message)
        self.category = category


def require(condition, category, message):
    if not condition:
        raise Rejected(category, message)


def number(value):
    if isinstance(value, bool) or not re.fullmatch(NUMBER, str(value)):
        raise ValueError(f'Expected a finite number, got {value!r}')
    return Decimal(str(value))


def within(value, bounds):
    low, high = map(number, bounds)
    return low <= value <= high


def group(name, *commands):
    return [f'puts {quote("@@ " + name)}', *commands]


def reports(log, exit_status):
    require(exit_status == 0, 'native', f'OpenSTA exited with status {exit_status}')
    # The optional-package notice can land after the first Tcl output when
    # OpenSTA's stdout and stderr share a log.
    lines = log.splitlines(keepends=True)
    notices = [index for index, line in enumerate(lines) if line.rstrip('\r\n') == READLINE_NOTICE]
    if len(notices) == 1:
        lines.pop(notices[0])
    chunks = re.split(r'^@@ ([a-z0-9/.-]+)\n', ''.join(lines), flags=re.M)
    prefix, labels, blocks = chunks[0], chunks[1::2], chunks[2::2]
    require(bool(labels) and labels[-1] == 'complete' and not blocks[-1].strip()
            and len(labels) == len(set(labels)), 'native',
            'OpenSTA transcript lacks unique report sections and completion')
    diagnostics = prefix.splitlines()
    for label, block in zip(labels, blocks, strict=True):
        # The setup and VCD readers account for their own diagnostics.
        if label not in ('setup', 'activity'):
            diagnostics.extend(block.splitlines())
    for line in diagnostics:
        require(not DIAGNOSTIC.match(line), 'native', f'OpenSTA diagnostic: {line.strip()}')
    return dict(zip(labels, blocks, strict=True))


def units(report):
    found = [line.split() for line in report.splitlines() if line.strip()]
    require(all(len(row) == 2 for row in found) and len({row[0] for row in found}) == len(found),
            'native', 'Malformed OpenSTA unit report')
    result = dict(found)
    require(result.get('time') == '1ns' and result.get('capacitance') == '1pF'
            and result.get('voltage') == '1v', 'native',
            f'Unexpected OpenSTA units: {result}')
    return result


_TCL = '''
proc zpin {name} {
    set pin [sta::find_pin $name]
    if {$pin eq "NULL" || [get_full_name $pin] ne $name} {
        error "Missing pin $name"
    }
    return $pin
}
proc znet {name} {
    set net [sta::find_net $name]
    if {$net eq "NULL" || [get_full_name $net] ne $name} {
        error "Missing net $name"
    }
    foreach pin [sta::net_connected_pins_sorted $net] {
        puts "[get_full_name $pin]\t[$pin is_driver]\t[$pin is_load]"
    }
}
proc zclocks {} {
    foreach clk [all_clocks] {
        puts "[get_full_name $clk]\t[$clk is_propagated]\t[$clk period]\t[$clk waveform]"
    }
}
proc zpath {args} {
    set paths [find_timing_paths {*}$args]
    foreach path $paths {
        set start [get_full_name [get_property $path startpoint]]
        set end [get_full_name [get_property $path endpoint]]
        puts [join [list PATH $start $end [$path end_transition] [$path check_role] \
            [$path slack] [$path margin] [$path data_arrival_time] [$path data_required_time]] "\t"]
    }
}
proc zarcs {from to} {
    foreach edge [get_timing_edges -from [zpin $from] -to [zpin $to]] {
        set disabled [expr {[$edge is_disabled_constant] || [$edge is_disabled_constraint]
            || [$edge is_disabled_loop] || [$edge is_disabled_cond_default]
            || [$edge is_disabled_preset_clear] || [$edge is_disabled_bidirect_inst_path]}]
        foreach arc [$edge timing_arcs] {
            puts "[$edge role]\t[$arc from_edge_name]\t[$arc to_edge_name]\t$disabled\t[$edge cond]"
        }
    }
}
'''.strip()


def setup(top, netlist, library, sdc, spef, *, after_link=()):
    return [_TCL, *library, f'read_verilog {quote(netlist)}',
            f'if {{![link_design {quote(top)}]}} {{error {{Cannot link routed design}}}}',
            *after_link,
            f'read_sdc {quote(sdc)}', f'read_spef {quote(spef)}',
            'set_propagated_clock [all_clocks]', *group('units', 'report_units')]


def wrap(commands):
    script = '\n'.join(commands)
    return ('if {[catch {\n' + script + '\n} message]} {\n'
            '    puts stderr "OpenSTA replay: $message"\n    exit 1\n}\n'
            'puts {@@ complete}\nexit 0\n')


def network_commands(nets):
    commands = group('annotation', 'report_parasitic_annotation -report_unannotated')
    for index, net in enumerate(nets):
        commands += group(f'net/{index}', f'znet {quote(net)}')
    return commands


def network(blocks, nets, spef_text, allowed):
    annotation = blocks['annotation']
    counts = annotation_counts(annotation)
    header = r'^Found \d+ (?:partially )?unannotated drivers\.$'
    tail = re.split(header, annotation, flags=re.M)
    require(len(tail) == 3 and not tail[0].strip(), 'annotation',
            'Invalid native parasitic annotation listing')
    missing, partial = (sorted(tail[i].split()) for i in (1, 2))
    require(len(missing) == counts['unannotated'] and len(partial) == counts['partially_unannotated'],
            'annotation', 'Native parasitic counts and driver names differ')
    require(not partial and set(missing) <= set(allowed), 'annotation',
            f'Unannotated SPEF drivers {missing}; partially annotated drivers {partial}')
    try:
        spef = read_spef(spef_text)
    except ValueError as error:
        raise Rejected('annotation', str(error)) from error
    for index, (net, expected) in enumerate(nets.items()):
        driver, terminals = expected['driver'], expected['terminals']
        actual = []
        for row in blocks[f'net/{index}'].splitlines():
            pin, is_driver, is_load = row.split('\t')
            role = '10' if pin == driver else '01'
            require(is_driver + is_load == role, 'annotation',
                    f'Unexpected OpenSTA terminal direction on {net} at {pin}')
            actual.append(pin)
        require(sorted(actual) == sorted(terminals), 'annotation',
                f'OpenSTA routed terminals differ on {net}: {actual}')
        try:
            wire = checked_wire(net, driver, terminals, spef)
        except ValueError as exc:
            raise Rejected('annotation', str(exc)) from exc
        require(wire is not None, 'annotation', f'Missing required SPEF block {net} ({driver})')
    return dict(counts, unannotated_drivers=missing, partial_drivers=partial,
                verified_nets=list(nets), spef_cap_unit_ff=spef.cap_scale)


def commands(top, netlist, views, sdc, spef, nets, mode):
    # The scorer validates the captured Liberty bytes before staging these paths.
    library = [f'read_liberty -{bound} {quote(views[f"{kind}_{view}"])}'
               for kind in ('cell', 'sram') for bound, view in (('min', 'early'), ('max', 'late'))]
    script = setup(top, netlist, library, sdc, spef)
    for pin, value in mode['case'].items():
        script.append(f'set_case_analysis {value} [zpin {quote(pin)}]')
    pins = [quote(pin) for pin in mode['case']]
    script += group('case',
                    'foreach name [list ' + ' '.join(pins) + '] {'
                    'puts "$name\t[sta::pin_sim_logic_value [zpin $name]]"}')
    script += network_commands(nets)
    script += group('setup', 'check_setup -verbose -no_input_delay -no_output_delay '
                    '-multiple_clock -no_clock -unconstrained_endpoints -loops -generated_clocks')
    script += group('clocks', 'zclocks')
    script += group('clock-checks', 'report_check_types -min_period -min_pulse_width '
                    '-max_count [expr {3 * [llength [get_pins -hierarchical *]] + 1}] '
                    f'-verbose -digits {DIGITS}')
    script += group('electrical-checks',
                    f'report_check_types -max_slew -max_capacitance -violators -digits {DIGITS}')
    for index, pin in enumerate(mode['slew_ns']):
        script += group(f'slew/{index}', f'report_slews -digits {DIGITS} [zpin {quote(pin)}]')
    for index, net in enumerate(mode['load_pf']):
        script += group(f'load/{index}', f'report_net -digits {DIGITS} {quote(net)}')
    for bound in ('max', 'min'):
        script += group(f'slack/{bound}', f'report_worst_slack -{bound} -digits {DIGITS}',
                        f'report_tns -{bound} -digits {DIGITS}',
                        f'puts "RAW [sta::worst_slack_cmd {bound}] [sta::total_negative_slack_cmd {bound}]"')
        script += group(f'worst/{bound}', f'zpath -path_delay {bound} -sort_by_slack',
                        path_report(bound) + ' -sort_by_slack')
    for index, path in enumerate(mode['paths']):
        for bound in ('max', 'min'):
            edge = path['edge']
            delay = f'{bound}_{edge}'
            options = (f'-{path["launch_edge"]}_through [zpin {quote(path["launch"])}] '
                       f'-{edge}_to [zpin {quote(path["capture"])}]')
            script += group(f'path/{index}/{bound}', f'zpath -path_delay {delay} {options}',
                            path_report(delay) + ' ' + options)
        if 'arc' in path:
            arc = path['arc']
            script += group(f'arc/{index}', f'zarcs {quote(arc["from"])} {quote(arc["to"])}')
    for index, arc in enumerate(mode['unconstrained'].values()):
        script += group(f'disabled/{index}', f'zarcs {quote(arc["from"])} {quote(arc["to"])}')
    return wrap(script)


def path_report(delay):
    # Use the same expanded field order as the kit's path timing reader.
    return report_command('__unused__', mode=delay).replace(' -path_group {__unused__}', '').replace(
        '-digits 9', f'-digits {DIGITS}')


def check_setup(block, allowed):
    if block.strip():
        lines = block.strip('\n').splitlines()
        header = re.fullmatch(r'Warning(?: \d+)?: (?:There is|There are) (\d+) unconstrained endpoints?\.',
                              lines[0])
        require(header is not None and int(header[1]) == len(lines) - 1, 'timing',
                f'OpenSTA setup diagnostic: {lines[0]}')
        actual = sorted(line.strip() for line in lines[1:])
    else:
        actual = []
    require(actual == sorted(allowed), 'timing', f'Unconstrained endpoints: {actual}; expected {allowed}')
    return actual


def clocks(block):
    result = {}
    for line in block.splitlines():
        name, propagated, period, waveform = line.split('\t')
        edges = [number(value) * NS for value in waveform.split()]
        require(name not in result and propagated == '1' and len(edges) == 2,
                'timing', f'Missing or unsupported propagated clock waveform on {name}')
        period_ns = number(period) * NS
        high = edges[1] - edges[0]
        low = period_ns - high
        require(min(high, low) > 0, 'timing', f'Invalid waveform for {name}')
        result[name] = {'period_ns': period_ns, 'high_ns': high, 'low_ns': low}
    return result


def verdict(value, name, category='timing'):
    rows = re.findall(rf'^\s*({NUMBER})\s+slack \((MET|VIOLATED)\)\s*$', value, re.M)
    require(len(rows) == 1, category, f'Missing native slack verdict for {name}')
    slack, native = rows[0]
    require(native == 'MET' and number(slack) >= 0, category,
            f'{name} {native} with slack {slack} ns')
    return number(slack)


def clock_checks(block, expected):
    sections = re.split(r'^Pin: (\S+)\s*\n', block, flags=re.M)
    result = {}
    require(not sections[0].strip(), 'timing', 'Malformed OpenSTA clock checks')
    for pin, data in zip(sections[1::2], sections[2::2], strict=True):
        pulse = re.findall(rf'^\s*({NUMBER})\s+required pulse width \((high|low)\)$', data, re.M)
        if pulse:
            (limit, edge), = pulse
            actual, = re.findall(rf'^\s*({NUMBER})\s+actual pulse width$', data, re.M)
        else:
            limit, = re.findall(rf'^\s*({NUMBER})\s+min period$', data, re.M)
            actual, = re.findall(rf'^\s*({NUMBER})\s+period$', data, re.M)
            limit, edge = str(-number(limit)), 'period'
        checks = result.setdefault(pin, {})
        require(edge not in checks, 'timing', f'Duplicate {pin} {edge} check')
        slack = verdict(data, f'{pin} {edge} clock check')
        required, measured = number(limit), number(actual)
        require(min(required, measured) > 0 and abs(measured - required - slack) <= PATH_REPORT_ROUNDING_NS,
                'timing', f'Inconsistent native {edge} clock check at {pin}')
        checks[edge] = dict(required_ns=required, actual_ns=measured, slack_ns=slack)
    for pin in expected:
        require(result.get(pin, {}).keys() == {'high', 'low', 'period'}, 'timing',
                f'Incomplete period or pulse-width checks at {pin}')
    return result


def capacitive_load(block, net):
    require(block.splitlines()[:1] == [f'Net {net}'], 'electrical', f'Missing load report for {net}')
    result = {}
    for label in ('Pin', 'Wire', 'Total'):
        text, = re.findall(rf'^ {label} capacitance: ([^\n]+)$', block, re.M)
        values = re.fullmatch(rf'({NUMBER})(?:\s*-\s*({NUMBER}))?', text.strip())
        require(values is not None, 'electrical', f'Invalid {label} capacitance of {net}')
        first, last = map(number, (values[1], values[2] or values[1]))
        require(0 <= first <= last, 'electrical', f'Invalid {label} capacitance range of {net}')
        result[label.lower() + '_pf'] = [first, last]
    return result


def pin_slews(block, pin):
    pattern = rf'{re.escape(pin)}\s+\^\s+({NUMBER}):({NUMBER})\s+v\s+({NUMBER}):({NUMBER})'
    fields = re.fullmatch(pattern, block.strip())
    require(fields is not None, 'electrical', f'Missing early/late slew at {pin}')
    values = list(map(number, fields.groups()))
    require(min(values) >= 0, 'electrical', f'Negative slew at {pin}: {values} ns')
    return dict(rise=values[:2], fall=values[2:])


def electrical(blocks, mode):
    check = blocks['electrical-checks']
    violations = [line.strip() for line in check.splitlines() if '(VIOLATED)' in line]
    require(not violations, 'electrical', f'OpenSTA slew or capacitance violation: {violations}')
    loads, slews = {}, {}
    for index, (pin, bounds) in enumerate(mode['slew_ns'].items()):
        slews[pin] = pin_slews(blocks[f'slew/{index}'], pin)
        require(all(within(value, bounds) for edges in slews[pin].values() for value in edges),
                'electrical', f'Slew outside approved bounds at {pin}: {slews[pin]} ns')
    for index, (net, bounds) in enumerate(mode['load_pf'].items()):
        loads[net] = capacitive_load(blocks[f'load/{index}'], net)
        for component, interval in bounds.items():
            measured = loads[net][component + '_pf']
            require(all(within(value, interval) for value in measured), 'electrical',
                    f'{component.capitalize()} load outside approved bounds at {net}: {measured} pF')
    return dict(slew_ns=slews, load_pf=loads)


def timing_path(block, bound, label, *, overall=False):
    header, *expanded = re.split(r'(?=^Startpoint: )', block, flags=re.M)
    rows = [line.split('\t') for line in header.splitlines() if line.startswith('PATH\t')]
    require(rows and len(rows) == len(expanded) and (overall or len(rows) == 1), 'timing',
            f'Missing or ambiguous constrained path for {label} {bound}')
    supported = []
    for fields, text in zip(rows, expanded, strict=True):
        _, start, end, edge, role, slack_s, margin_s, arrival_s, required_s = fields
        slack, margin, arrival, required = [number(value) * NS for value in
                                             (slack_s, margin_s, arrival_s, required_s)]
        printed = verdict(text, f'{label} {bound} ({start} to {end})')
        data = [match for line in text.split('data arrival time', 1)[0].splitlines()
                if (match := POINT.fullmatch(line))]
        path_group, = re.findall(r'^Path Group: (\S+)$', text, re.M)
        require(slack >= 0 and abs(slack - printed) <= PATH_REPORT_ROUNDING_NS
                and edge in ('^', 'v') and f'Path Type: {bound}\n' in text and data
                and any(point[3] == start for point in data)
                and (data[-1][3], data[-1][2]) == (end, edge),
                'timing', f'Native path data disagree for {label} {bound}')
        supported.append(dict(launch=start, capture=end, edge={'^': 'rise', 'v': 'fall'}[edge],
                              role=role, group=path_group, slack_ns=slack, margin_ns=margin,
                              arrival_ns=arrival, required_ns=required))
    return min(supported, key=lambda row: row['slack_ns'])


def native_slack(block, bound):
    wns = scalar(block, rf'^worst slack {bound} ({NUMBER})$', f'worst {bound} slack') / 1000
    tns = scalar(block, rf'^tns {bound} ({NUMBER})$', f'{bound} total negative slack') / 1000
    raw, = re.findall(rf'^RAW ({NUMBER}) ({NUMBER})$', block, re.M)
    raw_wns, raw_tns = (number(v) * NS for v in raw)
    require(raw_wns >= 0 and raw_tns == 0 and wns >= 0 and tns == 0, 'timing',
            f'{bound} WNS {raw_wns} ns, TNS {raw_tns} ns')
    require(abs(raw_wns - number(wns)) <= PATH_REPORT_ROUNDING_NS, 'timing',
            f'Native {bound} slack and printed slack disagree')
    return dict(wns_ns=raw_wns, tns_ns=raw_tns)


def condition(value):
    return re.sub(r'\s+', '', value).replace('&', '*').replace('|', '+')


def check_arc(block, path):
    spec = path['arc']
    transition = path['launch_edge'] if spec['role'] == 'clock-to-output' else path['edge']
    roles = ('Reg Clk to Q',) if spec['role'] == 'clock-to-output' else ('setup', 'hold')
    rows = [line.split('\t') for line in block.splitlines()]
    for wanted in roles:
        active = [condition(when) for role, origin, target, disabled, when in rows
                  if (role, origin, target, disabled) == (wanted, spec['edge'], transition, '0')]
        require(active == [condition(spec['when'])], 'timing',
                f'{path["name"]}: expected active {wanted} {spec["when"]!r}, found {active}')
    return spec


def disabled_arcs(blocks, exceptions):
    for index, (pin, expected) in enumerate(exceptions.items()):
        rows = [line.split('\t') for line in blocks[f'disabled/{index}'].splitlines()]
        read_arcs = [(disabled, condition(when)) for role, _, _, disabled, when in rows
                     if role == 'Reg Clk to Q']
        require(read_arcs and all(disabled == '1' for disabled, _ in read_arcs)
                and condition(expected['when']) in {when for _, when in read_arcs},
                'timing', f'Mode exception at {pin} has no disabled clock-to-output arc')


def evaluate(blocks, mode, nets, spef_text, allowed):
    report_units = units(blocks['units'])
    annotation = network(blocks, nets, spef_text, allowed)
    cases = dict(line.split('\t') for line in blocks['case'].splitlines())
    require(cases == {pin: str(value) for pin, value in mode['case'].items()}, 'timing',
            f'OpenSTA case values differ: {cases}')
    unconstrained = check_setup(blocks['setup'], mode['unconstrained'])
    disabled_arcs(blocks, mode['unconstrained'])
    measured_clocks = clocks(blocks['clocks'])
    limits = clock_checks(blocks['clock-checks'], mode['clock_pins'])
    require(measured_clocks.keys() == mode['clocks'].keys(), 'timing', 'Clock inventory differs')
    for name, fields in measured_clocks.items():
        require(all(within(value, mode['clocks'][name][key]) for key, value in fields.items()),
                'timing', f'Clock waveform outside approved bounds at {name}: {fields}')
    slack, worst = {}, {}
    for bound in ('max', 'min'):
        slack[bound] = native_slack(blocks[f'slack/{bound}'], bound)
        worst[bound] = timing_path(blocks[f'worst/{bound}'], bound, 'worst', overall=True)
        require(abs(worst[bound]['slack_ns'] - slack[bound]['wns_ns']) <= PATH_REPORT_ROUNDING_NS,
                'timing', f'Worst {bound} path does not match WNS')
    paths = {}
    for index, expected in enumerate(mode['paths']):
        name = expected['name']
        paths[name] = found = {}
        for bound, role in (('max', 'setup'), ('min', 'hold')):
            row = timing_path(blocks[f'path/{index}/{bound}'], bound, name)
            require(all(row[key] == expected[key] for key in ('launch', 'capture', 'edge'))
                    and row['role'] == role, 'timing', f'Wrong endpoint, edge or check on {name} {bound}')
            if 'margins_ns' in expected:
                target = expected['margins_ns'][role]
                require(abs(row['margin_ns'] - target) <= PATH_REPORT_ROUNDING_NS, 'timing',
                        f'{name} {role} margin {row["margin_ns"]} ns differs from {target} ns')
            found[role] = row
        if 'arc' in expected:
            found['arc'] = check_arc(blocks[f'arc/{index}'], expected)
        found['direction'] = expected['direction']
    return dict(units=report_units, annotation=annotation, case_analysis=cases, unconstrained=unconstrained,
                clocks=measured_clocks, clock_checks=limits, electrical=electrical(blocks, mode),
                slack=slack, worst=worst, required_paths=paths)
