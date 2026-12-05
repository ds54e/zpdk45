# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the shipped MOS temperature diagnostic and its fail-closed gate."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import combinations
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.models import qualification_matrix as qualification
from tools import v21_temp_qualification_diag as diagnostics

INSTALLED_THKOX = 'models/fit/thkox/ac13/zpdk45_thkox.lib'
THKOX_SHA256 = 'c8f96e4de5f7c25731c4b2243a8a4b70bf1e41731e1619331dd77af5a66ffd20'


class TemperatureParameterTests(unittest.TestCase):
    def test_shipped_temperature_parameters(self):
        for device, declaration in qualification.load_matrix()['devices'].items():
            with self.subTest(device=device):
                library = qualification.library_sources(
                    qualification.ROOT, device, 'tt', declaration['libraries']['tt'])[0]
                length = 180 if device.endswith('_thkox') else 50
                audit = diagnostics.audit_model_temperature_params(
                    library, declaration['spice_model'], length_nm=length)
                self.assertEqual(audit['tnom'], 27)
                self.assertGreater(audit['vsat'], 0)
                self.assertEqual(audit['unsupported_vsat_params'], {})
                self.assertEqual(audit['extra_bins'], [])
                if device.endswith('_core'):
                    self.assertGreater(audit['lint'], 0)
                    self.assertIsNone(audit['lvsat'])
                    self.assertEqual(audit['explicit_temp_param_count'], 4)
                    for field in ('kt1', 'kt1l', 'kt2', 'ute'):
                        self.assertIsNotNone(audit[field])
                else:
                    self.assertEqual(audit['explicit_temp_param_count'], 0)
                    for field in diagnostics.TEMPERATURE_PARAMS:
                        self.assertIsNone(audit[field])
                if device == 'pfet_thkox':
                    self.assertTrue(98.3 <= audit['t_vsat_zero_c'] <= 98.7)
                    self.assertAlmostEqual(audit['vsat'], 489303.84, places=2)
                    self.assertAlmostEqual(audit['lvsat'], -86660.14, places=2)
                    self.assertAlmostEqual(audit['vsat_eff_m_s'], 7858.6, delta=0.1)
                if device == 'nfet_thkox':
                    self.assertAlmostEqual(audit['vsat_eff_m_s'], 17627.4, delta=0.1)
                    self.assertAlmostEqual(audit['t_vsat_zero_c'], 187.3, delta=0.1)

    def test_tt_binning_and_omitted_values(self):
        with TemporaryDirectory() as work:
            path = Path(work) / 'probe.lib'
            path.write_text('.lib ss\n.model test.2 nmos (vsat=1 tnom=100)\n.endl ss\n'
                            '.LIB TT\n.MODEL test.1 NMOS (VSAT=100000\n'
                            '* + tnom=100\n+ lvsat=-1000 $ at=1\n+ )\n'
                            '.model other.2 nmos (kt1=-0.2)\n.endl tt\n', encoding='utf-8')
            audit = diagnostics.audit_model_temperature_params(path, 'test', length_nm=50)
            self.assertIsNone(audit['tnom'])
            self.assertIsNone(audit['at'])
            self.assertIsNone(audit['kt1'])
            self.assertEqual(audit['tnom_eff_c'], 27)
            self.assertEqual(audit['at_eff_m_s'], 33000)
            self.assertEqual(audit['vsat_eff_m_s'], 80000)
            self.assertAlmostEqual(audit['t_vsat_zero_c'], 27 + 80000 * 300.15 / 33000)
            self.assertEqual(audit['extra_bins'], [])

    def test_nonpositive_at_has_no_vsat_zero(self):
        with TemporaryDirectory() as work:
            path = Path(work) / 'probe.lib'
            path.write_text('.lib tt\n.model test nmos (vsat=100000 at=0)\n.endl tt\n', encoding='utf-8')
            audit = diagnostics.audit_model_temperature_params(path, 'test', length_nm=50)
            self.assertEqual(audit['at'], 0)
            self.assertEqual(audit['at_eff_m_s'], 0)
            self.assertIsNone(audit['t_vsat_zero_c'])

    def test_invalid_or_ambiguous_model_evidence_is_rejected(self):
        valid = '.lib tt\n.model test nmos (vsat=100000 kt1=-0.2)\n.endl tt\n'
        with TemporaryDirectory() as work:
            path = Path(work) / 'probe.lib'
            cases = (
                (valid.replace(' tt', ' ss'), r'\.lib tt'),
                (valid.replace('.endl tt', '.endl ss'), r'\.lib tt'),
                (valid + valid, r'\.lib tt'),
                (valid.replace('.model test', '.model other'), r'\.model test'),
                (valid.replace('.endl tt', '.model test.1 nmos (vsat=100)\n.endl tt'), r'\.model test'),
                (valid.replace('kt1=-0.2', 'kt1=NaN'), 'kt1'),
                (valid.replace('vsat=100000', 'vsat=inf'), 'vsat'),
                (valid.replace('kt1=-0.2', 'kt1=-1e999'), 'kt1'),
                (valid.replace('kt1=-0.2', 'kt1=wrong'), 'kt1'),
                (valid.replace('kt1=-0.2', 'kt1=-0.2 kt1=-0.3'), 'kt1'),
            )
            for text, error in cases:
                with self.subTest(text=text):
                    path.write_text(text, encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, error):
                        diagnostics.audit_model_temperature_params(path, 'test', length_nm=50)


class RequalificationGateTests(unittest.TestCase):
    def setUp(self):
        self.audit = dict(kt1=-0.2, ute=-1.5, vsat_eff_m_s=100000, t_vsat_zero_c=200)
        self.samples = {
            t: dict(converged=True, returncode=0, error_summary='', ion_a=0.002 - t * 5e-6,
                    ioff_a=(t + 41) * 1e-10, vth_v=0.50 - t * 0.001)
            for t in (-40, 24, 25, 27, 30, 40, 85, 100, 125)
        }

    def gate(self, baseline=None):
        return diagnostics.evaluate_requalification_gate('nfet_hvt', self.audit, self.samples,
                                                         supply_v=1.0, dc_baseline=baseline)

    def assert_reasons(self, *expected, baseline=None):
        result = self.gate(baseline)
        self.assertEqual(result['status'], 'fail' if expected else 'pass')
        self.assertEqual(result['reasons'], list(expected))
        self.assertEqual(result['gate_role'], 'necessary_diagnostic_screen_only')
        self.assertIs(result['provisional_thresholds_pending_spec'], True)
        self.assertIs(result['nominal_anchor_checked'], baseline is not None)
        return result['metrics']

    def test_healthy_candidate_and_inclusive_margin(self):
        self.assert_reasons()
        self.audit['t_vsat_zero_c'] = 150
        self.assert_reasons(baseline=self.samples[27].copy())
        self.audit['t_vsat_zero_c'] = None
        self.assert_reasons('vsat_margin_insufficient')
        for at in (0, -1000):
            with self.subTest(at=at), patch.dict(self.audit, at_eff_m_s=at):
                self.assert_reasons()

    def test_explicit_coefficients_must_be_finite(self):
        for field in ('kt1', 'ute'):
            for value in (None, float('nan'), float('inf'), True):
                with self.subTest(field=field, value=value), patch.dict(self.audit, {field: value}):
                    self.assert_reasons('missing_temp_params')

    def test_explicit_bsim4_defaults_are_rejected(self):
        for kt1, ute in ((-0.11, -1.5), (-0.109999, -1.500001), (-0.110001, -1.499999)):
            with self.subTest(kt1=kt1, ute=ute), patch.dict(self.audit, kt1=kt1, ute=ute):
                self.assert_reasons('unfitted_bsim4_defaults')
        with patch.dict(self.audit, kt1=-0.110002, ute=-1.5):
            self.assert_reasons()

    def test_either_zero_coefficient_is_rejected(self):
        for kt1, ute in ((0.0, 0.0), (0.0, -1.4), (-0.2, 0.0)):
            with self.subTest(kt1=kt1, ute=ute), patch.dict(self.audit, kt1=kt1, ute=ute):
                self.assert_reasons('degenerate_temp_params')

    def test_vsat_formula_fails_closed_for_unsupported_cards(self):
        model = '.lib tt\n.model test.1 nmos (vsat=100000 lvsat=-14000 kt1=-0.2 ute=-1.4\n+ {} )\n{}.endl tt\n'
        params = dict(lint=6e-10, wvsat=300, pvsat=100, lat=20000, wat=100, pat=100, tempmod=1)
        with TemporaryDirectory() as work:
            path = Path(work) / 'probe.lib'
            zeros = ' '.join(f'{key}=0' for key in (*params, 'xl', 'll', 'lw', 'lwl'))
            path.write_text(model.format(f'{zeros} binunit=1', ''), encoding='utf-8')
            self.audit = diagnostics.audit_model_temperature_params(path, 'test', length_nm=180)
            self.assertGreater(self.audit['t_vsat_zero_c'], 150)
            self.assert_reasons()
            for key, value in params.items():
                with self.subTest(key=key):
                    path.write_text(model.format(f'{key}={value}', ''), encoding='utf-8')
                    self.audit = diagnostics.audit_model_temperature_params(path, 'test', length_nm=180)
                    self.assertEqual(self.audit['unsupported_vsat_params'], {key: value})
                    self.assertEqual(self.audit['extra_bins'], [])
                    self.assertIsNone(self.audit['t_vsat_zero_c'])
                    self.assert_reasons('vsat_model_unsupported', 'vsat_margin_insufficient')
            path.write_text(model.format('', '.MODEL TEST.2 NMOS (VSAT=5000)\n'), encoding='utf-8')
            self.audit = diagnostics.audit_model_temperature_params(path, 'test', length_nm=180)
            self.assertEqual(self.audit['unsupported_vsat_params'], {})
            self.assertEqual(self.audit['extra_bins'], ['test.2'])
            self.assertIsNone(self.audit['t_vsat_zero_c'])
            self.assert_reasons('vsat_model_unsupported', 'vsat_margin_insufficient')

    def assert_unsupported_vsat_parameter(self, key, value, *, lvsat=-14000):
        with TemporaryDirectory() as work:
            path = Path(work) / 'probe.lib'
            path.write_text(f'.lib tt\n.model test nmos (vsat=100000 lvsat={lvsat} kt1=-0.2 ute=-1.4\n'
                            f'+ {key}={value})\n.endl tt\n', encoding='utf-8')
            self.audit = diagnostics.audit_model_temperature_params(path, 'test', length_nm=180)
        self.assertEqual(self.audit['unsupported_vsat_params'], {key: value})
        self.assertIsNone(self.audit['t_vsat_zero_c'])
        self.assert_reasons('vsat_model_unsupported', 'vsat_margin_insufficient')

    def test_vsat_formula_rejects_xl(self):
        self.assert_unsupported_vsat_parameter('xl', -1.2e-9)

    def test_vsat_formula_rejects_ll(self):
        self.assert_unsupported_vsat_parameter('ll', 1.08e-16)

    def test_vsat_formula_rejects_lw(self):
        self.assert_unsupported_vsat_parameter('lw', 6e-16)

    def test_vsat_formula_rejects_lwl(self):
        self.assert_unsupported_vsat_parameter('lwl', 1.08e-22)

    def test_vsat_formula_rejects_unsupported_binunit(self):
        for value, lvsat in ((2, -14000), (2, 0), (0, 0)):
            with self.subTest(binunit=value, lvsat=lvsat):
                self.assert_unsupported_vsat_parameter('binunit', value, lvsat=lvsat)

    def test_vsat_audit_detects_spice_assignments_without_equals(self):
        with TemporaryDirectory() as work:
            path = Path(work) / 'probe.lib'
            path.write_text('.lib tt\n.model at nmos (vsat=100000 lvsat=-14000 kt1=-0.2 ute=-1.4\n'
                            '+ tempmod 1 lint,6e-10 lat(20000))\n.endl tt\n', encoding='utf-8')
            self.audit = diagnostics.audit_model_temperature_params(path, 'at', length_nm=180)
            self.assertEqual(self.audit['unsupported_vsat_params'], dict(tempmod=1, lint=6e-10, lat=20000))
            self.assert_reasons('vsat_model_unsupported', 'vsat_margin_insufficient')

    def test_insufficient_or_invalid_vsat_margin(self):
        for field, value in (('t_vsat_zero_c', 140), ('t_vsat_zero_c', float('nan')),
                             ('vsat_eff_m_s', 0), ('vsat_eff_m_s', float('inf'))):
            with self.subTest(field=field, value=value), patch.dict(self.audit, {field: value}):
                self.assert_reasons('vsat_margin_insufficient')
        del self.audit['t_vsat_zero_c']
        self.assert_reasons('vsat_margin_insufficient')

    def test_nonconverged_or_missing_required_row(self):
        for changes in (dict(converged=False), dict(error_summary='DC aborted'), dict(returncode=1),
                        dict(vth_v=float('nan'))):
            with self.subTest(changes=changes), patch.dict(self.samples[100], changes):
                metrics = self.assert_reasons('convergence_failure', 'vth_slope_out_of_bounds', 'ion_nonmonotonic')
                self.assertEqual(metrics['failed_temperatures_c'], [100])
        for temperature in (40, 100):
            with self.subTest(missing=temperature):
                row = self.samples.pop(temperature)
                metrics = self.assert_reasons('convergence_failure', 'vth_slope_out_of_bounds', 'ion_nonmonotonic')
                self.assertEqual(metrics['failed_temperatures_c'], [temperature])
                self.samples[temperature] = row

    def test_nonconverged_extra_sample_at_end_of_grid_is_rejected(self):
        self.samples[123] = self.samples[125] | {'ion_a': self.samples[125]['ion_a'] + 1e-6}
        self.samples[124] = dict(converged=False, error_summary='DC aborted')
        metrics = self.assert_reasons('convergence_failure')
        self.assertEqual(metrics['failed_temperatures_c'], [124])

    def test_dc_limits_are_required_even_after_convergence(self):
        self.samples[100]['ioff_a'] = self.samples[100]['ion_a'] / 100
        metrics = self.assert_reasons('convergence_failure')
        self.assertEqual(metrics['failed_temperatures_c'], [100])

    def test_positive_high_temperature_threshold_slope(self):
        self.samples[125]['vth_v'] = self.samples[100]['vth_v'] + 0.005
        metrics = self.assert_reasons('vth_slope_out_of_bounds')
        self.assertGreater(metrics['vth_intervals_v_per_c'][-1]['slope'], 0)

    def test_sampled_ion_reversal_and_plateau(self):
        for factor in (1.01, 1.0):
            with self.subTest(factor=factor):
                self.samples[30]['ion_a'] = self.samples[27]['ion_a'] * factor
                self.assert_reasons('ion_nonmonotonic')

    def test_dense_one_degree_ion_rise_is_rejected(self):
        ion = self.samples[24]['ion_a']
        for t in range(24, 31):
            self.samples[t] = self.samples[24] | {'ion_a': ion * (1 + 0.005 * (t - 24) / 6),
                                                 'vth_v': 0.50 - t * 0.001}
        metrics = self.assert_reasons('ion_nonmonotonic')
        slopes = {(row['lo_c'], row['hi_c']): row['slope'] for row in metrics['ion_intervals_a_per_c']}
        for t in range(24, 29):
            self.assertGreater(slopes[t, t + 2], 0)

    def test_required_ion_pairs_are_checked_with_extra_samples(self):
        self.samples[39] = self.samples[40].copy()
        self.samples[40]['ion_a'] = self.samples[27]['ion_a'] + 1e-6
        self.samples[130] = self.samples[-40].copy()
        metrics = self.assert_reasons('ion_nonmonotonic')
        intervals = metrics['ion_intervals_a_per_c']
        pairs = {(row['lo_c'], row['hi_c']) for row in intervals}
        self.assertTrue(set(combinations(diagnostics.REQUIRED_TEMPERATURES, 2)) <= pairs)
        self.assertTrue(all(hi <= 125 for _, hi in pairs))
        self.assertEqual([(row['lo_c'], row['hi_c']) for row in intervals if row['slope'] >= 0], [(27, 40)])

    def test_leakage_must_be_strictly_increasing(self):
        self.samples[125]['ioff_a'] = self.samples[27]['ioff_a']
        self.assert_reasons('leakage_nonmonotonic')

    def test_nominal_anchor_drift_limits(self):
        for field, factor in (('ion_a', 1.02), ('ioff_a', 1.21)):
            with self.subTest(field=field):
                baseline = self.samples[27].copy()
                baseline[field] /= factor
                metrics = self.assert_reasons('nominal_anchor_drift', baseline=baseline)
                self.assertAlmostEqual(metrics['nominal_anchor_drift'][field], factor - 1)
        baseline = self.samples[27] | {'vth_v': self.samples[27]['vth_v'] - 0.006}
        self.assert_reasons('nominal_anchor_drift', baseline=baseline)
        self.assert_reasons('nominal_anchor_drift', baseline={})

    def test_nominal_anchor_allows_exact_limits(self):
        measured = self.samples[27]
        baseline = dict(ion_a=measured['ion_a'] / 1.01, ioff_a=measured['ioff_a'] / 1.20,
                        vth_v=measured['vth_v'] - 0.005)
        self.assert_reasons(baseline=baseline)


class DiagnosticReportTests(unittest.TestCase):
    def test_diagnostic_errors_reports_an_unexpected_extra_dc_failure(self):
        device = 'pfet_thkox'
        report = dict(
            param_audits={device: dict.fromkeys(diagnostics.TEMPERATURE_PARAMS)},
            requalification_gates={device: {'status': 'fail'}},
            pfet_thkox_collapse=dict(last_converged_c=98.4, first_abort_c=98.5, residual_c=0.02,
                                     vth_collapse_artifact=True,
                                     samples=[dict(temperature_c=98.5, vsat_ngspice_m_s=-2.44)]),
            pfet_thkox_nonmonotonicity=dict(detected=True, valley_c=24, peak_c=30, excursion_pct=2.7,
                                           ion_25_below_27=True),
            hvt_core_drift_comparison={'nfet_thkox_high_t_vth_sign_reversal': True},
        )
        samples = {device: {98.5: dict(converged=False, error_summary='expected Vsat abort')}}
        self.assertEqual(diagnostics.diagnostic_errors(report, samples), [])
        samples[device][110] = dict(converged=False, error_summary='unexpected DC abort')
        self.assertEqual(diagnostics.diagnostic_errors(report, samples), ['pfet_thkox at 110 C: unexpected DC abort'])

    def test_live_diagnostics(self):
        with (TemporaryDirectory() as out,
              patch.object(qualification, 'measure', wraps=qualification.measure) as measure):
            report = diagnostics.run_diagnostics(out=out)
            self.assertEqual(report, json.loads((Path(out) / 'report.json').read_text(encoding='utf-8')))
            self.assertEqual(sorted(path.name for path in Path(out).iterdir()), ['report.json'])
            cases = [call.args[1] for call in measure.call_args_list]
            self.assertEqual(len(cases), 52)
            self.assertEqual(len(set(cases)), len(cases))
            self.assertEqual(len({case.parent for case in cases}), 1)
            self.assertFalse(cases[0].parent.exists())

        self.assertEqual(report['probe_count'], 52)
        self.assertEqual(report['tool_versions'], {'ngspice': '44.2'})
        self.assertEqual(report['status'], 'pass', report['errors'])
        self.assertEqual(report['gate_role'], 'necessary_diagnostic_screen_only')
        self.assertIs(report['provisional_thresholds_pending_spec'], True)
        self.assertIs(report['nominal_anchor_checked'], False)
        for device in ('nfet_thkox', 'pfet_thkox'):
            self.assertEqual(report['probe_libraries'][device], dict(path=INSTALLED_THKOX, sha256=THKOX_SHA256))
        collapse = report['pfet_thkox_collapse']
        self.assertEqual(collapse['last_converged_c'], 98.4)
        self.assertEqual(collapse['first_abort_c'], 98.5)
        residual = abs(collapse['first_abort_c'] - collapse['t_vsat_zero_c'])
        self.assertAlmostEqual(collapse['residual_c'], residual)
        self.assertLessEqual(residual, 0.2)
        self.assertIs(collapse['vth_collapse_artifact'], True)
        rows = {row['temperature_c']: row for row in collapse['samples']}
        self.assertAlmostEqual(rows[98.4]['ion_a'] * 1e6, 0.911, places=3)
        self.assertAlmostEqual(rows[98.4]['vth_v'], 1.297, places=3)
        for temperature, vsat in ((98.5, -2.44415), (99, -57.4167), (100, -167.362), (125, -2915.99)):
            with self.subTest(temperature=temperature):
                row = rows[temperature]
                self.assertFalse(row['converged'])
                self.assertEqual(row['returncode'], 0)
                self.assertEqual(row['vsat_ngspice_m_s'], vsat)
                self.assertAlmostEqual(row['vsat_analytical_m_s'], vsat, delta=0.01)

        reversal = report['pfet_thkox_nonmonotonicity']
        self.assertIs(reversal['detected'], True)
        self.assertIs(reversal['ion_25_below_27'], True)
        self.assertEqual((reversal['valley_c'], reversal['peak_c']), (24.0, 30.0))
        self.assertGreater(reversal['excursion_pct'], 2.0)
        self.assertEqual([(row['lo_c'], row['hi_c']) for row in reversal['increasing_intervals_a_per_c']],
                         [(24, 25), (25, 27), (27, 30), (30, 40)])

        drift = report['hvt_core_drift_comparison']
        for device, comparison in drift['devices'].items():
            with self.subTest(device=device):
                self.assertEqual([row['temperature_c'] for row in comparison['samples']],
                                 [-40, 25, 27, 40, 85, 100, 125])
        self.assertAlmostEqual(drift['hvt_to_core_abs_slope_ratio']['nfet'], 0.35, delta=0.01)
        self.assertAlmostEqual(drift['hvt_to_core_abs_slope_ratio']['pfet'], 0.46, delta=0.01)
        self.assertIs(drift['nfet_thkox_high_t_vth_sign_reversal'], True)
        self.assertIsNone(drift['devices']['pfet_thkox']['vth_overall_mv_per_k'])
        self.assertIsNone(drift['devices']['pfet_thkox']['ion_125_to_27'])
        self.assertGreater(drift['devices']['nfet_thkox']['ioff_125_to_27'], 1)

        expected = {
            'nfet_core': [],
            'pfet_core': [],
            'nfet_hvt': ['missing_temp_params'],
            'pfet_hvt': ['missing_temp_params'],
            'nfet_thkox': ['missing_temp_params', 'vth_slope_out_of_bounds'],
            'pfet_thkox': ['missing_temp_params', 'vsat_margin_insufficient', 'convergence_failure',
                           'vth_slope_out_of_bounds', 'leakage_nonmonotonic', 'ion_nonmonotonic'],
        }
        self.assertEqual(report['requalification_gates'].keys(), expected.keys())
        for device, reasons in expected.items():
            with self.subTest(device=device):
                verdict = report['requalification_gates'][device]
                self.assertEqual(verdict['status'], 'fail' if reasons else 'pass')
                self.assertEqual(verdict['reasons'], reasons)
                self.assertEqual(verdict['gate_role'], 'necessary_diagnostic_screen_only')
                self.assertIs(verdict['provisional_thresholds_pending_spec'], True)
                self.assertIs(verdict['nominal_anchor_checked'], False)

    def test_cli_returns_one_for_failed_diagnostic_invariant(self):
        report = dict(status='fail', errors=['unexpected diagnostic verdict'])
        with (patch.object(diagnostics, 'run_diagnostics', return_value=report) as run,
              redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr):
            self.assertEqual(diagnostics.main(['--out', 'build/diagnostic']), 1)
        run.assert_called_once_with(out=Path('build/diagnostic'))
        self.assertIn('fail:', stdout.getvalue())
        self.assertIn(report['errors'][0], stderr.getvalue())
