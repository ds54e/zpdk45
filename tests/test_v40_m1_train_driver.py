# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0

from contextlib import nullcontext, redirect_stderr
import io
import json
import math
import os
from operator import setitem
from pathlib import Path
import stat
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np
from models.fit import v40_targets as targets
from models.fit import v40_train_driver as driver
from models.fit.holdout_vault import evaluate_holdout

def check_keys(value):
    if hasattr(value, 'items'):
        return all(key not in targets.EXCLUDED and check_keys(item) for key, item in value.items())
    return not isinstance(value, tuple) or all(map(check_keys, value))

class TrainingDriverTests(unittest.TestCase):
    def test_six_family_counts_and_exclusions(self):
        accessed, read = set(), targets.read_file

        def guarded(fd, name, **options):
            path = Path(os.readlink(f'/proc/self/fd/{fd}')) / name
            accessed.add(path)
            self.assertNotIn('holdout', str(path).lower())
            return read(fd, name, **options)
        with patch.object(targets, 'read_file', guarded):
            for family, count in zip(targets.FAMILIES, (36, 36, 29, 29, 491, 491), strict=True):
                loaded = targets.load_training_targets(family)
                self.assertEqual((len(loaded.rows), len({r['id'] for r in loaded.rows})), (count, count))
                self.assertTrue(check_keys(loaded.rows))
                for receipt in (r for group in loaded.exclusion_sha256s.values() for r in group):
                    self.assertRegex(receipt, r'^[0-9a-f]{64}$')
                if not family.endswith('_core'):
                    self.assertEqual([r['temperature_C'] for r in loaded.rows if r['kind'] == 'temperature'],
                                     [-40, -10, 27, 40, 70, 125])
                    self.assertEqual(len(loaded.exclusion_sha256s[f'v21_temp/{family}.json']), 2)
                if family.endswith('_thkox'):
                    ac = [r for r in loaded.rows if r['kind'] == 'ac13']
                    self.assertEqual({r['bias']['temperature_C'] for r in ac}, {25})
                    self.assertEqual(ac[0]['observables']['gm']['unit'], 'S')
                self.assertRaises(TypeError, setitem, loaded.rows[0], 'id', 'mutable')
                self.assertRaises(TypeError, setitem, loaded.sha256s, 'foreign.json', 'mutable')
        self.assertEqual(len(accessed), 12)

    def test_excluded_values_are_never_decoded(self):
        withheld = rb'{"sentinel": [1e9999, "unpaired \ud800", {"deep": [1, 2]}]}'
        raw = b'{"nested":[{"holdout_targets":' + withheld + b',"value":4}],"holdout":false}'
        with patch.object(targets.json, 'loads', wraps=json.loads) as decode:
            clean, hashes = targets.training_json(raw)
        self.assertEqual(clean, {'nested': [{'value': 4}]})
        self.assertEqual(hashes, (targets.digest(withheld), targets.digest(b'false')))
        self.assertTrue(all('sentinel' not in call.args[0] for call in decode.call_args_list))

    def test_holdout_paths_refused_before_read(self):
        with patch.object(targets, 'read_file', side_effect=AssertionError):
            for option in ('s3_dir', 's4_dir'):
                self.assertRaisesRegex(ValueError, 'holdout', targets.load_training_targets,
                                       'nfet_thkox', **{option: 'absent/Holdout/data'})
        with tempfile.TemporaryDirectory() as work:
            alias = Path(work) / 'training'
            alias.symlink_to(Path(work) / 'holdout', target_is_directory=True)
            self.assertRaisesRegex(ValueError, 'Symlink', targets.training_path, alias)

    def test_refit_restores_environment_and_allows_holdout(self):
        variables = ('ZPDK45_OPT_LOOP', 'OMP_THREAD_LIMIT')
        training = targets.TrainingTargets((), targets.freeze({}), targets.freeze({}))
        candidate = {'vsat': 1e5}
        defaults = {'dsub': 0.5, 'vsat': 1e5}
        outcome = ({}, {}, ())
        successful_fit = defaults, {}, ((0, 0), candidate, outcome, 0), []

        for prior in ((None, None), ('0', '8')):
            for fail in (False, True):
                with self.subTest(prior=prior, fail=fail), patch.dict(os.environ):
                    for key in variables:
                        os.environ.pop(key, None)
                    os.environ.update({key: value for key, value in zip(variables, prior)
                                       if value is not None})
                    with tempfile.TemporaryDirectory() as work:
                        vault = Path(work) / 'holdout'

                        def fit(*args):
                            self.assertEqual(tuple(os.environ.get(key) for key in variables), ('1', '1'))
                            with self.assertRaisesRegex(ValueError, 'sealed during optimization'):
                                evaluate_holdout(vault, 'test', candidate, dict)
                            if fail:
                                raise RuntimeError('fit failed')
                            return successful_fit

                        with (patch.object(driver, 'BinarySimulator', return_value=Mock(calls=0)),
                              patch.object(driver, 'TemporaryDirectory', return_value=nullcontext(work)),
                              patch.object(driver, 'optimize', side_effect=fit)):
                            args = ('nfet_core', 'single', 13, 1, training)
                            if fail:
                                with self.assertRaisesRegex(RuntimeError, 'fit failed'):
                                    driver.refit(*args)
                            else:
                                self.assertEqual(driver.refit(*args)['candidate_parameters'], candidate)
                        self.assertEqual(tuple(os.environ.get(key) for key in variables), prior)
                        self.assertFalse(vault.exists())
                        self.assertEqual(evaluate_holdout(vault, 'test', candidate, dict), candidate)

    def test_cube_split_is_stable_and_vault_contains_only_indices(self):
        with tempfile.TemporaryDirectory() as work:
            s3, s4, vault = (Path(work) / name for name in ('s3', 's4', 'vault'))
            for directory in (s3, s4):
                directory.mkdir()
            header = 'family,metric,temperature_C,W_nm,L_nm,VDS_V,target,min,max\n'
            (s3 / 'dc.csv').write_text(header + ''.join(
                f'nfet_core,id_A,{t},1000,50,1,1e-4,9e-5,1.1e-4\n' for t in range(10)))
            (s4 / 'noise.json').write_text(json.dumps({
                'family': 'nfet_core', 'metric': 'noise_psd_A2_Hz',
                'rows': [{'temperature_C': t, 'L_nm': 50 + t, 'target': 1e-20} for t in range(5)]}))
            with patch.object(targets, 'VAULT', vault):
                a = targets.load_training_targets('nfet_core', s3_dir=s3, s4_dir=s4)
                self.assertEqual(a, targets.load_training_targets('nfet_core', s3_dir=s3, s4_dir=s4))
            training = {row['id'] for row in a.rows if row['kind'] == 'cube'}
            self.assertEqual(len(training), 12)
            for stage, excluded in (('s3', 2), ('s4', 1)):
                path, = vault.glob(f'nfet_core-{stage}-*.json')
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                indices = json.loads(path.read_text())
                self.assertEqual(len(indices), excluded)
                self.assertTrue(training.isdisjoint(f'{source}:{index}' for source, index in indices))

    def test_binary_plot_preserves_complex_vectors_and_rejects_invalid_data(self):
        header = (b'Flags: complex\nNo. Variables: 2\nNo. Points: 1\nVariables:\n'
                  b'0 frequency frequency\n1 i(vd0) current\nBinary:\n')
        data = struct.pack('=4d', 1e6, 0, 3.2, -4.4)
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'test.raw'
            path.write_bytes(header + data)
            self.assertEqual(driver.read_raw(path)['i(vd0)'].tolist(), [3.2 - 4.4j])
            for bad in (header + data[:-8], header.replace(b'1 i(vd0) current', b'1') + data):
                path.write_bytes(bad)
                self.assertRaises(driver.MeasurementError, driver.read_raw, path)

    def test_physical_state_rejects_bad_injections(self):
        for family in targets.FAMILIES:
            ceiling = 1.6e5 if family.startswith('n') else 1e5
            driver.validate_parameters(family, dict(vsat=ceiling, capmod=2, xpart=0.5, dsub=0.55))
            for name, value in (('vsat', 709152.5), ('vsat', ceiling + 1), ('capmod', 1),
                                ('dsub', 1.451), ('xpart', 1.0), ('vsat', math.nan)):
                with self.subTest(family=family, name=name), self.assertRaises(ValueError):
                    driver.validate_parameters(family, {name: value})

    def test_two_bin_short_offset_joins_with_zero_derivative(self):
        seam, offset = driver.SEAM_M, driver.seam_offset
        step = seam * 1e-5
        card = driver.model_card('nfet_thkox', dict(binunit=1, short_delvto=0.2), 'ks3_2bin')
        for index in (1, 2):
            self.assertIn(f'.model candidate.{index}', card)
        self.assertEqual((offset(seam, 0.2), offset(seam + step, 0.2)), (0, 0))
        self.assertGreater(offset(seam - step, 0.2), 0)
        self.assertAlmostEqual(offset(seam - step / 2, 0.2) / offset(seam - step, 0.2), 0.25)

    def test_cli_guards_and_atomic_publication(self):
        with tempfile.TemporaryDirectory() as work, redirect_stderr(io.StringIO()):
            root = Path(work)
            alias = root / 'alias'
            alias.symlink_to(root, target_is_directory=True)
            args = ['--family', 'pfet_core', '--seed', '13', '--bin-mode', 'single', '--max-iter', '3', '--out']
            with patch.object(driver, 'load_training_targets', side_effect=AssertionError):
                for parent, mode in ((root, 0o777), (alias, 0o700)):
                    root.chmod(mode)
                    self.assertRaisesRegex(SystemExit, '^2$', driver.main,
                                           [*args, str(parent / 'result.json')])
                    self.assertFalse((parent / 'result.json').exists())
            out = root / 'candidate.json'
            with patch.object(driver, 'refit', return_value={'z': 1, 'a': 2}):
                self.assertEqual(driver.main([*args, str(out)]), 0)
            expected = '{\n  "a": 2,\n  "z": 1\n}\n'
            self.assertEqual(out.read_text(), expected)
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
            with patch.object(driver, 'refit', return_value={'z': math.nan}), self.assertRaises(SystemExit):
                driver.main([*args, str(out)])
            self.assertEqual(out.read_text(), expected)
            self.assertCountEqual(root.iterdir(), [alias, out])

    def test_signed_thick_oxide_fit_rejects_a_recrossing(self):
        rows = targets.load_training_targets('pfet_thkox').rows
        sim, sweep = Mock(family='pfet_thkox'), np.zeros((181, 8))
        sweep[:, 0] = -np.arange(181) * 0.01
        sweep[:, 3] = np.where(sweep[:, 0] > -0.55, 1e-7, 1e-6)
        sweep[:, 6] = sweep[:, 3] / 10
        sim.dc.return_value, sim.point.return_value = sweep, [0, 150e-6, 0, 0, 25e-6, 0]
        values = driver.thick_values(sim, {'toxe': 3e-9}, rows, 1)
        self.assertTrue(all(-0.60 <= values[f'P-TO-{i:02}'] <= -0.50 for i in (5, 6)))
        np.testing.assert_allclose([values['P-TO-07'], values['P-TO-08']], [-150, -25])
        sweep[56, 3], sweep[:, 6] = 1e-7, -sweep[:, 6]
        values = driver.thick_values(sim, {'toxe': 3e-9}, rows, 1)
        self.assertTrue({'P-TO-05', 'P-TO-06'}.isdisjoint(values))

    def test_temperature_deck_wiring_and_linear_threshold_at_full_supply(self):
        sim = driver.BinarySimulator('pfet_hvt', 'single', None)
        vg = -np.arange(501) * 0.002
        sweep = np.column_stack((vg, vg, np.full_like(vg, -1), np.where(vg >= -0.4, -1e-6, -3e-6),
                                 np.linspace(2e-9, 2e-4, vg.size), np.zeros_like(vg)))
        row = dict(temperature_C=27, W_nm=1000, L_nm=50, supply_V=1)
        with patch.object(sim, 'execute', return_value={'dc.dat': sweep}) as execute:
            self.assertEqual(driver.temperature_samples(sim, {}, [row])[27], (2e-9, 2e-4, 0.401))
        deck = execute.call_args.args[0]
        self.assertIn('\nvs0 s0 0 0\nm0 d0 g0 s0 s0 candidate ', deck)
        self.assertIn('\n.temp 27\nvg g 0 dc 0 ac 0\nvd d 0 dc -1 ac 0\n', deck)
        self.assertIn('\ndc vg 0 -1 -0.002\nwrdata dc.dat v(g) v(d) i(vs0) i(vd0) i(vg0)\n', deck)
        self.assertIn('\nm0 d0 g0 s0 0 candidate ', '\n'.join(sim.circuit('p', {}, [{'l': 50e-9}])))

    def test_ac_frequency_spread_and_exact_or_bounded_dc_verdicts(self):
        rows = [r for r in targets.load_training_targets('nfet_thkox').rows if r['kind'] == 'ac13'][:3]
        readings = {r['key'][-1]: dict(r['targets'], Cdb_on=r['targets']['Cdb']) for r in rows}
        for factors, passed in (((1, 1), True), ((0.9, 1.1), False)):
            for frequency, factor in zip((100_000, 1_000_000), factors, strict=True):
                readings[frequency]['gm'] *= factor
            scores = driver.score_ac13(rows, {rows[0]['key'][:-1]: readings})
            self.assertEqual([s.passed for s in scores.values()], [passed] * 3)
        hvt = targets.load_training_targets('nfet_hvt').rows[0]
        self.assertFalse(driver.hvt_residual(hvt, {'G-01': 1.500000000001}, {}).passed)
        core = next(r for r in targets.load_training_targets('pfet_core').rows if r['id'] == 'P-L-05')
        score = driver.core_residual(core, {'P-L-05': -8})
        self.assertEqual((score.passed, score.relative), (False, 8 / 15))
