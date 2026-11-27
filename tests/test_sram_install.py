# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""SRAM timing view coverage and fault controls on synthetic records."""
from dataclasses import replace
import errno
from hashlib import sha256
import json
from pathlib import Path
import re
from shutil import copytree
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from checks.sram.timing import check as timing_check
from checks.sram.timing.check import fixture, output_arc_faults
from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.config import CORNERS
from generators.digital.library import read
from generators.sram.contract import load_contract
from generators.sram.install import read_fixture_pairs, write_fixture_record
from generators.sram.timing import liberty
from generators.sram.timing.liberty import Arc, emit_pair, emit_release_pair, library_name, read_library


class SramLiberty(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = load_contract()
        cls.ports = {p['role']: p for p in cls.contract.data['ports_in_order']}
        cls.modes = {mode['name']: mode['when'] for mode in cls.contract.data['modes']}
        cls.clock = cls.contract.data['sample']['pin']
        cls.output = cls.ports['read_data']['name']
        cls.output_bit = cls.contract.port_bits[cls.output][0]
        cls.read_arc = Arc(cls.output_bit, cls.clock, 'rising_edge', cls.modes['read'])
        cls.early = fixture(cls.contract, 'tt', 'min')
        cls.late = fixture(cls.contract, 'tt', 'max')
        cls.text, cls.late_text = emit_pair(cls.early, cls.late, contract=cls.contract).values()

    def reject(self, text, message):
        self.assertNotEqual(text, self.text, 'Fault must change the fixture')
        with self.assertRaisesRegex(ValueError, message):
            read_library(text, 'tt', 'min', contract=self.contract)

    def fixture_group(self, header, indent):
        spaces = ' ' * indent
        pattern = rf'^{spaces}{re.escape(header)} \{{\n.*?^{spaces}\}}\n'
        match = re.search(pattern, self.text, flags=re.M | re.S)
        self.assertIsNotNone(match, f'Missing fixture group {header}')
        return match[0]

    def test_round_trip_all_corners_and_views(self):
        for corner, (_, _, name) in CORNERS.items():
            records = [fixture(self.contract, corner, view) for view in ('min', 'max')]
            pair = emit_pair(*records, contract=self.contract)
            library = self.contract.data['library'].split('/')[1]
            for view, record in zip(('min', 'max'), records, strict=True):
                with self.subTest(corner=corner, view=view):
                    filename = f'{library}__{name}__{view}.lib'
                    parsed = read_library(pair[filename], corner, view, contract=self.contract)
                    self.assertEqual(parsed, record)

    def test_output_limit_and_beyond_limit_table_columns(self):
        limit = self.ports['read_data']['max_capacitance_ff']
        self.assertEqual(limit, 4)
        self.assertEqual([load for load in GRIDS['final'].loads_ff if load > limit], [8, 16])
        self.assertIn('load columns beyond max_capacitance (fF): 8, 16', self.text)
        cap = 'max_capacitance : 0.004;'
        self.assertEqual(self.text.count(cap), 1 + len(self.contract.port_bits[self.output]))
        for header, indent in [(f'bus ({self.output})', 4),
                               *((f'pin ("{bit}")', 6) for bit in self.contract.port_bits[self.output])]:
            with self.subTest(group=header):
                group = self.fixture_group(header, indent)
                self.assertIn(cap, group)
                self.reject(self.text.replace(group, group.replace(cap, 'max_capacitance : 0.016;', 1)),
                            'max_capacitance: expected')
        record = read_library(self.text, 'tt', 'min', contract=self.contract)
        for kind, rows in self.early.tables[self.read_arc].items():
            self.assertEqual(tuple(row[-2:] for row in record.tables[self.read_arc][kind]),
                             tuple(row[-2:] for row in rows))

    def test_writer_refuses_changed_measurements_after_round_trip(self):
        for index, view in enumerate(('min', 'max')):
            with self.subTest(view=view):
                texts = [self.text, self.late_text]
                texts[index] = texts[index].replace('values ("0.61");', 'values ("0.62");', 1)
                parsed = read_library(texts[index], 'tt', view, contract=self.contract)
                self.assertEqual(parsed.clock_limits['minimum_period'], 0.62)
                with patch.object(liberty, '_emit', side_effect=texts):
                    with self.assertRaisesRegex(ValueError, rf'__{view}: measurements differ after Liberty round trip'):
                        emit_pair(self.early, self.late, contract=self.contract)

    def test_writer_refuses_mixed_corners(self):
        late = fixture(self.contract, 'ss', 'max')
        with self.assertRaisesRegex(ValueError, r'pair requires the same corner'):
            emit_pair(self.early, late, contract=self.contract)

    def test_individual_arc_predicates_and_table_edges(self):
        expected = {}
        for role, modes in {
            'word_address': (self.modes['read'], self.modes['write']),
            'write_data': (self.modes['write'],),
            'write_enable': (self.ports['select']['name'],),
            'select': ('',),
        }.items():
            for bit in self.contract.port_bits[self.ports[role]['name']]:
                for when in modes:
                    for edge_type in ('setup_rising', 'hold_rising'):
                        expected[Arc(bit, self.clock, edge_type, when)] = {
                            'rise_constraint', 'fall_constraint',
                        }
        for bit in self.contract.port_bits[self.output]:
            expected[Arc(bit, self.clock, 'rising_edge', self.modes['read'])] = {
                'cell_rise', 'cell_fall', 'rise_transition', 'fall_transition',
            }
        parsed = read_library(self.text, 'tt', 'min', contract=self.contract)
        self.assertEqual({arc: set(tables) for arc, tables in parsed.tables.items()}, expected)
        self.assertEqual(set(parsed.clock_limits), set(self.contract.data['timing']['clock_limits']))
        for tables in parsed.tables.values():
            for table in tables.values():
                self.assertEqual(tuple(map(len, table)), (7,) * 7)

    def test_writer_refuses_missing_and_extra_arcs(self):
        tables = dict(self.early.tables)
        read_tables = tables.pop(self.read_arc)
        with self.assertRaisesRegex(ValueError, r'Timing arcs: missing .*DOUT'):
            emit_pair(replace(self.early, tables=tables), self.late, contract=self.contract)
        tables[self.read_arc] = read_tables
        tables[replace(self.read_arc, when=self.modes['write'])] = read_tables
        with self.assertRaisesRegex(ValueError, r'Timing arcs: .*unexpected .*CS & WE'):
            emit_pair(replace(self.early, tables=tables), self.late, contract=self.contract)

    def test_parser_refuses_missing_read_and_write_output_arcs(self):
        bad = output_arc_faults(self.text, self.output_bit, self.modes['read'], self.modes['write'])
        self.reject(bad['missing-read'], r'Timing arcs: missing .*DOUT')
        self.reject(bad['write-output'], r'DOUT.*unexpected timing arc.*CS & WE')

    def test_opensta_controls_require_exact_path_changes(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        macro = (work / 'min.lib', work / 'max.lib')
        for path, text in zip(macro, (self.text, self.late_text), strict=True):
            path.write_text(text, encoding='ascii')
        probe = timing_check.probe_netlist(self.contract)
        expected = {}
        for label, mode, outcome in (('missing-read', 'read', 'missing'),
                                     ('write-output', 'write', 'unexpected')):
            paths = [f'{mode} output {self.output_bit} {bound}_{edge} rise'
                     for bound in ('min', 'max') for edge in ('rise', 'fall')]
            expected[label] = {name: f'{outcome} path: {name}' for name in paths}

        missing_read = expected['missing-read']
        write_output = expected['write-output']
        with patch.object(timing_check, '_run_sta', side_effect=[(missing_read, 0), (write_output, 0)]):
            controls = timing_check._check_controls(work, (), macro, self.contract, probe)
        self.assertEqual({label: set(paths) for label, paths in controls.items()},
                         {label: set(paths.values()) for label, paths in expected.items()})

        for reports, label in (([{}, write_output], 'missing-read'),
                               ([missing_read, write_output | missing_read], 'write-output')):
            with self.subTest(label=label):
                with patch.object(timing_check, '_run_sta', side_effect=[(paths, 0) for paths in reports]):
                    with self.assertRaisesRegex(AssertionError, rf'^{label}: expected only'):
                        timing_check._check_controls(work, (), macro, self.contract, probe)

    def test_parser_refuses_wrong_library_name(self):
        self.reject(self.text.replace('library (', 'library (wrong_', 1), r'Expected SRAM library')

    def test_parser_refuses_wrong_library_groups(self):
        template = self.fixture_group('lu_table_template (delay)', 2)
        extra = template.replace('(delay)', '(extra)', 1)
        for fault, replacement, group in (
            ('missing template', '', r'lu_table_template'),
            ('extra template', template + extra, r'lu_table_template.*extra'),
            ('extra cell', template + '  cell (EXTRA) {}\n', r'cell.*EXTRA'),
        ):
            with self.subTest(fault=fault):
                self.reject(self.text.replace(template, replacement, 1), rf'SRAM library: expected groups .*{group}')

    def test_parser_refuses_wrong_cell_groups(self):
        pin = self.fixture_group(f'pin ("{self.clock}")', 4)
        extra = '    pin ("EXTRA") { direction : input; }\n'
        for replacement, name in (('', self.clock), (pin + extra, 'EXTRA')):
            with self.subTest(pin=name):
                self.reject(self.text.replace(pin, replacement, 1), rf'SRAM cell: expected groups .*pin.*{name}')

    def test_parser_refuses_wrong_operating_conditions(self):
        conditions = self.fixture_group('operating_conditions (tt)', 2)
        changed, count = re.subn(r'voltage : [^;]+;', 'voltage : 0.5;', conditions)
        self.assertEqual(count, 1)
        self.reject(self.text.replace(conditions, changed, 1), r'Operating conditions voltage')

    def test_parser_refuses_wrong_pg_pin_attributes(self):
        for before, after, message in (
            ('pg_type : primary_power;', 'pg_type : primary_ground;', r'VDD pg_type'),
            ('voltage_name : "VDD";', 'voltage_name : "VSS";', r'VDD voltage_name'),
        ):
            with self.subTest(after=after):
                self.reject(self.text.replace(before, after, 1), message)

    def test_parser_refuses_wrong_arc_attributes(self):
        sense = 'timing_sense : non_unate;'
        for replacement, message in (
            ('timing_sense : positive_unate;', r'DOUT.*timing_sense: expected'),
            ('', r'DOUT.*attributes: missing .*timing_sense'),
            (sense + ' sdf_cond : "CS == 1";', r'DOUT.*attributes: .*unexpected .*sdf_cond'),
        ):
            with self.subTest(replacement=replacement):
                self.reject(self.text.replace(sense, replacement, 1), message)

    def test_parser_refuses_duplicate_timing_groups(self):
        for indent, message in ((8, r'duplicate timing arc'), (6, r'CLK: duplicate minimum_period check')):
            with self.subTest(message=message):
                group = self.fixture_group('timing ()', indent)
                self.reject(self.text.replace(group, group * 2, 1), message)

    def test_parser_refuses_nonpositive_transitions(self):
        pattern = r'(rise_transition \(delay\) \{\n\s+values \(\n\s+")[^,]+'
        for value in ('-0.01', '0'):
            with self.subTest(value=value):
                broken = re.sub(pattern, rf'\g<1>{value}', self.text, count=1)
                self.reject(broken, r'DOUT.*rise_transition\[0,0\].*positive time')

    def test_parser_refuses_reordered_bus_members_and_type(self):
        bits = self.contract.port_bits[self.output]
        pattern = r'^      pin \("(' + '|'.join(map(re.escape, bits)) + r')"\) \{\n.*?^      \}\n'
        left, right = re.finditer(pattern, self.text, flags=re.M | re.S)
        broken = self.text[:left.start()] + right[0] + left[0] + self.text[right.end():]
        self.reject(broken, rf'{self.output} bus member order')
        self.reject(self.text.replace('downto : true;', 'downto : false;', 1), r'bus type downto')

    def test_parser_refuses_wrong_edges_and_supply(self):
        for before, after, message in (
            ('timing_type : setup_rising;', 'timing_type : setup_falling;', r'unexpected timing arc.*setup_falling'),
            ('timing_type : rising_edge;', 'timing_type : falling_edge;', r'unexpected timing arc.*falling_edge'),
            ('related_ground_pin : "VSS";', 'related_ground_pin : "VDD";', r'related_ground_pin'),
            ('word_width : 2;', 'word_width : 1;', r'SRAM memory word_width'),
        ):
            with self.subTest(after=after):
                self.reject(self.text.replace(before, after, 1), message)

    def test_parser_refuses_wrong_units_and_table_axis(self):
        for before, after, message in (
            ('time_unit : "1ns";', 'time_unit : "1ps";', r'time_unit'),
            ('capacitive_load_unit (1, pf);', 'capacitive_load_unit (1, ff);', r'capacitive_load_unit'),
            ('variable_1 : input_net_transition;', 'variable_1 : total_output_net_capacitance;', r'variable_1'),
            ('0.002, 0.005,', '0.005, 0.002,', r'index_1: axis differs'),
        ):
            with self.subTest(after=after):
                self.reject(self.text.replace(before, after, 1), message)

    def test_parser_refuses_wrong_table_dimensions_and_nonfinite_value(self):
        first_row = re.search(r'values \(\n(\s*"[^"]+",\n)', self.text)[1]
        self.reject(self.text.replace(first_row, '', 1), r'expected 7 table rows')
        start, _, rest = first_row.partition(', ')
        shorter = start.split('"', 1)[0] + '"' + rest
        self.reject(self.text.replace(first_row, shorter, 1), r'expected 7 table columns')
        nonfinite = start.split('"', 1)[0] + '"1e999, ' + rest
        self.reject(self.text.replace(first_row, nonfinite, 1), r'Nonfinite')

    def test_writer_refuses_nonfinite_record_and_inverted_delay(self):
        arc = self.read_arc
        tables = {**self.early.tables, arc: dict(self.early.tables[arc])}
        row, *remaining = tables[arc]['cell_rise']
        for value in (float('nan'), float('inf'), float('-inf')):
            with self.subTest(value=value):
                tables[arc]['cell_rise'] = ((value, *row[1:]), *remaining)
                with self.assertRaisesRegex(ValueError, r'cell_rise\[0,0\].*finite'):
                    emit_pair(replace(self.early, tables=tables), self.late, contract=self.contract)
        with self.assertRaisesRegex(ValueError, r'min delay exceeds max delay'):
            emit_pair(self.late, self.early, contract=self.contract)

    def test_parser_refuses_bad_clock_limits(self):
        self.reject(self.text.replace('min_pulse_width_low : 0.29;', '', 1), r'CLK.*min_pulse_width_low')
        self.reject(self.text.replace('min_pulse_width_high : 0.24;', 'min_pulse_width_high : inf;', 1),
                    r'CLK min_pulse_width_high.*Nonfinite')
        self.reject(self.text.replace('values ("0.61");', 'values ("0.61, 0.62");', 1),
                    r'CLK minimum_period: expected one time')

    def test_measured_view_round_trips_scalar_checks_and_power(self):
        def measured(record):
            tables = {arc: {kind: ((-0.014 if arc.timing_type == 'hold_rising' else 0.023,),)
                            if kind.endswith('_constraint') else rows
                            for kind, rows in kinds.items()}
                      for arc, kinds in record.tables.items()}
            inputs = {pin: (0.002, 0.003) for port in self.ports.values() if port['direction'] == 'input'
                      for pin in self.contract.port_bits[port['name']]}
            return replace(record, tables=tables, input_capacitance=inputs, leakage_power=0.125)

        early, late = map(measured, (self.early, self.late))
        views = emit_release_pair(early, late, contract=self.contract)
        for view, expected in (('min', early), ('max', late)):
            raw = views[library_name(self.contract, 'tt', view) + '.lib']
            self.assertIn('leakage_power_unit : "1uW";', raw)
            self.assertIn('capacitive_load_unit (1, pf);', raw)
            self.assertIn('values ("-0.014");', raw)
            self.assertIn('fall_constraint (scalar)', raw)
            self.assertIn('2000 ps cycle', raw)
            self.assertNotIn('internal_power', raw)
            self.assertEqual(read_library(raw, 'tt', view, contract=self.contract, measured=True), expected)
            with self.assertRaisesRegex(ValueError, 'CLK capacitance: expected the larger edge capacitance'):
                changed = raw.replace('    capacitance : 0.003;', '    capacitance : 0.002;', 1)
                read_library(changed, 'tt', view, contract=self.contract, measured=True)


class SramFixtureRecord(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(TemporaryDirectory()))
        cls.contract = load_contract()
        cls.source = root / 'emitted'
        timing_check._write_fixtures(cls.source, cls.contract)

    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.directory = copytree(self.source, self.work / 'relocated views')
        self.receipt = self.directory / 'record.json'
        self.record = json.loads(self.receipt.read_text(encoding='utf-8'))

    def write_record(self):
        self.receipt.write_text(json.dumps(self.record), encoding='utf-8')

    def test_reads_copied_set_in_early_late_order(self):
        self.assertEqual(self.record['provenance'], 'synthetic-fixture')
        self.assertEqual(self.record['master'], self.contract.data['master'])
        self.assertEqual(self.record['contract_sha256'], self.contract.sha256)
        grid = GRIDS['final']
        self.assertEqual(self.record['grid'], dict(name='final', slews_ps=list(grid.slews_ps),
                                                   loads_ff=list(grid.loads_ff)))
        for entry in self.record['files']:
            raw = (self.directory / entry['filename']).read_bytes()
            self.assertEqual(entry['sha256'], sha256(raw).hexdigest())

        self.record['files'].reverse()
        self.write_record()
        for directory in (self.source, self.directory):
            with self.subTest(directory=directory.name):
                pairs = read_fixture_pairs(directory)
                self.assertEqual(list(pairs), list(CORNERS))
                for corner, pair in pairs.items():
                    self.assertEqual(pair, tuple(directory / (library_name(self.contract, corner, view) + '.lib')
                                                 for view in ('min', 'max')))

    def test_registered_check_uses_verified_paths_and_reports_all_controls(self):
        pairs = read_fixture_pairs(self.directory)
        standard = read(timing_check.ROOT / 'liberty')
        probe = timing_check.probe_netlist(self.contract)
        measures = {corner: tuple(fixture(self.contract, corner, view) for view in ('min', 'max'))
                    for corner in CORNERS}

        def verified_paths(directory):
            if directory.name == 'relocated':
                return pairs
            return read_fixture_pairs(directory)

        arc_faults = {'missing-read': [], 'write-output': []}
        loader_faults = {'unknown-corner': 'unknown corner', 'swapped-pair': 'swapped flags',
                         'missing-view': 'missing view'}
        with (patch.object(timing_check, 'read_fixture_pairs', side_effect=verified_paths),
              patch.object(timing_check, '_compare_measurements', wraps=timing_check._compare_measurements) as compare,
              patch.object(timing_check, '_run_sta', return_value=({}, 1)) as sta,
              patch.object(timing_check, '_check_controls', return_value=arc_faults) as controls,
              patch.object(timing_check, '_check_release_loader', return_value=(4, loader_faults)) as loader,
              patch.object(timing_check, 'command', return_value=SimpleNamespace(stdout='test OpenSTA\n'))):
            result = timing_check.run(self.work)

        compare.assert_called_once_with(pairs, measures, self.contract)
        self.assertEqual(sta.call_args_list, [
            call(self.work, corner, standard.timing(corner), pair, self.contract, probe)
            for corner, pair in pairs.items()
        ])
        controls.assert_called_once_with(self.work, standard.timing('tt'), pairs['tt'], self.contract, probe)
        self.assertEqual(loader.call_args.args[0], self.work)
        self.assertEqual(loader.call_args.args[-3:], (measures, self.contract, probe))
        self.assertEqual(result['counts']['negative_controls'], 15)
        self.assertEqual(result['counts']['release_loader_path_queries'], 4)

        early, late = pairs['tt']
        slow = pairs['ss'][0]
        failing_arc = next(iter(probe.captures))
        read_mode, = (mode for mode in self.contract.data['modes'] if mode['name'] == 'read')
        arc = Arc(failing_arc, self.contract.data['sample']['pin'], 'rising_edge', read_mode['when'])
        observations = json.loads((self.work / 'observations.json').read_text(encoding='utf-8'))
        self.assertEqual(observations['loader_refusals'], loader_faults)
        self.assertEqual(observations['record_refusals'], {
            'missing-file': f'{early.name}: missing or not a regular file',
            'duplicate-binding': f'record.json: duplicate tt/min binding for {early.name!r}',
            'stale-contract': 'record.json: stale SRAM fixture contract_sha256',
            'stale-grid': 'record.json: stale SRAM fixture grid',
            'swapped-bindings': f'record.json: tt/max binding expects {late.name}, got {early.name}',
            'unsafe-filename': f"record.json: unsafe filename '../{early.name}' for tt/min",
            'wrong-corner': f'{early.name}: tt/min: Expected SRAM library {early.stem}, got {(slow.stem,)}',
            'swapped-views': f'{early.name}: tt/min: Expected SRAM library {early.stem}, got {(late.stem,)}',
            'mixed-pair': f'tt: {early.name} and {late.name}: {arc} cell_rise[0,0]: min delay exceeds max delay',
            'changed-timing': f'{early.name}: SHA-256 differs from record.json',
        })

    def test_record_control_failure_prevents_sta(self):
        pairs = read_fixture_pairs(self.directory)
        with patch.object(timing_check, 'read_fixture_pairs', return_value=pairs):
            with patch.object(timing_check, '_run_sta') as sta:
                with self.assertRaisesRegex(AssertionError, r'missing-file: expected refusal .*missing'):
                    timing_check.run(self.work)
        sta.assert_not_called()

    def test_refuses_swapped_views_with_matching_library_names(self):
        early, late = read_fixture_pairs(self.directory)['tt']
        early_text, late_text = (path.read_text(encoding='ascii') for path in (early, late))
        for path, source, text in ((early, late, late_text), (late, early, early_text)):
            name = f'library ({source.stem})'
            self.assertIn(name, text)
            path.write_text(text.replace(name, f'library ({path.stem})', 1), encoding='ascii')
        write_fixture_record(self.directory, self.contract)
        pair = re.escape(f'tt: {early.name} and {late.name}: ')
        with self.assertRaisesRegex(ValueError, rf'^{pair}.*cell_rise\[0,0\]: min delay exceeds max delay$'):
            read_fixture_pairs(self.directory)

    def test_rejects_missing_binding_and_unexpected_library(self):
        entry = self.record['files'].pop()
        self.write_record()
        with self.assertRaisesRegex(ValueError, rf'missing SRAM Liberty bindings {entry["corner"]}/{entry["view"]}'):
            read_fixture_pairs(self.directory)

        self.record['files'].append(entry)
        self.write_record()
        (self.directory / 'extra.lib').touch()
        with self.assertRaisesRegex(ValueError, r'Unexpected SRAM Liberty files: extra\.lib'):
            read_fixture_pairs(self.directory)

    def test_rejects_directory_listing_error_with_readable_files(self):
        (self.directory / 'hidden-from-listing.lib').touch()
        denied = PermissionError(errno.EACCES, 'Permission denied')
        with patch.object(Path, 'iterdir', side_effect=denied):
            for entry in self.record['files']:
                raw = (self.directory / entry['filename']).read_bytes()
                self.assertEqual(sha256(raw).hexdigest(), entry['sha256'])
            self.assertTrue(self.receipt.read_bytes())
            with self.assertRaises(ValueError) as caught:
                read_fixture_pairs(self.directory)
        self.assertEqual(str(caught.exception),
                         f'{self.directory.name}: cannot list SRAM fixture directory: Permission denied')

    def test_rejects_absolute_filename_and_symlink(self):
        entry = self.record['files'][0]
        name = entry['filename']
        outside = self.source / name
        entry['filename'] = str(outside)
        self.write_record()
        with self.assertRaisesRegex(ValueError, rf'unsafe filename .*{re.escape(name)}.*tt/min'):
            read_fixture_pairs(self.directory)

        entry['filename'] = name
        self.write_record()
        link = self.directory / name
        link.unlink()
        link.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, rf'{re.escape(name)}: symbolic links are unsafe'):
            read_fixture_pairs(self.directory)

    def test_rejects_nonfixture_provenance_and_duplicate_fields(self):
        self.record['provenance'] = 'release'
        self.write_record()
        with self.assertRaisesRegex(ValueError, r'record\.json: expected synthetic-fixture provenance'):
            read_fixture_pairs(self.directory)

        raw = (self.source / 'record.json').read_text(encoding='utf-8')
        repeated = raw.replace('"schema": 1,', '"schema": 2, "schema": 1,', 1)
        self.assertNotEqual(raw, repeated)
        self.receipt.write_text(repeated, encoding='utf-8')
        with self.assertRaisesRegex(ValueError, r'record\.json: .*duplicate JSON field \'schema\''):
            read_fixture_pairs(self.directory)
