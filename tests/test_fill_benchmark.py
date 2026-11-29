# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check boundary benchmark output validation without running EDA tools."""
import hashlib
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.fill import benchmark
from generators.fill import MAX_INPUT_RECTS
from generators.fill.gds import MAX_SIDE_NM


class FillBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(TemporaryDirectory()))
        self.summary = self.out/'measurements.json'

    def measure(self, *, case=(10000, 100), edit_outputs=None, outcome=None):
        def fill(source, destination, report, layers):
            _, side, count = fixture.call_args.args
            if side > MAX_SIDE_NM or count > MAX_INPUT_RECTS:
                result = CompletedProcess([], 2, '', 'Error: resource limit\n')
            else:
                gds = f'filled GDS {side} {count}'.encode()
                input_counts = {layers[0]: count - 1, layers[1]: 1}
                data = {
                    'output_gds_sha256': hashlib.sha256(gds).hexdigest(),
                    'region_nm': [0, 0, side, side],
                    'layers': [
                        dict(layer=layer, input_rectangles=input_counts.get(layer, 0),
                             fill_shapes=0 if index == 10 else count + index)
                        for index, layer in enumerate(layers, start=1)
                    ],
                }
                destination.write_bytes(gds)
                report.write_text(json.dumps(data))
                result = CompletedProcess([], 0, '', '')

            if (side, count) == case:
                if edit_outputs is not None:
                    edit_outputs(destination, report)
                if outcome is not None:
                    return outcome
            return result, 0.05

        with patch.object(benchmark.fixtures, 'empty') as fixture, \
                patch.object(benchmark, 'command', side_effect=fill):
            return benchmark.measure(self.out)

    def assert_rejects(self, diagnostic, **kwargs):
        with self.assertRaisesRegex(AssertionError, diagnostic):
            self.measure(**kwargs)
        self.assertFalse(self.summary.exists())

    def assert_bad_report(self, change, diagnostic):
        def edit_outputs(destination, report):
            data = json.loads(report.read_text())
            change(data)
            report.write_text(json.dumps(data))

        self.assert_rejects(r'Invalid fill report 10000-100\.json: ' + diagnostic,
                            edit_outputs=edit_outputs)

    def test_records_matching_pairs_and_boundary_refusals(self):
        rows = self.measure()
        self.assertEqual(
            [(row['side_nm'], row['input_rectangles'], row['exit_code']) for row in rows],
            [(10000, 100, 0), (50000, 1000, 0), (MAX_SIDE_NM, MAX_INPUT_RECTS, 0),
             (MAX_SIDE_NM + 2.5, 0, 2), (MAX_SIDE_NM, MAX_INPUT_RECTS + 1, 2)],
        )
        for row in rows[:3]:
            expected = {f'metal{n}': row['input_rectangles'] + n for n in range(1, 10)}
            self.assertEqual(row['fill_shapes'], dict(expected, metal10=0))
        for row in rows[3:]:
            self.assertNotIn('fill_shapes', row)
        self.assertEqual(json.loads(self.summary.read_text())['cases'], rows)

    def test_rejects_missing_empty_and_mismatched_outputs(self):
        def empty_gds(destination, report):
            destination.write_bytes(b'')
            data = json.loads(report.read_text())
            data['output_gds_sha256'] = hashlib.sha256(b'').hexdigest()
            report.write_text(json.dumps(data))

        for diagnostic, edit_outputs in (
            ('Missing filled GDS', lambda gds, report: gds.unlink()),
            ('Missing fill report', lambda gds, report: report.unlink()),
            ('Empty filled GDS', empty_gds),
            ('Stale fill report', lambda gds, report: gds.write_bytes(b'!' + gds.read_bytes()[1:])),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.assert_rejects(diagnostic, edit_outputs=edit_outputs)

    def test_rejects_an_unexpected_exit(self):
        for case, code, expected in (((10000, 100), 2, 0), ((MAX_SIDE_NM + 2.5, 0), 0, 2)):
            with self.subTest(case=case):
                self.assert_rejects(f'exited {code}, expected {expected}', case=case,
                                    outcome=(CompletedProcess([], code, '', 'Unexpected exit\n'), 0.05))

    def test_rejects_a_refusal_that_leaves_an_output(self):
        for case in ((MAX_SIDE_NM + 2.5, 0), (MAX_SIDE_NM, MAX_INPUT_RECTS + 1)):
            for artifact, diagnostic, edit_outputs in (
                ('GDS', 'Refused case left filled GDS', lambda gds, report: gds.touch()),
                ('report', 'Refused case left fill report', lambda gds, report: report.touch()),
            ):
                with self.subTest(case=case, artifact=artifact):
                    self.assert_rejects(diagnostic, case=case, edit_outputs=edit_outputs)

    def test_rejects_a_refusal_with_two_lines(self):
        result = CompletedProcess([], 2, '', 'Error: resource limit\nSecond line\n')
        self.assert_rejects('Expected one refusal line', case=(MAX_SIDE_NM, MAX_INPUT_RECTS + 1),
                            outcome=(result, 0.05))

    def test_validates_and_records_slow_results(self):
        for seconds in (60, 61):
            with self.subTest(seconds=seconds):
                slow = (CompletedProcess([], 0, '', ''), seconds)
                rows = self.measure(outcome=slow)
                self.assertEqual(rows[0]['seconds'], seconds)
                self.assertEqual(json.loads(self.summary.read_text())['cases'], rows)
                self.assert_rejects('Stale fill report', outcome=slow,
                                    edit_outputs=lambda gds, report: gds.write_bytes(b'wrong GDS'))

    def test_rejects_invalid_json_or_a_non_object_report(self):
        for content, diagnostic in (('{', 'could not read JSON'), ('[]', 'expected a JSON object')):
            with self.subTest(content=content):
                self.assert_rejects(r'Invalid fill report 10000-100\.json: ' + diagnostic,
                                    edit_outputs=lambda gds, report: report.write_text(content))
        for constant in ('NaN', 'Infinity', '-Infinity'):
            with self.subTest(constant=constant):
                self.assert_bad_report(lambda data: data.update(output_gds_sha256=float(constant)),
                                       f'could not read JSON .*{constant}')

    def test_rejects_missing_report_fields(self):
        for field in ('output_gds_sha256', 'region_nm', 'layers'):
            with self.subTest(field=field):
                self.assert_bad_report(lambda data: data.pop(field), f'missing {field}')

    def test_rejects_the_wrong_region(self):
        self.assert_bad_report(lambda data: data.update(region_nm=[0, 0, 10000, 9999]),
                               'unexpected region_nm')

    def test_rejects_the_wrong_rectangle_total(self):
        self.assert_bad_report(lambda data: data['layers'][1].update(input_rectangles=0),
                               'expected 100 input rectangles, got 99')

    def test_rejects_missing_or_invalid_rectangle_counts(self):
        for change in (lambda layer: layer.pop('input_rectangles'),
                       lambda layer: layer.update(input_rectangles=None)):
            with self.subTest(change=change):
                self.assert_bad_report(lambda data: change(data['layers'][0]),
                                       'missing or invalid input_rectangles')

    def test_rejects_invalid_layer_records(self):
        for records in ({}, [None]):
            with self.subTest(records=records):
                self.assert_bad_report(lambda data: data.update(layers=records),
                                       'expected a list of layer records')

    def test_rejects_missing_duplicate_and_unrequested_layers(self):
        for fault, change in (
            ('missing layer', lambda layers: layers.pop()),
            ('duplicate layer', lambda layers: layers.append(layers[-1])),
            ('unrequested layer', lambda layers: layers[-1].update(layer='metal11')),
            ('missing layer name', lambda layers: layers[-1].pop('layer')),
        ):
            with self.subTest(fault=fault):
                self.assert_bad_report(lambda data: change(data['layers']),
                                       'expected exactly one record per requested layer')

    def test_rejects_missing_or_invalid_fill_shape_counts(self):
        diagnostic = 'expected a nonnegative integer fill_shapes for metal10'
        with self.subTest(fault='missing count'):
            self.assert_bad_report(lambda data: data['layers'][-1].pop('fill_shapes'), diagnostic)
        for value in (None, -1, False, 1.5):
            with self.subTest(value=value):
                self.assert_bad_report(lambda data: data['layers'][-1].update(fill_shapes=value),
                                       diagnostic)

    def test_failed_rerun_removes_previous_summary(self):
        self.measure()
        self.assertTrue(self.summary.is_file())
        self.assert_rejects('Missing fill report', edit_outputs=lambda gds, report: report.unlink())
