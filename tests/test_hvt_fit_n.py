# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the nominal nMOS evidence and the W-141 bias restriction without EDA."""
import argparse
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import math
import os
from pathlib import Path
import py_compile
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import numpy as np

from models.fit.config import BOUNDS
from models.fit.hvt import inputs, nominal
from models.fit.log.hvt.n import solve
from models.fit.physical_oxide import validate_card
from models.fit.spice import MeasurementError, Simulator
from tests.hvt_fit_fixture import ARCHIVED_INPUT_DIGESTS, probe_bootstrap


LOG = inputs.ROOT / 'models/fit/log/hvt/n'
ROUND_2 = LOG / 'round-2'
HISTORICAL_NOMINAL = 'models/fit/hvt/nominal.py'
SPEC = spec_from_file_location('hvt_n_round_2_solve', ROUND_2 / 'solve.py')
round_2_solver = module_from_spec(SPEC)
SPEC.loader.exec_module(round_2_solver)
EXCLUDED_CHECK = 'gm-over-Is on Vds = 0 (W-141)'
LENGTHS = ('5e-08', '1e-06', '2e-06', '1e-05')
PHYSICAL_INVENTORY = {'GATE-1', 'OFF-1-S', 'OFF-1-L', 'injection-velocity'} | {
    f'{check}-{length}' for length in LENGTHS
    for check in ('monotonic', 'gm-over-Is', 'derivative-continuity', 'source-drain-zero')
}


def source_block(path):
    return path.read_bytes().split(b'```python\n', 1)[1].split(b'```\n', 1)[0]


class NominalNmosReplay:
    def record(self, name):
        return tomllib.loads((self.log / name).read_text())

    def test_fit_inventory_and_reads(self):
        manifest = self.record('inputs.toml')
        reads = self.record('reads.toml')
        local = {str((LOG / name).relative_to(inputs.ROOT)) for name in ('solve.py', 'replay.py')}
        self.assertEqual(set(manifest['repo']), set(inputs.declared('n')) | local)
        for name, digest in manifest['repo'].items():
            with self.subTest(name=name):
                self.assertEqual(self.input_digest(name), digest)
        self.assertEqual(reads['urls'], [])
        launcher = str((LOG / 'replay.py').relative_to(inputs.ROOT))
        self.check_bootstrap(manifest, reads, launcher)
        self.assertEqual(set(reads['repo']['python_open']), set(manifest['repo']) - {
            launcher})
        for label in ('prefix', 'system', 'runtime'):
            self.assertLessEqual(set(reads[label]['python_open']), set(manifest[label]))
        self.assertIn('bin/ngspice', manifest['prefix'])
        self.assertIn('usr/bin/python3.12', manifest['system'])
        lock = json.loads((inputs.ROOT / 'env/tools.lock.json').read_bytes())
        self.assertEqual(manifest['wheels'], {package['filename']: package['sha256']
                         for package in lock['inputs'] if package['name'] in {'numpy', 'scipy'}})

    def test_unlisted_reads_refused_during_import_and_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'ok.py').write_text('value = 4\n')
            (root / 'unlisted.py').write_text('value = 8\n')
            output = root / 'run'
            output.mkdir()
            probe = """
import runpy
import sys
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
                                     tmp, str(self.log / 'replay.py')],
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((output / 'output').read_text(), 'ok')

    def test_default_derived_starts_and_selection(self):
        log = self.record('starts.toml')
        sim = Simulator(option='hvt')
        deck = sim.default_deck('n')
        self.assertEqual(hashlib.sha256(deck.encode()).hexdigest(), log['default_deck_sha256'])
        self.assertEqual(log['objective_cap'], 400)
        self.assertEqual(log['wall_seconds'], 2700)
        self.assertEqual(log['tolerances'], self.solver.TOLERANCES)
        self.assertEqual(log['selection'], self.solver.SELECTION)
        self.assertEqual(log['excluded_check'], EXCLUDED_CHECK)
        self.assertEqual(log['bounds'], {k: list(v) for k, v in self.solver.DOMAIN.items()})
        for name in ('pdiblc1', 'pdiblc2', 'pigcd'):
            self.assertEqual(log['bounds'][name], list(BOUNDS[name]))
        _, starts = self.solver.prepare(log['defaults'])
        self.assertEqual([s['id'] for s in starts], ['S0', 'S1', 'S2'])
        self.assertEqual(list(log['start']), [s['id'] for s in starts])

        losses = {}
        for start in starts:
            name = start['id']
            end = log['start'][name]
            self.assertEqual(end['seed'], start['seed'] or 'unperturbed')
            self.assertEqual(end['initial'], start['parameters'])
            self.assertEqual(end['initial_coordinates'], start['x'])
            model = sim.circuit('n', start['parameters'], [{'l': 1e-6}])[1]
            for parameter in ('pdiblc1', 'pdiblc2', 'pigcd'):
                self.assertIn(f'\n+ {parameter}=', model)
            self.assertLessEqual(end['evaluations'], log['objective_cap'])
            self.assertIn(end['status'], ('completed', 'failed', 'truncated'))
            if end['status'] == 'completed':
                self.assertIn(end['solver_status'], (1, 2, 3, 4))
                self.assertLess(end['wall_seconds'], log['wall_seconds'])
                losses[name] = end['loss']

            if 'final' not in end:
                self.assertNotEqual(end['status'], 'completed')
                continue
            self.assertLessEqual(1, end['final_evaluation'])
            self.assertLessEqual(end['final_evaluation'], end['evaluations'])
            validate_card(end['final'])
            for key, (lo, hi, _, _) in self.solver.DOMAIN.items():
                self.assertLessEqual(lo, end['final'][key])
                self.assertLessEqual(end['final'][key], hi)
            score = self.objective_score(end['measurements'], end['physical'])
            self.assertEqual(score['residuals'], end['residuals'])
            self.assertEqual(score['loss'], end['loss'])
            self.assertEqual(score['failed_rows'], end['failed_rows'])
            self.assertEqual(score['failed_physical'], end['failed_physical'])

        verify = self.record('verification.toml')
        self.assertEqual(verify['selected'], min(losses, key=losses.get))
        self.assertEqual(verify['loss'], losses[verify['selected']])

    def test_selection_refuses_failed_truncated_and_nonfinite_starts(self):
        completed = {'id': 'S2', 'status': 'completed', 'loss': 1.1}
        rejected = [{'id': 'S0', 'status': 'failed', 'loss': 0.0},
                    {'id': 'S1', 'status': 'truncated', 'loss': 0.0},
                    {'id': 'S3', 'status': 'completed', 'loss': math.inf}]
        self.assertIsNone(self.solver.select(rejected))
        self.assertIs(self.solver.select([*rejected, completed, {**completed, 'id': 'S4'}]), completed)

    def test_derivative_calls_run_under_the_objective_cap(self):
        plan = self.record('starts.toml')
        fixed, starts = self.solver.prepare(plan['defaults'])
        measured = dict(loss=0., failed_rows=[], failed_physical=[],
                        residuals=[0.] * (25 + len(PHYSICAL_INVENTORY)))

        def jacobian_at_passing_iterate(objective, x, *, jac, **options):
            self.assertNotIn('callback', options)
            self.assertTrue(np.all(objective(x) == 0.))
            jac(np.array(x))
            self.fail('the derivative loop exceeded the objective cap')

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(self.solver, 'CAP', 2), \
             patch.object(self.solver, 'evaluate', return_value=measured) as evaluate, \
             patch.object(self.solver, 'least_squares', side_effect=jacobian_at_passing_iterate):
            result = self.solver.fit(Simulator(option='hvt'), plan['defaults'], fixed, starts[0],
                               Path(directory))
        self.assertEqual(evaluate.call_count, 2)
        self.assertEqual([call.kwargs for call in evaluate.call_args_list],
                         [self.objective_kwargs] * 2)
        self.assertEqual(result['evaluations'], 2)
        self.assertEqual(result['status'], 'truncated')
        self.assertEqual(result['cause'], 'CapReached')
        self.assertIsNone(self.solver.select([result]))

    def test_repeat_and_threshold_control(self):
        data = self.record('verification.toml')
        selected = self.record('starts.toml')['start'][data['selected']]
        self.assertEqual(selected['status'], 'completed')
        rows = data['row']
        spec = nominal.target('n')
        self.assertEqual(list(rows), [r['id'] for r in spec['nominal']])
        values = {k: r['value'] for k, r in rows.items()}
        self.assertEqual(values, selected['measurements'])
        self.assertEqual(values, {k: r['repeat'] for k, r in rows.items()})
        self.assertEqual(data['physical'], selected['physical'])
        self.assertEqual(data['physical'], data['physical_repeat'])
        self.assertTrue(data['identical_to_fit'] and data['identical_repeat'])
        measured = nominal.score('n', values)
        residuals = []
        for target in spec['nominal']:
            k = target['id']
            row = rows[k]
            self.assertEqual(row['criterion'], target['acceptance'])
            self.assertEqual(row['unit'], target['unit'])
            self.assertEqual(row['passed'], k not in measured['failed_rows'])
            residuals.extend(row['residuals'])
        self.assertEqual(residuals, measured['residuals'])
        self.assertEqual(data['failed_rows'], measured['failed_rows'])
        control = {k: r['control'] for k, r in rows.items()}
        failed = nominal.score('n', control)['failed_rows']
        self.assertEqual(failed, data['control_failed'])
        self.assertEqual(data['threshold_control_V'], .12)
        card = selected['final']
        self.assertEqual(data['control_parameters'], {**card, 'vth0': card['vth0'] + .12})
        threshold_rows = {f'N-{g}-{i}' for g in ('S', 'L') for i in ('01', '02')}
        new_failed = sorted((set(failed) - set(measured['failed_rows'])) & threshold_rows)
        self.assertTrue(new_failed)
        self.assertEqual(new_failed, data['control_new_threshold_failures'])
        self.assertEqual(data['qualified'], not (data['failed_rows'] or data['failed_physical']))

    def test_w141_excludes_only_the_zero_drain_line_from_gm_over_is(self):
        self.assertEqual(self.solver.EXCLUDED_CHECK, EXCLUDED_CHECK)
        bench = self.solver.NominalPhysical(None, 'n', {})
        mesh = np.zeros((221, 221, 22))
        mesh[:, :, 2] = 1e-9
        bench.meshes[27] = mesh.reshape(-1, 22)
        gate = np.arange(221)*.005
        # A steep line fails on its own. At Vds = 0 its slope is excluded.
        steep = 1e-12*np.exp(45*gate)
        mesh[0, :, 2] = steep
        mesh[201, :, 2] = steep  # Outside the existing |Vds| <= 1 V gm/Is bench.
        key = 'gm-over-Is-5e-08'

        def check():
            bench.check(key, False, maximum_per_V=50, current_floor_A=1e-15)
            return bench.checks[key]

        self.assertEqual(check()['verdict'], 'PASS')
        for index in (1, 100, 200):
            with self.subTest(positive_drain_line=index):
                mesh[index, :, 2] = steep
                result = check()
                self.assertEqual(result['verdict'], 'FAIL')
                self.assertEqual(result['peak_Vds_V'], index*.005)
                mesh[index, :, 2] = 1e-9

    def test_physical_check_inventory_margins_and_verdicts(self):
        data = self.record('verification.toml')
        self.assertEqual(data['excluded_check'], EXCLUDED_CHECK)
        checks = data['physical']
        self.assertEqual(set(checks), PHYSICAL_INVENTORY)
        self.assertEqual(set(self.solver.PHYSICAL_CHECKS), PHYSICAL_INVENTORY)
        expected = {}
        violations = {}
        gate = checks['GATE-1']
        self.assertEqual(gate['points'], 3 * 4 * 221**2)
        expected['GATE-1'] = gate['maximum_ceiling_ratio'] <= 1
        violations['GATE-1'] = {'maximum_ceiling_ratio': 2}
        for length in LENGTHS:
            key = 'monotonic-' + length
            row = checks[key]
            expected[key] = min(row['minimum_dIs_dVg_step_A'],
                                row['minimum_dIs_dVd_step_A']) >= -row['current_floor_A']
            violations[key] = {'minimum_dIs_dVg_step_A': -2*row['current_floor_A']}
            key = 'gm-over-Is-' + length
            row = checks[key]
            self.assertEqual(row['minimum_Vds_V'], .005)
            self.assertEqual(row['maximum_Vds_V'], 1)
            self.assertLessEqual(.005, row['peak_Vds_V'])
            self.assertLessEqual(row['peak_Vds_V'], 1)
            expected[key] = row['maximum_per_V'] <= 1.602176634e-19/(1.380649e-23*300.15)
            violations[key] = {'maximum_per_V': 2*self.solver.THERMAL_LIMIT}
            key = 'derivative-continuity-' + length
            expected[key] = checks[key]['maximum_relative_refinement_error'] <= .01
            violations[key] = {'maximum_relative_refinement_error': .02}
            key = 'source-drain-zero-' + length
            expected[key] = checks[key]['maximum_difference_A'] <= checks[key]['ceiling_A']
            violations[key] = {'maximum_difference_A': 2*checks[key]['ceiling_A']}
        for key in ('OFF-1-S', 'OFF-1-L'):
            expected[key] = checks[key]['excess_nA'] <= checks[key]['ceiling_nA']
            violations[key] = {'excess_nA': 2*checks[key]['ceiling_nA']}
        key = 'injection-velocity'
        expected[key] = checks[key]['value_cm_s'] <= checks[key]['ceiling_cm_s']
        violations[key] = {'value_cm_s': 2*checks[key]['ceiling_cm_s']}
        self.assertEqual({k: r['verdict'] for k, r in checks.items()},
                         {k: 'PASS' if passed else 'FAIL' for k, passed in expected.items()})
        self.assertEqual(set(data['failed_physical']), {k for k in expected if not expected[k]})

        values = {name: row['value'] for name, row in data['row'].items()}
        score = self.objective_score(values, checks)
        self.assertEqual(score['physical_residuals'], data['physical_residuals'])
        self.assertEqual(score['loss'], data['loss'])
        for name, change in violations.items():
            with self.subTest(check=name):
                incomplete = {k: v for k, v in checks.items() if k != name}
                with self.assertRaisesRegex(MeasurementError, 'physical check inventory'):
                    self.objective_score(values, incomplete)
                mutated = {**checks, name: {**checks[name], **change, 'verdict': 'FAIL'}}
                failed = self.objective_score(values, mutated)
                self.assertIn(name, failed['failed_physical'])
                self.assertAlmostEqual(failed['physical_residuals'][name], 1)
                self.assertNotEqual(failed['residuals'], score['residuals'])


class NominalNmosFitTests(NominalNmosReplay, unittest.TestCase):
    log = LOG
    solver = solve
    objective_kwargs = {'margin': .05}

    def test_fit_inventory_and_reads(self):
        manifest = self.record('inputs.toml')
        reads = self.record('reads.toml')
        launcher = str((LOG / 'replay.py').relative_to(inputs.ROOT))
        current = inputs.inventory(inputs.declared('n'), 'n')
        for path in (LOG / 'solve.py', LOG / 'replay.py'):
            current[str(path.relative_to(inputs.ROOT))] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(manifest['repo'], current)
        self.check_bootstrap(manifest, reads, launcher)
        self.assertEqual(reads['urls'], [])
        # The opens observed in the original optimization predate the
        # inductor contract. The current direct verification opens it.
        self.assertEqual(set(reads['repo']['python_open']), set(current) - {launcher, 'devices/ind_spiral.json'})
        self.assertIn('devices/ind_spiral.json', reads['remeasurement_data_opens'])
        for label in ('prefix', 'system', 'runtime'):
            self.assertLessEqual(set(reads[label]['python_open']), set(manifest[label]))
        self.assertIn('bin/ngspice', manifest['prefix'])
        self.assertIn('usr/bin/python3.12', manifest['system'])
        lock = json.loads((inputs.ROOT / 'env/tools.lock.json').read_bytes())
        self.assertEqual(manifest['wheels'], {t['filename']: t['sha256'] for t in lock['inputs']
                                             if t['name'] in {'numpy', 'scipy'}})

    def check_bootstrap(self, manifest, reads, launcher):
        self.assertEqual(reads['sha256_inventory'], 'inputs.toml')
        inventory = (self.log / reads['sha256_inventory']).read_bytes()
        self.assertEqual(reads['inventory_sha256'], hashlib.sha256(inventory).hexdigest())
        self.assertEqual(reads['launcher_sha256'], manifest['repo'][launcher])
        self.assertEqual(reads['bootstrap'], [launcher, f'{LOG.relative_to(inputs.ROOT)}/inputs.toml'])

    def test_replay_refuses_a_cache_with_valid_stale_bytecode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            argparse_source = Path(argparse.__file__)
            metadata = argparse_source.stat()
            marker = 'planted argparse bytecode ran'
            source = root / 'argparse.py'
            payload = f'raise RuntimeError({marker!r})\n'
            source.write_bytes(payload.encode().ljust(metadata.st_size, b' '))
            os.utime(source, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
            prefix = root / 'cache'
            bytecode = prefix / argparse_source.parent.relative_to(argparse_source.anchor) / (
                f'argparse.{sys.implementation.cache_tag}.pyc')
            bytecode.parent.mkdir(parents=True)
            py_compile.compile(str(source), cfile=str(bytecode), doraise=True,
                               invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)

            command = [sys.executable, '-ISB', '-X', f'pycache_prefix={prefix}']
            control = subprocess.run([*command, '-c', 'import argparse'],
                                     capture_output=True, text=True, timeout=10)
            self.assertNotEqual(control.returncode, 0)
            self.assertIn(marker, control.stderr)
            probe = subprocess.run([*command, str(LOG / 'replay.py'), '--polarity', 'n'],
                                   capture_output=True, text=True, timeout=10)
            self.assertNotEqual(probe.returncode, 0)
            self.assertIn('pycache_prefix=/dev/null', probe.stderr)
            self.assertNotIn(marker, probe.stderr)

    def test_replay_checks_launcher_before_importing_helpers(self):
        with tempfile.TemporaryDirectory() as directory:
            relative = LOG.relative_to(inputs.ROOT)
            location = Path(directory) / relative
            location.mkdir(parents=True)
            (location / 'replay.py').write_bytes((LOG / 'replay.py').read_bytes())
            (location / 'inputs.toml').write_text(
                f'[repo]\n"{relative}/replay.py" = "{"0" * 64}"\n')
            probe = subprocess.run([sys.executable, '-ISB', '-v', '-X', 'pycache_prefix=/dev/null',
                                    str(location / 'replay.py'), '--polarity', 'n'],
                                   capture_output=True, text=True, timeout=10)
            self.assertNotEqual(probe.returncode, 0)
            self.assertIn('changed replay launcher', probe.stderr)
            for name in ('argparse', 'pathlib', 'env.python_requirement'):
                self.assertNotIn(f"import '{name}'", probe.stderr)

    def test_replay_installs_landlock_before_optional_imports(self):
        with tempfile.TemporaryDirectory() as directory:
            probe = probe_bootstrap(directory, LOG / 'replay.py')
            self.assertEqual(probe.returncode, 0, probe.stderr)

    def test_replay_confinement_under_a_copied_interpreter(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment = root / 'venv'
            running = Path(sys.executable)
            python = environment / 'bin' / running.name
            python.parent.mkdir(parents=True)
            shutil.copy2(running, python)
            # Preserve the base stdlib location when the fast suite is itself in a venv.
            (environment / 'pyvenv.cfg').write_text(
                f'home = {Path(sys._base_executable).parent}\ninclude-system-site-packages = false\n')
            self.assertFalse(python.samefile(running))
            self.assertEqual(hashlib.sha256(python.read_bytes()).digest(),
                             hashlib.sha256(running.read_bytes()).digest())

            launcher = LOG / 'replay.py'
            confined = probe_bootstrap(root / 'confined', launcher, python=python)
            self.assertEqual(confined.returncode, 0, confined.stderr)

    def objective_score(self, values, checks):
        return solve.score(values, checks, margin=solve.OBJECTIVE_MARGIN)

    def test_limits_describe_w141_for_both_polarities(self):
        text = (inputs.ROOT / 'docs/limits.md').read_text()
        section = text.split('## Transconductance at zero drain bias\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn('At Vds = 0 there is no channel current.', section)
        self.assertIn('gate leakage, so the gm/Is check measures the gate-current response.', section)
        self.assertIn('nMOS and pMOS models both fail', section)
        self.assertIn('only this drain-bias line from the gm/Is check.', section)

    def test_objective_margin_keeps_frozen_edge_verdicts(self):
        plan = self.record('starts.toml')
        verification = self.record('verification.toml')
        self.assertEqual(plan['objective_margin'], .05)
        self.assertEqual(plan['objective_margin_reason'], solve.OBJECTIVE_MARGIN_REASON)
        self.assertTrue(plan['objective_margin_reason'])
        self.assertEqual(plan['acceptance_margin'], 0)
        self.assertEqual(plan['difference_step'], .001)
        values = {name: row['value'] for name, row in verification['row'].items()}
        values['N-S-09'] = 180
        checks = verification['physical']
        objective = self.objective_score(values, checks)
        acceptance = solve.score(values, checks)
        self.assertNotIn('N-S-09', acceptance['failed_rows'])
        self.assertEqual(objective['failed_rows'], acceptance['failed_rows'])
        self.assertEqual(objective['physical_residuals'], acceptance['physical_residuals'])
        self.assertNotEqual(objective['residuals'], acceptance['residuals'])

        values['N-S-09'] = 180.01
        self.assertIn('N-S-09', solve.score(values, checks)['failed_rows'])
        values['N-S-09'] = verification['row']['N-S-09']['value']
        self.assertEqual(solve.score(values, checks)['loss'], verification['acceptance_loss'])
        objective = self.objective_score(values, checks)
        self.assertEqual(objective['loss'], verification['loss'])
        self.assertEqual([r for row in verification['row'].values() for r in row['objective_residuals']],
                         objective['residuals'][:solve.ROW_RESIDUALS])

    def test_run_writes_plan_before_fitting_and_verifies_at_zero_margin(self):
        plan = self.record('starts.toml')
        verification = self.record('verification.toml')
        values = {name: row['value'] for name, row in verification['row'].items()}
        checks = verification['physical']
        control = {name: row['control'] for name, row in verification['row'].items()}
        chosen = plan['start'][verification['selected']]
        calls = []

        def finish_start(sim, defaults, fixed, start, folder):
            frozen = json.loads((folder.parent / 'starts.json').read_bytes())
            self.assertEqual(frozen['objective_margin'], .05)
            self.assertEqual(frozen['acceptance_margin'], 0)
            self.assertEqual(frozen['objective_margin_reason'], plan['objective_margin_reason'])
            self.assertEqual([s['id'] for s in frozen['starts']], ['S0', 'S1', 'S2'])
            calls.append(start['id'])
            if start['id'] != verification['selected']:
                return dict(id=start['id'], status='truncated', loss=0.,
                            cause='CapReached', evaluations=plan['objective_cap'])
            return dict(id=start['id'], status='completed', parameters=chosen['final'],
                        cause=chosen['termination'], evaluations=chosen['evaluations'],
                        values=values, physical=checks, **self.objective_score(values, checks))

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(solve, 'fit', side_effect=finish_start), \
             patch.object(solve, 'evaluate', wraps=solve.evaluate) as evaluate, \
             patch.object(solve, 'physical', return_value=checks), \
             patch.object(nominal, 'measure', side_effect=[values, values, control]), \
             patch('builtins.print'):
            output = Path(directory)
            qualified = solve.run(Simulator(option='hvt'), plan['defaults'], output)
            result = json.loads((output / 'verification/nominal.json').read_bytes())

        self.assertEqual(calls, ['S0', 'S1', 'S2'])
        self.assertEqual([call.kwargs.get('margin', 0) for call in evaluate.call_args_list], [0, 0])
        self.assertEqual(result['selected'], verification['selected'])
        self.assertEqual(result['measured']['loss'], verification['acceptance_loss'])
        self.assertEqual(result['objective_score']['loss'], verification['loss'])
        self.assertEqual(qualified, verification['qualified'])

    def test_qualification_gates(self):
        plan = self.record('starts.toml')
        verification = self.record('verification.toml')
        start = verification['selected']
        chosen = plan['start'][start]
        passing_values = {name: row['value'] for name, row in verification['row'].items()}
        passing_checks = verification['physical']
        shifted_values = {name: row['control'] for name, row in verification['row'].items()}
        failed_row = {**passing_values, 'N-S-09': 181.}
        different_values = {**passing_values, 'N-S-09': passing_values['N-S-09'] - .01}
        failed_check = {**passing_checks, 'GATE-1': dict(passing_checks['GATE-1'],
                        verdict='FAIL', maximum_ceiling_ratio=2.)}

        cases = (
            ('recorded pass', True, {}),
            ('failed row', False, dict(measured=failed_row)),
            ('failed physical check', False, dict(physical=failed_check)),
            ('different repeat', False, dict(repeat=different_values)),
            ('fit mismatch', False, dict(fit=different_values)),
            ('missed threshold fault', False, dict(control=failed_row)),
        )
        for case, expected, changes in cases:
            with self.subTest(case=case):
                measured = changes.get('measured', passing_values)
                repeat = changes.get('repeat', measured)
                fitted = changes.get('fit', measured)
                checks = changes.get('physical', passing_checks)
                control = changes.get('control', shifted_values)
                endpoint = dict(id=start, status='completed', parameters=chosen['final'],
                                cause=chosen['termination'], evaluations=chosen['evaluations'],
                                values=fitted, physical=checks, **self.objective_score(fitted, checks))
                results = [endpoint if name == start else
                           dict(id=name, status='truncated', cause='CapReached',
                                evaluations=plan['objective_cap']) for name in plan['start']]

                with tempfile.TemporaryDirectory() as directory, \
                     patch.object(solve, 'fit', side_effect=results), \
                     patch.object(solve, 'physical', return_value=checks), \
                     patch.object(nominal, 'measure', side_effect=[measured, repeat, control]), \
                     patch('builtins.print'):
                    output = Path(directory)
                    qualified = solve.run(Simulator(option='hvt'), plan['defaults'], output)
                    result = json.loads((output / 'verification/nominal.json').read_bytes())

                self.assertIs(qualified, expected)
                self.assertIs(result['qualified'], expected)


class Round2NominalNmosFitTests(NominalNmosReplay, unittest.TestCase):
    log = ROUND_2
    solver = round_2_solver
    objective_kwargs = {}

    def input_digest(self, name):
        if name in ARCHIVED_INPUT_DIGESTS:
            return ARCHIVED_INPUT_DIGESTS[name]
        if name == HISTORICAL_NOMINAL:
            return hashlib.sha256(source_block(ROUND_2 / 'nominal-as-run.md')).hexdigest()
        path = inputs.ROOT / name
        if path.parent == LOG:
            path = ROUND_2 / path.name
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def check_bootstrap(self, manifest, reads, launcher):
        actual = reads['as_run_bootstrap']
        original = source_block(self.log / actual['artifact'])
        self.assertEqual(hashlib.sha256(original).hexdigest(), actual['sha256'])
        replay_line = f'"{launcher}" = "{manifest["repo"][launcher]}"'
        recorded_line = f'"{launcher}" = "{actual["sha256"]}"'
        inventory = (self.log / 'inputs.toml').read_text()
        self.assertEqual(inventory.count(replay_line), 1)
        as_run_inventory = inventory.replace(replay_line, recorded_line)
        self.assertEqual(hashlib.sha256(as_run_inventory.encode()).hexdigest(),
                         actual['inventory_sha256'])

    def objective_score(self, values, checks):
        return self.solver.score(values, checks)
