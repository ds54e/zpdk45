# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the nominal nMOS evidence against the frozen targets, without EDA."""
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

from models.fit.hvt import inputs, nominal
from models.fit.physical_oxide import validate_card
from models.fit.spice import Simulator
from tests.hvt_fit_fixture import ARCHIVED_INPUT_DIGESTS


ORIGINAL_LOG = inputs.ROOT / 'models/fit/log/hvt/n'
LOG = ORIGINAL_LOG / 'round-1'
SPEC = spec_from_file_location('hvt_n_round_1_solve', LOG / 'solve.py')
solve = module_from_spec(SPEC)
SPEC.loader.exec_module(solve)


def record(name):
    return tomllib.loads((LOG / name).read_text())


class NominalNmosFitTests(unittest.TestCase):
    def test_fit_inventory_and_reads(self):
        manifest = record('inputs.toml')
        reads = record('reads.toml')
        files = set(inputs.declared('n')) | {
            str((ORIGINAL_LOG / filename).relative_to(inputs.ROOT))
            for filename in ('solve.py', 'replay.py')}
        self.assertEqual(set(manifest['repo']), files)
        for name, digest in manifest['repo'].items():
            with self.subTest(name=name):
                if name in ARCHIVED_INPUT_DIGESTS:
                    self.assertEqual(ARCHIVED_INPUT_DIGESTS[name], digest)
                    continue
                path = inputs.ROOT / name
                if path.parent == ORIGINAL_LOG:
                    path = LOG / path.name
                if name == 'models/fit/hvt/nominal.py':
                    archived = (ORIGINAL_LOG / 'round-2/nominal-as-run.md').read_bytes()
                    contents = archived.split(b'```python\n', 1)[1].split(b'```\n', 1)[0]
                else:
                    contents = path.read_bytes()
                self.assertEqual(hashlib.sha256(contents).hexdigest(), digest)
        self.assertEqual(reads['urls'], [])
        self.assertEqual(set(reads['repo']['python_open']), files - {
            str((ORIGINAL_LOG / 'replay.py').relative_to(inputs.ROOT))})
        for label in ('prefix', 'system'):
            self.assertLessEqual(set(reads[label]['python_open']), set(manifest[label]))
        self.assertIn('bin/ngspice', manifest['prefix'])
        self.assertIn('usr/bin/python3.12', manifest['system'])
        lock = json.loads((inputs.ROOT / 'env/tools.lock.json').read_bytes())
        for name in ('numpy', 'scipy'):
            package = next(i for i in lock['inputs'] if i['name'] == name)
            self.assertEqual(manifest['wheels'][package['filename']], package['sha256'])

    def test_unlisted_reads_refused_during_import_and_execution(self):
        # Use harmless source files in a new directory. Run in a subprocess
        # because the kernel restriction intentionally lasts until process exit.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'ok.py').write_text('value = 4\n')
            (root / 'unlisted.py').write_text('value = 8\n')
            output = root / 'run'
            output.mkdir()
            probe = """
import sys
import runpy
from pathlib import Path
sys.path.insert(0, sys.argv[1])
restrict = runpy.run_path(sys.argv[3])['restrict']
root = Path(sys.argv[2])
sys.path.insert(0, str(root))
restrict([root / 'ok.py'], root / 'run', set())
import ok
assert ok.value == 4
try:
    import unlisted
except PermissionError:
    pass
else:
    raise AssertionError('unlisted import succeeded')
try:
    (root / 'unlisted.py').read_bytes()
except PermissionError:
    pass
else:
    raise AssertionError('unlisted execution read succeeded')
(root / 'run' / 'output').write_text('ok')
"""
            result = subprocess.run([sys.executable, '-ISB', '-c', probe, str(inputs.ROOT),
                                     tmp, str(LOG / 'replay.py')],
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((output / 'output').read_text(), 'ok')

    def test_default_derived_starts_and_selection(self):
        log = record('starts.toml')
        verify = record('verification.toml')
        deck = Simulator(option='hvt').default_deck('n')
        self.assertEqual(hashlib.sha256(deck.encode()).hexdigest(), log['default_deck_sha256'])
        self.assertEqual(log['objective_cap'], 400)
        self.assertEqual(log['wall_seconds'], 2700)
        self.assertEqual(log['bounds'], {k: list(v) for k, v in solve.DOMAIN.items()})
        _, starts = solve.prepare(log['defaults'])
        self.assertEqual([s['id'] for s in starts], ['S0', 'S1', 'S2'])
        self.assertEqual(set(log['start']), {s['id'] for s in starts})
        losses = {}
        for start in starts:
            end = log['start'][start['id']]
            self.assertEqual(end['seed'], start['seed'] or 'unperturbed')
            self.assertEqual(end['initial'], start['parameters'])
            self.assertLessEqual(1, end['final_evaluation'])
            self.assertLessEqual(end['final_evaluation'], end['evaluations'])
            self.assertLessEqual(end['evaluations'], log['objective_cap'])
            self.assertLess(end['wall_seconds'], log['wall_seconds'])
            self.assertEqual(end['status'], 'completed')
            validate_card(end['final'])
            for key, (lo, hi, _, _) in solve.DOMAIN.items():
                self.assertLessEqual(lo, end['final'][key])
                self.assertLessEqual(end['final'][key], hi)
            score = nominal.score('n', end['measurements'])
            loss = math.fsum(r*r for r in score['residuals'])
            self.assertTrue(math.isclose(loss, end['loss'], rel_tol=2e-15))
            self.assertEqual(score['failed_rows'], end['failed_rows'])
            losses[start['id']] = loss
        self.assertEqual(verify['selected'], min(losses, key=losses.get))
        self.assertAlmostEqual(verify['loss'], losses[verify['selected']])

    def test_repeat_and_threshold_control(self):
        data = record('verification.toml')
        selected = record('starts.toml')['start'][data['selected']]
        rows = data['row']
        spec = nominal.target('n')
        self.assertEqual(list(rows), [r['id'] for r in spec['nominal']])
        values = {k: r['value'] for k, r in rows.items()}
        self.assertEqual(values, selected['measurements'])
        self.assertEqual(values, {k: r['repeat'] for k, r in rows.items()})
        self.assertTrue(data['identical_to_fit'] and data['identical_repeat'])
        score = nominal.score('n', values)
        residuals = []
        for target in spec['nominal']:
            k = target['id']
            row = rows[k]
            self.assertEqual(row['criterion'], target['acceptance'])
            self.assertEqual(row['unit'], target['unit'])
            self.assertEqual(row['passed'], k not in score['failed_rows'])
            residuals.extend(row['residuals'])
        self.assertEqual(residuals, score['residuals'])
        self.assertEqual(data['failed_rows'], score['failed_rows'])
        control = {k: r['control'] for k, r in rows.items()}
        failed = nominal.score('n', control)['failed_rows']
        self.assertEqual(failed, data['control_failed'])
        self.assertEqual(data['threshold_control_V'], .12)
        card = selected['final']
        self.assertEqual(data['control_parameters'], {**card, 'vth0': card['vth0'] + .12})
        threshold_rows = {f'N-{g}-{i}' for g in ('S', 'L') for i in ('01', '02')}
        self.assertTrue((set(failed) - set(score['failed_rows'])) & threshold_rows)
        self.assertEqual(data['qualified'], not (score['failed_rows'] or data['failed_physical']))

    def test_physical_check_inventory_and_verdicts(self):
        data = record('verification.toml')
        checks = data['physical']
        expected = {}
        gate = checks['GATE-1']
        self.assertEqual(gate['points'], 3 * 4 * 221**2)
        expected['GATE-1'] = gate['maximum_ceiling_ratio'] <= 1
        for length in ('5e-08', '1e-06', '2e-06', '1e-05'):
            key = 'monotonic-' + length
            row = checks[key]
            expected[key] = min(row['minimum_dIs_dVg_step_A'],
                                row['minimum_dIs_dVd_step_A']) >= -row['current_floor_A']
            key = 'gm-over-Is-' + length
            expected[key] = checks[key]['maximum_per_V'] <= 1.602176634e-19/(1.380649e-23*300.15)
            key = 'derivative-continuity-' + length
            expected[key] = checks[key]['maximum_relative_refinement_error'] <= .01
            key = 'source-drain-zero-' + length
            expected[key] = checks[key]['maximum_difference_A'] <= checks[key]['ceiling_A']
        for key in ('OFF-1-S', 'OFF-1-L'):
            expected[key] = checks[key]['excess_nA'] <= checks[key]['ceiling_nA']
        key = 'injection-velocity'
        expected[key] = checks[key]['value_cm_s'] <= checks[key]['ceiling_cm_s']
        self.assertEqual(set(checks), set(expected))
        self.assertEqual({k: r['verdict'] for k, r in checks.items()},
                         {k: 'PASS' if passed else 'FAIL' for k, passed in expected.items()})
        self.assertEqual(set(data['failed_physical']), {k for k in expected if not expected[k]})
