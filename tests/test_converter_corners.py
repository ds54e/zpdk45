# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check converter corner observations, deck selection and published tables."""
import json
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from checks.common import ROOT
from checks.digital.paths.spice import Simulator, Trace
from checks.mixed import converter, corners
from examples.mixed.converter.refresh_corners import refresh
from models.fit.limits import converter_lines
from tests.test_converter_simulation import VIN, waveform


def constant(trace, field, value):
    col = trace.columns[field]
    return Trace([(*row[:col], value, *row[col+1:]) for row in trace.samples], list(trace.columns))


class CornerTests(unittest.TestCase):
    def test_pad_readout_and_signed_delay_do_not_use_typical_code_or_delay_bounds(self):
        trace = waveform(12, 8)
        result = corners.observe(trace, VIN)
        self.assertTrue(result['completed'])
        self.assertEqual((result['code'], result['done_edge']), (12, 8))
        self.assertAlmostEqual(result['delay_ps'], result['trip_ps'] - result['equality_ps'])
        self.assertGreater(result['delay_ps'], 0)

        higher_input = VIN + .015
        result = corners.observe(constant(trace, 'core_input', higher_input), higher_input)
        self.assertTrue(result['completed'])
        self.assertLess(result['delay_ps'], 0)

    def test_missing_done_and_unsettled_data_are_reported(self):
        trace = waveform()
        for value in (0., 1.):
            with self.subTest(done=value):
                result = corners.observe(constant(trace, 'done', value), VIN)
                self.assertIs(result['completed'], False)
                self.assertIsNone(result['done_edge'])
                self.assertIsNone(result['code'])
                self.assertIsNotNone(result['delay_ps'])
        result = corners.observe(constant(trace, 'data2', .5), VIN)
        self.assertEqual(result['done_edge'], 6)
        self.assertIs(result['completed'], False)
        self.assertIsNone(result['code'])
        self.assertIn('Unsettled output pad', result['note'])

    def test_timeout_with_no_comparator_trip_can_still_complete(self):
        trace = constant(waveform(15, 15), 'cmp', 0.)
        result = corners.observe(trace, VIN)
        self.assertTrue(result['completed'])
        self.assertEqual((result['code'], result['done_edge']), (15, 15))
        self.assertIsNone(result['delay_ps'])

    def test_sweep_changes_only_models_and_temperature_and_preserves_failed_rows(self):
        design = converter.connections()
        blocks = (*design['pins'].values(), *design['blocks'].values())
        order = {block['cell']: list(block['nets']) for block in blocks}
        decks = {}

        def native(argv, directory, log):
            decks[directory.parent.name, directory.name] = (directory/argv[-1]).read_text()
            if directory.name == 'vin-0.7':
                raise RuntimeError('simulated ngspice failure')
            log.write_text('')

        def trace(sim, label, circuit, probes, end, *, step):
            self.assertEqual((end, step), (converter.END_PS, converter.STEP_PS))
            self.assertEqual(probes['done'], 'pad_done')
            sim.run(label, circuit, [], step, end)
            observed = waveform()
            return constant(observed, 'done', 0.) if sim.directory.name == 'held-done-low' else observed

        with tempfile.TemporaryDirectory() as scratch:
            work = Path(scratch)
            with (patch.object(converter, 'INPUTS_V', (VIN, .7, .8)),
                  patch.object(converter, 'libraries', return_value=('', order, {})),
                  patch.object(Simulator, 'trace', trace),
                  patch('checks.digital.paths.spice.executable')):
                result = corners.sweep(work, work/'pdk', {}, native)
                self.assertEqual(result, json.loads((work/'corner-measurements.json').read_text()))
                self.assertIn('| 0.7 | — | — | — | Unknown | — | — | — | Unknown |',
                              (work/'corner-measurements.md').read_text())
            for corner, temp in (('ss', 125), ('ff', -40)):
                deck = decks[corner, f'vin-{VIN}']
                self.assertIn(f'/zpdk45_corner.lib" {corner}\n.temp {temp}\n', deck)
                self.assertEqual(result[corner]['temperature_c'], temp)
                self.assertEqual(result[corner]['supply_v'], 1.)
                rows = result[corner]['conversions']
                self.assertEqual([row['input_v'] for row in rows], [VIN, .7, .8])
                self.assertEqual([row['completed'] for row in rows], [True, None, True])
                self.assertEqual(rows[1]['note'], 'simulated ngspice failure')
                circuit, _, _ = converter.compose(design, order, work/'pdk/libs.tech/ngspice', VIN)
                self.assertIn('\n'.join(('VDD VDD 0 1', 'VSS VSS 0 0', *circuit.lines)), deck)
            control = result['held_done_low']
            self.assertIs(control['completed'], False)
            self.assertIn('Xpad_done vdd vss vss pad_done IO_OUT', decks['corners', 'held-done-low'])

    def test_readme_and_limits_share_the_measured_sweep(self):
        record = tomllib.loads((ROOT/corners.RECORD).read_text())
        for corner, temp in (('ss', 125), ('ff', -40)):
            self.assertEqual(record[corner]['temperature_c'], temp)
            self.assertEqual(record[corner]['supply_v'], converter.SUPPLY_V)
            self.assertEqual([row['input_v'] for row in record[corner]['conversions']],
                             list(converter.INPUTS_V))
        table = '\n'.join(corners.published_table())
        self.assertIn(table, converter.CONNECTIONS.with_name('README.md').read_text())
        self.assertIn(table, '\n'.join(converter_lines()))

    def test_corner_record_comparison_detects_perturbed_fields(self):
        published = '''\
[ss]
temperature_c = 125
supply_v = 1.0
conversions = [
    { input_v = 0.55, code = 3, done_edge = 4, delay_ps = 101.62, completed = true },
]
[ff]
temperature_c = -40
supply_v = 1.0
conversions = [
    { input_v = 0.55, code = 2, done_edge = 3, delay_ps = -50.0, completed = true },
]
'''
        results = tomllib.loads(published)
        results['held_done_low'] = {'completed': False}
        results['ss']['conversions'][0]['delay_ps'] += .01
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch)/'corners.toml'
            path.write_text(published)
            self.assertEqual(corners.record_errors(results, path), [])
            for field, original, changed in (
                    ('corners', '[ss]', '[tt]'),
                    ('temperature_c', 'temperature_c = 125', 'temperature_c = 126'),
                    ('supply_v', 'supply_v = 1.0', 'supply_v = 0.99'),
                    ('input_v', 'input_v = 0.55', 'input_v = 0.56'),
                    ('code', 'code = 3', 'code = 4'),
                    ('done_edge', 'done_edge = 4', 'done_edge = 5'),
                    ('delay_ps', 'delay_ps = 101.62', 'delay_ps = 101.7'),
                    ('completed', 'completed = true', 'completed = false')):
                with self.subTest(field=field):
                    self.assertIn(original, published)
                    path.write_text(published.replace(original, changed, 1))
                    errors = corners.record_errors(results, path)
                    self.assertEqual(len(errors), 1, errors)
                    self.assertIn(field, errors[0])

    def refresh_fixture(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = ROOT/corners.RECORD
        record = root/corners.RECORD
        record.parent.mkdir(parents=True)
        record.write_bytes(source.read_bytes())
        readme = record.with_name('README.md')
        readme.write_bytes(source.with_name('README.md').read_bytes())
        mixed = dict(name='mixed', status='fail', tool_versions={'ngspice': '44.2'},
                     measurements={'corners': tomllib.loads(record.read_text())})
        return root, record, readme, mixed

    def test_refresh_updates_record_and_table_from_a_mixed_result(self):
        root, record, readme, mixed = self.refresh_fixture()
        output = root/'mixed.json'
        old_table = '\n'.join(corners.published_table(root))
        readme_text = readme.read_text()
        expected = tomllib.loads(record.read_text())
        results = mixed['measurements']['corners']
        slow = results['ss']['conversions'][0]
        fast = results['ff']['conversions']
        slow.update(code=0, done_edge=0, delay_ps=None)
        fast[0].update(code=None, done_edge=None, delay_ps=None, completed=False)
        fast[-1].update(code=15, done_edge=17)
        mixed['error'] = corners.record_errors(results, record)[0]
        self.assertIn('ff VIN=0.55 V code', mixed['error'])
        output.write_text(json.dumps(mixed))

        refresh(output, root)

        refreshed = record.read_bytes()
        refreshed_readme = readme.read_bytes()
        expected['ss']['conversions'][0] = dict(input_v=.55, code=0, done_edge=0, completed=True)
        expected['ff']['conversions'][0] = dict(input_v=.55, completed=False)
        expected['ff']['conversions'][-1]['done_edge'] = 17
        self.assertEqual(tomllib.loads(refreshed.decode()), expected)
        new_table = '\n'.join(corners.published_table(root))
        updated_readme = refreshed_readme.decode()
        self.assertEqual(updated_readme, readme_text.replace(old_table, new_table, 1))
        self.assertIn('| 0.55 | 0 | 0 | — | Yes | — | — | — | No |', updated_readme)
        self.assertIn('| 0.95 | 15 | 15 | -100.4 | Yes | 15 | 17 | 657.2 | Yes |', updated_readme)

        slow['completed'] = None
        output.write_text(json.dumps(mixed))
        with self.assertRaisesRegex(ValueError, r'ss VIN=0\.55 V has no completion reading'):
            refresh(output, root)
        self.assertEqual(record.read_bytes(), refreshed)
        self.assertEqual(readme.read_bytes(), refreshed_readme)

    def test_refresh_refuses_invalid_completed_readings(self):
        root, record, readme, mixed = self.refresh_fixture()
        output = root/'mixed.json'
        original_record = record.read_bytes()
        original_readme = readme.read_bytes()
        rows = mixed['measurements']['corners']['ff']['conversions']
        original_row = rows[-1]
        missing = object()
        for field, value in (
                ('code', missing), ('code', None), ('code', True), ('code', .5),
                ('code', 15.0), ('code', -1), ('code', 16),
                ('done_edge', missing), ('done_edge', None), ('done_edge', False),
                ('done_edge', .5), ('done_edge', 15.0), ('done_edge', -1), ('done_edge', 18)):
            with self.subTest(field=field, value='missing' if value is missing else value):
                row = original_row.copy()
                if value is missing:
                    del row[field]
                else:
                    row[field] = value
                rows[-1] = row
                output.write_text(json.dumps(mixed))
                with self.assertRaisesRegex(ValueError, rf'ff VIN=0\.95 V.*\b{field}\b'):
                    refresh(output, root)
                self.assertEqual(record.read_bytes(), original_record)
                self.assertEqual(readme.read_bytes(), original_readme)
