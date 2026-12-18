# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Live closure from trainer defaults, ranked selection and refusal controls."""
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scipy.optimize import brentq

from models.fit import v40_lib_builder as b, v40_m1_physics_closure as closure, v40_train_driver as trainer
from models.fit import v40_noise_gummel as audit, v40_targets as targets
from models.fit.gm_id_lut import generate_lut
from models.fit.v40_pipeline import Card
from tests.test_v40_m1_noise_gummel import fixture as s4_fixture
from tools.strict_io import parse_strict_json


class PhysicsClosure(unittest.TestCase):
    def setUp(self):
        (b.ROOT / 'build').mkdir(exist_ok=True)
        self.root = Path(self.enterContext(TemporaryDirectory(dir=b.ROOT / 'build')))
        self.inbox = self.root / 'receipts'
        self.inbox.mkdir()
        self.out, self.handoff = self.root / 'cards', self.root / 'handoff'
        self.args = [str(self.inbox), '--out', str(self.out)]
        self.record = dict(family='nfet_core', seed=1, bin_mode='single', holdout_touched=False,
                           training_target_pass_count='1/2', max_relative_training_residual=0.1,
                           candidate_parameters=dict(vsat=80000, dsub=.56, vth0=.5))

    def write(self, name='test', **changes):
        path = self.inbox / (name + '.json')
        path.write_bytes(b.canonical(self.record | changes))
        return path

    def defaults(self, family, mode='single'):
        rows = trainer.load_training_targets(family).rows
        sim = trainer.BinarySimulator(family, mode, self.root)
        return trainer.candidate_defaults(sim, rows, trainer.parameter_bounds(family, mode, rows))

    def test_json_holdout_isolation(self):
        payloads = b'{"holdout_rows":[{"id":0}],"holdout_targets":{"target":0},"rows":['
        kept = b'{"holdout":false,"holdout_flag":0,"is_holdout":0,"id":3}]}'
        marked = b'{"HoLdOuT":true},{" SPLIT ":" HOLDOUT_extra "},{"Holdout_Flag":1},{" is_holdout ":"true"},'
        for cube, rows in ((False, marked + kept), (True, kept)):
            self.assertEqual(targets.training_json(payloads + rows, cube=cube)[0], {'rows': [{'id': 3}]})
        self.assertRaisesRegex(ValueError, 'mismatched brackets', targets.training_json, b'{"holdout": [1}}')
        for raw in (b'{"Holdout":true}', b'{"rows":[{"split":"holdout"}]}', b'{"holdout":true,"rows":[{}]}',
                    b'{"rows":[{"Holdout_Flag":true}]}', b'{"rows":[{" is_holdout ":true}]}'):
            self.assertRaisesRegex(ValueError, 'holdout row', targets.training_json, raw, cube=True)

    def test_csv_holdout_isolation(self):
        path = self.inbox / 'cases.csv'
        for raw in ('family, Holdout \nnfet_core,false\n', 'family, SPLIT \nnfet_core,holdout \n',
                    'family,role\nnfet_core,HOLDOUT_extra\n', 'family\nnfet_core,HOLDOUT\n'):
            path.write_text(raw)
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, 'unsplit training cube'):
                targets._cube(self.inbox, 's4', 'nfet_core', {}, {})

    def test_small_s4_split_and_live_gummel(self):
        for family, length, gate, count in (('nfet_core', 100, 1, 3),
                                           ('nfet_thkox', 500, 1.8, 2), ('pfet_thkox', 500, -1.8, 2)):
            case = dict(family=family, metric='gummel_residual', temperature_C=27, L_nm=length,
                        W_nm=1000, VGS_V=gate, VDS_V=0, target=0, min=0, max=1e-6)
            with self.subTest(family=family), patch.object(targets, 'VAULT', self.root / 'vault'):
                self.write(f'{family}-0', **case)
                self.assertRaisesRegex(ValueError, 'at least two rows', targets._cube, self.inbox, 's4', family, {}, {})
                for index in range(1, count):
                    self.write(f'{family}-{index}', **case)
                rows = targets._cube(self.inbox, 's4', family, {}, {})
                self.assertEqual(len(rows), count - 1)
                sim = trainer.BinarySimulator(family, 'single', self.root)
                params = self.defaults(family)
                self.assertEqual(params['igcmod'], int(family == 'nfet_core'))
                scores, _, _ = trainer.evaluate(sim, params, rows[:1], 4)
                self.assertTrue(scores[rows[0]['id']].passed)

    def test_s4_audit_refuses_dead_and_duplicate_cases(self):
        row = s4_fixture()
        for slope in (0, -1):
            with self.assertRaisesRegex(ValueError, 'Gummel conductance'):
                audit.verify_gummel([(x, slope * x) for x, _ in row['gummel']])
        for name in ('one.json', 'two.json'):
            (self.inbox / name).write_bytes(audit.canonical(row))
        with self.assertRaisesRegex(ValueError, 'Duplicate S4 case'):
            audit.aggregate_s4(self.inbox)

    def test_live_thick_oxide_audit_uses_temporary_directory(self):
        with patch.object(audit, 'ROOT', self.root / 'absent'), patch('tempfile.tempdir', str(self.root)):
            report = audit.audit_live(('nfet_thkox', 'pfet_thkox'))
        self.assertEqual({c['fixture']['gate_v'] for c in report['cases']}, {-1.8, 1.8})
        self.assertFalse(any(self.root.glob('noise-gummel-*')))

    def test_live_handoff(self):
        originals = {}
        for family in b.FAMILIES:
            mode = 'ks3_2bin' if family == 'nfet_thkox' else 'single'
            p = self.defaults(family, mode)
            p.update(cgso=1e-10, cgdo=3e-10, clc=1.6e-7, igcmod=1, igbmod=1, ntnoi=.6, short_delvto=0)
            originals[family] = p
            self.write(family, family=family, bin_mode=mode, candidate_parameters=p)
        before, bench = self.raw_card(self.inbox / 'nfet_core.json'), b.Ngspice(self.root)
        self.assertGreater(abs(b.fdt(bench, before, before.bins[0])), .01)
        self.assertRaises(b.Rejected, b.charge_and_capacitance, bench, before, before.bins[0])
        self.assertEqual(closure.main([*self.args, '--build-handoff', str(self.handoff)]), 0)
        def read(name):
            return parse_strict_json((self.handoff / name).read_bytes(), name)
        manifest = read('m1_reseal_handoff.json')
        self.assertEqual(set(manifest['winners']), b.FAMILIES.keys())
        for name, digest in manifest['files'].items():
            self.assertEqual(b.digest((self.handoff / name).read_bytes()), digest)
        self.assertEqual(read('default_dominance_ledger.json')['undeclared_dominant_count'], 0)
        for family, result in read('model_form_limits.json')['families'].items():
            path = self.out / f'{family}-001.json'
            card, data = b.load_candidate(path), parse_strict_json(path.read_bytes(), family)
            self.assertEqual((data['pre_closure_target_passed'], data['pre_closure_max_rel_err']), (1, .1))
            self.assertIs(data['holdout_touched'], False)
            self.assertEqual(data['training_score_source'], 'post_closure_live_training_rescore')
            rows, direct = trainer.load_training_targets(family).rows, closure.ClosedSimulator(card, self.root)
            self.assertIn(direct.models.replace('.model candidate.', f'.model {family}.'),
                          (self.handoff / b.LIB_NAME).read_text())
            scores, _, _ = trainer.evaluate(direct, card.bins[0].params, rows, len(trainer.STAGES) - 1)
            self.assertEqual((card.target_passed, card.target_total, card.max_rel_err),
                             (sum(s.passed for s in scores.values()), len(rows), max(s.relative for s in scores.values())))
            self.assertEqual(data['evaluated_rows'], len(scores))
            self.assertEqual(data['unmeasured_mismatch_rows'], 6 if family.endswith('_core') else 0)
            if len(card.bins) == 2:
                self.assertEqual(card.bins[0].high, card.bins[1].low)
                self.assertLessEqual(data['multi_bias_seam_max_rel_jump'], 1e-3)
                self.assertLessEqual(result['ks3_seam']['relative_current_jump'], 1e-3)
                self.assertLessEqual(result['ks3_seam']['relative_log_slope_jump'], .05)
            if family == 'nfet_core':
                original = scores.pop('N-L-01')
                for key, value in [('N-M-03', original), ('N-L-01', trainer.Residual(False, trainer.MISSING, 0))]:
                    with patch.object(trainer, 'evaluate', return_value=(scores | {key: value}, {}, ())), self.assertRaises(b.Rejected):
                        closure.rescore_training(card, self.root)
            for model, metrics in zip(card.bins, result['bins'], strict=True):
                p = model.params
                pipeline_card = Card(family, p)
                self.assertEqual((p['igcmod'], p['igbmod'], p['tnoimod']), (1, 1, 0))
                self.assertEqual((p['dmcg'], p['dmci']), (1.075e-7, 5.75e-8))
                self.assertEqual({key: p[key] for key in ('aigc', 'bigc', 'cigc') if key in p},
                                 {key: originals[family][key] for key in ('aigc', 'bigc', 'cigc')
                                  if key in originals[family]})
                lut = generate_lut(self.root / f'{family}.npz', pipeline_card,
                                   [1e-6], [model.bench_length], [.7 * card.vdd], [.05])
                self.assertEqual(lut['family'], family)
                self.assertEqual((p['cle'], p['clc']), (.6, originals[family]['clc']))
                self.assertTrue({'short_delvto', 'vfb'}.isdisjoint(p))
                self.assertEqual(p['cgso'], p['cgdo'])
                for source, drain in closure.JUNCTION:
                    self.assertEqual((p[source], p[drain]), (originals[family][drain],) * 2)
                self.assertTrue(math.isfinite(metrics['gate_row_sd_asymmetry']))
                self.assertGreater(p['cf'], 0)
                self.assertGreater(min(metrics['self_capacitance_f'].values()), 0)
                self.assertLessEqual(abs(metrics['fdt_residual']), .002)
                self.assertLessEqual(metrics['gate_sd_relative_error'], 1e-6)
                self.assertLessEqual(metrics['gummel_relative_error'], 1e-6)
                self.assertLessEqual(metrics['charge_loop_residual'], 1e-5)

    def raw_card(self, path):
        cardfile = self.root / 'before.json'
        cardfile.write_bytes(b.canonical(closure.prepare(path.read_bytes(), path.name)[1]))
        return b.load_candidate(cardfile)

    def test_materialized_defaults_preserve_dc_and_ac(self):
        card = self.raw_card(self.write(candidate_parameters=dict(vsat=80000, dsub=.56)))
        model, sim = card.bins[0], b.Ngspice(self.root)
        model.params.update(b.diffusion_defaults(), dmcgt=0, geomod=0, permod=1, dwj=0,
                            igcmod=1, igbmod=1, pigcd=1)
        before = b.ledger_observables(sim, card, model, model.params)[0]
        closure.declare(sim, card, model)
        self.assertEqual(b.ledger_observables(sim, card, model, model.params)[0], before)
        for changes, key in ((dict(dmcg=0), 'dmcg'), (dict(dmci=0), 'dmci'),
                             (dict(dmcg=0, dmci=0), 'dmcg'), (dict(dmcgt=1.65e-7), 'dmcgt'),
                             (dict(geomod=8), 'geomod'), (dict(permod=0), 'permod'), (dict(dwj=50e-9), 'dwj')):
            candidate = self.raw_card(self.write(candidate_parameters=dict(vsat=80000, dsub=.56) | changes))
            with self.subTest(changes=changes), self.assertRaisesRegex(b.Rejected, f'{key} conflicts'):
                closure.declare(None, candidate, candidate.bins[0])

    def test_single_point_seam_can_hide_a_jump(self):
        path = self.write(family='nfet_thkox', bin_mode='ks3_2bin', candidate_parameters=dict(
            self.record['candidate_parameters'], u0=.05))
        card, sim = self.raw_card(path), b.Ngspice(self.root)
        short, long = (model.params for model in card.bins)
        def current(params, fraction):
            cmd = [*b.at_bias(fraction * card.vdd, card.vdd), 'op', 'print i(vd)']
            return -b.measure(sim.bench(card, params, b.L_SPLIT, cmd), ['i(vd)'])['i(vd)']
        short['vth0'] += .005
        reference = current(long, .7)
        short['u0'] = brentq(lambda u: current(short | dict(u0=u), .7) - reference, .04, .08)
        self.assertLessEqual(b.check_seam(sim, card)['relative_current_jump'], 1e-3)
        self.assertGreater(b.relative_error(current(short, .3), current(long, .3), 1e-30), 1e-3)
        self.assertRaisesRegex(ValueError, 'multi-bias bin-seam', closure.check_multi_bias_seam, sim, card)

    def test_directory_alias(self):
        p = self.defaults('nfet_core')
        for seed in (2, 1):
            self.write(str(seed), seed=seed, candidate_parameters=p, training_target_pass_count=f'{seed}/3')
        self.write('stale-first', seed=3, candidate_parameters=p | dict(kf=1e-12), training_target_pass_count='2/2')
        self.write('offset', short_delvto=.03)
        args = [str(self.inbox / '..' / self.inbox.name), *self.args, '--top-k', '2', '--skip-invalid']
        path = self.write('contaminated', holdout_touched=True, short_delvto=.03)
        self.assertRaisesRegex(SystemExit, '^2$', closure.main, args)
        path.unlink()
        self.assertEqual(closure.main(args), 0)
        cards = [parse_strict_json(p.read_bytes(), p.name) for p in sorted(self.out.glob('*.json'))]
        self.assertEqual([c['seed'] for c in cards], [1, 2])
        self.assertEqual(len({c['source_receipt_sha256'] for c in cards}), 2)

    def test_unsupported_offsets(self):
        for mode in ('single', 'ks3_2bin'):
            for value in (.03, None, False, '0', 'holdout', '1e-999'):
                for change in (dict(short_delvto=value), dict(candidate_parameters=self.record['candidate_parameters'] | dict(short_delvto=value))):
                    path = self.write(family='pfet_thkox', bin_mode=mode, **change)
                    with self.assertRaisesRegex(ValueError, 'holdout' if value == 'holdout' else 'nonzero short_delvto'):
                        closure.prepare(path.read_bytes().replace(b'"1e-999"', b'1e-999'), path.name)

    def test_rank_and_reject_all_contaminated_inputs(self):
        for seed, count, error in ((3, '1/2', .1), (2, '1/2', .1), (0, '2/5', .1), (1, '1/2', .2)):
            self.write(str(seed), seed=seed, training_target_pass_count=count, max_relative_training_residual=error)
        self.assertEqual([r['seed'] for _, r in sorted(closure.collect([self.inbox])['nfet_core'])], [2, 3, 1, 0])
        for extra in (dict(holdout_touched=True), dict(holdout_touched=0), dict(payload=['HoLdOuT']),
                      dict(holdout_targets={}), dict(holdout_touched=None)):
            self.write(**extra)
            self.assertRaisesRegex(ValueError, 'holdout', closure.close, [self.inbox], self.out)
        path = self.write()
        for bad in (b'"seed":3', b'"x":NaN', b'"x":1e999'):
            path.write_bytes(b.canonical(self.record)[:-1] + b',' + bad + b'}')
            self.assertRaisesRegex(ValueError, 'invalid JSON', closure.close, [self.inbox], self.out)
        path.rename(self.inbox / 'HoldOut.json')
        self.assertRaisesRegex(ValueError, 'holdout', closure.close, [self.inbox], self.out)
        self.assertFalse(self.out.exists())

    def test_links_and_clobber(self):
        alias = self.inbox / 'alias.json'
        alias.symlink_to(self.write())
        self.assertRaisesRegex(ValueError, 'Symlink', closure.close, [self.inbox], self.out)
        alias.unlink()
        for dest in (self.out, self.handoff):
            dest.symlink_to(self.root / 'absent')
            with self.assertRaisesRegex(ValueError, 'Unsafe path'):
                closure.close([self.inbox], self.out, build_handoff=self.handoff)
            dest.unlink()
            dest.mkdir()
            with self.assertRaisesRegex(ValueError, 'already exists'):
                closure.close([self.inbox], self.out, build_handoff=self.handoff)
            self.assertEqual(list(dest.iterdir()), [])
            dest.rmdir()
        self.assertFalse(self.out.exists())
