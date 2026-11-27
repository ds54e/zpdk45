# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the archived round 2 pMOS fit decisions."""
import csv
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

from models.fit.config import BOUNDS, flavour
from models.fit.hvt import inputs, nominal
from models.fit.scoring import physical_residual
from models.fit.spice import Simulator
from tests.hvt_fit_fixture import ARCHIVED_INPUT_DIGESTS


ORIGINAL = 'models/fit/log/hvt/p'
DIRECTORY = inputs.ROOT / ORIGINAL / 'round-2'
EXCLUDED_CHECK = 'gm-over-Is at Vds = 0 only (W-141)'
GM_LIMIT = 1.602176634e-19 / (1.380649e-23 * 300.15)
PHYSICAL_RULES = ('monotonic', 'gm-over-Is', 'derivative-continuity', 'source-drain-zero')
PHYSICAL_NAMES = ('GATE-1', 'OFF-1-S', 'OFF-1-L', 'injection-velocity',
                  *(f'{test}-{length}' for length in ('5e-08', '1e-06', '2e-06', '1e-05')
                    for test in PHYSICAL_RULES))


def record(name):
    return json.loads((DIRECTORY / name).read_bytes())


class HvtPmosReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.driver = runpy.run_path(str(DIRECTORY / 'fit.py'))

    def test_inputs_and_observed_reads(self):
        inventory = record('inputs.json')
        hashes = inventory['sha256']
        reads = record('reads.json')
        self.assertEqual(reads['inputs_sha256'], hashlib.sha256((DIRECTORY / 'inputs.json').read_bytes()).hexdigest())
        archived = {f'{ORIGINAL}/{name}': DIRECTORY / name for name in ('guard.py', 'fit.py', 'run.sh')}
        archived['models/fit/hvt/nominal.py'] = DIRECTORY / 'as-run/nominal.py'
        allowed = set(inputs.declared('p')) | archived.keys()
        self.assertEqual({name for name in hashes if not name.startswith('$')}, allowed)
        for name in allowed:
            with self.subTest(path=name):
                digest = ARCHIVED_INPUT_DIGESTS.get(name)
                if digest is None:
                    path = archived.get(name, inputs.ROOT / name)
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                self.assertEqual(digest, hashes[name])
        self.assertIn('$TOOLS_PREFIX/bin/ngspice', hashes)
        self.assertEqual(reads['preflight_sha256_verifications'], len(hashes))
        native = reads['ngspice_executable_and_dynamic_dependencies']
        self.assertIn('$TOOLS_PREFIX/bin/ngspice', native)
        self.assertTrue(set(native) <= hashes.keys())
        self.assertEqual(reads['urls_read'], [])
        self.assertEqual(reads['electrical_inputs'], ['models/targets/hvt/pmos.json'])
        original = DIRECTORY / 'as-run/inputs.json'
        self.assertEqual(reads['optimization_inputs_sha256'], hashlib.sha256(original.read_bytes()).hexdigest())
        original_hashes = record('as-run/inputs.json')['sha256']
        current_driver = {f'{ORIGINAL}/{name}' for name in ('guard.py', 'fit.py')}
        self.assertEqual(hashes.keys(), original_hashes.keys())
        self.assertEqual({k for k in hashes if hashes[k] != original_hashes[k]}, current_driver)
        for name in current_driver:
            archived = DIRECTORY / 'as-run' / Path(name).name
            self.assertEqual(hashlib.sha256(archived.read_bytes()).hexdigest(), original_hashes[name])
        self.assertTrue(set(reads['python_opens_after_guard']) <= original_hashes.keys())
        verification = DIRECTORY / 'verify-inputs.json'
        self.assertEqual(reads['verification_inputs_sha256'], hashlib.sha256(verification.read_bytes()).hexdigest())
        extra = record('verify-inputs.json')['sha256']
        self.assertEqual(extra, {f'{ORIGINAL}/{name}':
                                hashlib.sha256((DIRECTORY / name).read_bytes()).hexdigest()
                                for name in ('starts.json', 'results.json')})
        self.assertTrue(extra.keys().isdisjoint(hashes))
        observed = set(reads['verification_python_opens_after_guard'])
        self.assertTrue(extra.keys() <= observed <= hashes.keys() | extra.keys())
        self.assertEqual(reads['read_boundary_control'],
                         {'listed_file_readable': True, 'unlisted_module_open_denied': True,
                          'unlisted_native_open_denied': True})
        lock = json.loads((inputs.ROOT / 'env/tools.lock.json').read_bytes())
        for package in ('numpy', 'scipy'):
            entry = next(item for item in lock['inputs'] if item['name'] == package)
            self.assertEqual(inventory['wheels'][package],
                             {k: entry[k] for k in ('version', 'filename', 'sha256')})

    def test_rebuild_default_derived_starts(self):
        driver = self.driver
        plan = record('starts.json')
        rows, bounds, fixed = driver['design'](nominal.target('p'))
        self.assertEqual(plan['bounds'], {k: list(v) for k, v in bounds.items()})
        self.assertEqual(plan['fixed'], {k: list(v) for k, v in fixed.items()})
        self.assertEqual(plan['wall_seconds_per_start'], 55 * 60)
        self.assertEqual(plan['cap'], 400)
        self.assertEqual(plan['tolerances'], dict(ftol=1e-5, xtol=1e-5, gtol=1e-5))
        for name in ('ngate', 'pdiblc2', 'pclm', 'pdiblc1'):
            self.assertEqual(bounds[name], BOUNDS[name])
        ngate, reason = flavour('p')['ngate']
        self.assertEqual(plan['ngate_start'], dict(value=ngate, reason=reason))
        deck = Simulator(option='hvt').default_deck('p').encode()
        self.assertEqual(list(plan['starts']), ['S0', 'S1', 'S2'])
        for start, saved in plan['starts'].items():
            with self.subTest(start=start):
                self.assertEqual(hashlib.sha256(deck).hexdigest(), saved['deck_sha256'])
                self.assertEqual(saved['queried']['vth0'], -.7)
                self.assertEqual(saved['queried']['toxe'], 3e-9)
                self.assertEqual(saved['queried']['pigcd'], 1)
                self.assertEqual(saved['parameters']['pigcd'], saved['queried']['pigcd'])
                self.assertEqual(saved['queried']['ngate'], 0)
                if start != 'S2':
                    self.assertAlmostEqual(saved['parameters']['ngate'] / ngate, 1.)
                self.assertEqual(saved['default_count'], 888)
                x = driver['starting_point'](start, saved['queried'], rows, bounds)
                card = driver['decode'](x, bounds, fixed, saved['queried'])
                self.assertEqual(card, saved['parameters'])

    def replay(self, data):
        scored = nominal.score('p', data['measurements'])
        self.assertEqual(data['failed_rows'], scored['failed_rows'])
        self.assertEqual(data['row_residuals'], scored['residuals'])
        self.assertEqual(set(data['physical']), set(PHYSICAL_NAMES))
        terms = {key: physical_residual(key, data['physical'][key], 'p') for key in PHYSICAL_NAMES}
        self.assertEqual(data['physical_residuals'], terms)
        self.assertEqual(data['residuals'], scored['residuals'] + list(terms.values()))
        self.assertAlmostEqual(data['loss'], math.fsum(x*x for x in data['residuals']),
                               delta=max(1e-12, 1e-14 * data['loss']))
        return set(scored['failed_rows'])

    def test_selection_repeat_and_negative_control(self):
        plan = record('starts.json')
        results = record('results.json')['results']
        self.assertEqual([r['start'] for r in results], list(plan['starts']))
        for r in results:
            with self.subTest(start=r['start']):
                self.assertEqual(r['evaluations'], sum(r['calls_by_role'].values()))
                self.assertLessEqual(r['evaluations'], plan['cap'])
                if r['status'] == 'COMPLETED':
                    self.assertGreater(r['calls_by_role']['derivative'], 0)
                    self.assertGreater(r['solver_status'], 0)
                    self.assertLess(r['wall_seconds'], plan['wall_seconds_per_start'])
                    self.replay(r)
                else:
                    self.assertIn(r['status'], ('TRUNCATED', 'FAILED'))
                    self.assertNotIn('parameters', r)
                    self.assertNotIn('loss', r)
                    if r.get('reason') == 'objective cap':
                        self.assertEqual(r['evaluations'], plan['cap'])
                if 'best_observed_objective' in r:
                    self.replay(r['best_observed_objective'])
        eligible = [r for r in results if r['status'] == 'COMPLETED' and math.isfinite(r['loss'])]
        verify = record('verification.json')
        if eligible:
            candidate = min(eligible, key=lambda r: r['loss'])
            self.assertEqual(verify['selected'], candidate['start'])
            self.assertIsNone(verify['diagnostic_start'])
        else:
            observed = [(r['start'], r['best_observed_objective']) for r in results
                        if 'best_observed_objective' in r]
            start, candidate = min(observed, key=lambda pair: pair[1]['loss'])
            self.assertIsNone(verify['selected'])
            self.assertEqual(verify['diagnostic_start'], start)
        self.assertEqual(verify['parameters'], candidate['parameters'])
        first = verify['first']
        for name in first:
            self.assertEqual(first[name], candidate[name])
        misses = self.replay(first)
        self.assertEqual(verify['repeat'], first)
        self.assertTrue(verify['repeat_identical'])
        control = verify['perturbation']
        self.assertEqual(control['parameters'], dict(verify['parameters'],
                         vth0=verify['parameters']['vth0'] + control['delta_vth0']))
        newly_failed = self.replay(control['measured']) - misses
        self.assertTrue({'P-S-01', 'P-S-02', 'P-L-01', 'P-L-02'} & newly_failed)
        self.assertTrue(control['detected'])
        self.assertEqual(verify['qualified'], bool(eligible) and not misses and all(
            c['verdict'] == 'PASS' for c in first['physical'].values()))

    def test_all_truncated_verification_path(self):
        plan = record('starts.json')
        results = record('results.json')['results']
        expected = record('verification.json')
        self.assertTrue(all(result['status'] == 'TRUNCATED' for result in results))
        defaults = {}
        plan['starts'][expected['diagnostic_start']]['defaults_sha256'] = hashlib.sha256(b'{}').hexdigest()
        lookup = Mock(return_value=defaults)
        evaluate = Mock(side_effect=[expected['first'], expected['repeat'], expected['perturbation']['measured']])
        verifier = self.driver['verify']
        with tempfile.TemporaryDirectory() as directory, patch.dict(verifier.__globals__, evaluate=evaluate):
            output = Path(directory)
            verifier(Mock(), output, plan, results, lookup)
            reproduced = json.loads((output / 'verification.json').read_bytes())
        lookup.assert_called_once_with(expected['diagnostic_start'])
        self.assertEqual(evaluate.call_count, 3)
        self.assertEqual(reproduced, expected)
        self.assertIsNone(reproduced['selected'])
        self.assertFalse(reproduced['qualified'])

    def test_absolute_row_report(self):
        with (DIRECTORY / 'rows.tsv').open() as stream:
            table = list(csv.DictReader((line for line in stream if not line.startswith('#')), delimiter='\t'))
        spec = nominal.target('p')
        measured = record('verification.json')['first']
        values = measured['measurements']
        expected = []
        for r in spec['nominal']:
            key = r['id']
            value, interval = values[key], r['acceptance']
            lo, hi = interval.get('min'), interval.get('max')
            if interval['kind'] == 'exact':
                lo = hi = interval['value']
            if interval['kind'] == 'relative_min':
                lo = float(Decimal(str(values[interval['reference']])) + Decimal(str(interval['offset'])))
            if 'ceiling' in interval:
                hi = min(hi, interval['ceiling'])
            if key.endswith(nominal.EDGE_ROWS):
                components = value
            elif key.endswith(nominal.OFF_ROWS):
                current = max(abs(value['Is_A']), value['floor_A'])
                components = {'source (floor applied)': current * 1e9 / r['condition']['W_um']}
            elif key.endswith(('-S-05', '-L-05')):
                linear, sat = (Decimal(str(values[key[:-2] + number])) for number in ('01', '02'))
                components = {'reported': value, 'from thresholds': float((linear - sat) * 1000 / Decimal('.95'))}
            else:
                components = {'value': value}
            for label, number in components.items():
                excess = number - lo if lo is not None and number < lo else 0.
                if hi is not None and number > hi:
                    excess = number - hi
                expected.append((key, label, r['unit'], number, lo, hi, excess,
                                 'FAIL' if key in measured['failed_rows'] else 'PASS'))
        actual = [(r['row'], r['component'], r['unit'], float(r['measurement']),
                   float(r['minimum']) if r['minimum'] else None, float(r['maximum']) if r['maximum'] else None,
                   float(r['signed_excess']), r['verdict']) for r in table]
        self.assertEqual(actual, expected)

    def test_all_nominal_physical_verdicts(self):
        plan = record('starts.json')
        verify = record('verification.json')
        self.assertEqual(plan['physical_exclusion'], EXCLUDED_CHECK)
        self.assertEqual(verify['physical_exclusion'], EXCLUDED_CHECK)
        self.assertEqual(tuple(plan['physical_residual_order']), PHYSICAL_NAMES)
        self.assertEqual(plan['residual_count'], plan['row_residual_count'] + len(PHYSICAL_NAMES))
        checks = verify['first']['physical']
        passed = {}
        for length in ('5e-08', '1e-06', '2e-06', '1e-05'):
            key = 'monotonic-' + length
            rule = checks[key]
            passed[key] = min(rule['minimum_dIs_dVg_step_A'], rule['minimum_dIs_dVd_step_A']) >= -rule['current_floor_A']
            key = 'source-drain-zero-' + length
            passed[key] = checks[key]['maximum_difference_A'] <= checks[key]['ceiling_A']
            key = 'gm-over-Is-' + length
            rule = checks[key]
            passed[key] = rule['maximum_per_V'] <= GM_LIMIT
            self.assertEqual(rule['excluded_abs_Vds_V'], 0)
            self.assertEqual(rule['included_abs_Vds_V'], [.005, 1.])
            self.assertGreaterEqual(rule['maximum_at_abs_Vds_V'], .005)
            self.assertLessEqual(rule['maximum_at_abs_Vds_V'], 1.)
            key = 'derivative-continuity-' + length
            passed[key] = checks[key]['maximum_relative_refinement_error'] <= .01
        passed['GATE-1'] = checks['GATE-1']['maximum_ceiling_ratio'] <= 1
        self.assertEqual(checks['GATE-1']['points'], 4 * 221**2)
        self.assertEqual(checks['GATE-1']['temperature_C'], 27)
        for key in ('OFF-1-S', 'OFF-1-L'):
            passed[key] = checks[key]['excess_nA'] <= checks[key]['ceiling_nA']
        key = 'injection-velocity'
        passed[key] = checks[key]['value_cm_s'] <= checks[key]['ceiling_cm_s']
        self.assertEqual({k: c['verdict'] for k, c in checks.items()},
                         {k: 'PASS' if ok else 'FAIL' for k, ok in passed.items()})

    def test_all_physical_checks_contribute_and_missing_checks_fail(self):
        objective = self.driver['physical_terms']
        passing = dict.fromkeys(PHYSICAL_NAMES, {'verdict': 'PASS'})
        self.assertEqual(objective(passing), dict.fromkeys(PHYSICAL_NAMES, 0.))
        failures = {
            'GATE-1': {'maximum_ceiling_ratio': 2.},
            'OFF-1': {'excess_nA': .32, 'ceiling_nA': .16},
            'injection-velocity': {'value_cm_s': 2e7, 'ceiling_cm_s': 1e7},
            'monotonic': {'minimum_dIs_dVg_step_A': -2e-15, 'minimum_dIs_dVd_step_A': 0.,
                          'current_floor_A': 1e-15},
            'gm-over-Is': {'maximum_per_V': 2 * GM_LIMIT},
            'derivative-continuity': {'maximum_relative_refinement_error': .02},
            'source-drain-zero': {'maximum_difference_A': 2e-15, 'ceiling_A': 1e-15},
        }
        for name in PHYSICAL_NAMES:
            with self.subTest(check=name):
                violated = next(details for prefix, details in failures.items() if name.startswith(prefix))
                checks = {**passing, name: {'verdict': 'FAIL', **violated}}
                self.assertEqual(objective(checks), {**dict.fromkeys(PHYSICAL_NAMES, 0.), name: 1.})
                del checks[name]
                with self.assertRaisesRegex(self.driver['MeasurementError'], 'check inventory'):
                    objective(checks)

    def test_gm_over_source_ignores_only_the_zero_drain_line(self):
        n = 221
        mesh = np.zeros((n, n, 7))
        mesh[:, :, 1] = -np.arange(n)[:, None] / 200
        mesh[:, :, 2] = -1e-12
        mesh[0, 82, 2] = -1e-10
        bench = Mock()
        measure = self.driver['gm_over_source']
        measure(bench, mesh.reshape(n*n, -1), 0, 5e-8)
        self.assertEqual(bench.check.call_args.args, ('gm-over-Is-5e-08', True))
        for drain in range(1, 201):
            with self.subTest(abs_Vds=drain / 200):
                mesh[drain, 82, 2] = -2e-12
                measure(bench, mesh.reshape(n*n, -1), 0, 5e-8)
                self.assertEqual(bench.check.call_args.args, ('gm-over-Is-5e-08', False))
                self.assertEqual(bench.check.call_args.kwargs['maximum_at_abs_Vds_V'], drain / 200)
                mesh[drain, 82, 2] = -1e-12
