# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the archived round 1 pMOS fit decisions."""
import csv
from decimal import Decimal
import hashlib
import json
import math
import runpy
import unittest

from models.fit.hvt import inputs, nominal
from models.fit.spice import Simulator
from tests.hvt_fit_fixture import ARCHIVED_INPUT_DIGESTS


ORIGINAL = 'models/fit/log/hvt/p'
DIRECTORY = inputs.ROOT / ORIGINAL / 'round-1'


def record(name):
    return json.loads((DIRECTORY / name).read_bytes())


class HvtPmosRoundOneReplayTests(unittest.TestCase):
    def test_inputs_and_observed_reads(self):
        inventory = record('inputs.json')
        hashes = inventory['sha256']
        reads = record('reads.json')
        self.assertEqual(reads['inputs_sha256'], hashlib.sha256((DIRECTORY / 'inputs.json').read_bytes()).hexdigest())
        archived = {f'{ORIGINAL}/{name}': DIRECTORY / name for name in
                    ('guard.py', 'fit.py', 'run.sh')}
        archived['models/fit/hvt/nominal.py'] = DIRECTORY.parent / 'round-2/as-run/nominal.py'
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
        self.assertEqual(reads['urls_read'], [])
        self.assertEqual(reads['electrical_inputs'], ['models/targets/hvt/pmos.json'])
        self.assertTrue(set(reads['python_opens_after_guard']) <= hashes.keys())
        lock = json.loads((inputs.ROOT / 'env/tools.lock.json').read_bytes())
        for package in ('numpy', 'scipy'):
            entry = next(item for item in lock['inputs'] if item['name'] == package)
            self.assertEqual(inventory['wheels'][package],
                             {k: entry[k] for k in ('version', 'filename', 'sha256')})

    def test_rebuild_default_derived_starts(self):
        driver = runpy.run_path(str(DIRECTORY / 'fit.py'))
        plan = record('starts.json')
        rows, bounds, fixed = driver['design'](nominal.target('p'))
        self.assertEqual(plan['bounds'], {k: list(v) for k, v in bounds.items()})
        self.assertEqual(plan['fixed'], {k: list(v) for k, v in fixed.items()})
        self.assertEqual(plan['wall_seconds_per_start'], 55 * 60)
        self.assertEqual(plan['cap'], 400)
        deck = Simulator(option='hvt').default_deck('p').encode()
        self.assertEqual(list(plan['starts']), ['S0', 'S1', 'S2'])
        for start, saved in plan['starts'].items():
            with self.subTest(start=start):
                self.assertEqual(hashlib.sha256(deck).hexdigest(), saved['deck_sha256'])
                self.assertEqual(saved['queried']['vth0'], -.7)
                self.assertEqual(saved['queried']['toxe'], 3e-9)
                self.assertEqual(saved['default_count'], 888)
                x = driver['starting_point'](start, saved['queried'], rows, bounds)
                card = driver['decode'](x, bounds, fixed, saved['queried']['epsrox'])
                self.assertEqual(card, saved['parameters'])

    def replay(self, data):
        scored = nominal.score('p', data['measurements'])
        self.assertEqual(data['failed_rows'], scored['failed_rows'])
        self.assertEqual(data['residuals'], scored['residuals'])
        self.assertAlmostEqual(data['loss'], math.fsum(x*x for x in scored['residuals']), places=10)
        return set(scored['failed_rows'])

    def test_selection_repeat_and_negative_control(self):
        plan = record('starts.json')
        results = record('results.json')['results']
        self.assertEqual([r['start'] for r in results], list(plan['starts']))
        for r in results:
            with self.subTest(start=r['start']):
                self.assertEqual(r['evaluations'], sum(r['calls_by_role'].values()))
                self.assertGreater(r['calls_by_role']['derivative'], 0)
                self.assertLessEqual(r['evaluations'], plan['cap'])
                if r['status'] == 'COMPLETED':
                    self.assertGreater(r['solver_status'], 0)
                    self.assertLess(r['wall_seconds'], plan['wall_seconds_per_start'])
                    self.replay(r)
        eligible = [r for r in results if r['status'] == 'COMPLETED' and math.isfinite(r['loss'])]
        selected = min(eligible, key=lambda r: r['loss'])
        verify = record('verification.json')
        self.assertEqual(verify['selected'], selected['start'])
        self.assertEqual(verify['parameters'], selected['parameters'])
        first = verify['first']
        for name in ('loss', 'measurements', 'residuals', 'failed_rows'):
            self.assertEqual(first[name], selected[name])
        misses = self.replay(first)
        self.assertEqual(verify['repeat'], first)
        self.assertTrue(verify['repeat_identical'])
        control = verify['perturbation']
        self.assertEqual(control['parameters'], dict(verify['parameters'],
                         vth0=verify['parameters']['vth0'] + control['delta_vth0']))
        newly_failed = self.replay(control['measured']) - misses
        self.assertTrue({'P-S-01', 'P-S-02'} <= newly_failed)
        self.assertTrue(control['detected'])
        self.assertEqual(verify['qualified'], not misses and all(
            c['verdict'] == 'PASS' for c in verify['physical'].values()))
        self.assertFalse(verify['qualified'])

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
        checks = record('verification.json')['physical']
        passed = {}
        for length in ('5e-08', '1e-06', '2e-06', '1e-05'):
            key = 'monotonic-' + length
            rule = checks[key]
            passed[key] = min(rule['minimum_dIs_dVg_step_A'], rule['minimum_dIs_dVd_step_A']) >= -rule['current_floor_A']
            key = 'source-drain-zero-' + length
            passed[key] = checks[key]['maximum_difference_A'] <= checks[key]['ceiling_A']
            key = 'gm-over-Is-' + length
            passed[key] = checks[key]['maximum_per_V'] <= 1.602176634e-19 / (1.380649e-23 * 300.15)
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
