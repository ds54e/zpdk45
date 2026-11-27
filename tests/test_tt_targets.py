# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""No native tools: exercise the same comparison and mutation as the native check."""
import copy
import hashlib
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from checks import common
from checks.models import tt_targets
from checks.models import check as aggregate
from checks.models.tt_targets import EXPECTED, compare, outcome, shifted_card
from models.fit.run import parse_library


class TargetCheckTests(unittest.TestCase):
    def test_aggregate_preserves_unavailable_and_failed_child_outcomes(self):
        filenames = ('tt_targets.json', 'tt_targets-negative.json', 'tt_targets-asymmetry.json')
        failures = ('Target reproduction failed', 'Threshold control was not detected',
                    'Source capacitance control was not detected')
        for stage in range(3):
            cases = ('not-run', 'execution-error', 'no-verdict', 'undetected-pass',
                     'undetected-fail')
            if stage == 2:
                cases += ('undetected-drain-only',)
            for case in cases:
                with self.subTest(stage=stage, case=case), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    work = root/'models'
                    work.mkdir()
                    # A previous run must not supply any stage's current result.
                    for filename in filenames:
                        (work/filename).write_text(json.dumps(dict(error='stale reason')))
                    calls = []
                    def child(arguments):
                        index = len(calls)
                        calls.append(arguments)
                        self.assertFalse((work/filenames[index]).exists())
                        rows = copy.deepcopy(self.rows)
                        if index != 0:
                            row = next(r for r in rows if r['id'] == (
                                'N-S-01' if index == 1 else 'N-P-02'))
                            if index == 1:
                                row['value'] += .05
                            else:
                                row['verdict'] = 'FAIL'
                                if index == stage and case == 'undetected-drain-only':
                                    row['value']['drain'] *= 2
                                    row['source_verdict'] = 'PASS'
                                else:
                                    row['value']['source'] *= 2
                                    row['source_verdict'] = 'FAIL'
                        if index == stage and case in ('undetected-pass', 'undetected-fail'):
                            rows = copy.deepcopy(self.rows)
                            if case == 'undetected-fail' or index == 0:
                                next(r for r in rows if r['id'] == 'N-L-03')['value'] *= 1.01
                        differences = compare(rows, self.expected)
                        result = dict(execution='RUN', verdict='FAIL' if differences else 'PASS',
                                      negative_control=index != 0, differences=differences, rows=rows)
                        if index == 2:
                            result['control'] = 'previous_source_values'
                        if index == stage:
                            if case == 'not-run':
                                result.update(execution='NOT_RUN', verdict='ERROR', error='missing tool')
                            elif case == 'execution-error':
                                result.update(verdict='ERROR', error='measurement failed')
                            elif case == 'no-verdict':
                                result.pop('verdict')
                        code = outcome(result)
                        if index != 0:
                            result['negative_control_detected'] = code == 0
                        (work/filenames[index]).write_text(json.dumps(result))
                        if index < stage:
                            self.assertEqual(code, 0)
                        elif case.startswith('undetected'):
                            self.assertEqual(code, 1 if stage == 0 else 2)
                        else:
                            self.assertEqual(code, 2)
                        return code
                    unavailable = not case.startswith('undetected')
                    code, status = (2, 'could not run') if unavailable else (1, 'fail')
                    output = io.StringIO()
                    with patch.object(tt_targets, 'main', side_effect=child), \
                            patch.object(tt_targets, 'BUILD', work), \
                            patch.object(common, 'BUILD', root), \
                            patch('sys.argv', ['check', '--out', str(root/'out.json')]), \
                            redirect_stdout(output):
                        self.assertEqual(common.main('models', aggregate.run), code)
                    self.assertEqual(len(calls), stage+1)
                    result = json.loads((root/'out.json').read_text())
                    self.assertEqual(result['status'], status)
                    self.assertEqual(output.getvalue(), 'models: '+status+'\n')
                    reason = {'not-run': 'missing tool', 'execution-error': 'measurement failed',
                              'no-verdict': 'Target checker could not run'}.get(case, failures[stage])
                    self.assertIn(reason, result['error'])
                    self.assertNotIn('stale reason', result['error'])

    def test_aggregate_cannot_use_stale_result_when_child_writes_nothing(self):
        filenames = ('tt_targets.json', 'tt_targets-negative.json', 'tt_targets-asymmetry.json')
        for stage in range(3):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                calls = []
                for filename in filenames:
                    (root/filename).write_text(json.dumps(dict(error='stale reason')))
                def child(arguments):
                    index = len(calls)
                    calls.append(arguments)
                    self.assertFalse((root/filenames[index]).exists())
                    if index == stage:
                        return 2
                    (root/filenames[index]).write_text(json.dumps(dict(
                        execution='RUN', verdict='PASS' if index == 0 else 'FAIL',
                        negative_control_detected=True)))
                    return 0
                with patch.object(tt_targets, 'main', side_effect=child), \
                        patch.object(tt_targets, 'BUILD', root):
                    with self.assertRaises(FileNotFoundError) as caught:
                        aggregate.run(root)
                self.assertEqual(len(calls), stage+1)
                self.assertNotIn('stale reason', str(caught.exception))

    def setUp(self):
        self.expected=json.loads(EXPECTED.read_text())
        self.rows=copy.deepcopy(self.expected['rows'])

    def test_reference_and_reordering(self):
        self.assertEqual(hashlib.sha256(EXPECTED.read_bytes()).hexdigest(),
                         '1fdf9ffd4183e32a0a1b1119211d7076cf650a83c6e60be15507363f36a537e3')
        self.assertEqual(compare(self.rows,self.expected),[])
        self.assertEqual(compare(list(reversed(self.rows)),self.expected),[])

    def test_first_last_failed_and_nested_rows_detected(self):
        for index in (0,-1,next(i for i,r in enumerate(self.rows) if r['verdict']=='FAIL')):
            rows=copy.deepcopy(self.rows)
            value=rows[index]['value']
            if isinstance(value,dict):value[next(iter(value))]*=1.000002
            else:rows[index]['value']*=1.000002
            self.assertTrue(compare(rows,self.expected))

    def test_inventory_verdict_nonfinite_and_tolerance_controls(self):
        for rows in (self.rows[:-1],self.rows+[self.rows[0]]):
            self.assertTrue(compare(rows,self.expected))
        for bad in (None,True,math.nan,math.inf,'1.5'):
            rows=copy.deepcopy(self.rows);rows[0]['value']['n']=bad
            self.assertTrue(compare(rows,self.expected))
        rows=copy.deepcopy(self.rows);rows[-1]['verdict']='FAIL' if rows[-1]['verdict']=='PASS' else 'PASS'
        self.assertTrue(compare(rows,self.expected))
        rows=copy.deepcopy(self.rows);rows[0]['value']['n']*=1.0000005
        self.assertEqual(compare(rows,self.expected),[])
        expected=copy.deepcopy(self.expected);expected['relative_tolerance']=.1
        with self.assertRaises(ValueError):compare(self.rows,expected)

    def test_threshold_copy_changes_only_threshold(self):
        path=Path(__file__).resolve().parents[1]/'models/lib/zpdk45.lib'
        original=path.read_text();before=parse_library(original);after=parse_library(shifted_card(original))
        for p in ('n','p'):
            self.assertAlmostEqual(after[p].pop('vth0')-before[p].pop('vth0'),.05)
            self.assertEqual(after[p],before[p])
        self.assertEqual(path.read_text(),original)
        with self.assertRaises(ValueError):shifted_card('* no models\n')

    def test_missing_prefix_cannot_pass_either_mode(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(tt_targets, 'BUILD', Path(temp)), patch.dict(os.environ), redirect_stdout(io.StringIO()):
            os.environ.pop('TOOLS_PREFIX', None)
            for args, name in (([], 'tt_targets.json'), (['--negative-control'], 'tt_targets-negative.json')):
                with self.subTest(args=args):
                    self.assertEqual(tt_targets.main(args), 2)
                    result = json.loads((Path(temp)/name).read_text())
                    self.assertEqual(result['execution'], 'NOT_RUN')
                    self.assertEqual(result['verdict'], 'ERROR')
                    self.assertIn('TOOLS_PREFIX is not set', result['error'])
                    self.assertEqual(result['exit_code'], 2)

    def test_exit_codes_require_threshold_measurement_difference(self):
        result = dict(execution='RUN', verdict='PASS', negative_control=False, differences=[])
        self.assertEqual(outcome(result), 0)
        result.update(verdict='FAIL', differences=['N-L-05: measured value differs'])
        self.assertEqual(outcome(result), 1)
        result['negative_control'] = True
        self.assertEqual(outcome(result), 2)
        result['differences'] = ['N-S-01: verdict differs']
        self.assertEqual(outcome(result), 2)
        result['differences'].append('N-S-01: measured value differs')
        self.assertEqual(outcome(result), 0)
        for changes in ({'verdict': 'PASS'}, {'verdict': 'ERROR'},
                        {'execution': 'NOT_RUN'}, {'error': 'simulation failed'}):
            with self.subTest(changes=changes):
                self.assertEqual(outcome(dict(result, **changes)), 2)

    def source_control_outcome(self, rows):
        differences = compare(rows, self.expected)
        return outcome(dict(execution='RUN', verdict='FAIL' if differences else 'PASS',
                            negative_control=True, control='previous_source_values',
                            differences=differences, rows=rows))

    def test_source_control_rejects_verdict_only_and_drain_only_faults(self):
        rows = copy.deepcopy(self.rows)
        edge = next(row for row in rows if row['id'] == 'N-P-02')
        edge['verdict'] = 'FAIL'
        self.assertEqual(self.source_control_outcome(rows), 2)

        edge['source_verdict'] = 'PASS'
        edge['value']['drain'] *= 2
        self.assertEqual(self.source_control_outcome(rows), 2)

    def test_source_control_requires_the_changed_source_to_fail(self):
        rows = copy.deepcopy(self.rows)
        failed = next(row for row in rows if row['id'] == 'N-P-02')
        changed = next(row for row in rows if row['id'] == 'N-P-03')
        failed.update(verdict='FAIL', source_verdict='FAIL')
        changed['source_verdict'] = 'PASS'
        changed['value']['source'] *= 1.000002
        self.assertEqual(self.source_control_outcome(rows), 2)

        changed['value']['drain'] *= 2
        changed['verdict'] = 'FAIL'
        self.assertEqual(self.source_control_outcome(rows), 2)

    def test_failed_source_assessment_requires_a_finite_change_outside_tolerance(self):
        rows = copy.deepcopy(self.rows)
        edge = next(row for row in rows if row['id'] == 'N-P-02')
        edge.update(verdict='FAIL', source_verdict='FAIL')
        source = edge['value'].pop('source')
        self.assertEqual(self.source_control_outcome(rows), 2)

        for reading in (None, True, '1.5', {}, math.nan, math.inf, -math.inf, source,
                        source * (1 + tt_targets.RELATIVE_TOLERANCE / 2)):
            with self.subTest(reading=reading):
                edge['value']['source'] = reading
                self.assertEqual(self.source_control_outcome(rows), 2)

        edge['value']['source'] = source * 2
        self.assertEqual(self.source_control_outcome(rows), 0)

    def test_unwritable_build_is_runtime_error_in_either_mode(self):
        with tempfile.TemporaryDirectory() as temp, redirect_stderr(io.StringIO()):
            blocked = Path(temp)/'not-a-directory'
            blocked.write_text('deliberate output failure')
            with patch.object(tt_targets, 'BUILD', blocked):
                for args in ([], ['--negative-control']):
                    with self.subTest(args=args):
                        self.assertEqual(tt_targets.main(args), 2)

    def test_native_runtime_restores_environment_and_temporary_directory(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ):
            os.environ.pop('NGSPICE', None)
            os.environ['TMPDIR'] = temp
            previous_tempdir = tempfile.tempdir
            with self.assertRaisesRegex(RuntimeError, 'deliberate control'):
                with tt_targets.native_runtime(Path(temp)/'ngspice', Path(temp)/'build'):
                    self.assertEqual(tempfile.tempdir, str(Path(temp)/'build'))
                    self.assertEqual(os.environ['NGSPICE'], str(Path(temp)/'ngspice'))
                    raise RuntimeError('deliberate control')
            self.assertEqual(tempfile.tempdir, previous_tempdir)
            self.assertEqual(os.environ['TMPDIR'], temp)
            self.assertNotIn('NGSPICE', os.environ)
