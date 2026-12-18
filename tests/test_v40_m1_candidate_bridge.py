# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Training receipt selection, conversion, and refusal controls."""
from contextlib import redirect_stderr
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from models.fit import v40_candidate_bridge as bridge, v40_lib_builder as builder, v40_train_driver as trainer
from models.fit import v40_m1_physics_closure as closure
from tools.strict_io import parse_strict_json


class CandidateBridge(unittest.TestCase):
    def setUp(self):
        build = builder.ROOT / 'build'
        build.mkdir(exist_ok=True)
        self.root = Path(self.enterContext(TemporaryDirectory(dir=build)))
        self.inbox = self.root / 'receipts'
        self.inbox.mkdir()
        self.out, self.handoff = self.root / 'cards', self.root / 'handoff'
        self.record = dict(family='nfet_core', seed=1, bin_mode='single', holdout_touched=False,
                           training_target_pass_count='6/8', max_relative_training_residual=0.1,
                           candidate_parameters=dict(dsub=0.61, vsat=80000, vth0=0.42, k3=17))

    def write(self, name='fit', **changes):
        path = self.inbox / (name + '.json')
        path.write_text(json.dumps(self.record | changes))
        return path

    def refused(self, message):
        self.assertRaisesRegex(ValueError, message, bridge.bridge, [self.inbox], self.out)
        self.assertFalse(self.out.exists())

    def test_round_trip(self):
        for family in builder.FAMILIES:
            params = self.record['candidate_parameters'] | ({'short_delvto': -0.0} if family == 'pfet_thkox' else {})
            self.write(family, family=family, candidate_parameters=params,
                       bin_mode='ks3_2bin' if family.endswith('thkox') else 'single')
        bridge.bridge([self.inbox], self.out)
        for family, (mos, vdd) in builder.FAMILIES.items():
            path = self.out / f'{family}-001.json'
            record = parse_strict_json(path.read_bytes(), path.name)
            card = builder.load_candidate(path)
            thick = family.endswith('thkox')
            bounds = [180e-9, 1800e-9] if thick else [50e-9, 20e-6]
            self.assertEqual((card.family, card.mos_type, card.vdd), (family, mos, vdd))
            self.assertEqual((card.target_passed, card.target_total), (6, 8))
            self.assertEqual(card.bin_mode, 'ks3_2bin' if thick else 'single')
            self.assertEqual(record['l_range_m'], bounds)
            self.assertEqual(record['params'].get('l_split_m'), 7.2e-7 if thick else None)
            edges = [bounds[0], 7.2e-7, bounds[1]] if thick else bounds
            self.assertEqual([(b.low, b.high) for b in card.bins], list(zip(edges, edges[1:])))
            for model in card.bins:
                self.assertEqual(model.params, dict(
                    ados=1, delta=0.01, nigc=1, noff=1, ntox=1, pigcd=1, toxref=3e-9, w0=2.5e-6,
                    xpart=0.5, capmod=2, binunit=1, level=54, version=4.8, tnom=27,
                    lmin=model.low, lmax=model.high, wmin=1e-6 if thick else 90e-9,
                    wmax=1.25e-6 if thick else 20e-6) | self.record['candidate_parameters'])
            raw = json.dumps(record['params'], sort_keys=True, separators=(',', ':')).encode()
            self.assertEqual(sha256(raw).hexdigest(), card.card_sha256)

    def test_contract_overrides(self):
        invalid = dict(tnom=125, binunit=2, wmin=0, wmax=1, level=53, version=4.7, lmin=0, lmax=1, diomod=1.5)
        for key, value in invalid.items():
            self.write(candidate_parameters=self.record['candidate_parameters'] | {key: value})
            self.refused(key)

    def test_trainer_card(self):
        family = 'pfet_core'
        with (patch.dict('os.environ'),
              patch.object(trainer, 'TemporaryDirectory', lambda **kw: TemporaryDirectory(dir=self.root))):
            fit = trainer.refit(family, 'single', 2, 1, trainer.load_training_targets(family))
        self.write(**fit)
        bridge.bridge([self.inbox], self.out)
        card = builder.load_candidate(next(self.out.iterdir()))
        sim, model = builder.Ngspice(self.root), card.bins[0]
        self.assertRaisesRegex(builder.Rejected, 'active igcmod.*explicit pigcd', builder.default_ledger, sim, card, model)
        baseline, _ = builder.ledger_observables(sim, card, model, model.params)
        raw = trainer.model_card(family, fit['candidate_parameters'], 'single').replace('.model candidate ', '.model dut ')
        with patch.object(builder, 'model_block', return_value=raw):
            values, _ = builder.ledger_observables(sim, card, model, {})
        for key in ('id_sat', 'id_lin', 'cgg'):
            self.assertLessEqual(builder.relative_error(values[key], baseline[key], 0), 1e-12)

    def test_rank_and_package(self):
        for seed, count, error in [(9, '4/5', .6), (8, '4/5', .6), (7, '8/10', .7), (1, '3/4', 0)]:
            self.write(str(seed), seed=seed, training_target_pass_count=count, max_relative_training_residual=error)
        with patch.object(builder, 'package') as package:
            self.assertEqual(bridge.main([str(self.inbox), '--out', str(self.out),
                                          '--build-handoff', str(self.handoff)]), 0)
            package.assert_called_once_with(self.out, self.handoff)
        self.assertEqual([builder.load_candidate(p).seed for p in sorted(self.out.iterdir())], [8, 9, 7])

    def test_short_delvto_refused(self):
        for value in (0.2, -0.01, 0.05):
            with self.subTest(value=value), redirect_stderr(StringIO()) as log:
                self.write(family='nfet_thkox', bin_mode='ks3_2bin',
                           candidate_parameters=self.record['candidate_parameters'] | dict(short_delvto=value))
                self.refused('no eligible')
                self.assertIn('fit.json: refused: short_delvto', log.getvalue())
        path = self.write(candidate_parameters=self.record['candidate_parameters'] | dict(short_delvto='1e-500'))
        path.write_text(path.read_text().replace('"1e-500"', '1e-500'))
        with redirect_stderr(StringIO()), self.assertRaisesRegex(ValueError, 'no eligible'):
            bridge.bridge([self.inbox], self.out)
        self.write('eligible')
        with redirect_stderr(StringIO()):
            bridge.bridge([self.inbox], self.out)
        self.assertEqual([p.name for p in self.out.iterdir()], ['nfet_core-001.json'])

    def test_corrupt_short_delvto_aborts_loudly(self):
        for value in ('0.0', ' -0.00 ', '1e-500', 'NaN', 'not_a_number', True, False, None, []):
            for where in ('record', 'candidate'):
                params = self.record['candidate_parameters']
                change = dict(short_delvto=value) if where == 'record' else dict(candidate_parameters=params | dict(short_delvto=value))
                record = self.record | change
                with self.subTest(value=value, where=where):
                    with self.assertRaises(ValueError) as caught:
                        bridge.convert(record, raw=json.dumps(record).encode())
                    self.assertNotIsInstance(caught.exception, bridge.UnsupportedOffset)
                    self.write('corrupt', **change)
                    with redirect_stderr(StringIO()) as log, self.assertRaisesRegex(ValueError, 'corrupt.json'):
                        bridge.collect([self.inbox])
                    self.assertEqual(log.getvalue(), '')
        self.assertRaises(bridge.UnsupportedOffset, bridge.convert,
                          self.record | dict(short_delvto=0.05), raw=json.dumps(self.record | dict(short_delvto=0.05)).encode())
        for text in ('0', '0.0', '-0.0', '0e5'):
            with self.subTest(token=text):
                raw = json.dumps(self.record).replace('"holdout_touched"', f'"short_delvto": {text}, "holdout_touched"')
                bridge.convert(json.loads(raw), raw=raw.encode())

    def test_mixed_offsets_corruption_wins_over_unsupported_in_either_order(self):
        self.write('eligible')
        for top, nested in ((0.05, False), (0.05, '0.0'), (-0.01, None), (1, []), (0.05, True), (0.05, float('nan')),
                            (False, 0.05), ('0.0', 0.05), (None, -0.01), ([], 1), (0.05, 'x')):
            record = self.record | dict(short_delvto=top, candidate_parameters=self.record['candidate_parameters']
                                        | dict(short_delvto=nested))
            raw = json.dumps(record).encode()
            self.write('bad', **{k: record[k] for k in ('short_delvto', 'candidate_parameters')})
            calls = (lambda: bridge.convert(parse_strict_json(raw, 'bad.json'), raw=raw),
                     lambda: closure.prepare(raw, 'bad.json'),
                     lambda: bridge.collect([self.inbox]),
                     lambda: closure.collect([self.inbox], skip_invalid=True))
            for call in calls:
                with self.subTest(top=top, nested=nested, call=calls.index(call)), redirect_stderr(StringIO()) as log:
                    with self.assertRaises(ValueError) as caught:
                        call()
                    self.assertNotIsInstance(caught.exception, (bridge.UnsupportedOffset, builder.Rejected))
                    self.assertNotIn('refused', log.getvalue())
        # Valid nonzero offsets in both fields stay skippable next to an eligible receipt.
        self.write('bad', short_delvto=0.05, candidate_parameters=self.record['candidate_parameters'] | dict(short_delvto=-0.01))
        with redirect_stderr(StringIO()) as log:
            self.assertEqual(list(bridge.collect([self.inbox])), ['nfet_core'])
            self.assertEqual(len(bridge.collect([self.inbox])['nfet_core']), 1)
            self.assertEqual(len(closure.collect([self.inbox], skip_invalid=True)['nfet_core']), 1)
        self.assertIn('bad.json', log.getvalue())

    def test_offset_tokens_with_unbounded_exponents_are_classified_by_significand(self):
        self.write('eligible')
        huge = '1' + '0' * 19
        for text, zero in ((f'1e-{huge}', False), (f'-2.5E-{huge}', False),
                           (f'0e-{huge}', True), (f'-0.000E{huge}', True), ('1e-400', False), ('0e-400', True)):
            raw = json.dumps(self.record).replace('"holdout_touched"', f'"short_delvto": {text}, "holdout_touched"').encode()
            (self.inbox / 'tiny.json').write_bytes(raw)
            with self.subTest(token=text), redirect_stderr(StringIO()) as log:
                if zero:
                    bridge.convert(parse_strict_json(raw, 'tiny.json'), raw=raw)
                    self.assertEqual(len(bridge.collect([self.inbox])['nfet_core']), 2)
                    self.assertEqual(len(closure.collect([self.inbox], skip_invalid=True)['nfet_core']), 2)
                    continue
                with self.assertRaises(bridge.UnsupportedOffset):
                    bridge.convert(parse_strict_json(raw, 'tiny.json'), raw=raw)
                with self.assertRaises(builder.Rejected):
                    closure.prepare(raw, 'tiny.json')
                self.assertEqual(len(bridge.collect([self.inbox])['nfet_core']), 1)
                self.assertEqual(len(closure.collect([self.inbox], skip_invalid=True)['nfet_core']), 1)
                self.assertIn('tiny.json', log.getvalue())
        # A quoted numeral stays corrupt even with an unbounded exponent.
        raw = json.dumps(self.record | dict(short_delvto=f'1e-{huge}')).encode()
        (self.inbox / 'tiny.json').write_bytes(raw)
        with self.assertRaises(ValueError) as caught:
            bridge.collect([self.inbox])
        self.assertNotIsInstance(caught.exception, bridge.UnsupportedOffset)

    def test_holdout_and_missing_parameters(self):
        for change in (dict(holdout_touched=True), dict(holdout_touched=0), dict(holdout_touched=None),
                       dict(stages=[{'source': 'HoLdOuT.json'}]), dict(metadata={'holdout': []})):
            self.write(**change)
            self.refused('holdout')
        del self.record['candidate_parameters']
        self.write()
        self.refused('candidate_parameters')
        self.write().rename(self.inbox / 'fit-holdout.json')
        with patch.object(bridge, 'read_file', side_effect=AssertionError), self.assertRaisesRegex(ValueError, 'holdout'):
            bridge.bridge([self.inbox], self.out)

    def test_strict_json_and_tampered_card(self):
        path = self.write()
        for field in ('"seed":3', '"metric":1e999', '"metric":NaN'):
            path.write_text(json.dumps(self.record)[:-1] + ',' + field + '}')
            self.refused('invalid JSON')
        self.write()
        bridge.bridge([self.inbox], self.out)
        path, = self.out.iterdir()
        record = parse_strict_json(path.read_bytes(), path.name)
        record['card_sha256'] = '0' * 64
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, 'card_sha256 mismatch'):
            builder.load_candidate(path)

    def test_symlinks_and_clobber(self):
        path = self.write()
        link = self.inbox / 'alias.json'
        link.symlink_to(path)
        self.refused('Symlink')
        link.unlink()
        for destination in (self.out, self.handoff):
            destination.symlink_to(self.root / 'missing')
            with self.assertRaisesRegex(ValueError, 'Unsafe path'):
                bridge.bridge([self.inbox], self.out, build_handoff=self.handoff)
            destination.unlink()
            destination.mkdir()
            with self.assertRaisesRegex(ValueError, 'already exists'):
                bridge.bridge([self.inbox], self.out, build_handoff=self.handoff)
            self.assertEqual(list(destination.iterdir()), [])
            destination.rmdir()
        self.assertFalse(self.out.exists())
