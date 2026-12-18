# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise target isolation, candidate byte preservation, and a live parallel fit."""
from contextlib import contextmanager
from concurrent.futures import Future
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from models.fit import scoring
from tools import temp_autofit as autofit
from tools import temp_qualification_diag as diagnostics

FIT = [-40, 27, 85, 125]
HOLDOUT = [25, 40, 100]

def target_spec():
    # Project test values for a synthetic contract exercising the TC fitter.
    def rows(temperatures):
        return {str(temp): dict(vth_slope_range_v_per_c=[-2.5e-3, -0.15e-3], ioff_ratio_range=[0.001, 1000],
                                ion_monotonic_tt=True, vsat_zero_min_c=150) for temp in temperatures}
    return dict(schema_version=1, device='nfet_hvt', supply_v=1, length_nm=50, width_nm=1000,
        fit_temperatures_c=FIT.copy(), holdout_temperatures_c=HOLDOUT.copy(), param_bounds={'kt1': [-0.65, -0.43],
            'ute': [-5.0, -3.5]}, targets=rows(FIT), holdout_targets=rows(HOLDOUT))

def freeze(work, spec):
    raw = json.dumps(spec).encode('ascii')
    path = work / 'targets.json'
    path.write_bytes(raw)
    return path, sha256(raw).hexdigest()

def scratch():
    return TemporaryDirectory(prefix='v21-autofit-test-')

@contextmanager
def temporary_path():
    with scratch() as directory:
        yield Path(directory)

def passing_samples(temperatures):
    return {temp: dict(converged=True, returncode=0, error_summary='', ion_a=0.002 - temp * 5e-6,
                       ioff_a=(temp + 41) * 1e-10, vth_v=0.50 - temp * 0.001) for temp in temperatures}

def source_snapshot(root):
    # Git metadata may be unavailable. Snapshot the source tree, excluding local and generated files.
    ignored = {'build', 'logs', 'review', 'reviews', '.git'}
    files = {}
    for directory, dirs, names in os.walk(root):
        folder = Path(directory)
        if folder == root:
            dirs[:] = [name for name in dirs if name not in ignored and not name.startswith('.')]
            names = [name for name in names if name not in ignored]
        dirs[:] = [name for name in dirs if name != '__pycache__']
        for name in names + [name for name in dirs if (folder / name).is_symlink()]:
            path = folder / name
            if path.suffix != '.pyc':
                content = os.readlink(path) if path.is_symlink() else sha256(path.read_bytes()).digest()
                files[path.relative_to(root)] = (path.lstat().st_mode, content)
    return files

class TargetSpecTests(unittest.TestCase):
    def test_exact_hash_and_duplicate_json_keys(self):
        with scratch() as folder:
            path, digest = freeze(Path(folder), target_spec())
            self.assertEqual(autofit.load_target_spec(path, digest.upper())['target_spec_sha256'], digest)
            path.write_bytes(path.read_bytes() + b'\n')
            self.assertRaisesRegex(ValueError, 'SHA-256 mismatch', autofit.load_target_spec, path, digest)
            self.assertRaisesRegex(ValueError, '64 hexadecimal', autofit.load_target_spec, path, '')
            raw = path.read_bytes().replace(b'"kt1":', b'"kt1": [-0.5, -0.3], "kt1":')
            path.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, 'appears twice'):
                autofit.load_target_spec(path, sha256(raw).hexdigest())

    def test_each_grid_is_sorted_unique_finite_and_disjoint(self):
        for changes in (dict(holdout_temperatures_c=HOLDOUT + [125]), dict(fit_temperatures_c=[-40, 85, 125]),
                        dict(holdout_temperatures_c=[40, 25]), dict(holdout_temperatures_c=[25, 25.0]),
                        dict(holdout_temperatures_c=[False]), dict(holdout_temperatures_c=[float('inf')])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                autofit.validate_target_spec(target_spec() | changes)

    def test_empty_holdout_grid_is_refused(self):
        spec = dict(target_spec(), holdout_temperatures_c=[], holdout_targets={})
        self.assertRaisesRegex(ValueError, 'holdout_temperatures_c must be nonempty', autofit.validate_target_spec, spec)

    def test_forbidden_parameter_in_spec_and_writer(self):
        with temporary_path() as work:
            for key in ('vsat', 'vth0', 'lvsat', 'tnom', 'binunit', *diagnostics.VSAT_LENGTH_OFFSETS):
                with self.subTest(parameter=key):
                    spec = target_spec()
                    spec['param_bounds'][key] = [1, 2]
                    with self.assertRaisesRegex(ValueError, 'supported temperature coefficients'):
                        autofit.validate_target_spec(spec)
                    with self.assertRaisesRegex(ValueError, 'supported temperature coefficients'):
                        autofit.emit_candidate_library('nfet_hvt', {'kt1': -0.5, key: 1}, out=work, length_nm=50)
            self.assertEqual(list(work.iterdir()), [])

    def test_bad_numeric_bounds(self):
        for bounds in ([1, 1], [1, 0], [False, 1], [0, float('inf')], [float('nan'), 1], [0, 10**400], [0, '1']):
            with self.subTest(bounds=bounds), self.assertRaisesRegex(ValueError, 'kt1'):
                autofit.validate_target_spec(target_spec() | {'param_bounds': {'kt1': bounds}})

    def test_unobservable_body_bias_parameters_are_refused_in_spec_and_writer(self):
        with scratch() as folder:
            out = Path(folder) / 'candidate'
            for key in ('kt2', 'uc1'):
                with self.subTest(parameter=key):
                    spec = target_spec()
                    spec['param_bounds'][key] = [-1, 1]
                    message = f'{key} is unobservable at Vbs=0; requires body-bias targets'
                    self.assertRaisesRegex(ValueError, message, autofit.validate_target_spec, spec)
                    with self.assertRaisesRegex(ValueError, message):
                        autofit.emit_candidate_library('nfet_hvt', {'kt1': -0.5, key: 0}, out=out, length_nm=50)
            self.assertFalse(out.exists())

    def test_single_length_spec_refuses_kt1l_and_writer_accepts_it(self):
        spec = target_spec()
        spec['param_bounds']['kt1l'] = [-1e-8, 1e-8]
        message = 'kt1l is unobservable in single-length schema v1'
        self.assertRaisesRegex(ValueError, message, autofit.validate_target_spec, spec)
        with scratch() as folder:
            candidate = autofit.emit_candidate_library('nfet_hvt', {'kt1l': 2.5e-9}, out=folder, length_nm=50)
            source, _ = autofit._shipped_library('nfet_hvt')
            inserted = b'+ kt1l=2.5e-09\n'
            content = candidate.read_bytes()
            self.assertEqual(content.count(inserted), 1)
            self.assertEqual(content.replace(inserted, b''), source.read_bytes())

    def test_target_rows_are_validated_in_both_splits(self):
        for label, key in (('targets', '-40'), ('holdout_targets', '100')):
            for changes in (dict(vsat_zero_min_c=149), dict(vsat_zero_min_c=True), dict(ion_monotonic_tt=1),
                            dict(ss_ztc_policy='other'), dict(ioff_ratio_range=[0, 1]), dict(unknown=3),
                            dict(vth_slope_range_v_per_c=[1, 1])):
                spec = target_spec()
                spec[label][key].update(changes)
                with self.subTest(label=label, changes=changes), self.assertRaises(ValueError):
                    autofit.validate_target_spec(spec)
            spec = target_spec()
            spec[label][key + '.0'] = spec[label][key]
            self.assertRaisesRegex(ValueError, 'unexpected or repeated', autofit.validate_target_spec, spec)

    def test_ion_ratio_band_requires_positive_ordered_bounds_in_both_splits(self):
        for label, key in (('targets', '125'), ('holdout_targets', '100')):
            spec = target_spec()
            for bounds in ([0, 0.95], [-0.8, 0.95], [0.95, 0.8], [0.8, float('inf')]):
                with self.subTest(split=label, bounds=bounds):
                    spec[label][key]['ion_ratio_range'] = bounds
                    self.assertRaisesRegex(ValueError, 'ion_ratio_range', autofit.validate_target_spec, spec)
            spec[label][key]['ion_ratio_range'] = [0.8, 0.95]
            row = autofit.validate_target_spec(spec)[label][float(key)]
            self.assertEqual(row['ion_ratio_range'], (0.8, 0.95))

class CandidateLibraryTests(unittest.TestCase):
    def test_unselected_line_byte_change_blocks_emission(self):
        render = autofit._render_candidate
        def corrupt(base, model, params):
            candidate = render(base, model, params)
            start, end = autofit._model_body(candidate, model).span(2)
            body = candidate[start:end]
            self.assertIn(b'+ u0=', body)
            return candidate[:start] + body.replace(b'+ u0=', b'+  u0=', 1) + candidate[end:]
        with temporary_path() as out, patch.object(autofit, '_render_candidate', side_effect=corrupt):
            with self.assertRaisesRegex(ValueError, 'changed bytes outside the selected temperature parameters'):
                autofit.emit_candidate_library('nfet_hvt', {'kt1': -0.5}, out=out, length_nm=50)
            self.assertEqual(list(out.iterdir()), [])

    def test_deterministic_temperature_only_emission_for_both_libraries(self):
        for device, length, suffix in (('nfet_hvt', 50, 'models/lib/zpdk45_hvt.lib'),
                                       ('pfet_thkox', 180, 'models/fit/thkox/ac13/zpdk45_thkox.lib')):
            with self.subTest(device=device), temporary_path() as work:
                source, declaration = autofit._shipped_library(device)
                self.assertEqual(source.relative_to(autofit.qualification.ROOT).as_posix(), suffix)
                base = source.read_bytes()
                shipped = work / source.name
                shipped.write_bytes(base)
                params = {'at': 15000, 'kt1': -0.5, 'ute': -1.5}
                with patch.object(autofit, '_shipped_library', return_value=(shipped, declaration)):
                    first = autofit.emit_candidate_library(device, params, out=work / 'first', length_nm=length)
                    second = autofit.emit_candidate_library(
                        device, dict(reversed(list(params.items()))), out=work / 'second', length_nm=length)
                    with self.assertRaises(FileExistsError):
                        autofit.emit_candidate_library(device, params, out=first.parent, length_nm=length)
                content = first.read_bytes()
                self.assertEqual(first.name, f'{device}_v21_candidate.lib')
                self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o644)
                self.assertEqual(content, second.read_bytes())
                inserted = b'+ kt1=-0.5\n+ ute=-1.5\n+ at=15000\n'
                self.assertEqual(content.count(inserted), 1)
                self.assertEqual(content.replace(inserted, b''), base)
                self.assertEqual(list(first.parent.iterdir()), [first])
                self.assertEqual(source.read_bytes(), base)
                self.assertEqual(shipped.read_bytes(), base)
                audit = diagnostics.audit_model_temperature_params(first, declaration['spice_model'], length_nm=length)
                self.assertEqual(audit['unsupported_vsat_params'], {})
                self.assertGreater(audit['vsat_eff_m_s'], 0)
                self.assertEqual(audit['tnom'], 27)
                self.assertGreater(audit['t_vsat_zero_c'], 180)
                if device == 'pfet_thkox':
                    default = diagnostics.audit_model_temperature_params(shipped, device, length_nm=length)
                    self.assertAlmostEqual(default['t_vsat_zero_c'], 98.48, places=2)

    def test_existing_coefficient_is_updated_and_an_unsafe_candidate_is_discarded(self):
        with temporary_path() as work:
            first = autofit.emit_candidate_library('pfet_thkox', {'at': 15000, 'ute': -1.5}, out=work, length_nm=180)
            _, row = autofit._shipped_library('pfet_thkox')
            with patch.object(autofit, '_shipped_library', return_value=(first, row)):
                second = autofit.emit_candidate_library('pfet_thkox', {'at': 0}, out=work / 'updated', length_nm=180)
                with self.assertRaisesRegex(ValueError, 'below 150 C'):
                    autofit.emit_candidate_library('pfet_thkox', {'at': 33000}, out=work / 'failed', length_nm=180)
            self.assertEqual(second.read_bytes(), first.read_bytes().replace(b'+ at=15000\n', b'+ at=0\n'))
            self.assertEqual(list((work / 'failed').iterdir()), [])

    def test_version_query_is_pinned_and_single_threaded(self):
        banner = SimpleNamespace(stdout='** ngspice-44.2 : Circuit level simulation program')
        with patch.dict(os.environ, {'OMP_THREAD_LIMIT': '8'}), patch.object(
                autofit.subprocess, 'run', return_value=banner) as launch:
            autofit._pinned_ngspice()
            self.assertEqual(launch.call_args.kwargs['env']['OMP_THREAD_LIMIT'], '1')
            banner.stdout = 'ngspice-44.20'
            self.assertRaisesRegex(RuntimeError, 'ngspice 44.2', autofit._pinned_ngspice)

class FitScoringTests(unittest.TestCase):
    def test_derived_target_requires_a_finite_numeric_reference(self):
        for polarity in ('n', 'p'):
            prefix = polarity.upper()
            identifier, reference_id = f'{prefix}-L-02', f'{prefix}-L-01'
            row = next(row for row in scoring.targets(polarity) if row['id'] == identifier)
            cases = ({}, *({reference_id: value} for value in (
                True, float('nan'), float('inf'), -float('inf'), '0.35', Fraction(7, 20))))
            for reference in cases:
                with self.subTest(reference_id=reference_id, reference=reference):
                    measurements = {identifier: 0.35, **reference}
                    with self.assertRaisesRegex(ValueError, reference_id):
                        scoring.interval(row, measurements)
                    result = scoring.assess(row, measurements)
                    self.assertEqual(result['verdict'], 'FAIL')
                    self.assertEqual(result['residuals'], [scoring.MEASUREMENT_ERROR_RESIDUAL])
            result = scoring.assess(row, {identifier: 0.35, reference_id: 0.35})
            self.assertEqual((result['verdict'], result['residuals']), ('PASS', [0.0]))

    def test_exact_input_verdict_matches_the_row_residual(self):
        row = next(row for row in scoring.targets('n') if row['id'] == 'G-01')
        cases = ((1.5 + 1e-12, 'PASS', 0.0), (1.5 + 4e-12, 'FAIL', scoring.MEASUREMENT_ERROR_RESIDUAL))
        for value, verdict, residual in cases:
            with self.subTest(value=value):
                measurements = {'G-01': value}
                result = scoring.assess(row, measurements)
                self.assertEqual((result['verdict'], result['residuals']), (verdict, [residual]))
                self.assertEqual(scoring.row_residual(row, value, measurements), residual)

    def test_physical_residual_rejects_boolean_metrics_and_limits(self):
        cases = (
            ('GATE-1', {'maximum_ceiling_ratio': True}),
            ('source-drain-zero', {'maximum_difference_A': 1e-14, 'ceiling_A': True}),
            ('temperature-sign-S', {'slope_mV_K': False}),
            ('monotonic', {'minimum_dIs_dVg_step_A': True, 'minimum_dIs_dVd_step_A': 0, 'current_floor_A': 1}),
        )
        for name, metrics in cases:
            with self.subTest(name=name):
                check = {'verdict': 'FAIL', **metrics}
                self.assertEqual(scoring.physical_residual(name, check, 'n'), scoring.MEASUREMENT_ERROR_RESIDUAL)


class FitIsolationTests(unittest.TestCase):
    def test_interior_margin_preserves_inclusive_band_limits_and_strict_ion_order(self):
        for bounds, logarithmic in (((-2.5e-3, -0.15e-3), False), ((0.1, 10.0), True)):
            for endpoint in bounds:
                with self.subTest(bounds=bounds, endpoint=endpoint):
                    violation, residual = autofit._band_errors(endpoint, bounds, logarithmic=logarithmic)
                    self.assertEqual(violation, 0.0)
                    self.assertGreater(residual, 0.0)
        violation, residual = autofit._ordering_errors(1.0 + 1e-5, 1.0)
        self.assertEqual(violation, 0.0)
        self.assertGreater(residual, 0.0)
        self.assertGreater(autofit._ordering_errors(1.0, 1.0)[0], 0.0)

    def test_ion_ratio_band_is_scored_linearly_and_reported(self):
        spec = target_spec()
        spec['targets']['125']['ion_ratio_range'] = [0.8, 0.95]
        targets = autofit.validate_target_spec(spec)['targets']
        samples = passing_samples((27, 125))
        samples[27]['ion_a'] = 1.0
        audit = dict(at_eff_m_s=0, t_vsat_zero_c=None)
        for ratio, failures in ((0.5, ['ion_ratio_range']), (0.875, [])):
            with self.subTest(ratio=ratio):
                samples[125]['ion_a'] = ratio
                violations, _, (metric,) = autofit._target_metrics(samples, (125,), targets, audit)
                self.assertAlmostEqual(max(violations), max(0, 0.8 - ratio) / 0.95)
                self.assertEqual(metric['ion_ratio'], ratio)
                self.assertEqual(metric['failed_targets'], failures)
        _, _, (nominal,) = autofit._target_metrics(samples, (27,), targets, audit)
        self.assertEqual(nominal['ion_ratio'], 1.0)

    def test_ss_policy_fails_closed_with_tt_data(self):
        spec = target_spec()
        spec['targets']['125']['ss_ztc_policy'] = 'ztc_bounded'
        targets = autofit.validate_target_spec(spec)['targets']
        audit = dict(at_eff_m_s=0, t_vsat_zero_c=None)
        _, _, (metric,) = autofit._target_metrics(passing_samples((27, 125)), (125,), targets, audit)
        self.assertEqual(metric['failed_targets'], ['ss_ztc_policy'])

    def test_holdout_access_starts_after_seed_selection_and_each_temperature_is_simulated_once(self):
        cases = (((25, 40, 100), ()), ((40, 100), (25,)), ((100,), (25, 40)))
        for holdout, gate_only in cases:
            with self.subTest(holdout=holdout, gate_only=gate_only):
                self.check_fit_and_final_samples(holdout, gate_only)

    def check_fit_and_final_samples(self, holdout, gate_only):
        optimizing = False
        simulations = []
        fit_measure_temps, final_temps = tuple(sorted((*FIT, *gate_only))), tuple(sorted(FIT + HOLDOUT))
        target_metrics = autofit._target_metrics

        class GuardedTemperatures(tuple):
            def __iter__(self):
                if optimizing:
                    raise AssertionError('the optimizer accessed holdout temperatures')
                return super().__iter__()

        class GuardedSpec(dict):
            def __getitem__(self, key):
                if optimizing and key.startswith('holdout'):
                    raise AssertionError('the optimizer accessed holdout data')
                return super().__getitem__(key)

        def run_in_process(function, *args):
            nonlocal optimizing
            optimizing = True
            try:
                future = Future()
                future.set_result(function(*args))
                return future
            finally:
                optimizing = False

        def measure(probe, library, temperatures, directory):
            simulations.extend((optimizing, library.name, temp) for temp in temperatures)
            if optimizing:
                self.assertEqual(temperatures, fit_measure_temps)
                self.assertTrue(set(temperatures).isdisjoint(holdout))
            return passing_samples(temperatures)

        def score(samples, temperatures, targets, audit):
            self.assertEqual(tuple(sorted(samples)), fit_measure_temps if optimizing else final_temps)
            if optimizing:
                self.assertEqual(tuple(temperatures), tuple(FIT))
            return target_metrics(samples, temperatures, targets, audit)
        raw_spec = target_spec()
        raw_spec['holdout_temperatures_c'] = list(holdout)
        raw_spec['holdout_targets'] = {str(temp): raw_spec['holdout_targets'][str(temp)] for temp in holdout}
        spec = GuardedSpec(autofit.validate_target_spec(raw_spec), target_spec_sha256='0' * 64)
        spec['holdout_temperatures_c'] = GuardedTemperatures(spec['holdout_temperatures_c'])
        with scratch() as folder, patch.object(autofit, 'ProcessPoolExecutor') as pool, \
                patch.object(autofit, 'load_target_spec', return_value=spec), \
                patch.object(autofit, '_target_metrics', side_effect=score), \
                patch.object(autofit, '_measure', side_effect=measure), patch.object(autofit, '_pinned_ngspice'):
            pool.return_value.__enter__.return_value.submit.side_effect = run_in_process
            work = Path(folder)
            receipt = autofit.fit_temperature_params(work / 'unused.json', target_spec_sha256='0' * 64,
                                                     out=work, starts=2, max_nfev=1, jobs=2)
            # TRF moves an initial point on a bound slightly into the feasible region.
            self.assertAlmostEqual(spec['param_bounds']['kt1'][1], receipt['fitted_params']['kt1'], places=10)
            self.assertEqual(pool.call_args.kwargs['max_workers'], 2)
            self.assertEqual(pool.call_args.kwargs['mp_context'].get_start_method(), 'spawn')
            self.assertTrue(any(in_fit for in_fit, _, _ in simulations))
            candidate = 'nfet_hvt_v21_candidate.lib'
            self.assertEqual(tuple(temp for in_fit, name, temp in simulations if name == candidate and not in_fit),
                             final_temps)
            self.assertEqual([row['temperature_c'] for row in receipt['fit_metrics']], FIT)
            self.assertEqual([row['temperature_c'] for row in receipt['holdout_metrics']], list(holdout))
            self.assertEqual(receipt['gate_verdict']['metrics']['failed_temperatures_c'], [])
            simulations.clear()
            spec['holdout_targets'][100]['ioff_ratio_range'] = (5, 6)
            with self.assertRaisesRegex(ValueError, 'ioff_ratio_range'):
                autofit.fit_temperature_params(work / 'unused.json', target_spec_sha256='0' * 64,
                                               out=work / 'failed', starts=2, max_nfev=1, jobs=2)
            self.assertFalse((work / 'failed').exists())
            self.assertEqual(tuple(temp for in_fit, name, temp in simulations if name == candidate and not in_fit),
                             final_temps)

class FitPublicationTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(scratch()))
        self.path, self.digest = freeze(self.work, target_spec())
        self.pool = self.enterContext(patch.object(autofit, 'ProcessPoolExecutor'))
        self.enterContext(patch.object(autofit, '_pinned_ngspice'))
        self.measure = self.enterContext(patch.object(autofit, '_measure', side_effect=self.passing_measure))
        self.first = {'kt1': -0.5, 'ute': -4}
        self.out = self.work / 'output'

    @staticmethod
    def passing_measure(probe, library, temperatures, directory):
        return passing_samples(temperatures)

    def fit(self, *results):
        futures = []
        for result in results:
            future = Future()
            future.set_result(result)
            futures.append(future)
        self.pool.return_value.__enter__.return_value.submit.side_effect = futures
        return autofit.fit_temperature_params(self.path, target_spec_sha256=self.digest, out=self.out,
                                              starts=len(results), max_nfev=1)

    def test_exact_gate_pass_beats_tiny_violation_and_seed_breaks_ties(self):
        violation, _ = autofit._band_errors(1.0 + 1e-11, (0.5, 1.0))
        self.assertGreater(violation, 0)
        self.assertLess(violation, 1e-10)
        fail, worse = autofit._candidate_rank([violation], [0.0], 0), autofit._candidate_rank([0.0], [0.02], 1)
        late = autofit._candidate_rank([0.0], [0.01], 3)
        early = autofit._candidate_rank([0.0], [0.01], 2)
        self.assertEqual(fail, (1, violation, 0.0, 0))
        self.assertLess(fail, autofit._candidate_rank([2 * violation], [0.0], 0))
        receipt = self.fit((fail, dict(self.first, kt1=-0.53)), (worse, dict(self.first, kt1=-0.55)),
                           (late, dict(self.first, kt1=-0.54)), (early, self.first))
        self.assertEqual(receipt['fitted_params'], self.first)

    def test_nominal_dc_delta_limit_blocks_publication(self):
        for field in diagnostics.DC_FIELDS:
            with self.subTest(field=field):
                self.out = self.work / field
                def drift(probe, library, temperatures, directory):
                    samples = passing_samples(temperatures)
                    if library.name == 'nfet_hvt_v21_candidate.lib':
                        samples[27][field] *= 1 + 2e-9
                    return samples
                self.measure.side_effect = drift
                with self.assertRaisesRegex(ValueError, '27 C relative DC delta .* exceeds 1e-09'):
                    self.fit(((0, 0.0, 0.0, 0), self.first))
                self.assertFalse(self.out.exists())
        self.out = self.work / 'nominal'
        self.measure.side_effect = self.passing_measure
        self.assertEqual(self.fit(((0, 0.0, 0.0, 0), self.first))['nominal_27c_max_rel_delta'], 0)

    def test_gate_verdict_blocks_publication(self):
        for gate in (dict(status='fail', reasons=[]), dict(status='pass', reasons=['ion_nonmonotonic'])):
            with self.subTest(gate=gate), patch.object(diagnostics, 'evaluate_requalification_gate', return_value=gate):
                self.out = self.work / gate['status']
                with self.assertRaisesRegex(ValueError, 'candidate failed requalification'):
                    self.fit(((0, 0.0, 0.0, 0), self.first))
                self.assertFalse(self.out.exists())


def check_publication(folder):
    # The published 2.1 temperature files must be regular files that rebuild their pinned SHA256SUMS exactly.
    manifest = folder / 'SHA256SUMS'
    files = {path.relative_to(folder).as_posix(): path for path in folder.rglob('*') if path != manifest}
    rebuilt = ''.join(f'{sha256(path.read_bytes()).hexdigest()}  {name}\n'
                      for name, path in sorted(files.items()) if path.is_file()).encode('ascii')
    if any(path.is_symlink() for path in (folder, manifest, *files.values())) or manifest.read_bytes() != rebuilt:
        raise ValueError('publication files differ from their manifest')
    if sha256(rebuilt).hexdigest() != '4dfe8378cb9c9f6b9296b955fd1f4f2547ba1e4492e710aa86e5216d8064f38a':
        raise ValueError('publication manifest differs from its pinned SHA-256')


class PublishedArtifactTests(unittest.TestCase):
    def test_published_files_are_pinned_and_changes_are_rejected(self):
        published = autofit.qualification.ROOT / 'models/fit/v21_temp'
        check_publication(published)
        with scratch() as folder:
            copy = Path(shutil.copytree(published, Path(folder) / 'copy'))
            library, manifest = copy / 'zpdk45_thkox.lib', copy / 'SHA256SUMS'
            old = sha256(library.read_bytes()).hexdigest()
            library.write_bytes(library.read_bytes() + b'* changed\n')
            with self.assertRaisesRegex(ValueError, 'differ from their manifest'):
                check_publication(copy)
            manifest.write_text(manifest.read_text().replace(old, sha256(library.read_bytes()).hexdigest()))
            with self.assertRaisesRegex(ValueError, 'pinned SHA-256'):
                check_publication(copy)
            (copy / 'link').symlink_to(library.name)
            with self.assertRaisesRegex(ValueError, 'differ from their manifest'):
                check_publication(copy)

class LiveFitTests(unittest.TestCase):
    def test_pinned_parallel_hvt_fit_and_thick_oxide_convergence(self):
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('The live fit requires the pinned ngspice tool')
        root = autofit.qualification.ROOT
        build = root / 'build'
        build.mkdir(exist_ok=True)
        before = source_snapshot(root)
        with TemporaryDirectory(prefix='v21-autofit-smoke-', dir=build) as folder:
            work = Path(folder)
            spec = target_spec()
            # Keep the 27 C slope's next sample the same during optimization and final scoring.
            fit = sorted(FIT + [40])
            holdout = [temp for temp in HOLDOUT if temp != 40]
            spec['fit_temperatures_c'] = fit
            spec['holdout_temperatures_c'] = holdout
            spec['targets']['40'] = spec['holdout_targets'].pop('40')
            # Use a single emittable ute so the regression isolates movement in kt1.
            spec['param_bounds']['ute'] = [-4.200000000001, -4.199999999999]
            device, length = spec['device'], spec['length_nm']
            spice = autofit._pinned_ngspice()
            source, row = autofit._shipped_library(device)
            probe = autofit.Probe(device, row, spice, spec['supply_v'], length, spec['width_nm'])
            # Derive a narrow slope band around a feasible shifted candidate.
            shifted = autofit.emit_candidate_library(device, {'kt1': -0.53, 'ute': -4.2},
                                                     out=work / 'shifted', length_nm=length)
            shifted_samples = autofit._measure(probe, shifted, sorted(fit + holdout), shifted.parent)
            audit = diagnostics.audit_model_temperature_params(shifted, row['spice_model'], length_nm=length)
            self.assertEqual(diagnostics.evaluate_requalification_gate(
                device, audit, shifted_samples, supply_v=probe.supply_v)['status'], 'pass')
            shifted_fit = {temp: shifted_samples[temp] for temp in fit}
            fit_targets = autofit.validate_target_spec(spec)['targets']
            _, _, shifted_metrics = autofit._target_metrics(shifted_fit, fit, fit_targets, audit)
            for metric in shifted_metrics:
                temp, slope = metric['temperature_c'], metric['vth_slope_v_per_c']
                spec['targets'][str(temp)]['vth_slope_range_v_per_c'] = [slope - 2e-7, slope + 2e-7]
            bounds = autofit._emittable_bounds(autofit.validate_target_spec(spec)['param_bounds'])
            self.assertEqual(autofit._default_fraction('kt1', *bounds['kt1']), 1.0)
            default_kt1 = bounds['kt1'][1]
            start = autofit.emit_candidate_library(device, {'kt1': default_kt1, 'ute': -4.2},
                                                   out=work / 'start', length_nm=length)
            samples = autofit._measure(probe, start, fit, start.parent)
            audit = diagnostics.audit_model_temperature_params(start, row['spice_model'], length_nm=length)
            fit_targets = autofit.validate_target_spec(spec)['targets']
            _, _, start_metrics = autofit._target_metrics(samples, fit, fit_targets, audit)
            self.assertTrue(any('vth_slope_range_v_per_c' in metric['failed_targets'] for metric in start_metrics))
            path, digest = freeze(work, spec)
            out, temporary = work / 'hvt', work / 'scratch'
            temporary.mkdir()
            with patch.dict(os.environ, {'TMPDIR': str(temporary)}), patch('tempfile.tempdir', None):
                receipt = autofit.fit_temperature_params(path, target_spec_sha256=digest, out=out,
                                                         starts=2, max_nfev=6, jobs=2)
            self.assertEqual(list(temporary.iterdir()), [])
            self.assertGreater(abs(receipt['fitted_params']['kt1'] - default_kt1), 0.05)
            self.assertLessEqual(receipt['nominal_27c_max_rel_delta'], 1e-9)
            self.assertEqual(receipt['gate_verdict']['status'], 'pass')
            self.assertEqual(receipt['gate_verdict']['reasons'], [])
            self.assertEqual(receipt['target_spec_sha256'], digest)
            self.assertEqual(receipt['starts'], 2)
            self.assertEqual(receipt['max_nfev'], 6)
            self.assertEqual(receipt['tool_versions']['ngspice'], '44.2')
            self.assertEqual([row['temperature_c'] for row in receipt['fit_metrics']], fit)
            self.assertEqual([row['temperature_c'] for row in receipt['holdout_metrics']], holdout)
            for label in ('fit_metrics', 'holdout_metrics'):
                self.assertTrue(all(not row['failed_targets'] for row in receipt[label]))
            candidate, report = out / 'nfet_hvt_v21_candidate.lib', out / 'fit-receipt.json'
            source, _ = autofit._shipped_library('nfet_hvt')
            self.assertEqual(receipt['base_library_sha256'], sha256(source.read_bytes()).hexdigest())
            self.assertEqual(receipt['candidate_library_sha256'], sha256(candidate.read_bytes()).hexdigest())
            self.assertEqual(json.loads(report.read_bytes()), receipt)
            self.assertEqual(set(out.iterdir()), {candidate, report})
            device = 'pfet_thkox'
            source, row = autofit._shipped_library(device)
            shipped = work / source.name
            shipped.write_bytes(source.read_bytes())
            with patch.object(autofit, '_shipped_library', return_value=(shipped, row)):
                patched = autofit.emit_candidate_library(device, dict(kt1=-0.5, ute=-1.5, at=15000),
                                                         out=work / 'thkox', length_nm=180)
            probe = autofit.Probe(device, row, spice, row['nominal_v'], 180, 1000)
            temperatures = (27, 100, 125)
            results = {}
            for name, library in (('base', shipped), ('candidate', patched)):
                cases = work / name
                cases.mkdir()
                results[name] = autofit._measure(probe, library, temperatures, cases)
            for temp in (100, 125):
                self.assertFalse(diagnostics.dc_succeeded(results['base'][temp]))
                self.assertRegex(results['base'][temp]['error_summary'], diagnostics.VSAT_ABORT)
                self.assertTrue(diagnostics.dc_succeeded(results['candidate'][temp]), results['candidate'][temp])
            self.assertLessEqual(autofit._nominal_delta(results['candidate'], results['base'][27]), 1e-9)
        self.assertFalse(work.exists())
        self.assertEqual(source_snapshot(root), before)
