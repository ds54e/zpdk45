"""Read characterized libraries and evaluate timing with pinned OpenSTA."""
import math
import os
from pathlib import Path
import random
import re
import subprocess

from checks.common import ROOT
from checks.digital import scan_liberty
from checks.digital.tools.check import clean
from checks.liberty.interpolation import bilinear
from generators.digital.liberty import writer
from generators.digital.liberty.config import contracts, CONSTRAINT_TIMINGS, PILOT_CELLS
from generators.digital.liberty.parse import parse

# report_dcalc prints nine decimal places in ns and uses single-precision
# quantities (including unit conversion). Eight float32 epsilons plus half a
# printed digit cover those operations; this is not a physical timing bound.
RELATIVE = 8 * 2**-23
ABSOLUTE_NS = .5e-9

VALUE_CONTROL = 'sta_changed_value'
INTERIOR_VALUE_CONTROL = 'sta_changed_interior_value'
SYNTAX_CONTROL = 'sta_syntax'
COMMAND_TIMEOUT = 30


def program():
    binary = Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).resolve()/'bin/sta'
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise FileNotFoundError('missing prefix program: sta')
    return binary


def selections(values):
    rng = random.Random(20023)
    selected = []
    # Required arc classes, with seeded pin/grid choices and both output edges.
    classes = [('INV_X1', 'combinational'), ('BUF_X1', 'combinational'), ('NAND3_X1', 'combinational'),
               ('DFF_X1', 'rising_edge'), ('DFF_X1', 'setup_rising'), ('DFF_X1', 'hold_rising')]
    cells = {k[0] for k in values}
    if cells <= set(PILOT_CELLS):
        classes = [('INV_X1', 'combinational'), ('NOR4_X1', 'combinational'), *classes[3:],
                   ('DFFR_X1', 'rising_edge'), ('DFFR_X1', 'setup_rising'), ('DFFR_X1', 'hold_rising'),
                   ('DFFR_X1', 'recovery_rising'), ('DFFR_X1', 'removal_rising'), ('DFFR_X1', 'clear')]
    for cell, timing in classes:
        if cell not in cells:
            continue
        keys = sorted(k for k in values if k[0] == cell and k[3] == timing and
                      k[4] in ('cell_rise', 'cell_fall', 'rise_constraint', 'fall_constraint'))
        candidates = sorted({(k[1], k[2], k[7]) for k in keys})
        source, target, when = rng.choice(candidates)
        arc = [k for k in keys if k[1:3] == (source, target) and k[7] == when]
        x = rng.choice(sorted({k[5] for k in arc}))
        y = rng.choice(sorted({k[6] for k in arc if k[5] == x}))
        point = [k for k in arc if k[5:7] == (x, y)]
        one_edge = timing in ('recovery_rising', 'removal_rising', 'clear')
        if len(point) != (1 if one_edge else 2):
            raise ValueError('Missing OpenSTA sample arc edges')
        selected.append(point)
    if not selected:
        # An incomplete final-grid assembly may have none of the release's
        # named probes. Keep the same report and control on an available arc.
        keys = sorted(k for k in values if k[3] == 'combinational' and k[4] == 'cell_rise')
        if not keys:
            raise ValueError('No eligible OpenSTA sample arcs')
        rise = rng.choice([key for key in keys if not key[-1]] or keys)
        selected.append([rise, (*rise[:4], 'cell_fall', *rise[5:])])
    return selected


def inventory(text, specs):
    sections = re.findall(r'^INVENTORY (\w+)\n(.*?)^END_INVENTORY$', text, re.M | re.S)
    if len(sections) != len(specs) or {name for name, _ in sections} != set(specs):
        raise AssertionError('OpenSTA cell inventory differs')
    for name, body in sections:
        pins = re.findall(r'^ (\w+) (input|output|internal|power|ground)\b', body, re.M)
        spec = specs[name]
        expected = dict.fromkeys(spec['inputs'], 'input')
        if spec['output']: expected[spec['output']] = 'output'
        expected.update(VDD='power', VSS='ground')
        if spec.get('sequential'): expected.update(IQ='internal', IQN='internal')
        if len(pins) != len(expected) or dict(pins) != expected:
            raise AssertionError('OpenSTA pin inventory differs: '+name)
    return sum(len(re.findall(r'^ \w+ (?:input|output|internal|power|ground)\b', b, re.M)) for _, b in sections)


def reported(text, keys, values):
    source, target = keys[0][1:3]
    arc_type = keys[0][3].split('_')[0]
    if arc_type in ('recovery', 'removal'):
        # report_dcalc lists both async checks on CLK -> RN in either mode.
        sections = re.split(r'^Arc type: ([^\n]+)\n', text, flags=re.M)
        text = '\n'.join(body for name, body in zip(sections[1::2], sections[2::2])
                         if name == arc_type)
    blocks = re.findall(r'^'+re.escape(source)+r' ([\^v]) -> '+re.escape(target)+
                        r' ([\^v])\n(.*?)(?=^\.\.|\Z)', text, re.M | re.S)
    if len(blocks) != len(keys): raise AssertionError('Missing or extra OpenSTA arc reports')
    observed = {}
    constraint = 'constraint' in keys[0][4]
    label = 'Check' if constraint else 'Delay'
    for _, edge, body in blocks:
        numbers = re.findall(r'^'+label+r' = (\S+)$', body, re.M)
        if len(numbers) != 1 or edge in observed:
            raise AssertionError('Ambiguous OpenSTA value')
        observed[edge] = float(numbers[0])
    rows = []
    for key in keys:
        actual = observed['^' if 'rise' in key[4] else 'v']
        expected = values[key]
        bound = RELATIVE*abs(expected)+ABSOLUTE_NS
        difference = abs(actual-expected)
        rows.append(dict(key=list(key), table=expected, observed=actual,
                         absolute_difference_ns=difference, bound_ns=bound,
                         passed=math.isfinite(actual) and difference <= bound))
    return rows


def conditional_pins(specs):
    """Select pins with more than one sensitizing side vector."""
    return [(name, pin, selected) for name, spec in specs.items() for pin in spec['inputs']
            if len(selected := [a for a in spec['arcs'] if a['source'] == pin]) > 1]


def mixed_senses(arcs):
    return len({arc['positive'] for arc in arcs}) > 1


def sense_control_pin(pins):
    """Use the first pin with mixed senses for both sense controls."""
    return next((pin for pin in pins if mixed_senses(pin[2])), None)


def sense_mutations(arc):
    flipped = 'negative_unate' if arc['positive'] else 'positive_unate'
    return dict(sta_flipped_sense=flipped, sta_non_unate_sense='non_unate')


def path_queries(directional):
    return [(mode, edge, input_edge) for mode in ('min', 'max') for edge in ('rise', 'fall')
            for input_edge in (('rise', 'fall') if directional else ('any',))]


def path_report_script(source, directional):
    lines = []
    for mode, edge, input_edge in path_queries(directional):
        from_option = '-from' if input_edge == 'any' else f'-{input_edge}_from'
        lines.append(f'puts "PATH {mode} {edge} {input_edge}"\n'
                     f'report_checks {from_option} {source} -{edge}_to Y -path_delay {mode} -digits 9\n')
    return ''.join(lines)


def probe_reports(text, labels):
    sections = re.split(r'^((?:BEGIN_PROBE|END_PROBE)\b.*)\n?', text, flags=re.M)
    expected = [f'{marker} {label}' for label in labels for marker in ('BEGIN_PROBE', 'END_PROBE')]
    if sections[1::2] != expected:
        raise AssertionError('Unexpected OpenSTA conditional probe labels')
    # OpenSTA prints its startup banner before the first probe. The gaps
    # after each probe should have no output other than whitespace.
    report_line = r'^[ \t]*(?:PATH\b|Startpoint:|Endpoint:|Path (?:Group|Type):|No paths found\.)'
    if re.search(report_line, sections[0], re.M) or any(gap.strip() for gap in sections[4::4]):
        raise AssertionError('Unexpected OpenSTA report content outside conditional probes')
    return sections[2::4]


def path_reports(text, name, source, arcs, values, point, *, directional, early_values=None, grouped=False):
    sections = re.split(r'^(PATH\b.*)\n?', text, flags=re.M)
    queries = path_queries(directional)
    if sections[1::2] != [f'PATH {mode} {edge} {input_edge}' for mode, edge, input_edge in queries]:
        raise AssertionError('Missing OpenSTA conditional path reports')
    if grouped and sections[0].strip():
        raise AssertionError('Unexpected OpenSTA content before the first conditional path report')
    rows = []
    for (mode, edge, input_edge), body in zip(queries, sections[2::2], strict=True):
        conditions = [a['when'] for a in arcs
                      if not directional or (input_edge == edge) == a['positive']]
        expected_path = bool(conditions)
        no_path = 'No paths found.'
        found = body.strip() != no_path
        if grouped and found and no_path in body:
            raise AssertionError('OpenSTA no-path response must stand alone')
        row = dict(cell=name, source=source, mode=mode, edge=edge, input_edge=input_edge,
                   conditions=[a['when'] for a in arcs], expected_conditions=conditions,
                   expected_path=expected_path, path_found=found)
        rows.append(row)
        if not found:
            row['passed'] = not expected_path
            continue
        if (len(re.findall(r'^Startpoint: '+source+r'\b', body, re.M)) != 1 or
                len(re.findall(r'^Endpoint: Y\b', body, re.M)) != 1):
            raise AssertionError('Unexpected OpenSTA conditional endpoints')
        if grouped and [kind.strip() for kind in re.findall(r'^[ \t]*Path Type:(.*)$', body, re.M)] != [mode]:
            raise AssertionError('Unexpected OpenSTA conditional path type for '+mode+' query')
        markers = {'rise': '^', 'fall': 'v'}
        starts = re.findall(r'^\s*\S+\s+\S+\s+([\^v]) '+source+r' \(in\)$', body, re.M)
        delays = re.findall(r'^\s*(\S+)\s+\S+\s+([\^v]) dut/Y \('+name+r'\)$', body, re.M)
        if (len(starts) != 1 or len(delays) != 1 or delays[0][1] != markers[edge]
                or (input_edge != 'any' and starts[0] != markers[input_edge])):
            raise AssertionError('Unexpected OpenSTA conditional path edges or delay')
        actual = float(delays[0][0])
        if not expected_path:
            row.update(observed=actual, passed=False)
            continue
        table = early_values if mode == 'min' and early_values is not None else values
        candidates = [table[(name, source, 'Y', 'combinational', 'cell_'+edge, *point, c)]
                      for c in conditions]
        expected = (min if mode == 'min' else max)(candidates)
        bound = RELATIVE*abs(expected)+ABSOLUTE_NS
        row.update(table=expected, observed=actual, bound_ns=bound,
            absolute_difference_ns=abs(actual-expected),
            passed=expected_path and math.isfinite(actual) and abs(actual-expected) <= bound)
    return rows


def sense_controls(folder, text, script, execute, name, source, arcs, values, point, *,
                   early_text=None, early_values=None):
    arc = arcs[0]
    pattern = (r'related_pin : "'+source+r'";\n        timing_type : combinational;\n'
               r'        when : "'+re.escape(arc['when'])+r'";\n        timing_sense : (\w+);')
    sources = [('library.lib', text)]
    if early_text is not None:
        sources.append(('early.lib', early_text))
    controls = []
    for label, value in sense_mutations(arc).items():
        altered_script = script
        for original, contents in sources:
            cell = re.search(r'^  cell \('+name+r'\) \{\n.*?^  \}\n', contents, re.M | re.S)
            sense, = re.finditer(pattern, cell[0])
            start, stop = (cell.start()+index for index in sense.span(1))
            library = f'{label}-{original}' if early_text is not None else label+'.lib'
            (folder/library).write_text(contents[:start]+value+contents[stop:])
            altered_script = altered_script.replace(' '+original+'\n', ' '+library+'\n', 1)
        result = execute(folder, altered_script, label)
        assert clean(result, allow_readline=True), 'OpenSTA warning or error in arc-sense control'
        rows = path_reports(result.stdout, name, source, arcs, values, point, directional=True,
                            early_values=early_values)
        if value == 'non_unate':
            detected = all(r['path_found'] for r in rows) and any(not r['passed'] for r in rows)
        else:
            detected = any(r['expected_path'] and not r['path_found'] for r in rows)
        controls.append(dict(control=label, detected=detected, cell=name, pin=source,
                             condition=arc['when'], rows=rows))
    return controls


def conditional_paths(folder, text, specs, values, execute, grid, pilot, *, early_text=None):
    rows, controls = [], []
    load = 'read_liberty library.lib\n'
    early_values = None
    if early_text is not None:
        (folder/'early.lib').write_text(early_text)
        early_values = writer.read_values(early_text)
        load = 'read_liberty -min early.lib\nread_liberty -max library.lib\n'
    point = tuple(axis[len(axis)//2] for axis in (grid.slews_ps, grid.loads_ff))
    pins = conditional_pins(specs)
    if pilot:
        pins = [('NOR4_X1', arc['source'], [arc])
                for arc in specs.get('NOR4_X1', {}).get('arcs', [])]
    sense_pin = sense_control_pin(pins)
    for name, source, arcs in pins:
        spec = specs[name]
        modes = ('case', 'tie') if {'TIEHI', 'TIELO'} <= specs.keys() and not pilot else ('case',)
        cases = [(mode, arc) for mode in modes for arc in arcs]
        if not pilot:
            cases.append(('free', None))
            if mixed_senses(arcs):
                cases.append(('free_edges', None))
        labels = [f'path-{name}-{source}-{index}' for index in range(len(cases))]
        groups = {}
        # Library loads and base constraints are fixed for this pin. Group
        # only probes with identical Verilog, including any physical ties.
        for index, (mode, arc) in enumerate(cases):
            inputs = [source] if mode == 'tie' else spec['inputs']
            net = 'module probe(input '+', '.join(inputs)+', output Y);\n'
            if mode == 'tie':
                for pin, bit in arc['side'].items():
                    net += f'wire {pin};\n'+('TIEHI' if bit else 'TIELO')+f' tie_{pin}(.Y({pin}));\n'
            net += name+' dut('+', '.join('.'+p+'('+p+')' for p in [*spec['inputs'], 'Y'])+');\nendmodule\n'
            groups.setdefault(net, []).append(index)

        pin_rows = {}
        control_script = None
        for net, indices in groups.items():
            label = labels[indices[0]]
            (folder/(label+'.v')).write_text(net)
            setup = (load + f'read_verilog {label}.v\nlink_design probe\n'
                'create_clock -name virtual -period 2\n'
                'set_input_delay 0 -clock virtual [all_inputs]\n'
                'set_output_delay 0 -clock virtual [all_outputs]\n'
                f'set_input_transition {point[0]/1000:.9g} [all_inputs]\n'
                f'set_load {point[1]/1000:.9g} [all_outputs]\n')
            script = [setup]
            for index in indices:
                mode, arc = cases[index]
                script.append(f'puts "BEGIN_PROBE {labels[index]}"\n')
                side = arc['side'] if mode == 'case' else {}
                script.extend(f'set_case_analysis {bit} [get_ports {pin}]\n' for pin, bit in side.items())
                reports = path_report_script(source, mode != 'free')
                script.extend((reports, f'puts "END_PROBE {labels[index]}"\n'))
                if side:
                    ports = ' '.join(side)
                    script.append(f'unset_case_analysis [get_ports {{{ports}}}]\n')
                if mode == 'free_edges' and (name, source, arcs) == sense_pin:
                    control_script = setup + reports
            group_labels = [labels[index] for index in indices]
            try:
                result = execute(folder, ''.join(script), label, timeout=COMMAND_TIMEOUT*len(indices))
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f'OpenSTA conditional path timed out after {exc.timeout} s for '
                                   + ', '.join(group_labels)) from exc
            if result.returncode:
                raise AssertionError(f'OpenSTA conditional path exit status {result.returncode} for '
                                     + ', '.join(group_labels))
            assert clean(result, allow_readline=True), 'OpenSTA warning or error in conditional path'
            bodies = probe_reports(result.stdout, group_labels)
            for index, body in zip(indices, bodies, strict=True):
                mode, arc = cases[index]
                pin_rows[index] = path_reports(body, name, source, [arc] if arc else arcs, values,
                                               point, directional=mode != 'free', early_values=early_values,
                                               grouped=True)
        # The free-side probes run with the case probes, but follow ties in the report.
        for index, (mode, _) in enumerate(cases):
            rows.extend(dict(stimulus=mode, **r) for r in pin_rows[index])
        if control_script is not None:
            # Constants let OpenSTA infer the physical sense from the function.
            # With free side pins it must select the table by the declared sense.
            # OpenSTA matches early and late arc groups by sense. Apply
            # the same fault to both views to test the path itself.
            controls = sense_controls(folder, text, control_script, execute, name, source, arcs, values,
                                      point, early_text=early_text, early_values=early_values)
    return rows, controls


def sample_script(index, key, spec, library='library.lib'):
    _, source, target, timing, _, x, y, _ = key
    constraint = timing in CONSTRAINT_TIMINGS
    script = (f'read_liberty {library}\nread_verilog probe-{index}.v\nlink_design probe\n'
              f'set_input_transition {x/1000:.9g} [all_inputs]\n')
    if not constraint:
        script += f'set_load {y/1000:.9g} [all_outputs]\n'
    if 'CLK' in spec['inputs']:
        script += ('create_clock -period 2 [get_ports CLK]\n'
                   f'set_clock_transition {(y if constraint else x)/1000:.9g} [all_clocks]\n')
    mode = 'min' if timing.startswith(('hold', 'removal')) else 'max'
    return script + f'report_dcalc -from dut/{source} -to dut/{target} -digits 9 -{mode}\n'


def adjacent_midpoint(axis, point):
    i = axis.index(point)
    other = axis[i+1] if i+1 < len(axis) else axis[i-1]
    return (point + other)/2


def scan_probe_row(label, body, expected, line):
    _, analysis, edge, pin = label.split('-')
    actual = None
    if expected is None:
        passed = body.strip() == 'No paths found.'
    else:
        matches = re.findall(r'^\s*([+-]?\d+\.\d+)\s+\S+\s+'+re.escape(line)+r'$', body, re.M)
        actual = float(matches[0]) if len(matches) == 1 else None
        passed = (actual is not None and re.findall(r'^Path Type: (\S+)$', body, re.M) == [analysis]
                  and '^ dut/CLK (SDFF_X1)' in body
                  and abs(actual-expected) <= ABSOLUTE_NS + RELATIVE*abs(expected))
        if pin in ('D', 'SI'):
            startpoints = re.findall(r'^Startpoint: (\S+)', body, re.M)
            data_edges = re.findall(r'^[ \t]*\S+[ \t]+\S+[ \t]+([\^v]) dut/(D|SI) \(SDFF_X1\)$', body, re.M)
            marker = '^' if edge == 'rise' else 'v'
            passed = passed and startpoints == [pin] and data_edges == [(marker, pin)]
    return dict(probe=label, expected_ns=expected, actual_ns=actual, passed=passed)


def scan_mode_paths(folder, values, grid, execute, *, early_values=None):
    """Query both Q transitions and both data transitions through setup and hold."""
    (folder/'scan-mode.v').write_text(
        'module probe(input CLK, D, SI, SE, output Q);\n'
        '  SDFF_X1 dut(.CLK(CLK), .D(D), .SI(SI), .SE(SE), .Q(Q));\nendmodule\n')
    load = ('read_liberty library.lib\n' if early_values is None else
            'read_liberty -min early.lib\nread_liberty -max library.lib\n')
    slew = grid.slews_ps[len(grid.slews_ps)//2]
    capacitance = grid.loads_ff[len(grid.loads_ff)//2]
    script = [
        load, 'read_verilog scan-mode.v\nlink_design probe\n',
        'create_clock -name scan_clock -period 2 [get_ports CLK]\n',
        f'set_clock_transition {slew/1000:.9g} [all_clocks]\n',
        f'set_input_transition {slew/1000:.9g} [get_ports {{D SI}}]\n',
        'set_input_delay 0.2 -clock scan_clock [get_ports {D SI}]\n',
        'set_output_delay 0.2 -clock scan_clock [get_ports Q]\n',
        f'set_load {capacitance/1000:.9g} [get_ports Q]\n',
    ]
    queries = {}
    for enable, selected, condition in ((0, 'D', '!SE'), (1, 'SI', 'SE')):
        script.append(f'set_case_analysis {enable} [get_ports SE]\n')
        for analysis, check in (('min', 'hold'), ('max', 'setup')):
            tables = early_values if analysis == 'min' and early_values is not None else values
            for edge, marker in (('rise', '^'), ('fall', 'v')):
                for pin in ('D', 'SI', 'Q'):
                    label = f'{enable}-{analysis}-{edge}-{pin}'
                    script.append(f'puts "BEGIN_PROBE {label}"\n')
                    if pin == 'Q':
                        script.append(f'report_checks -to [get_ports Q] -path_delay {analysis}_{edge} -digits 9\n')
                        key = ('SDFF_X1', 'CLK', 'Q', 'rising_edge', 'cell_'+edge, slew, capacitance, condition)
                        expected, line = tables[key], f'{marker} dut/Q (SDFF_X1)'
                    else:
                        script.append(f'report_checks -{edge}_from [get_ports {pin}] '
                                      f'-to [get_pins dut/{pin}] -path_delay {analysis} -digits 9\n')
                        key = ('SDFF_X1', 'CLK', pin, check+'_rising', edge+'_constraint', slew, slew, condition)
                        sign = -1 if check == 'setup' else 1
                        expected = sign * tables[key] if pin == selected else None
                        line = f'library {check} time'
                    queries[label] = (expected, line)
                    script.append(f'puts "END_PROBE {label}"\n')
        script.append('unset_case_analysis [get_ports SE]\n')
    def reports(commands, name):
        result = execute(folder, commands, name)
        if not clean(result, allow_readline=True):
            raise RuntimeError('OpenSTA warning or error in scan timing modes')
        return dict(zip(queries, probe_reports(result.stdout, queries), strict=True))

    commands = ''.join(script)
    bodies = reports(commands, 'scan-mode')
    rows = [scan_probe_row(label, body, *queries[label]) for label, body in bodies.items()]
    changed = [scan_probe_row(label, body, *queries[label]) for label, body in
               reports(commands.replace('set_case_analysis 0 ', 'set_case_analysis 1 '), 'scan-mode-control').items()]
    missed = [row for row in changed if not row['passed']
              and row['probe'].startswith('0-') and row['probe'].endswith(('-D', '-SI'))]
    target, replay = '0-min-rise-D', '1-min-rise-SI'
    swapped = scan_probe_row(target, bodies[replay], *queries[target])
    # The numeric comparison must pass so the control exercises report identity.
    expected, actual = swapped['expected_ns'], swapped['actual_ns']
    matching_value = actual is not None and abs(actual-expected) <= ABSOLUTE_NS + RELATIVE*abs(expected)
    controls = [
        dict(control='sta_scan_enable_stuck_high', detected=len(missed) == 8),
        dict(control='sta_scan_data_pin_replay', probe=target, replay=replay,
             detected=matching_value and not swapped['passed']),
    ]
    return rows, controls


def evaluate(out, texts, *, names=None, library_suffix='', early_texts=None, check_paths=True,
             scan_views=False):
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    binary = program()
    version = subprocess.check_output([str(binary), '-version'], text=True).strip()
    if version != '3.1.0': raise AssertionError('Expected pinned OpenSTA 3.1.0')
    specs = contracts() if names is None else contracts(tuple(names))
    pilot = set(specs) <= set(PILOT_CELLS)
    rows, path_rows, interior_rows, controls, inventories = [], [], [], [], {}
    scan_rows = []
    def execute(folder, script, label, *, timeout=COMMAND_TIMEOUT):
        (folder/(label+'.tcl')).write_text(script+'\nexit\n')
        result = subprocess.run([str(binary), '-exit', label+'.tcl'], cwd=folder,
                                capture_output=True, text=True, timeout=timeout,
                                env={**os.environ, 'OMP_NUM_THREADS':'1'})
        (folder/(label+'.log')).write_text(result.stdout+result.stderr)
        return result
    for corner, text in texts.items():
        folder = out/corner; folder.mkdir(parents=True, exist_ok=True)
        (folder/'library.lib').write_text(text)
        result = execute(folder, 'read_liberty library.lib\n'
            'foreach c [get_lib_cells */*] {\n'
            'puts "INVENTORY [get_name $c]"\nreport_lib_cell [get_name $c]\nputs END_INVENTORY\n}', 'inventory')
        assert clean(result, allow_readline=True), 'OpenSTA warning or error reading '+corner
        inventories[corner] = dict(cells=len(specs), pins=inventory(result.stdout, specs))
        values = writer.read_values(text)
        grid = writer.read_grid(parse(text))
        if check_paths:
            paths, path_controls = conditional_paths(
                folder, text, specs, values, execute, grid, pilot,
                early_text=early_texts[corner] if early_texts is not None else None)
            path_rows.extend(dict(corner=corner, **r) for r in paths)
            controls.extend(dict(corner=corner, **r) for r in path_controls)
        if scan_views:
            early_values = None
            if early_texts is not None:
                (folder/'early.lib').write_text(early_texts[corner])
                early_values = writer.read_values(early_texts[corner])
            mode_rows, mode_controls = scan_mode_paths(folder, values, grid, execute, early_values=early_values)
            scan_rows.extend(dict(corner=corner, **row) for row in mode_rows)
            controls.extend(dict(corner=corner, **row) for row in mode_controls)
        samples = selections(values)
        scripts = []
        for index, keys in enumerate(samples):
            name = keys[0][0]
            spec = specs[name]
            ports = [*spec['inputs'], spec['output']]
            net = 'module probe('+', '.join(ports)+');\n'
            net += 'input '+', '.join(spec['inputs'])+';\noutput '+spec['output']+';\n'
            net += name+' dut('+', '.join('.'+p+'('+p+')' for p in ports)+');\nendmodule\n'
            (folder/f'probe-{index}.v').write_text(net)
            script = sample_script(index, keys[0], spec)
            scripts.append(script)
            result = execute(folder, script, f'sample-{index}')
            assert clean(result, allow_readline=True), 'OpenSTA warning or error evaluating '+corner
            rows.extend(dict(corner=corner, **r) for r in reported(result.stdout, keys, values))
        # Exercise the numerical comparison itself, not a file-hash comparison.
        reader = scan_liberty.read_library if scan_views else writer.read_library
        data = reader(text, corner, names=specs, library_suffix=library_suffix)
        key = samples[0][0]
        target = dict(cell=key[0], pin=key[1], condition=key[7])
        for row in data['values']:
            if tuple(row[f] for f in writer.FIELDS) == key: row['value'] *= 1.1
        emit = scan_liberty.emit if scan_views else writer.emit
        (folder/'changed.lib').write_text(emit(data, library_suffix=library_suffix))
        result = execute(folder, scripts[0].replace('library.lib','changed.lib'), 'changed-value')
        detected = clean(result, allow_readline=True) and not all(
            r['passed'] for r in reported(result.stdout, samples[0], values))
        controls.append(dict(corner=corner, control=VALUE_CONTROL, detected=detected, **target))
        if pilot:
            x = adjacent_midpoint(grid.slews_ps, key[5])
            y = adjacent_midpoint(grid.loads_ff, key[6])
            interior = [(*k[:5], x, y, k[7]) for k in samples[0]]
            estimates = {k: bilinear(values, k, x, y, grid) for k in interior}
            script = sample_script(0, interior[0], specs[key[0]])
            result = execute(folder, script, 'interior')
            assert clean(result, allow_readline=True), 'OpenSTA warning or error interpolating '+corner
            interior_rows.extend(dict(corner=corner, **r)
                                 for r in reported(result.stdout, interior, estimates))
            result = execute(folder, script.replace('library.lib', 'changed.lib'), 'changed-interior')
            detected = clean(result, allow_readline=True) and not all(
                r['passed'] for r in reported(result.stdout, interior, estimates))
            controls.append(dict(corner=corner, control=INTERIOR_VALUE_CONTROL, detected=detected, **target))
        (folder/'broken.lib').write_text('library (broken) { cell ( syntax error }\n')
        result = execute(folder, 'read_liberty broken.lib', 'syntax')
        detected = not clean(result, allow_readline=True) and 'syntax error' in result.stdout+result.stderr
        controls.append(dict(corner=corner, control=SYNTAX_CONTROL, detected=detected))
    report = dict(version=version, seed=20023, inventory=inventories, rows=rows,
                  path_rows=path_rows, interior_rows=interior_rows, controls=controls)
    if scan_views:
        report['scan_rows'] = scan_rows
    return report
