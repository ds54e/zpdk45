# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the shipped MOS temperature diagnostic and its fail-closed gate."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import combinations
import math
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.models import qualification_matrix as qualification
from tools import temp_qualification_diag as diagnostics

INSTALLED_THKOX = 'models/fit/thkox/ac13/zpdk45_thkox.lib'
THKOX_SHA256 = 'c8f96e4de5f7c25731c4b2243a8a4b70bf1e41731e1619331dd77af5a66ffd20'


def audit_probe_library(work, text, *, length_nm, model='test'):
    path = Path(work) / 'probe.lib'
    path.write_text(text, encoding='utf-8')
    return diagnostics.audit_model_temperature_params(path, model, length_nm=length_nm)


def assert_diagnostic_screen(test, verdict, *, anchored=False):
    test.assertEqual(verdict['gate_role'], 'necessary_diagnostic_screen_only')
    test.assertIs(verdict['provisional_thresholds_pending_spec'], True)
    test.assertIs(verdict['nominal_anchor_checked'], anchored)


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
        work = self.enterContext(TemporaryDirectory())
        audit = audit_probe_library(work, '.lib ss\n.model test.2 nmos (vsat=1 tnom=100)\n.endl ss\n'
            '.LIB TT\n.MODEL test.1 NMOS (VSAT=100000\n' '* + tnom=100\n+ lvsat=-1000 $ at=1\n+ )\n'
            '.model other.2 nmos (kt1=-0.2)\n.endl tt\n', length_nm=50)
        for parameter in ('tnom', 'at', 'kt1'):
            self.assertIsNone(audit[parameter], parameter)
        for field, expected in (('tnom_eff_c', 27), ('at_eff_m_s', 33000), ('vsat_eff_m_s', 80000)):
            self.assertEqual(audit[field], expected)
        self.assertAlmostEqual(audit['t_vsat_zero_c'], 27 + 80000 * 300.15 / 33000)
        self.assertEqual(audit['extra_bins'], [])

    def test_nonpositive_at_has_no_vsat_zero(self):
        with TemporaryDirectory() as work:
            audit = audit_probe_library(work, '.lib tt\n.model test nmos (vsat=100000 at=0)\n.endl tt\n', length_nm=50)
            self.assertEqual(audit['at'], 0)
            self.assertEqual(audit['at_eff_m_s'], 0)
            self.assertIsNone(audit['t_vsat_zero_c'])

    def test_invalid_or_ambiguous_model_evidence_is_rejected(self):
        valid = '.lib tt\n.model test nmos (vsat=100000 kt1=-0.2)\n.endl tt\n'
        path = Path(self.enterContext(TemporaryDirectory())) / 'probe.lib'
        cases = ((valid.replace(' tt', ' ss'), r'\.lib tt'), (valid.replace('.endl tt', '.endl ss'), r'\.lib tt'),
            (valid + valid, r'\.lib tt'), (valid.replace('.model test', '.model other'), r'\.model test'),
            (valid.replace('.endl tt', '.model test.1 nmos (vsat=100)\n.endl tt'), r'\.model test'),
            (valid.replace('kt1=-0.2', 'kt1=NaN'), 'kt1'), (valid.replace('vsat=100000', 'vsat=inf'), 'vsat'),
            (valid.replace('kt1=-0.2', 'kt1=-1e999'), 'kt1'), (valid.replace('kt1=-0.2', 'kt1=wrong'), 'kt1'),
            (valid.replace('kt1=-0.2', 'kt1=-0.2 kt1=-0.3'), 'kt1'))
        for text, error in cases:
            with self.subTest(text=text):
                path.write_text(text, encoding='utf-8')
                with self.assertRaisesRegex(ValueError, error):
                    diagnostics.audit_model_temperature_params(path, 'test', length_nm=50)


class RequalificationGateTests(unittest.TestCase):
    def setUp(self):
        self.audit = dict(kt1=-0.2, ute=-1.5, vsat_eff_m_s=100000, t_vsat_zero_c=200)
        self.samples = {t: dict(converged=True,
                                returncode=0, error_summary='', ion_a=0.002 - t * 5e-6, ioff_a=(t + 41) * 1e-10,
                                vth_v=0.50 - t * 0.001) for t in (-40, 24, 25, 27, 30, 40, 85, 100, 125)}

    def gate(self, baseline=None):
        return diagnostics.evaluate_requalification_gate('nfet_hvt', self.audit, self.samples,
                                                         supply_v=1.0, dc_baseline=baseline)

    def assert_reasons(self, *expected, baseline=None):
        result = self.gate(baseline)
        self.assertEqual(result['status'], 'fail' if expected else 'pass')
        self.assertEqual(result['reasons'], list(expected))
        assert_diagnostic_screen(self, result, anchored=baseline is not None)
        return result['metrics']

    def test_healthy_candidate_and_inclusive_margin(self):
        self.assert_reasons()
        self.audit['t_vsat_zero_c'] = 150
        self.assert_reasons(baseline=self.samples[27].copy())  # legacy audit without an AT field
        with patch.dict(self.audit, at_eff_m_s=1000):
            self.assert_reasons('vsat_margin_insufficient')
            self.audit['t_vsat_zero_c'] = 150.5
            self.assert_reasons()
        self.audit['t_vsat_zero_c'] = None
        self.assert_reasons('vsat_margin_insufficient')
        with patch.dict(self.audit, at_eff_m_s=0):
            self.assert_reasons()

    def test_negative_at_checks_the_cold_end(self):
        # at < 0 puts the Vsat zero below Tnom: it must lie below -40 C with the same 25 C margin.
        for at, zero, reasons in ((-1000, -66, ()), (-1000, -65, ('vsat_margin_insufficient',)), (-1000, -64, ('vsat_margin_insufficient',)),
                                  (-6e5, -13.0, ('vsat_margin_insufficient',)), (-6e5, None, ('vsat_margin_insufficient',))):
            with self.subTest(at=at, zero=zero), patch.dict(self.audit, at_eff_m_s=at, t_vsat_zero_c=zero):
                self.assert_reasons(*reasons)
        with TemporaryDirectory() as work:
            text = '.lib tt\n.model test nmos (vsat=80000 at={})\n.endl tt\n'
            for at, expected in ((-6e5, 27 - 80000 * 300.15 / 6e5), (6e5, 27 + 80000 * 300.15 / 6e5)):
                audit = audit_probe_library(work, text.format(at), length_nm=50)
                self.assertAlmostEqual(audit['t_vsat_zero_c'], expected)
            audit = audit_probe_library(work, text.format(-6e5), length_nm=50)
            self.assertLess(audit['t_vsat_zero_c'], 27)
        self.assertTrue(diagnostics.vsat_margin_ok(0, None))
        self.assertFalse(diagnostics.vsat_margin_ok(float('nan'), 200))
        from tools import temp_autofit
        for at, zero, expected in ((-6e5, -13.0, False), (-1e3, -70.0, True), (-1e3, -65.0, False), (1e3, 200.0, True), (1e3, 150.0, False), (1e3, 100.0, False),
                                   (0.0, None, True)):
            with self.subTest(at=at, zero=zero):
                self.assertIs(temp_autofit._vsat_margin_ok(dict(at_eff_m_s=at, t_vsat_zero_c=zero), 150.0), expected)

    def test_vsat_margin_boundaries_use_the_signed_root(self):
        from tools import temp_autofit
        hot, cold = 150.0, -65.0
        cases = ((1e3, hot, False), (1e3, math.nextafter(hot, 0), False), (1e3, math.nextafter(hot, 1e9), True),
                 (-1e3, cold, False), (-1e3, math.nextafter(cold, 0), False), (-1e3, math.nextafter(cold, -1e9), True),
                 (-1e3, -64.99999999999999, False), (1e3, 149.99999999999997, False), (-1e3, math.inf, False),
                 (1e3, math.nan, False), (0.0, None, True), (None, 150.0, True), (None, 149.0, False),
                 (-261000.0, -65.0, False), (300150.0, 150.0, False))
        for at, zero, expected in cases:
            with self.subTest(at=at, zero=zero), patch.dict(self.audit, at_eff_m_s=at, t_vsat_zero_c=zero):
                self.assertIs(diagnostics.vsat_margin_ok(at, zero), expected)
                self.assertIs(temp_autofit._vsat_margin_ok(self.audit, 150.0), expected)
                self.assertEqual(self.gate()['status'], 'pass' if expected else 'fail')
                shortfall = diagnostics.vsat_shortfall_c(at, zero)
                self.assertEqual(shortfall is None or shortfall < 0 or (shortfall == 0 and at is None), expected)

    def test_exact_strict_limits_fail_gate_staging_and_scoring_on_real_cards(self):
        from tools import temp_autofit
        from tests.test_v21_temp_autofit import passing_samples, target_spec
        targets = temp_autofit.validate_target_spec(target_spec())['targets']
        text = '.lib tt\n.model test nmos (vsat={} at={})\n.endl tt\n'
        with TemporaryDirectory() as work:
            for vsat, at, root, message in ((80000, -261000, -65.0, 'cold margin'), (123000, 300150, 150.0, 'below 150 C')):
                audit = audit_probe_library(work, text.format(vsat, at), length_nm=50)
                with self.subTest(at=at):
                    # The float64 guard may step the reported zero one ulp toward Tnom; it never passes a limit.
                    self.assertAlmostEqual(audit['t_vsat_zero_c'], root, delta=1e-12)
                    self.assertFalse(diagnostics.vsat_margin_ok(at, root))
                    self.assertFalse(temp_autofit._vsat_margin_ok(audit, 150.0))
                    with patch.object(temp_autofit, '_write_synced'), patch.object(temp_autofit, '_render_candidate'), \
                            patch.object(temp_autofit, '_audit_candidate', return_value=audit):
                        with self.assertRaisesRegex(ValueError, message) as caught:
                            temp_autofit._stage_candidate(None, b'', 'test', {}, 50)
                    self.assertEqual(('150 C' in str(caught.exception)) and 'cold' not in str(caught.exception), at > 0)
                    _, _, (metric,) = temp_autofit._target_metrics(passing_samples((125,)), (125,), targets, audit)
                    self.assertIn('vsat_zero_min_c', metric['failed_targets'])
            for vsat, at in ((80000, -260999), (123000, 300149)):
                audit = audit_probe_library(work, text.format(vsat, at), length_nm=50)
                self.assertTrue(temp_autofit._vsat_margin_ok(audit, 150.0))
                with patch.object(temp_autofit, '_write_synced'), patch.object(temp_autofit, '_render_candidate'), \
                        patch.object(temp_autofit, '_audit_candidate', return_value=audit):
                    temp_autofit._stage_candidate(None, b'', 'test', {}, 50)
                _, _, (metric,) = temp_autofit._target_metrics(passing_samples((125,)), (125,), targets, audit)
                self.assertNotIn('vsat_zero_min_c', metric['failed_targets'])

    def test_tiny_finite_at_saturates_the_root_instead_of_failing(self):
        from tools import temp_autofit
        from tests.test_v21_temp_autofit import passing_samples, target_spec
        targets = temp_autofit.validate_target_spec(target_spec())['targets']
        text = '.lib tt\n.model test nmos (vsat={} at={})\n.endl tt\n'
        with TemporaryDirectory() as work:
            for at in (-1e-305, 1e-305, -5e-324, 5e-324):
                audit = audit_probe_library(work, text.format(80000, at), length_nm=50)
                with self.subTest(at=at):
                    self.assertTrue(math.isfinite(audit['t_vsat_zero_c']))
                    self.assertEqual(math.copysign(1.0, audit['t_vsat_zero_c']), math.copysign(1.0, at))
                    self.assertTrue(diagnostics.vsat_margin_ok(at, audit['t_vsat_zero_c']))
                    self.assertTrue(temp_autofit._vsat_margin_ok(audit, 150.0))
                    with patch.dict(self.audit, at_eff_m_s=at, t_vsat_zero_c=audit['t_vsat_zero_c']):
                        self.assert_reasons()
                    with patch.object(temp_autofit, '_write_synced'), patch.object(temp_autofit, '_render_candidate'), \
                            patch.object(temp_autofit, '_audit_candidate', return_value=audit):
                        temp_autofit._stage_candidate(None, b'', 'test', {}, 50)
                    _, _, (metric,) = temp_autofit._target_metrics(passing_samples((125,)), (125,), targets, audit)
                    self.assertNotIn('vsat_zero_min_c', metric['failed_targets'])
            # Genuinely bad cards stay rejected: non-positive Vsat, and a root exactly on a limit.
            self.assertFalse(diagnostics.vsat_margin_ok(1e-305, math.inf))
            self.assertFalse(diagnostics.vsat_margin_ok(-1e-305, -math.inf))
            for value in ('nan', 'inf'):
                with self.assertRaises(ValueError):
                    audit_probe_library(work, text.format(80000, value), length_nm=50)
            audit = audit_probe_library(work, text.format(-80000, -1e-305), length_nm=50)
            self.assertLess(audit['vsat_eff_m_s'], 0)
            with patch.dict(self.audit, vsat_eff_m_s=audit['vsat_eff_m_s'], at_eff_m_s=-1e-305, t_vsat_zero_c=audit['t_vsat_zero_c']):
                self.assert_reasons('vsat_margin_insufficient')
            audit = audit_probe_library(work, text.format(80000, 0), length_nm=50)
            self.assertIsNone(audit['t_vsat_zero_c'])

    def test_intermediate_product_overflow_keeps_the_representable_root(self):
        from tools import temp_autofit
        from tests.test_v21_temp_autofit import passing_samples, target_spec
        targets = temp_autofit.validate_target_spec(target_spec())['targets']
        text = '.lib tt\n.model test nmos (vsat={} at={})\n.endl tt\n'
        with TemporaryDirectory() as work:
            # Scaling Vsat and AT together keeps the root: -23.025 / 77.025 C fail, exact -65 / 150 C fail, huge margins pass.
            cases = ((1e306, -6e306, False), (1e306, 6e306, False), (3e307, -1.6e308, False), (3e307, 1.6e308, False),
                     (8e305, -2.61e306, False), (1.23e306, 3.0015e306, False),
                     (1e306, -1e300, True), (1e306, 1e300, True), (1e305, -1e-300, True),
                     # Roots exactly on a margin at other scales (the decimal root is exactly -65 / 150 C) must fail,
                     # while a genuinely adjacent root keeps the strict contract.
                     (40188.8, -131115.96, False), (65581.017, 160033.67685, False),
                     (1.2e307, -3.915e307, False), (5.166e307, 1.26063e308, False),
                     (5.992e305, -1.95489e306, False), (7.0848e305, 1.728864e306, False),
                     (80000, -261000, False), (123000, 300150, False),
                     (80000, -260999, True), (123000, 300149, True))
            for vsat, at, ok in cases:
                audit = audit_probe_library(work, text.format(vsat, at), length_nm=50)
                with self.subTest(vsat=vsat, at=at):
                    self.assertTrue(math.isfinite(audit['t_vsat_zero_c']))
                    self.assertEqual(diagnostics.vsat_margin_ok(at, audit['t_vsat_zero_c']), ok)
                    self.assertEqual(temp_autofit._vsat_margin_ok(audit, 150.0), ok)
                    with patch.dict(self.audit, at_eff_m_s=at, vsat_eff_m_s=vsat, t_vsat_zero_c=audit['t_vsat_zero_c']):
                        self.assert_reasons(*(() if ok else ('vsat_margin_insufficient',)))
                    _, _, (metric,) = temp_autofit._target_metrics(passing_samples((125,)), (125,), targets, audit)
                    self.assertEqual('vsat_zero_min_c' not in metric['failed_targets'], ok)
                    with patch.object(temp_autofit, '_write_synced'), patch.object(temp_autofit, '_render_candidate'), \
                            patch.object(temp_autofit, '_audit_candidate', return_value=audit):
                        if ok: temp_autofit._stage_candidate(None, b'', 'test', {}, 50)
                        else:
                            with self.assertRaises(ValueError): temp_autofit._stage_candidate(None, b'', 'test', {}, 50)
            exact = {(8e305, -2.61e306): -65.0, (1.23e306, 3.0015e306): 150.0, (40188.8, -131115.96): -65.0,
                     (65581.017, 160033.67685): 150.0, (1.2e307, -3.915e307): -65.0, (5.166e307, 1.26063e308): 150.0,
                     (5.992e305, -1.95489e306): -65.0, (7.0848e305, 1.728864e306): 150.0}
            for (vsat, at), root in exact.items():
                self.assertAlmostEqual(audit_probe_library(work, text.format(vsat, at), length_nm=50)['t_vsat_zero_c'], root, delta=1e-12)

    def test_tiny_finite_at_publishes_a_candidate_library(self):
        from tools import temp_autofit
        for at in (-1e-305, 1e-305):
            with self.subTest(at=at), TemporaryDirectory() as work:
                candidate = temp_autofit.emit_candidate_library('nfet_hvt', {'kt1': -0.5, 'at': at}, out=work, length_nm=50)
                audit = diagnostics.audit_model_temperature_params(candidate, 'nfet_hvt', length_nm=50)
                self.assertTrue(math.isfinite(audit['t_vsat_zero_c']))

    def test_binned_cancellation_decimal_length_and_float64_zero_fail_closed(self):
        from tools import temp_autofit
        from tests.test_v21_temp_autofit import passing_samples, target_spec
        targets = temp_autofit.validate_target_spec(target_spec())['targets']
        def deck(vsat, lvsat, at=None):
            lines = ['.lib tt', '.model dut nmos (', '+ level=54', '+ version=4.8', '+ tnom=27', '+ kt1=-0.2', '+ ute=-1.5',
                     '+ binunit=1', f'+ vsat={vsat}'] + ([] if lvsat is None else [f'+ lvsat={lvsat}'])
            return '\n'.join(lines + ([] if at is None else [f'+ at={at!r}']) + ['+ )', '.endl tt', ''])
        # (length nm, Vsat, LVSAT, AT, passes): cancellation of Vsat against the length bin term (simulator Vsat <= 0
        # at an operating end), the deck's decimal length 180.8 nm (roots exactly -65 / 150 C), and a float64 Vsat
        # that is already 0 at the 150 C limit although the decimal root lies just beyond it.
        cases = ((50, '-99999.9999999999782', '5000', -7.10513775e-11, False),
                 (50, '-99999.9999999999782', '5000', 5.31441197561e-11, False),
                 (50, '400000', '-19999.9999999999958', -2.7e-10, False),
                 (50, '400000', '-19999.9999999999958', 2e-10, False),
                 (180.8, '480000', '-72320', -261000.0, False), (180.8, '523000', '-72320', 300150.0, False),
                 (50, '123000.000000000016', None, 300150.0, False),
                 (180.8, '480000', '-72320', -260999.0, True), (180.8, '523000', '-72320', 300149.0, True))
        with TemporaryDirectory() as work:
            for length, vsat, lvsat, at, ok in cases:
                audit = audit_probe_library(work, deck(vsat, lvsat, at), length_nm=length, model='dut')
                source = Path(work) / 'source.lib'
                source.write_text(deck(vsat, lvsat), encoding='utf-8')
                with self.subTest(length=length, vsat=vsat, lvsat=lvsat, at=at):
                    zero = audit['t_vsat_zero_c']
                    self.assertEqual(diagnostics.vsat_margin_ok(at, zero), ok)
                    self.assertEqual(temp_autofit._vsat_margin_ok(audit, 150.0), ok)
                    if not ok: self.assertTrue(zero >= -65.0 if at < 0 else zero <= 150.0)
                    with patch.dict(self.audit, at_eff_m_s=at, vsat_eff_m_s=audit['vsat_eff_m_s'], t_vsat_zero_c=zero):
                        self.assert_reasons(*(() if ok else ('vsat_margin_insufficient',)))
                    _, _, (metric,) = temp_autofit._target_metrics(passing_samples((125,)), (125,), targets, audit)
                    self.assertEqual('vsat_zero_min_c' not in metric['failed_targets'], ok)
                    with patch.object(temp_autofit, '_shipped_library', return_value=(source, {'spice_model': 'dut'})):
                        if ok: self.assertTrue(temp_autofit.emit_candidate_library(
                            'nfet_hvt', {'at': at}, out=Path(work) / f'out{at}', length_nm=length).is_file())
                        else:
                            with self.assertRaises(ValueError):
                                temp_autofit.emit_candidate_library('nfet_hvt', {'at': at}, out=Path(work) / f'out{at}', length_nm=length)
            # The exact decimal length makes the roots land on the limits themselves.
            for vsat, at, root in (('480000', -261000, -65.0), ('523000', 300150, 150.0)):
                audit = audit_probe_library(work, deck(vsat, '-72320', at), length_nm=180.8, model='dut')
                self.assertLessEqual(abs(audit['t_vsat_zero_c'] - root), 1e-12)

    def test_ngspice_number_evaluation_matches_the_simulator_bit_for_bit(self):
        # Values read back from the pinned ngspice 44.2: digits accumulate as `(10 * m + char) - 48` and the scale is
        # applied once as pow(10, exponent), which differs from float() by an ulp and underflows long exponents to zero.
        for literal, expected in (('-19999.9999999999958', -20000.0), ('19999.9999999999958', 20000.0),
                                  ('1.00000000000000000000e-305', 0.0), ('4.509e-8', 4.5089999999999995e-08),
                                  ('0.1234567890123456789', 0.12345678901234568), ('50n', 5.000000000000000435e-08),
                                  ('400000', 400000.0), ('100000.00000000008', 100000.00000000007),
                                  ('2.5MEG', 2.5e6), ('1k', 1000.0), ('5.', 5.0), ('+.5', 0.5)):
            with self.subTest(literal=literal):
                self.assertEqual(diagnostics._ngspice_eval(literal), expected)
        for literal in ('', '-', 'e5', '1_0', '1e', '1x'):
            with self.subTest(literal=literal), self.assertRaises(ValueError):
                diagnostics._ngspice_eval(literal)

    def test_simulator_literal_rounding_cancellation_fails_closed(self):
        from tools import temp_autofit
        def deck(vsat, lvsat, at):
            return '\n'.join(['.lib tt', '.model dut nmos (', '+ level=54', '+ version=4.8', '+ tnom=27', '+ kt1=-0.2', '+ ute=-1.5',
                              '+ binunit=1', f'+ vsat={vsat}', f'+ lvsat={lvsat}', f'+ at={at!r}', '+ )', '.endl tt', ''])
        long_vsat = '72940.892396054386428508007547739211309208570152652305152873798827938425811865321485690549236733'
        long_lvsat = '-4061.154490695444604171570388938999045329301060890352197608178238641335128359038361070871'
        # (length nm, Vsat, LVSAT, AT, nominal Vsat positive, card passes). The pinned simulator parses every literal
        # with its own rounding: `l=45.09n` and long decimal spellings land an ulp from float(), so a cancelling card is
        # not positive there while a card a few ulps above zero can still be fine. The margin cases are nominally
        # positive and must fail on the root alone; the last three 45.09 nm rows must pass.
        cases = ((45.09, '100000.00000000002', '-4509', 0.0, False, False), (45.09, '100000.00000000003', '-4509', -7e-11, True, False),
                 (45.09, '100000.00000000003', '-4509', 5e-11, True, False), (45.09, '180000.000000000015', '-4509', -261000.0, True, False),
                 (45.09, '223000.000000000050', '-4509', 300150.0, True, False), (45.09, '100000', '-4509', 0.0, False, False),
                 (45.09, '100000.00000000008', '-4509', 0.0, True, True), (45.09, '180000.00000000014', '-4509', -261000.0, True, True),
                 (45.09, '223000.00000000015', '-4509', 300150.0, True, True), (45.09, '200000', '-4509', 0.0, True, True),
                 (45.09, '200000', '-4509', -100.0, True, True), (50, '-99999.9999999999782', '5000', 0.0, False, False),
                 (55.67733485688931, long_vsat, long_lvsat, 0.0, False, False), (55.67733485688931, long_vsat, long_lvsat, -1e-12, False, False),
                 (55.67733485688931, long_vsat, long_lvsat, 1e-12, False, False), (45.09, '1.00000000000000000000e-305', '0', 0.0, False, False),
                 (80, '128385.00000000012112345678901234567890123456789012', '-10270.8', 0.0, False, False),
                 (80, '128385.00000000012112345678901234567890123456789012', '-10270.8', -1e-11, False, False),
                 (80, '128385.00000000012112345678901234567890123456789012', '-10270.8', 1e-11, False, False),
                 (50, '618640.0000000008471234567890123456789012345678901234567', '0', -2018313.0, True, False),
                 (50, '100737.00000000013012345678901234567890123456789012345678901234567890123456789012345', '0', 245822.85, True, False),
                 (50, '100000', '0', 0.0, True, True), (50, '80000', '0', -260999.0, True, True), (50, '123000', '0', 300149.0, True, True))
        with TemporaryDirectory() as work:
            for index, (length, vsat, lvsat, at, nominal, ok) in enumerate(cases):
                audit = audit_probe_library(work, deck(vsat, lvsat, at), length_nm=length, model='dut')
                source = Path(work) / 'source.lib'
                source.write_text(deck(vsat, lvsat, 0.0), encoding='utf-8')
                with self.subTest(length=length, vsat=vsat[:30], lvsat=lvsat[:12], at=at):
                    if at == 0: self.assertIsNone(audit['t_vsat_zero_c'])
                    self.assertEqual(audit['vsat_eff_m_s'] > 0, nominal)
                    self.assertEqual(diagnostics.vsat_margin_ok(at, audit['t_vsat_zero_c']) and audit['vsat_eff_m_s'] > 0, ok)
                    with patch.dict(self.audit, at_eff_m_s=at, vsat_eff_m_s=audit['vsat_eff_m_s'], t_vsat_zero_c=audit['t_vsat_zero_c']):
                        self.assert_reasons(*(() if ok else ('vsat_margin_insufficient',)))
                    with patch.object(temp_autofit, '_shipped_library', return_value=(source, {'spice_model': 'dut'})):
                        if ok: self.assertTrue(temp_autofit.emit_candidate_library(
                            'nfet_hvt', {'at': at}, out=Path(work) / f'out{index}', length_nm=length).is_file())
                        else:
                            with self.assertRaises(ValueError):
                                temp_autofit.emit_candidate_library('nfet_hvt', {'at': at}, out=Path(work) / f'out{index}', length_nm=length)

    def test_wrapped_exponent_literals_fail_closed_in_audit_and_publication(self):
        from tools import temp_autofit
        from tests.test_v21_temp_autofit import passing_samples
        def deck(key, literal):
            fields = dict(vsat='100000', lvsat='0', at='0')
            fields[key] = literal
            return '\n'.join(['.lib tt', '.model dut nmos (', '+ level=54', '+ version=4.8', '+ tnom=27', '+ kt1=-0.2',
                              '+ ute=-1.5', '+ binunit=1', *(f'+ {name}={value}' for name, value in fields.items() if name != 'at' or value != '0'),
                              *([f'+ {key}={literal}'] if key not in fields else []), '+ )', '.endl tt', ''])
        # ngspice reads the exponent digits into a 32-bit int, so these wrap to small exponents (100000, -600000 ...)
        # while float() reads zero. Every one must be refused, for the AT, LVSAT and unsupported LAT terms alike.
        wrapped = (('at', '1e-4294967291'), ('at', '-1e-4294967291'), ('at', '-600000e-4294967296'), ('at', '600000e-4294967296'),
                   ('at', '-60000e-4294967295'), ('lvsat', '-1e-4294967291'), ('lvsat', '-5001e-4294967296'),
                   ('lat', '-30000e-4294967296'), ('at', '1e1000001'), ('at', '1e-' + '9' * 5000))
        controls = (('at', '-600000e-400'), ('at', '1e-400'), ('at', '-1e-305'), ('at', '0'), ('lvsat', '-1e-400'))
        samples = passing_samples(diagnostics.REQUIRED_TEMPERATURES)
        with TemporaryDirectory() as work:
            for index, (key, literal) in enumerate(wrapped + controls):
                ok = index >= len(wrapped)
                source = Path(work) / 'source.lib'
                source.write_text(deck(key, literal), encoding='utf-8')
                params = {'kt1': -0.2} if key == 'at' else {'at': 0.0}
                with self.subTest(key=key, literal=literal[:30]):
                    with patch.object(temp_autofit, '_shipped_library', return_value=(source, {'spice_model': 'dut'})):
                        if not ok:
                            with self.assertRaises(ValueError):
                                diagnostics.audit_model_temperature_params(source, 'dut', length_nm=50)
                            with self.assertRaises(ValueError):
                                temp_autofit.emit_candidate_library('nfet_hvt', params, out=Path(work) / f'out{index}', length_nm=50)
                            continue
                        audit = diagnostics.audit_model_temperature_params(source, 'dut', length_nm=50)
                        self.assertEqual(audit['unsupported_vsat_params'], {})
                        self.assertTrue(temp_autofit._vsat_margin_ok(audit, 150.0))
                        gate = diagnostics.evaluate_requalification_gate('dut', audit, samples, supply_v=1.0)
                        self.assertNotIn('vsat_margin_insufficient', gate['reasons'])
                        self.assertTrue(temp_autofit.emit_candidate_library(
                            'nfet_hvt', params, out=Path(work) / f'out{index}', length_nm=50).is_file())

    @staticmethod
    def write_vsat_deck(path, **fields):
        fields = dict(dict(tnom='27', vsat='100000', lvsat='0', at='0'), **fields)
        lines = ['.lib tt', '.model dut nmos (', '+ level=54', '+ version=4.8', '+ kt1=-0.2', '+ ute=-1.5', '+ binunit=1']
        path.write_text('\n'.join(lines + [f'+ {key}={value}' for key, value in fields.items()] + ['+ )', '.endl tt', '']),
                        encoding='utf-8')
        return path

    def test_nonpositive_nominal_kelvin_and_raw_exponent_bound_fail_closed(self):
        from tools import temp_autofit
        from tests.test_v21_temp_autofit import passing_samples
        samples = passing_samples(diagnostics.REQUIRED_TEMPERATURES)
        with TemporaryDirectory() as work:
            source = Path(work) / 'source.lib'
            with patch.object(temp_autofit, '_shipped_library', return_value=(source, {'spice_model': 'dut'})):
                for tnom in ('-300', '-273.15', '-273.15000000000001', '-1e9'):
                    with self.subTest(tnom=tnom):
                        self.write_vsat_deck(source, tnom=tnom, at='-100000')
                        with self.assertRaises(ValueError):
                            diagnostics.audit_model_temperature_params(source, 'dut', length_nm=50)
                        with self.assertRaises(ValueError):
                            temp_autofit.emit_candidate_library('nfet_hvt', {'kt1': -0.2}, out=Path(work) / 'out', length_nm=50)
                # 27 C passes with a negative AT; a nominal just above absolute zero is audited, and its Vsat zero is far below 150 C.
                self.write_vsat_deck(source, at='-100000')
                audit = diagnostics.audit_model_temperature_params(source, 'dut', length_nm=50)
                self.assertEqual(diagnostics.evaluate_requalification_gate('dut', audit, samples, supply_v=1.0)['status'], 'pass')
                self.assertTrue(temp_autofit.emit_candidate_library('nfet_hvt', {'kt1': -0.2}, out=Path(work) / 'ok', length_nm=50).is_file())
                self.write_vsat_deck(source, tnom='-273.14', at='100000')
                audit = diagnostics.audit_model_temperature_params(source, 'dut', length_nm=50)
                self.assertFalse(temp_autofit._vsat_margin_ok(audit, 150.0))
        # The raw exponent counts before the fractional digits are subtracted: 0.000...0e1000001 is refused, e1000000 is not.
        mantissa = '0.' + '0' * 1_000_000
        with self.assertRaises(ValueError):
            diagnostics._ngspice_eval(mantissa + 'e1000001')
        with self.assertRaises(ValueError):
            diagnostics._ngspice_eval('1e1000001')
        self.assertEqual(diagnostics._ngspice_eval(mantissa + 'e1000000'), 0.0)
        with TemporaryDirectory() as work:
            source = Path(work) / 'source.lib'
            self.write_vsat_deck(source, at=mantissa + 'e1000001')
            with self.assertRaises(ValueError):
                diagnostics.audit_model_temperature_params(source, 'dut', length_nm=50)
            self.write_vsat_deck(source, at=mantissa + 'e1000000')
            self.assertIsNone(diagnostics.audit_model_temperature_params(source, 'dut', length_nm=50)['t_vsat_zero_c'])

    def test_subnormal_coefficients_use_the_first_float64_zero(self):
        from tools import temp_autofit
        from tests.test_v21_temp_autofit import passing_samples
        samples = passing_samples(diagnostics.REQUIRED_TEMPERATURES)
        # Decaying subnormal AT, VSAT and LVSAT lose whole units at every step, so the float64 zero sits far inside the
        # analytical one (177.0 C -> 102.0 C, 150.0 C -> 139.6 C, -65.0 C -> -48.0 C).
        rejected = ((400, '3e-323', '-1e-323', '1e-323', 102.0375), (50, '1e-323', '0', '2e-323', 139.55625),
                    (50, '1e-323', '0', '-3e-323', -48.0375))
        controls = ((50, '100000', '0', '-3e-323'), (50, '100000', '0', '2e-323'), (50, '100000', '0', '0'),
                    (50, '80000', '0', '-260999'), (50, '123000', '0', '300149'))
        with TemporaryDirectory() as work:
            source = Path(work) / 'source.lib'
            with patch.object(temp_autofit, '_shipped_library', return_value=(source, {'spice_model': 'dut'})):
                for index, (length, vsat, lvsat, at, expected) in enumerate(rejected):
                    with self.subTest(vsat=vsat, at=at):
                        self.write_vsat_deck(source, vsat=vsat, lvsat=lvsat, at=at)
                        audit = diagnostics.audit_model_temperature_params(source, 'dut', length_nm=length)
                        self.assertAlmostEqual(audit['t_vsat_zero_c'], expected, places=6)
                        # Exactly the first float at which the simulator's Vsat(T) is not positive.
                        vsat_sim = diagnostics._ngspice_eval(vsat) + diagnostics._ngspice_eval(lvsat) * (1e-6 / diagnostics._ngspice_eval(f'{length}n'))
                        at_sim, kelvin = diagnostics._ngspice_eval(at), 300.15
                        def gone(temperature):
                            return not vsat_sim - at_sim * ((temperature + 273.15) / kelvin - 1.0) > 0
                        zero = audit['t_vsat_zero_c']
                        self.assertTrue(gone(zero))
                        self.assertFalse(gone(math.nextafter(zero, 27.0)))
                        self.assertFalse(diagnostics.evaluate_requalification_gate('dut', audit, samples, supply_v=1.0)['status'] == 'pass')
                        self.assertFalse(temp_autofit._vsat_margin_ok(audit, 150.0))
                        with self.assertRaises(ValueError):
                            temp_autofit.emit_candidate_library('nfet_hvt', {'kt1': -0.21}, out=Path(work) / f'out{index}', length_nm=length)
                for index, (length, vsat, lvsat, at) in enumerate(controls):
                    with self.subTest(vsat=vsat, at=at):
                        self.write_vsat_deck(source, vsat=vsat, lvsat=lvsat, at=at)
                        audit = diagnostics.audit_model_temperature_params(source, 'dut', length_nm=length)
                        self.assertEqual(diagnostics.evaluate_requalification_gate('dut', audit, samples, supply_v=1.0)['status'], 'pass')
                        self.assertTrue(temp_autofit._vsat_margin_ok(audit, 150.0))
                        self.assertTrue(temp_autofit.emit_candidate_library(
                            'nfet_hvt', {'kt1': -0.21}, out=Path(work) / f'ok{index}', length_nm=length).is_file())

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
            zeros = ' '.join(f'{key}=0' for key in (*params, 'xl', 'll', 'lw', 'lwl'))
            self.audit = audit_probe_library(work, model.format(f'{zeros} binunit=1', ''), length_nm=180)
            self.assertGreater(self.audit['t_vsat_zero_c'], 150)
            self.assert_reasons()
            for key, value in params.items():
                with self.subTest(key=key):
                    self.audit = audit_probe_library(work, model.format(f'{key}={value}', ''), length_nm=180)
                    self.assertEqual(self.audit['unsupported_vsat_params'], {key: value})
                    self.assertEqual(self.audit['extra_bins'], [])
                    self.assertIsNone(self.audit['t_vsat_zero_c'])
                    self.assert_reasons('vsat_model_unsupported', 'vsat_margin_insufficient')
            self.audit = audit_probe_library(work, model.format('', '.MODEL TEST.2 NMOS (VSAT=5000)\n'), length_nm=180)
            self.assertEqual(self.audit['unsupported_vsat_params'], {})
            self.assertEqual(self.audit['extra_bins'], ['test.2'])
            self.assertIsNone(self.audit['t_vsat_zero_c'])
            self.assert_reasons('vsat_model_unsupported', 'vsat_margin_insufficient')

    def assert_unsupported_vsat_parameter(self, key, value, *, lvsat=-14000):
        with TemporaryDirectory() as work:
            self.audit = audit_probe_library(
                work, f'.lib tt\n.model test nmos (vsat=100000 lvsat={lvsat} kt1=-0.2 ute=-1.4\n'
                f'+ {key}={value})\n.endl tt\n', length_nm=180)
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
            self.audit = audit_probe_library(
                work, '.lib tt\n.model at nmos (vsat=100000 lvsat=-14000 kt1=-0.2 ute=-1.4\n'
                '+ tempmod 1 lint,6e-10 lat(20000))\n.endl tt\n', length_nm=180, model='at')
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
        self.assertEqual(self.assert_reasons('convergence_failure')['failed_temperatures_c'], [124])

    def test_dc_limits_are_required_even_after_convergence(self):
        self.samples[100]['ioff_a'] = self.samples[100]['ion_a'] / 100
        self.assertEqual(self.assert_reasons('convergence_failure')['failed_temperatures_c'], [100])

    def test_positive_high_temperature_threshold_slope(self):
        self.samples[125]['vth_v'] = self.samples[100]['vth_v'] + 0.005
        self.assertGreater(self.assert_reasons('vth_slope_out_of_bounds')['vth_intervals_v_per_c'][-1]['slope'], 0)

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
        intervals = self.assert_reasons('ion_nonmonotonic')['ion_intervals_a_per_c']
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


class HvtSupplyLimitTests(unittest.TestCase):
    def test_hvt_max_v_equals_nominal(self):
        matrix = qualification.load_matrix()
        for device in ('nfet_hvt', 'pfet_hvt'):
            with self.subTest(device=device):
                row = matrix['devices'][device]
                self.assertEqual((row['nominal_v'], row['max_v']), (1.0, 1.0))
                for bad in (1.1, 0.9, True):
                    mutated = json.loads(json.dumps(matrix))
                    mutated['devices'][device]['max_v'] = bad
                    with self.assertRaisesRegex(qualification.QualificationError, 'supply limits'):
                        qualification.qualification_row(mutated, device)
        for device, temp, vdd in (('nfet_hvt', 27, 1.1), ('nfet_hvt', 27, 0.01),
                                  ('nfet_thkox', 26.0, 1.8), ('nfet_thkox', 25, 0.01)):
            with self.subTest(device=device, temp=temp, vdd=vdd), self.assertRaises(qualification.QualificationError):
                qualification.require_qualified(device, corner='tt', temperature_c=temp, vdd_v=vdd, matrix=matrix)


class DiagnosticReportTests(unittest.TestCase):
    def test_diagnostic_errors_reports_an_unexpected_extra_dc_failure(self):
        device = 'pfet_thkox'
        report = dict(param_audits={device: dict.fromkeys(diagnostics.TEMPERATURE_PARAMS)},
            requalification_gates={device: {'status': 'fail'}},
            pfet_thkox_collapse=dict(last_converged_c=98.4, first_abort_c=98.5, residual_c=0.02,
                                     vth_collapse_artifact=True,
                                     samples=[dict(temperature_c=98.5, vsat_ngspice_m_s=-2.44)]),
            pfet_thkox_nonmonotonicity=dict(detected=True, valley_c=24, peak_c=30, excursion_pct=2.7,
                                           ion_25_below_27=True),
            hvt_core_drift_comparison={'nfet_thkox_high_t_vth_sign_reversal': True})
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
        assert_diagnostic_screen(self, report)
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
        for device, ratio in (('nfet', 0.35), ('pfet', 0.46)):
            self.assertAlmostEqual(drift['hvt_to_core_abs_slope_ratio'][device], ratio, delta=0.01)
        self.assertIs(drift['nfet_thkox_high_t_vth_sign_reversal'], True)
        self.assertIsNone(drift['devices']['pfet_thkox']['vth_overall_mv_per_k'])
        self.assertIsNone(drift['devices']['pfet_thkox']['ion_125_to_27'])
        self.assertGreater(drift['devices']['nfet_thkox']['ioff_125_to_27'], 1)
        expected = {'nfet_core': [], 'pfet_core': [], 'nfet_hvt': ['missing_temp_params'], 'pfet_hvt':
                    ['missing_temp_params'], 'nfet_thkox': ['missing_temp_params', 'vth_slope_out_of_bounds'],
                    'pfet_thkox': ['missing_temp_params', 'vsat_margin_insufficient', 'convergence_failure',
                                   'vth_slope_out_of_bounds', 'leakage_nonmonotonic', 'ion_nonmonotonic']}
        self.assertEqual(report['requalification_gates'].keys(), expected.keys())
        for device, reasons in expected.items():
            with self.subTest(device=device):
                verdict = report['requalification_gates'][device]
                self.assertEqual(verdict['status'], 'fail' if reasons else 'pass')
                self.assertEqual(verdict['reasons'], reasons)
                assert_diagnostic_screen(self, verdict)

    def test_cli_returns_one_for_failed_diagnostic_invariant(self):
        report = dict(status='fail', errors=['unexpected diagnostic verdict'])
        with (patch.object(diagnostics, 'run_diagnostics', return_value=report) as run,
              redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr):
            self.assertEqual(diagnostics.main(['--out', 'build/diagnostic']), 1)
        run.assert_called_once_with(out=Path('build/diagnostic'))
        self.assertIn('fail:', stdout.getvalue())
        self.assertIn(report['errors'][0], stderr.getvalue())
