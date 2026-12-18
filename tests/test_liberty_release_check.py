# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent final-grid check controls without native tools."""
from collections import Counter
from contextlib import contextmanager, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks import common
from checks.common import CheckFailure
from checks.io import v16_release_bridge as bridge
from checks.liberty import check, history, oracle, sta, validation
from generators.digital.liberty import config, record, writer
from generators.digital.liberty.characterize import release
from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.parse import parse
from generators.digital.stdcells.generate import build, cdl
from generators.io import active, liberty_v16 as io_lib
from generators.symbols.generate import all_contracts
from generators.symbols.io import pad
from tests.test_liberty import fixture

@contextmanager
def temporary_path():
    with TemporaryDirectory() as directory:
        yield Path(directory)

class IOReleaseBridgeTests(unittest.TestCase):
    def test_cdl_compares_output_pad_sizing_to_the_reference(self):
        name = 'IO_OUT_IO'
        master, circuits = active.master(name), all_contracts()
        text = active.circuit_cdl(master, circuits)
        reference = bridge._reference(master, name, io_lib.ROLES[name], {}, circuits)['cdl']
        original = bridge._cdl(text, name)
        self.assertEqual(original['instances'], reference)

        mos = next(line for line in text.splitlines() if line.startswith('M'))
        equivalent = mos.replace('w=0.000001', 'W=1u').replace('nf=1', 'NF=1.0')
        self.assertNotEqual(mos, equivalent)
        observed = bridge._cdl(text.replace(mos, equivalent), name)
        self.assertEqual(observed, original)
        expected, staged = bridge._cdl_connectivity(name, reference, observed['instances'])
        self.assertEqual(bridge.contract._cdl_instances(staged, 'staged CDL'),
                         bridge.contract._cdl_instances(expected, 'reference CDL'))

        for key in ('w', 'l', 'nf', 'm'):
            with self.subTest(key=key):
                mutated = re.sub(rf'\b{key}=\S+', f'{key}=2', mos)
                observed = bridge._cdl(text.replace(mos, mutated), name)
                self.assertNotEqual(observed, original)
                with self.assertRaisesRegex(ValueError, 'CDL device parameters differ'):
                    bridge._cdl_connectivity(name, reference, observed['instances'])

    def test_cdl_handles_params_separator_and_rejects_bad_instances(self):
        def parse_cdl(body):
            return bridge._cdl(f'.subckt C A Y\n{body}\n.ends C\n', 'C')['instances']

        call = parse_cdl('X1 A Y inv_core params: m=2')['X1']
        self.assertEqual(call, dict(model='inv_core', nets=['A', 'Y'], params={'m': 2}))
        self.assertEqual(parse_cdl('x1 A Y inv_core M=2.0'), {'X1': call})
        quoted = parse_cdl("M1 A Y 0 0 NM label=\"a,b=c\" note='d,e=f'")['M1']['params']
        self.assertEqual(quoted, {'label': '"a,b=c"', 'note': "'d,e=f'"})
        for body in ('X0 bare_tie', 'X1 A Y inv_core\nx1 A Y inv_core',
                     'X1 A Y inv_core m=2 M=3', 'X1 A Y inv_core m=2 params:',
                     'M1 A Y 0 0 NM l=0.25u w=1u,w=2u', 'M1 A Y 0 0 NM l=0.25u w=1u,W=2u',
                     'Rload A Y resistor m=2 ,M=3'):
            with self.subTest(body=body), self.assertRaises(ValueError):
                parse_cdl(body)

    def test_xschem_reads_top_level_format_and_pin_records(self):
        filler = 'K {type=subcircuit format="@name @pinlist IO_FILL_1_IO" template="name=x1"}\n'
        filler += 'B 5 0 0 1 1 {name=VSSIO\ndir=inout}\nB 5 2 0 3 1 {name=VDDIO dir=inout}\n'
        self.assertEqual(bridge._xschem(filler, 'IO_FILL_1_IO'), ['VSSIO', 'VDDIO'])
        self.assertEqual(bridge._xschem(pad('IO_ANA_IO'), 'IO_ANA_IO'),
                         list(active.SPECS['IO_ANA_IO'].pin_order))
        spoof = 'T {comment:\nformat="@name @pinlist IO_ANA_IO"\nB 5 0 0 1 1 {name=FAKE dir=in}\n}\n'
        passive = pad('IO_ANA_IO')
        self.assertEqual(bridge._xschem(spoof + passive, 'IO_ANA_IO'),
                         list(active.SPECS['IO_ANA_IO'].pin_order))
        broken = passive.replace('format="@name @pinlist IO_ANA_IO"', 'format="@name @pinlist OTHER"')
        with self.assertRaisesRegex(ValueError, 'netlisting format'):
            bridge._xschem(broken + spoof, 'IO_ANA_IO')
        with self.assertRaisesRegex(ValueError, 'unbalanced Xschem record braces'):
            bridge._xschem(filler.replace('name=x1"}', 'name=x1"'), 'IO_FILL_1_IO')

    def test_io_liberty_rejects_pin_level_threshold_and_signal_overrides(self):
        cfg, grid = io_lib.Conditions(), io_lib.SMOKE_GRID
        provenance = dict(frozen_sha=cfg.frozen_sha, thkox_sha256='b'*64, rc_corner=cfg.rc_corner,
                          core_corner=cfg.core_corner, ngspice_version='44.2', tool_lock_sha256='c'*64,
                          decks={cell: {'layout_sha256': 'd'*64} for cell in io_lib.ROLES})
        metrics = dict.fromkeys((*io_lib.METRICS, *io_lib.AUX_METRICS), 1.0)
        metrics['peak_thin_voltage_v'] = 0.0
        text = io_lib.emit(cfg, grid, provenance, [(*point, metrics) for point in io_lib.points(grid)],
                           kit_version=(1, 6))
        record = dict(provenance=provenance, rails_v=cfg.rails(), temperature_c=cfg.temp,
                      grid=[list(axis) for axis in grid], arcs=[list(arc) for arc in io_lib.ARCS],
                      peak_thin_voltage_v=metrics['peak_thin_voltage_v'])

        def normalize(payload):
            return bridge.normalize_liberty(payload, record | dict(liberty_sha256=sha256(payload.encode()).hexdigest()))

        pin = normalize(text)[cfg.core_corner]['cells']['IO_UP']['pins']['A']
        self.assertEqual(pin['thresholds']['input_rise'], [50., cfg.v_core / 2])
        first_pin = '    pin (A) {\n'
        self.assertIn(first_pin, text.split('  cell (IO_UP) {', 1)[1].split('  cell (', 1)[0])
        for override in ('input_threshold_pct_rise : 80;', 'input_threshold_rise_pct : 80;',
                         'input_signal_level : VDDIO;', 'output_voltage : VDDIO;'):
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, r'Liberty IO_UP\.A: unexpected'):
                normalize(text.replace(first_pin, first_pin + f'      {override}\n', 1))

    def test_io_liberty_rejects_wrong_group_and_complex_attribute_terminators(self):
        for text in ('library (L) { capacitive_load_unit (1, ff) { } }',
                     'library (L) { voltage_map (VDD, 1) { } }',
                     'library (L) { cell (C) { pin (A); } }',
                     'library (L) { cell (C) { pin (Y) { timing (); } } }',
                     'library (L) { lu_table_template (T) { index_1 ("1, 2") {} } }'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'invalid group or complex attribute'):
                bridge._parse_library(text)


class PairedOpenSTA(unittest.TestCase):
    def test_subset_without_named_opensta_probes_checks_both_edges(self):
        values = writer.read_values(writer.emit(fixture(names=('INV_X8',))))
        point, = sta.selections(values)
        rise, fall = point
        self.assertEqual(rise[:5], ('INV_X8', 'A', 'Y', 'combinational', 'cell_rise'))
        self.assertEqual(fall, (*rise[:4], 'cell_fall', *rise[5:]))
        self.assertIn(rise, values)
        self.assertIn(fall, values)
        self.assertRaisesRegex(ValueError, 'No eligible OpenSTA sample arcs', sta.selections, {})

    def test_conditional_paths_use_distinct_analysis_views_and_control_the_pair(self):
        names = ('MUX2_X1', 'TIEHI', 'TIELO')
        late = writer.emit(fixture(names=names), library_suffix='__max')
        data = fixture(names=names)
        for row in data['values']:
            if row['kind'] in ('cell_rise', 'cell_fall'):
                row['value'] *= .7
        early = writer.emit(data, library_suffix='__min')
        specs = config.contracts(names)
        name, source, senses = sta.sense_control_pin(sta.conditional_pins(specs))

        def render(folder, script, reads):
            """Model the lifetime of constants within one OpenSTA process."""
            texts = {mode: (folder/path).read_text() for mode, path in reads.items()}
            values = {mode: writer.read_values(text) for mode, text in texts.items()}
            arcs = {}
            for mode, text in texts.items():
                cell, = [c for c in parse(text).children('cell') if c.args == (name,)]
                output, = [p for p in cell.children('pin') if p.args == ('Y',)]
                arcs[mode] = [arc.attrs for arc in output.children('timing') if arc.attrs['related_pin'] == source]
            net, = re.findall(r'^read_verilog (\S+)$', script, re.M)
            ties = re.findall(r'^TIE(HI|LO) tie_\w+\(\.Y\((\w+)\)\);$', (folder/net).read_text(), re.M)
            constants = {pin: '1' if tie == 'HI' else '0' for tie, pin in ties}
            markers = {'rise': '^', 'fall': 'v', 'any': '^'}
            lines = []
            for line in script.splitlines():
                if match := re.fullmatch(r'set_case_analysis ([01]) \[get_ports (\w+)\]', line):
                    bit, port = match.groups()
                    constants[port] = bit
                if match := re.fullmatch(r'unset_case_analysis \[get_ports \{(.*)\}\]', line):
                    for port in match[1].split():
                        del constants[port]
                if not (match := re.fullmatch(r'puts "([^"]+)"', line)):
                    continue
                lines.append(match[1])
                if not match[1].startswith('PATH '):
                    continue
                _, mode, edge, input_edge = match[1].split()
                eligible = [a for a in arcs[mode] if all(('!' if bit == '0' else '')+port in a['when'].split(' & ')
                        for port, bit in constants.items())
                    and (input_edge == 'any' or a['timing_sense'] == 'non_unate'
                        or (input_edge == edge) == (a['timing_sense'] == 'positive_unate'))]
                if not eligible:
                    lines.append('No paths found.')
                    continue
                delay = (min if mode == 'min' else max)(values[mode][name, source, 'Y',
                        'combinational', 'cell_'+edge, 40, 4, a['when']] for a in eligible)
                lines.extend((f'Startpoint: {source} (input port)', 'Endpoint: Y (output port)',
                              f'Path Type: {mode}', f'0 0 {markers[input_edge]} {source} (in)',
                              f'{delay:.9f} {delay:.9f} {markers[edge]} dut/Y ({name})'))
            return '\n'.join(lines)+'\n'

        for arcs in (senses, list(reversed(senses))):
            with self.subTest(order=[a['when'] for a in arcs]), temporary_path() as folder:
                (folder/'library.lib').write_text(late)
                roles = Counter()
                groups = []
                labels = [f'path-{name}-{source}-{index}' for index in range(6)]

                def execute(folder, script, label, *, timeout=30):
                    loads = re.findall(r'^read_liberty -(min|max) (\S+)$', script, re.M)
                    self.assertEqual(len(loads), 2)
                    reads = dict(loads)
                    self.assertEqual(script.count('link_design probe\n'), 1)
                    self.assertEqual(script.count('create_clock -name virtual'), 1)
                    stdout = render(folder, script, reads)
                    if label.startswith('sta_'):
                        self.assertEqual(reads, {'min': label+'-early.lib', 'max': label+'-library.lib'})
                    else:
                        self.assertEqual(reads, {'min': 'early.lib', 'max': 'library.lib'})
                        setup = script.split('puts "BEGIN_PROBE ', 1)[0]
                        sections = re.findall(r'^puts "BEGIN_PROBE ([^"]+)"\n(.*?)^puts "END_PROBE \1"$',
                                              script, re.M | re.S)
                        groups.append([probe for probe, _ in sections])
                        self.assertGreaterEqual(timeout, 30*len(sections))
                        resets = re.findall(r'^unset_case_analysis \[get_ports \{(.*)\}\]$', script, re.M)
                        self.assertEqual([set(ports.split()) for ports in resets],
                            [set(arc['side']) for index, arc in enumerate(arcs) if labels[index] in groups[-1]])
                        separate = ''.join(f'BEGIN_PROBE {probe}\n'+render(folder, setup+body, reads)
                                           +f'END_PROBE {probe}\n' for probe, body in sections)
                        self.assertEqual(stdout, separate)
                    roles.update(reads.values())
                    return SimpleNamespace(returncode=0, stdout=stdout, stderr='')

                with patch.object(sta, 'conditional_pins', return_value=[(name, source, arcs)]):
                    rows, controls = sta.conditional_paths(folder, late, specs, writer.read_values(late),
                                                            execute, config.SHIPPED_GRID, False, early_text=early)
                self.assertEqual((folder/'early.lib').read_text(), early)
                self.assertEqual(groups, [[labels[0], labels[1], labels[4], labels[5]], [labels[2]], [labels[3]]])
                expected = [(mode, [a['when'] for a in active], *query) for mode,
                    active in [('case', [arcs[0]]), ('case', [arcs[1]]), ('tie', [arcs[0]]), ('tie', [arcs[1]]),
                        ('free', arcs), ('free_edges', arcs)] for query in sta.path_queries(mode != 'free')]
                self.assertEqual([(r['stimulus'], r['conditions'], r['mode'], r['edge'], r['input_edge'])
                                  for r in rows], expected)
                self.assertTrue(all(r['passed'] for r in rows))
                self.assertEqual([r['control'] for r in controls], ['sta_flipped_sense', 'sta_non_unate_sense'])
                for row in controls:
                    self.assertTrue(row['detected'])
                    for library in ('early', 'library'):
                        self.assertEqual(roles[f'{row["control"]}-{library}.lib'], 1)

    def test_grouped_reports_require_exact_probe_and_query_labels(self):
        labels = ['one', 'two']
        queries = ''.join(f'PATH {mode} {edge} {input_edge}\nNo paths found.\n'
                          for mode, edge, input_edge in sta.path_queries(False))
        first, second = (f'BEGIN_PROBE {label}\n{queries}END_PROBE {label}\n' for label in labels)
        self.assertEqual(sta.probe_reports(first+second, labels), [queries, queries])
        for output in (first, first+first+second, second+first,
                       first+second.replace('END_PROBE two', 'END_PROBE unexpected')):
            with self.assertRaisesRegex(AssertionError, 'OpenSTA conditional probe labels'):
                sta.probe_reports(output, labels)
        for output in (queries+first+second, first+queries+second, first+second+queries):
            self.assertRaisesRegex(AssertionError, 'outside conditional probes', sta.probe_reports, output, labels)
        name, source, arcs = sta.sense_control_pin(sta.conditional_pins(config.contracts(('XOR2_X1',))))
        def reports(body):
            return sta.path_reports(body, name, source, arcs, {}, (40, 4), directional=False)
        self.assertTrue(all(r['expected_path'] and not r['passed'] for r in reports(queries)))
        for body in ('', queries+queries, queries+'PATH extra\n'):
            self.assertRaisesRegex(AssertionError, 'Missing OpenSTA conditional path reports', reports, body)
        wrong_edge = queries.replace('No paths found.\n', 'Startpoint: A (input port)\n'
                                     'Endpoint: Y (output port)\n0 0 ^ A (in)\n' '0.01 0.01 v dut/Y (XOR2_X1)\n', 1)
        with self.assertRaisesRegex(AssertionError, 'Unexpected OpenSTA conditional path edges or delay'):
            reports(wrong_edge)
        directional = ''.join(f'PATH {mode} {edge} {input_edge}\nNo paths found.\n'
                              for mode, edge, input_edge in sta.path_queries(True))
        wrong_direction = directional.replace('No paths found.\n', 'Startpoint: A (input port)\n'
            'Endpoint: Y (output port)\n0 0 v A (in)\n' '0.01 0.01 ^ dut/Y (XOR2_X1)\n', 1)
        with self.assertRaisesRegex(AssertionError, 'Unexpected OpenSTA conditional path edges or delay'):
            sta.path_reports(wrong_direction, name, source, arcs, {}, (40, 4), directional=True)

    def test_grouped_paths_reject_misplaced_and_mislabeled_reports(self):
        specs = config.contracts(('XOR2_X1',))
        name, source, arcs = sta.sense_control_pin(sta.conditional_pins(specs))
        arcs = sorted(arcs, key=lambda arc: not arc['positive'])
        values = {(name, source, 'Y', 'combinational', 'cell_'+edge, 40, 4, arc['when']): .01
                  for arc in arcs for edge in ('rise', 'fall')}

        def report(mode, edge, input_edge):
            start, end = ('v' if direction == 'fall' else '^' for direction in (input_edge, edge))
            return (f'Startpoint: {source} (input port)\nEndpoint: Y (output port)\nPath Type: {mode}\n'
                    f'0 0 {start} {source} (in)\n0.010000000 0.010000000 {end} dut/Y ({name})\n')
        no_path = 'No paths found.\n'
        probes = []
        for index, (active, directional) in enumerate(((arcs[:1], True), (arcs[1:], True),
                                                        (arcs, False), (arcs, True))):
            label = f'path-{name}-{source}-{index}'
            queries = []
            for mode, edge, input_edge in sta.path_queries(directional):
                found = not directional or any((input_edge == edge) == a['positive'] for a in active)
                queries.append(f'PATH {mode} {edge} {input_edge}\n'
                               + (report(mode, edge, input_edge) if found else no_path))
            probes.append(f'BEGIN_PROBE {label}\n'+''.join(queries)+f'END_PROBE {label}\n')
        # The free probe and first case use identical delays and rise directions.
        free_max, free_min = report('max', 'rise', 'any'), report('min', 'rise', 'any')
        original = ''.join(probes)
        replacements = (('wrong view', probes[0].replace(free_min, free_max, 1), 'conditional path type'),
            ('missing view', probes[0].replace('Path Type: min\n', '', 1), 'conditional path type'),
            ('duplicate view', probes[0].replace('Path Type: min\n', 'Path Type: min\n'*2, 1),
                'conditional path type'), ('before first query', probes[0].replace('PATH min rise rise\n',
                    free_min+'PATH min rise rise\n', 1), 'before the first conditional path report'),
            ('no-path response before report', probes[0].replace(free_min, no_path+free_min, 1),
                'OpenSTA no-path response must stand alone'), ('no-path response after report',
                probes[0].replace(free_min, free_min+no_path, 1), 'OpenSTA no-path response must stand alone'))
        with (TemporaryDirectory() as directory, patch.object(sta, 'conditional_pins',
                return_value=[(name, source, arcs)]), patch.object(sta, 'sense_control_pin', return_value=None)):
            def evaluate(stdout):
                result = subprocess.CompletedProcess([], 0, stdout, '')
                return sta.conditional_paths(Path(directory), '', specs, values, lambda *args, **kwargs: result,
                                             config.SHIPPED_GRID, False)
            rows, _ = evaluate(original)
            self.assertEqual(len(rows), 28)
            self.assertTrue(all(row['passed'] for row in rows))
            for problem, first_probe, diagnostic in replacements:
                with self.subTest(problem=problem), self.assertRaisesRegex(AssertionError, diagnostic):
                    evaluate(first_probe+''.join(probes[1:]))
            for content in (free_min, no_path):
                with self.subTest(content=content), self.assertRaisesRegex(AssertionError, 'outside conditional probes'):
                    evaluate(original+content)

    def test_grouped_process_failures_name_all_probes_in_the_check_result(self):
        names = ('XOR2_X1',)
        text = writer.emit(fixture(names=names))
        labels = [f'path-XOR2_X1-A-{index}' for index in range(4)]
        for status, code, diagnostic in (('fail', 1, 'exit status -11'), ('could not run', 2, 'timed out')):
            with self.subTest(status=status), TemporaryDirectory() as directory:
                out = Path(directory)/'result.json'

                def run(command, *, cwd, timeout, **kwargs):
                    if command[-1] == 'inventory.tcl':
                        return subprocess.CompletedProcess(command, 0, '', '')
                    self.assertEqual(command[-1], labels[0]+'.tcl')
                    script = (cwd/command[-1]).read_text()
                    self.assertEqual(re.findall(r'^puts "BEGIN_PROBE (\S+)"$', script, re.M), labels)
                    if status == 'could not run':
                        raise subprocess.TimeoutExpired(command, timeout)
                    return subprocess.CompletedProcess(command, -11, '', '')
                with (patch.object(common, 'BUILD', Path(directory)/'checks'),
                    patch('sys.argv', ['check', '--out', str(out)]), redirect_stdout(StringIO()),
                    patch.object(sta, 'program', return_value=Path('sta')),
                    patch.object(sta, 'inventory', return_value=5), patch.object(sta.subprocess, 'check_output',
                        return_value='3.1.0\n'), patch.object(sta.subprocess, 'run', side_effect=run)):
                    self.assertEqual(common.main('liberty', lambda folder: sta.evaluate(folder, {'tt': text},
                                                                                       names=names)), code)
                row = json.loads(out.read_text())
                self.assertEqual(row['status'], status)
                for detail in (diagnostic, *labels):
                    with self.subTest(detail=detail):
                        self.assertIn(detail, row['error'])

    def test_grouped_paths_reject_warning_and_syntax_error(self):
        specs = config.contracts(('XOR2_X1',))
        for diagnostic in ('Warning: unexpected input\n', 'Error: syntax error\n'):
            with self.subTest(diagnostic=diagnostic), TemporaryDirectory() as directory:
                result = SimpleNamespace(returncode=0, stdout='', stderr=diagnostic)
                with self.assertRaisesRegex(AssertionError, 'OpenSTA warning or error in conditional path'):
                    sta.conditional_paths(Path(directory), '', specs, {}, lambda *args, **kwargs: result,
                                          config.SHIPPED_GRID, False)

class ReleaseStructure(unittest.TestCase):
    def test_structure_controls_require_their_own_error(self):
        names = ('DLH_X1', 'DFFR_X2', 'SDFF_X1')
        data = fixture(names=names)
        text = writer.emit(data, library_suffix='__min')
        required = {'sequential_arc', 'double_drive_removal', 'scan_next_state',
                    'scan_clock_mode', 'scan_constraint_D', 'scan_constraint_SI', 'scan_constraint_SE'}

        def structure(parsed):
            try:
                return validation.sequential_timing_groups(parsed)
            except ValueError:
                raise ValueError('Changed Liberty bytes') from None
        with (temporary_path() as out, patch.object(sta, 'program'),
            patch.object(sta, 'evaluate', return_value=dict(rows=[], path_rows=[], controls=[dict(corner='tt',
                    control=control, detected=True) for control in (sta.VALUE_CONTROL, sta.SYNTAX_CONTROL)])),
            patch.object(check.subprocess, 'check_output', return_value=b'ngspice-44.2'),
            patch.object(check, 'sequential_timing_groups', side_effect=structure)):
            values = writer.read_values(text)
            with self.assertRaises(CheckFailure) as rejected:
                check.validate_tables(
                    out, {'tt': text}, {'tt': data}, full=False, hashes={'tt': check.record.digest(text.encode())},
                    view='min', library_suffix='__min', final=True, measure_sample=lambda *args: values[args[3]])
            rows = json.loads((out/'controls.json').read_text())['rows']
        self.assertEqual({r['control'] for r in rows if not r['detected']}, required)
        for control in required:
            self.assertIn(f'tt {control} Changed Liberty bytes', str(rejected.exception))

    def test_scan_and_double_drive_groups_and_terminal_order(self):
        grid = GRIDS['final']
        data = fixture(names=('AOI21_X1', 'SDFF_X1', 'DFFR_X2'), slews=grid.slews_ps, loads=grid.loads_ff)
        for suffix in ('', '__min', '__max'):
            text = writer.emit(data, library_suffix=suffix)
            parsed = parse(text)
            scan = next(c for c in parsed.children('cell') if c.args == ('SDFF_X1',))
            self.assertEqual(validation.sequential_timing_groups(parsed), 16)
            self.assertGreater(validation.sensitizing_states(parsed), 0)
            netlist = cdl(build('SDFF_X1'))
            validation.terminal_order(scan, netlist)
            with self.assertRaisesRegex(ValueError, 'terminal order mismatch: SDFF_X1'):
                validation.terminal_order(scan, netlist.replace('SDFF_X1 D SI', 'SDFF_X1 SI D', 1))
            faults = validation.mutations(text)
            with self.assertRaisesRegex(ValueError, 'sensitizing states or senses: AOI21_X1'):
                validation.sensitizing_states(parse(faults['conditional_arc']))
            with self.assertRaisesRegex(ValueError, 'sequential state description: SDFF_X1'):
                validation.sequential_timing_groups(parse(faults['scan_next_state']))
            for control, cell in (('scan_clock_mode', 'SDFF_X1'), ('scan_constraint_D', 'SDFF_X1'),
                                  ('scan_constraint_SI', 'SDFF_X1'), ('scan_constraint_SE', 'SDFF_X1'),
                                  ('double_drive_removal', 'DFFR_X2')):
                with self.subTest(suffix=suffix, control=control):
                    with self.assertRaisesRegex(ValueError, 'sequential timing groups: '+cell):
                        validation.sequential_timing_groups(parse(faults[control]))
            for pin in scan.children('pin'):
                for index, arc in enumerate(pin.children('timing')):
                    with self.subTest(suffix=suffix, pin=pin.args, arc=arc.attrs):
                        bad = deepcopy(parsed)
                        scan_copy = next(c for c in bad.children('cell') if c.args == scan.args)
                        target = next(p for p in scan_copy.children('pin') if p.args == pin.args)
                        target.groups.remove(target.children('timing')[index])
                        with self.assertRaisesRegex(ValueError, 'sequential timing groups: SDFF_X1'):
                            validation.sequential_timing_groups(bad)

class HistoryBounds(unittest.TestCase):
    def test_release_comparison_bounds_history_offsets(self):
        for category in ('delay', 'transition'):
            for view, expected, passed in (('min', .09, True), ('max', .11, True), ('min', .05, True),
                ('max', .20, True), ('min', .049, False), ('max', .201, False), ('min', .01, False),
                ('max', 1., False), ('min', .11, False), ('max', .09, False)):
                with self.subTest(category=category, view=view, expected=expected):
                    self.assertEqual(check.compare_release_value(category, expected, .10, view)['passed'], passed)
        for view in ('min', 'max'):
            self.assertTrue(check.compare_release_value('delay', -.001, -.00101, view)['passed'])
            self.assertTrue(check.compare_release_value('delay', .0005, .000505, view)['passed'])
            self.assertFalse(check.compare_release_value('delay', -.001, -.01, view)['passed'])
            for collapsed in (0., -.1):
                self.assertFalse(check.compare_release_value('transition', collapsed, .1, view)['passed'])
                self.assertFalse(check.compare_release_value('transition', .1, collapsed, view)['passed'])

    def test_shipped_release_rejects_resealed_timing_collapse(self):
        shipped = config.ROOT/'liberty'
        receipt = release.published_final(shipped)
        self.assertEqual(release.verify_final(shipped, receipt), receipt)
        with patch.object(release, 'COMPATIBLE_RELEASE_SOURCE_SHA256', '0'*64):
            with self.assertRaisesRegex(ValueError, '^Final release inputs or selection changed$'):
                release.verify_final(shipped, receipt)
        with temporary_path() as folder:
            for name in receipt['files']:
                shutil.copyfile(shipped/name, folder/name)
            path = folder/release.filename('ff', 'min')
            original = path.read_text()
            # The sealed tokens identify DFF_X1 CLK-to-Q delay, its rise transition and a signed delay.
            for value, replacement in ((.01623645, .001623645), (.01623645, 0.0), (.01623645, -.001),
                                       (.006012713, 0.0), (-.005610554, -.02)):
                with self.subTest(value=value, replacement=replacement):
                    token = f'"{value},'
                    self.assertEqual(original.count(token), 1)
                    changed = original.replace(token, f'"{replacement:{writer.PRECISION}},', 1).encode()
                    path.write_bytes(changed)
                    receipt['files'][path.name]['sha256'] = record.digest(changed)
                    (folder/'record.json').write_text(json.dumps(receipt))
                    context = r' \(min\)' if value == .006012713 else ':'
                    with self.assertRaisesRegex(ValueError, 'Invalid final minimum and maximum values at ff'+context):
                        release.verify_final(folder, release.published_final(folder))

    def test_capture_validates_the_requested_stop_and_preserves_dc_deck(self):
        with TemporaryDirectory() as directory:
            bench = oracle.Oracle(directory, 'unused', 1., 27, 'unused', 'tt')
            def run(*args, **kwargs):
                (Path(directory)/'probe.dat').write_text(f'0 0 0 0 0\n{endpoint:.17g} 1 1 0 0\n')
                return SimpleNamespace(returncode=0)
            stop = 6e-9
            with patch.object(oracle.subprocess, 'run', side_effect=run):
                endpoint = math.nextafter(stop, -math.inf)
                args = ('INV_X1', ('A',), 'Y', {'A': '0'}, 4, 'A', 'probe')
                bench.capture(*args, stop=stop)
                endpoint = 5.5e-9
                self.assertRaises(ValueError, lambda: bench.capture(*args, stop=stop))
                endpoint = 5e-9
                bench.capture(*args)
                self.assertIn('tran 0.05p 5n 0 0.05p\n', (Path(directory)/'probe.cir').read_text())

    def test_reachability_and_seeded_grid_points_use_independent_cdl(self):
        names = ('XOR2_X1', 'XNOR2_X1', 'MUX2_X1', 'NAND4_X1', 'AOI221_X1')
        nets = {name: cdl(build(name)) for name in names}
        pins, starts, floating = history.reachable_starts(nets['XOR2_X1'])
        self.assertEqual(pins, ('A', 'B'))
        self.assertIn((0, 0), floating)
        self.assertEqual(starts[(0, 0)], [((0, 1), (0, 0)), ((1, 0), (0, 0)),
                                           ((0, 0), (0, 1), (0, 0)), ((1, 0), (0, 1), (0, 0))])
        grid = GRIDS['final']
        text = writer.emit(fixture(names=names, slews=grid.slews_ps, loads=grid.loads_ff))
        values = writer.read_values(text)
        selected = history.sample_plan(parse(text), values, nets, 'ss')
        self.assertEqual(Counter(key[0] for key, *_ in selected),
                         {'XOR2_X1': 4, 'XNOR2_X1': 4, 'MUX2_X1': 6, 'NAND4_X1': 1, 'AOI221_X1': 1})
        self.assertEqual(len({(*key[:5], key[-1]) for key, *_ in selected}), len(selected))
        for key, _, before, witnesses in selected:
            self.assertIn(key, values)
            self.assertTrue(witnesses)
            self.assertTrue(all(witness[-1] == before and len(witness) > 1 for witness in witnesses))
        self.assertEqual(history.sample_plan(parse(text), values, nets, 'ss'), selected)
        self.assertNotEqual(history.sample_plan(parse(text), values, nets, 'ff'), selected)
        broken = nets['XOR2_X1'].replace('Y B NX', 'Y VDD VSS', 1)
        self.assertRaises(ValueError, history.reachable_starts, broken)

    def test_history_ramp_and_launch_retry(self):
        oracle = history.HistoryOracle('.', 'unused', 1., 27, 'unused', 'tt')
        key = ('NAND2_X1', 'A', 'Y', 'combinational', 'cell_fall', 12, 4, 'B')
        pins, before, witness = ('A', 'B'), (0, 1), ((0, 0), (0, 1))
        observations = []

        def capture(name, inputs, output, signals, load, observed, label, *, stop, step_ps):
            self.assertEqual((name, tuple(inputs), output, load, observed), ('NAND2_X1', pins, 'Y', 4, 'A'))
            self.assertEqual(step_ps, .1)
            launch = stop-(1500+20)*1e-12
            prior = label != 'dc'
            self.assertEqual(signals['B'], oracle.pwl([(0, 0), (500, 0), (500+10/.6, 1)]) if prior else '1.0')
            self.assertEqual(signals['A'], oracle.pwl([(0, 0), (round(launch*1e12), 0), (round(launch*1e12)+20, 1)]))
            observations.append(label)
            voltage = .001 if label.endswith('-500') else .00025 if prior else 0.
            return [(t, a, y, 0., 0.) for t,
                    a, y in[(0., 0., 1.), (launch-110e-12, 0., 1.), (launch-50e-12, 0., 1.), (launch, 0., 1.-voltage),
                            (launch+20e-12, 1., 1.), (launch+40e-12, 1., 0.), (stop, 1., 0.)]]
        with patch.object(oracle, 'capture', side_effect=capture):
            readings = oracle.readings(key, pins, before, (witness,))
        self.assertEqual(observations, ['dc', 'start-1-500', 'start-1-750'])
        self.assertEqual([r['dwell_ps'] for r in readings], [1000, 750])
        self.assertEqual([r['start'] for r in readings], [(before,), witness])
        self.assertAlmostEqual(readings[1]['delay_ns'], .020)
        self.assertAlmostEqual(readings[1]['transition_ns'], .012)

    def test_extrema_can_come_from_different_starts(self):
        key = ('MUX2_X1', 'S', 'Y', 'combinational', 'cell_rise', 20, 4, '!A & B')
        transition = (*key[:4], 'rise_transition', *key[5:])
        runs = [dict(delay_ns=delay, transition_ns=slew, start=((index,),), dwell_ps=500)
                for index, (delay, slew) in enumerate(((.12, .1), (.1, .16), (.14, .12)))]
        early, late = {key: .1, transition: .1}, {key: .14, transition: .16}
        results = history.compare_extremes(runs, early, late, key)
        self.assertTrue(all(r['passed'] for r in results))
        self.assertEqual([r['start'] for r in results], [((1,),), ((2,),), ((0,),), ((1,),)])
        early[key] -= .00001
        late[transition] += .00001
        self.assertTrue(check.compare_release_value('delay', early[key], runs[0]['delay_ns'], 'min')['passed'])
        self.assertTrue(check.compare_release_value('transition', late[transition], runs[0]['transition_ns'], 'max')['passed'])
        results = history.compare_extremes(runs, early, late, key)
        self.assertEqual([r['passed'] for r in results], [False, True, True, False])

    def test_omitted_table_start_fails_the_registered_verdict(self):
        grid = GRIDS['final']
        data = fixture(names=('NAND4_X1',), slews=grid.slews_ps, loads=grid.loads_ff)
        key = next(k for k in writer.read_values(writer.emit(data)) if k[4] == 'cell_rise')
        transition = (*key[:4], 'rise_transition', *key[5:])
        values = writer.read_values(writer.emit(data))
        before, start = (0, 1, 1, 1), ((1, 1, 1, 1), (0, 1, 1, 1))
        readings = [dict(delay_ns=values[key], transition_ns=values[transition], start=(before,), dwell_ps=1000),
                    dict(delay_ns=values[key]-.00001, transition_ns=values[transition], start=start, dwell_ps=500)]
        with (temporary_path() as out, patch.object(check, 'validate_tables', return_value=dict(
                counts={}, tool_versions={}, limits=[])), patch.object(check, 'check_liberty_truth'),
              patch.object(history, 'sample_plan', return_value=[(key, ('A', 'B', 'C', 'D'), before, (start,))]),
              patch.object(check, 'measure_history_point', return_value=readings)):
            paths = {view: {'tt': out/f'{view}.lib'} for view in ('min', 'max')}
            for view in paths:
                paths[view]['tt'].write_text(writer.emit(data, library_suffix=f'__{view}'))
            with self.assertRaisesRegex(CheckFailure, r'tt min history NAND4_X1\.\w+, .*cell_rise, .*table .* replay '):
                check.validate_final_views(out/'check', paths, ('NAND4_X1',))

    def test_dwell_exception_on_either_side_of_launch_limit(self):
        bench = history.HistoryOracle('.', 'unused', 1., 27, 'unused', 'tt')
        key = ('XOR2_X1', 'A', 'Y', 'combinational', 'cell_rise', 10, 4, '!B')
        transition = (*key[:4], 'rise_transition', *key[5:])
        before, start = (0, 0), ((0, 1), (0, 0))
        early = {key: .100, transition: .120}
        late = {key: .140, transition: .150}
        for error, dwells in ((.0004995, [1000, 500, 750]), (.0005005, [1000, 750, 500]),
                              (.0004985, [1000, 500]), (.0005015, [1000, 750])):
            def observe(_key, _pins, vectors, dwell, label, dc=None):
                offset = error if dwell == 500 else 0.
                delay, slew = {1000: (.140, .150), 500: (.100, .130), 750: (.110, .120)}[dwell]
                reading = dict(delay_ns=delay, transition_ns=slew, start=vectors, dwell_ps=dwell)
                return (None if offset > .000501 else reading), offset
            with self.subTest(error=error), patch.object(bench, 'observe', side_effect=observe):
                readings = bench.readings(key, ('A', 'B'), before, (start,))
                self.assertEqual([r['dwell_ps'] for r in readings], dwells)
                rows = history.compare_extremes(readings, early, late, key)
                self.assertEqual([r['passed'] for r in rows], [500 in dwells, True, 750 in dwells, True])
                faster = dict(delay_ns=.095, transition_ns=.120, start=((1, 0), before), dwell_ps=500)
                self.assertFalse(history.compare_extremes([*readings, faster], early, late, key)[0]['passed'])
