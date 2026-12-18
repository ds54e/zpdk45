# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compact regressions for the staged fit, sealed holdout and live design LUT."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from math import fsum
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from models.fit import v40_pipeline as fit
from models.fit.gm_id_lut import generate_lut
from models.fit.holdout_vault import canonical_json, evaluate_holdout, in_optimization
from tools.zpdk45_assume import analyze_assumptions, main as assume_main

CV_LOOP = tuple(fit.Bias(1.05e-6, 1e-6, vg, vd) for vg, vd in ((.8, .05), (.9, .05), (.9, .1), (.8, .1)))

def dominance():
    return analyze_assumptions({'a': 1, 'b': 1}, {'a': (.5, 1.5)}, {'b': (.5, 1.5)},
                               lambda p: {'gain': 100 * p['a'] + 10 * p['b']}, inventory={'gain': ['b']})

def candidate(family):
    thick = family.endswith('thkox')
    values = dict(agidl=1e-8, ntnoi=.97, dsub=.8, vsat=8e4, vth0=.4 if family[0] == 'n' else -.4,
                  k1=.5, k2=0, u0=.03, toxe=3e-9 if thick else 1.5e-9)
    return fit.Card(family, dict(values, u0_long=.04) if thick else values)

class GovernanceTests(unittest.TestCase):
    def test_hard_boxes_and_model_scope(self):
        for family, rejected in [('nfet_core', {'vsat': 709152.5}), ('pfet_hvt', {'vsat': 100001}),
                                 ('nfet_thkox', {'capmod': 1}), ('pfet_core', {'dsub': 1.46}),
                                 ('nfet_core', {'lvsat': 1e6}), ('nfet_core', {'xpart': float('nan')})]:
            self.assertRaises(ValueError, fit.validate_card, rejected, family)
        for family in fit.FAMILIES:
            card = candidate(family)
            fit.validate_card(card.parameters, family, complete=True)
            fit.validate_hoisted_lib(fit.model_text((card,)))
        nested = ' .SUBCKT w d g s b\n\t.MODEL bad NMOS()\n .ENDS w'
        self.assertRaisesRegex(ValueError, 'inside', fit.validate_hoisted_lib, nested)

    def test_holdout_burn_limit_and_tamper(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'holdout_ledger.json'
            def burn(release, value):
                return evaluate_holdout(work, release, {'u0': value}, lambda card: card['u0'])
            with patch.dict(os.environ, {'ZPDK45_OPT_LOOP': '1'}):
                self.assertRaisesRegex(ValueError, 'sealed', burn, '4.0', .02)
            self.assertFalse(path.exists())
            self.assertEqual([burn('4.0', value) for value in (.02, .03, .04)], [.02, .03, .04])
            self.assertRaisesRegex(ValueError, 'burn limit', burn, '4.0', .05)
            self.assertEqual(burn('4.1', .03), .03)
            original = path.read_bytes()
            tampered, rolled_back = json.loads(original), json.loads(original)
            tampered['burns'][0]['sha256'] = 'f' * 64
            rolled_back['burns'].pop()
            for payload, diagnostic in ((canonical_json(tampered), 'integrity'),
                                        (b'{"burns":[],' + original[1:], 'integrity'),
                                        (canonical_json(rolled_back), 'rolled back')):
                path.write_bytes(payload)
                self.assertRaisesRegex(ValueError, diagnostic, burn, '4.1', .03)

    def test_concurrent_and_failed_burns(self):
        with tempfile.TemporaryDirectory() as work, ThreadPoolExecutor(max_workers=4) as threads:
            self.assertRaises(ZeroDivisionError, evaluate_holdout, work, '4.0', {}, lambda _: 1 / 0)
            futures = [threads.submit(evaluate_holdout, work, '4.0', {}, dict) for _ in range(4)]
            self.assertEqual(sum(future.exception() is None for future in futures), 2)
            self.assertEqual(sum(isinstance(future.exception(), ValueError) for future in futures), 2)

    def test_holdout_rejects_noncanonical_releases(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'holdout_ledger.json'
            head = Path(work) / 'holdout_ledger.head'
            for _ in range(3):
                self.assertEqual(evaluate_holdout(work, 'v4.0', {}, dict), {})
            with self.assertRaisesRegex(ValueError, 'burn limit'):
                evaluate_holdout(work, 'v4.0', {}, dict)
            original = path.read_bytes()
            original_head = head.read_bytes()
            for release in ('v4.0 ', ' v4.0', 'v4.0\t', 'v4.0\n', 'v4.0\x00', 'v4. 0', 'v4.0\x7f'):
                with self.subTest(release=release):
                    path.write_bytes(original)
                    head.write_bytes(original_head)
                    with self.assertRaisesRegex(ValueError, 'model release'):
                        evaluate_holdout(work, release, {}, dict)
                    self.assertEqual(path.read_bytes(), original)
                    data = json.loads(original)
                    record = data['burns'][-1]
                    record.update(release=release, burn=1)
                    del record['sha256']
                    record['sha256'] = sha256(canonical_json(record)).hexdigest()
                    path.write_bytes(canonical_json(data))
                    head.write_text(record['sha256'] + '\n')
                    with self.assertRaisesRegex(ValueError, 'integrity'):
                        evaluate_holdout(work, 'v4.1', {}, dict)

    def test_assumption_dominance_and_svd(self):
        passing = dominance()
        self.assertAlmostEqual(sum(record.variance_fraction for record in passing.records), 1.0)
        failing = analyze_assumptions({'b': 1}, {}, {'b': (.5, 1.5)}, lambda p: {'gain': p['b']},
                                      inventory={'gain': ['b']})
        self.assertEqual(failing.undeclared_dominant_count, 1)
        self.assertRaisesRegex(ValueError, 'undeclared dominant', failing.enforce)
        constant = fit.Sensitivity('a', 'offset', False, 0, 0)
        fit.DefaultDominanceLedger((*passing.records, constant)).enforce()
        self.assertRaisesRegex(ValueError, 'variance fractions for gain', fit.DefaultDominanceLedger,
                               (fit.Sensitivity('a', 'gain', False, .05, .85), constant))
        audit = fit.audit_jacobian([[1, 1]], .01)
        self.assertEqual((audit.rank, audit.condition_number), (1, None))
        self.assertAlmostEqual(audit.tikhonov_condition_number, np.sqrt(201))

    def test_assumption_cli_rejects_missing_or_stale_inventory(self):
        for names, nominal, diagnostic in ((['ntnoi'], dict(dsub=.8), 'missing nominal values'),
                                           (['ntnoi'], dict(dsub=.8, ntnoi=1), 'missing uncertainty bands'),
                                           ([], dict(dsub=.8), 'supplied default inventory does not match the evaluated circuit')):
            spec = canonical_json(dict(nominal=nominal, assumptions={'dsub': [.7, .9]}, defaults={}))
            with patch.object(Path, 'read_bytes', side_effect=[canonical_json({'sid': names}), spec]), \
                    patch('sys.stdout') as out, patch('sys.stderr') as err, \
                    patch('tools.zpdk45_assume.guarded_run') as evaluate, self.assertRaises(SystemExit) as error:
                evaluate.return_value.stdout = canonical_json(dict(metrics={'sid': 1}, inventory={'sid': ['ntnoi']}, circuit_sha256='a' * 64))
                assume_main(['--inventory', 'inventory.json', 'spec.json', 'evaluator'])
            self.assertEqual(error.exception.code, 1)
            err.write.assert_called_once_with(diagnostic + (' for inventoried defaults: ntnoi\n' if names else '\n'))
            out.write.assert_not_called()
            self.assertEqual(evaluate.call_count, int(not names))

    def test_multi_metric_variance_normalization(self):
        nominal = {f'p{i:02d}': 0 for i in range(32)}
        def evaluate(parameters):
            signal = parameters['p00'] + 7.5e-9 * fsum(parameters[name] for name in nominal if name != 'p00')
            return {'plus': 10 + signal, 'minus': 10 - signal}
        ledger = analyze_assumptions(nominal, dict.fromkeys(nominal, (-1, 1)), {}, evaluate,
                                     inventory={'plus': [], 'minus': []})
        for metric in ('plus', 'minus'):
            self.assertEqual(fsum(item.variance_fraction for item in ledger.records if item.metric == metric), 1)

    def test_measurement_negative_controls(self):
        oracle = 4 * fit.BOLTZMANN * 300.15 * .001
        self.assertAlmostEqual(float(fit.check_noise_oracle(oracle, .001, 300.15)), 0)
        self.assertRaisesRegex(ValueError, 'FDT', fit.check_noise_oracle, oracle * 1.02, .001, 300.15)
        self.assertRaisesRegex(ValueError, 'self-capacitances', fit.check_cv, [[0] * 4], [-np.eye(4)], [True], [])
        with patch.object(Path, 'read_bytes', return_value=b'Flags: real\nVariables:\n0\nBinary:\n'):
            self.assertRaisesRegex(ValueError, 'raw header', fit._read_raw, Path('bad.raw'))

@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned ngspice')
class LiveFitTests(unittest.TestCase):
    def test_six_family_refit_and_live_qualification(self):
        problems = {}
        for family in fit.FAMILIES:
            values = dict(candidate(family).parameters, moin=15)
            target = {key: values.pop(key) for key in ('vth0', 'dsub', 'vsat', 'moin', 'ntnoi')}
            if family.endswith('thkox'):
                target['u0_long'] = values.pop('u0_long')
            def residual(*names):
                def score(card, goals={name: target[name] for name in names}):
                    self.assertTrue(in_optimization())
                    return [(card.parameters[key] / nominal - 1) / .001 for key, nominal in goals.items()]
                return score
            mobility = ('vsat', 'u0_long') if family.endswith('thkox') else ('vsat',)
            training = tuple(residual(*names) for names in (('vth0',), ('dsub',), mobility, ('moin',), ('ntnoi',)))
            seeds = {key: value * 1.05 for key, value in target.items()}
            equilibrium = fit.Bias(1.05e-6, 1e-6, .9, 0)
            off = fit.Bias(1.05e-6, 1e-6, 0, .9, ad=1e-13, source_area=1e-13)
            problems[family] = fit.FamilyFit(seeds, training, values, (CV_LOOP,), (equilibrium,),
                                             dict.fromkeys((27, 85), (equilibrium,)),
                                             dict.fromkeys((27, 85), (off,)), lambda _: dominance())
        with tempfile.TemporaryDirectory() as work:
            results = fit.refit(problems, work)
            library = (Path(work) / 'zpdk45_v40.lib').read_text()
            fit.validate_hoisted_lib(library)
            self.assertEqual(library.count('.model '), 8)
            limits = json.loads((Path(work) / 'model_form_limits.json').read_bytes())
            self.assertEqual(limits['families']['pfet_thkox']['bounds']['vsat'][1], 1e5)
            for result in results.values():
                self.assertTrue(all(abs(errors[0]) <= .01 for errors in result['stage5']['noise_relative_delta'].values()))
                self.assertLessEqual(result['cv']['loop_relative_error'], 1e-5)
            self.assertEqual(len(results['nfet_core']['stage5']['leakage_a'][27]), 4)
            self.assertEqual(len(results['pfet_hvt']['fit'].jacobians), 5)
            self.assertEqual(results['pfet_thkox']['fit'].jacobians[2].rank, 2)
            deck = (f'.lib "{Path(work) / "zpdk45_v40.lib"}" tt\n'
                    'vd d 0 .2\nvg g 0 .9\nx1 d g 0 0 nfet_thkox_x w=1.05u l=.72u')
            raw, = fit.BatchEvaluator().run(deck, ['op', 'write op.raw i(vd)'], ['op.raw'])
            self.assertLess(float(raw['i(vd)'][0]), 0)

    def test_fdt_checks_the_external_drain_port(self):
        params = dict(candidate('nfet_core').parameters, rdsmod=1, rdw=500, rsw=500)
        probes = {27: (fit.Bias(1.05e-6, 1e-6, .9, 0),)}
        evaluator, ledger = fit.BatchEvaluator(), dominance()
        result = fit.qualify_stage5(evaluator, fit.Card('nfet_core', params), probes, probes, ledger)
        self.assertAlmostEqual(result['noise_relative_delta'][27][0], .00348217, places=6)
        failing = fit.Card('nfet_core', dict(params, ntnoi=1.04))
        self.assertRaisesRegex(ValueError, 'FDT', fit.qualify_stage5, evaluator, failing, probes, probes, ledger)

    def test_thkox_bin_transition_and_terminal_symmetry(self):
        evaluator = fit.BatchEvaluator()
        for family in ('nfet_thkox', 'pfet_thkox'):
            card = candidate(family)
            step = 1e-11
            points = [fit.Bias(1.05e-6, fit.BIN_SWITCH + i * step, .9, .2) for i in (-2, -1, 0, 1, 2)]
            currents = evaluator.measure(card, points)['id']
            left = (3 * currents[2] - 4 * currents[1] + currents[0]) / (2 * step)
            right = (-3 * currents[2] + 4 * currents[3] - currents[4]) / (2 * step)
            self.assertLess(abs(left - right) / max(abs(left), abs(right)), 1e-5)
        asymmetric = fit.Card('nfet_core', {**candidate('nfet_core').parameters, 'cgso': 1e-10, 'cgdo': 3e-10})
        self.assertRaisesRegex(ValueError, 'terminal gate-driven', fit.qualify_cv,
                               evaluator, asymmetric, [CV_LOOP], [fit.Bias(1.05e-6, 1e-6, .9, 0)])

    def test_lut_shape_values_and_reproducibility(self):
        with tempfile.TemporaryDirectory() as work:
            first, second = (Path(work) / name for name in ('first.npz', 'second.npz'))
            grid = ([1e-6, 1.1e-6], [.72e-6, .9e-6], [.65, .9], [0, .1])
            metadata = generate_lut(first, candidate('pfet_thkox'), *grid)
            self.assertEqual(metadata, generate_lut(second, candidate('pfet_thkox'), *grid))
            self.assertEqual(first.read_bytes(), second.read_bytes())
            with np.load(first, allow_pickle=False) as table:
                self.assertEqual(json.loads(table['metadata'].tobytes()), metadata)
                for name in ('gm_id', 'id_w', 'gm_gds', 'ft', 'cgg_w'):
                    self.assertEqual(table[name].shape, (2, 2, 2, 2))
                    self.assertTrue(np.all(table[name][..., 1] > 0))
                    self.assertEqual(sha256(table[name].tobytes()).hexdigest(), metadata['arrays'][name]['sha256'])
                self.assertTrue(np.isnan(table['gm_id'][..., 0]).all())
            unsigned = {key: value for key, value in metadata.items() if key != 'sha256'}
            self.assertEqual(metadata['sha256'], sha256(canonical_json(unsigned)).hexdigest())
