# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Z-Probe table audit, refusals, controls and receipts; the live replay runs only with ngspice outside fast mode."""
from hashlib import sha256
import ast, errno, functools, json, os, re, shutil, stat, subprocess, sys, tempfile, types, unittest, zipfile
from pathlib import Path
from unittest import mock
import numpy as np
from checks.analog import zprobe_lut_size as card
from checks.digital.harvest_replay import body_digest
from checks.evidence_schema import validate_receipt
from models.fit import gm_id_lut as lut
from models.fit.holdout_vault import canonical_json as table_json, parse_json
from tools.strict_io import canonical_json

SPEC = dict(vdd=1.0, vicm=.7, cload_f=1e-12, gain_db_min=34, gbw_hz_min=5e7, pm_deg_min=60, headroom_v_min=.02)
LIMITS = parse_json((Path(__file__).resolve().parents[1] / 'models/capabilities.json').read_bytes())['limits']; LENGTHS = (1.2e-7, 2e-7, 3e-7, 5e-7)

def synthetic(path, family='nfet_core', lengths=LENGTHS, vbs=(-.2, 0)):
    """A smooth table from the real generator with a formula for ngspice."""
    def formula(evaluator, card_, points, **options):
        w, vgs, vds = (np.array([getattr(point, name) for point in points]) for name in ('w', 'vgs', 'vds')); gm = (drain := 2.4 * w * (vds > 0)) * (40 - 35 * vgs); return dict(id=drain, gm=gm, gds=gm / 40, vdsat=.05 + 0 * w, vth=.35 + 0 * w, cgg_terminal=1e-9 * w)
    with mock.patch.object(lut, 'measure_points', formula): lut.generate_lut(path, lut.SealedCard(family), (1e-6, 2e-5), lengths, np.linspace(0, 1, 21), np.linspace(0, 1, 11), vbs=vbs)
    return path

def rewrite(source, target, drop=(), dtype=None, edit=None, unit=None):
    """Copy a table; with dtype or edit, record fresh shapes and digests so that only the card's own checks can object."""
    with np.load(source, allow_pickle=False) as data:
        arrays = {name: data[name] for name in data.files if name != 'metadata'}; meta = parse_json(data['metadata'].tobytes())
    arrays = {name: array.astype(dtype) if dtype else array for name, array in arrays.items() if name not in drop}; arrays.update((name, change(arrays.get(name))) for name, change in (edit or {}).items())
    for name in drop: del meta['arrays'][name]  # Gone from the payload and the manifest alike.
    meta['arrays'].update((name, meta['arrays'][name] | {'unit': text}) for name, text in (unit or {}).items())
    if drop or dtype or edit or unit:
        for name, array in arrays.items(): meta['arrays'].setdefault(name, {'dtype': '<f8'}).update(sha256=sha256(array.tobytes(order='C')).hexdigest(), shape=list(array.shape))
        meta['sha256'] = sha256(table_json({k: v for k, v in meta.items() if k != 'sha256'})).hexdigest()
    np.savez(target, **arrays, metadata=np.frombuffer(table_json(meta), dtype=np.uint8)); return target


def assert_signed(test, receipt):
    """The sha256 signs the compact body, as the harvest replay recomputes it, and no waveform is retained."""
    body = {k: v for k, v in receipt.items() if k != 'sha256'}
    test.assertEqual(receipt['sha256'], sha256(canonical_json(body)[:-1]).hexdigest())
    test.assertEqual(receipt['sha256'], body_digest(body))
    test.assertEqual(receipt['metrics']['waveform_bytes_retained'], 0)


class Base(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())); self.tables = {family: synthetic(self.work / f'{family}.npz', family) for family in ('nfet_core', 'pfet_core')}

class ToolFree(Base):
    def test_table_audit_rejects_missing_arrays_bad_digests_and_dtype(self):
        path = self.tables['nfet_core']; self.assertEqual(card.load_table(path).family, 'nfet_core')
        for name in ('vth', 'vdsat', 'id_w', 'cgg_w', 'gm_id', 'gm_gds'):  # Payload, manifest and digests agree; only the card can object.
            self.assertRaises(ValueError, card.load_table, rewrite(path, self.work / f'no_{name}.npz', drop=(name,)))
        self.assertRaisesRegex(ValueError, 'official', card.load_table, bad := rewrite(path, self.work / 'no_ft.npz', drop=('ft',))); self.assertNotIn('ft', lut.Table(bad).arrays)  # The official reader takes it.
        self.assertEqual(card.zprobe_card(dict(self.tables, nfet_core=bad), SPEC, request=dict(family='nfet_core', quantity='ft'))['verdict'], 'FAIL'); self.assertRaisesRegex(ValueError, '5D', card.load_table, synthetic(self.work / 'flat.npz', vbs=None))
        with np.load(path) as data: arrays = {name: data[name] for name in data.files}; np.savez(bad := self.work / 'digest.npz', **arrays | {'gm_id': data['gm_id'] * 1.1})  # A changed value under the recorded digest.
        self.assertRaisesRegex(ValueError, 'digests', card.load_table, bad); narrow = rewrite(path, self.work / 'f4.npz', dtype='<f4'); self.assertEqual(lut.Table(narrow).family, 'nfet_core')  # Consistent digests, wrong dtype; the official reader accepts it.
        self.assertRaisesRegex(ValueError, 'Hz', card.load_table, ghz := rewrite(path, self.work / 'ghz.npz', unit={'ft': 'GHz'})); self.assertEqual(lut.Table(ghz).family, 'nfet_core'); self.assertEqual(card.zprobe_card(dict(self.tables, nfet_core=ghz), SPEC, request=dict(quantity='ft'))['verdict'], 'FAIL')  # Rehashed wrong unit; the official reader accepts it.
        self.assertRaisesRegex(ValueError, '<f8', card.load_table, narrow); (self.work / 'junk.npz').write_bytes(b'not a zip'); self.assertRaises(ValueError, card.load_table, self.work / 'junk.npz')
        def manifest(**change):  # A rehashed manifest with other top-level fields.
            with np.load(path) as data: meta = parse_json(data['metadata'].tobytes()); arrays = {n: data[n] for n in data.files if n != 'metadata'}
            meta = {k: v for k, v in meta.items() if k != 'sha256'} | change; meta['sha256'] = sha256(table_json(meta)).hexdigest(); np.savez(target := self.work / f'm{len(list(self.work.iterdir()))}.npz', **arrays, metadata=np.frombuffer(table_json(meta), dtype=np.uint8)); return target
        for change in (dict(schema_version=999), dict(schema_version=True), dict(schema_version=1.0), dict(simulator='ngspice-0.0')):  # JSON true and 1.0 compare equal to 1; only the integer is the writer's declaration.
            self.assertRaisesRegex(ValueError, 'declaration', card.load_table, bad := manifest(**change)); self.assertEqual(card.zprobe_card(dict(self.tables, nfet_core=bad), SPEC)['verdict'], 'FAIL')  # Rejected before any simulator discovery.
        every = card.load_table(path).arrays  # An empty Vds axis, with every quantity resized to match it.
        edits = {'int64': {'ft': lambda a: np.nan_to_num(a).astype('<i8')}, 'short_vth': {'vth': lambda a: a[..., :1]},
                 'empty_vth': {'vth': lambda a: a[:0]}, 'inf_vth': {'vth': lambda a: a + np.inf}, 'nan_vth': {'vth': lambda a: a * np.nan},
                 'nan_gm_id': {'gm_id': lambda a: a * np.nan}, 'zero_ft': {'ft': lambda a: a * 0}, 'negated_cgg_ft': {'cgg_w': lambda a: -a, 'ft': lambda a: -a}, 'broadcast_ft': {'ft': lambda a: a[..., :1]},  # Table() would broadcast it.
                 'inf_at_zero_current': {'gm_id': lambda a: np.where(np.isnan(a) | (a == 0), np.inf, a)},
                 'vbs_above_zero': {'Vbs': lambda a: np.append(a, a[-1] + .01)} | {n: lambda a: np.concatenate([a, a[..., -1:]], axis=-1) for n in every if n not in lut.AXES_5D},
                 'w_above_20um': {'W': lambda a: np.append(a[:-1], 2.0005e-5)}, 'l_below_50nm': {'L': lambda a: np.append(4e-8, a[1:])}, 'w_below_90nm': {'W': lambda a: np.append(8e-8, a[1:])}, 'w_off_grid': {'W': lambda a: np.append(a[:1] + 1e-10, a[1:])}, 'l_off_grid': {'L': lambda a: np.append(a[:1], a[1:] + 1e-10)}, 'w_1e6_off': {'W': lambda a: np.append(a[:1] + 1e-15, a[1:])}, 'l_1e6_off': {'L': lambda a: np.append(a[:1], a[1:] + 1e-15)}, 'w_2e9_off': {'W': lambda a: np.append(a[:1] + 2e-18, a[1:])}, 'w_merged': {'W': lambda a: np.append(a[:-2], [np.nextafter(20e-6, 0), 20e-6])}, 'l_merged': {'L': lambda a: np.array([a[0], 3e-7, np.nextafter(3e-7, np.inf), a[3]])},  # In range, 0.1 nm and 0.000001 nm (a 300.000001 nm style width) off the 2.5 nm drawing grid; past the family's declared device limits.
                 'negated_vdsat_at_vds0': {'vdsat': lambda a: np.concatenate([-a[..., :1, :], a[..., 1:, :]], axis=-2)}, 'negated_id_w_and_gm_id': {n: lambda a: np.where(np.arange(a.size).reshape(a.shape) == a.shape[4], -a, a) for n in ('id_w', 'gm_id')}, 'extra_fmax': {'fmax': lambda _: np.full(every['gm_id'].shape, 1e15)},  # The writer stores magnitudes. Paired sign flip at one conducting point (gm_id * id_w and ft intact; id_w is abs(Id) / W); an unmeasured array. Digests refreshed.
                 'empty_vds': {n: (lambda a: a[:0]) if n == 'Vds' else (lambda a: a[:, :, :, :0]) for n in every if n == 'Vds' or n not in lut.AXES_5D}}
        for name, edit in edits.items():
            with self.subTest(name):
                self.assertRaises(ValueError, card.load_table, bad := rewrite(path, self.work / f'{name}.npz', edit=edit)); receipt = card.zprobe_card(dict(self.tables, nfet_core=bad), SPEC); self.assertEqual((receipt['verdict'], bool(receipt['levers'])), ('FAIL', True))
        for name, text in (('w_above_20um', 'device limits'), ('l_below_50nm', 'device limits'), ('w_off_grid', 'drawing grid'), ('l_off_grid', 'drawing grid'), ('w_1e6_off', 'drawing grid'), ('l_1e6_off', 'drawing grid'), ('w_2e9_off', 'drawing grid'), ('w_merged', 'drawing grid'), ('l_merged', 'drawing grid'), ('negated_vdsat_at_vds0', 'vdsat'), ('negated_id_w_and_gm_id', 'id_w'), ('extra_fmax', 'official')): self.assertRaisesRegex(ValueError, text, card.load_table, self.work / f'{name}.npz')  # Rejected for that reason.
        np.savez_compressed(z := self.work / 'z.npz', **arrays); card.load_table(z); blob, info = bytearray(z.read_bytes()), zipfile.ZipFile(z).getinfo('vth.npy')  # Corrupt the deflate stream of one member only.
        blob[info.header_offset + 30 + len(info.filename) + int.from_bytes(blob[info.header_offset + 28:info.header_offset + 30], 'little')] |= 7; z.write_bytes(blob); self.assertRaises(ValueError, card.load_table, z); self.assertEqual(card.zprobe_card(dict(self.tables, nfet_core=z), SPEC)['verdict'], 'FAIL'); flag = lambda m: m[1] + bytes([m[2][0] | 1]); (z := self.work / 'enc.npz').write_bytes(re.sub(rb'(PK\x03\x04..|PK\x01\x02....)(.)', flag, path.read_bytes(), flags=re.S))  # The "encrypted" bit on every member: the zip reader raises RuntimeError, which must not escape.
        self.assertRaises(ValueError, card.load_table, z); self.assertEqual(card.zprobe_card(dict(self.tables, nfet_core=z), SPEC)['verdict'], 'FAIL'); self.assertEqual(card._at_length(card.load_table(path), 2e-7).axes[1].tolist(), [2e-7]); ulp = rewrite(path, self.work / 'ulp.npz', edit={'L': lambda a: np.array([120., 200., 300., 500.]) * 1e-9}); self.assertEqual((card.load_table(ulp).axes[1].tolist(), card.load_table(ulp).arrays['L'].tolist()), (list(LENGTHS),) * 2)  # 1 ULP off the literals: canonicalized.

    def test_the_table_is_validated_and_used_from_a_single_read(self):
        clean, official, target = self.tables['nfet_core'], lut.Table, self.work / 'swap.npz'; wrong = rewrite(clean, self.work / 'i8.npz', edit={'ft': lambda a: np.nan_to_num(a).astype('<i8')})  # Stored int64, manifest and digests consistent.
        for first, then in ((clean, wrong), (wrong, clean)):  # The file is replaced right after the card has read it.
            shutil.copyfile(first, target)
            with mock.patch.object(lut, 'Table', lambda path: shutil.copyfile(then, target) and official(path)):
                if first is clean: self.assertEqual(card.load_table(target).metadata, official(clean).metadata)  # The bytes that were read, not the replacement.
                else: self.assertRaisesRegex(ValueError, '<f8', card.load_table, target)

    def test_pelgrom_uses_only_calibrated_lengths_and_refusals_are_unsupported_with_declared_limits(self):
        self.assertAlmostEqual(card.pelgrom_sigma_v('nfet_core', 1e-6, 1.2e-7), 4.5e-3 / (2 * .12) ** .5); self.assertAlmostEqual(card.pelgrom_sigma_v('nfet_thkox', 1e-6, 1.8e-7), 5e-3 / (2 * .18) ** .5)
        for family, w, l in (('nfet_core', 1e-6, 2e-7), ('pfet_core', 1e-6, 1.1e-7), ('nfet_hvt', 1e-6, 1.2e-7), ('nfet_core', 0, 1.2e-7),
                             ('nfet_core', float('nan'), 1.2e-7), ('nfet_thkox', 1e-6, 1.2e-7)): self.assertRaises(ValueError, card.pelgrom_sigma_v, family, w, l)
        self.assertEqual([sorted(card.calibrated_lengths('nfet_core')), sorted(card.calibrated_lengths('pfet_thkox'))], [[50, 120, 400], [180, 1800]])
        for request, code in ((dict(quantity='flicker_noise'), 'ANA-FLICKER-NOISE'), (dict(family='nfet_hvt', quantity='ft'), 'ANA-HVT-FT'),
                              (dict(family='pfet_hvt', quantity='noise'), 'ANA-HVT-NOISE'), (dict(mc_l_m=2e-7), 'ANA-MC-LENGTH'),
                              (dict(family='nfet_hvt', mc_l_m=1.2e-7), 'ANA-HVT-PVT'),
                              (dict(family='nfet_thkox', quantity='ft'), 'ANA-FAMILY-NO-TABLE'), (dict(family='pfet_hvt'), 'ANA-FAMILY-NO-TABLE'),  # Evidence exists for the core tables only.
                              (dict(family='pfet_core', mc_l_m=4e-7), 'ANA-MC-GEOMETRY'), (dict(mc_l_m=4e-7), 'ANA-MC-GEOMETRY'), (dict(mc_l_m=1.2e-7, mc_w_m=1e-6), 'ANA-MC-GEOMETRY'),
                              *((dict(mc_w_m=w, **family), 'ANA-MC-GEOMETRY') for family in ({}, dict(family='pfet_core')) for w in (1e-6, float('nan'), -1e-6))):  # The replayed pair is the nFET at 120 nm.
            with self.subTest(request=request):
                receipt = card.zprobe_card(self.tables, SPEC, request=request); self.assertEqual((receipt['verdict'], receipt['summary'].split()[1]), ('UNSUPPORTED', code + ':')); self.assertTrue(receipt['limit_ids'] and set(receipt['limit_ids']) <= LIMITS.keys() and receipt['levers'] and validate_receipt(receipt) == receipt); self.assertFalse(any(k in receipt['metrics'] for k in ('sigma_v', 'value', 'ft')))
        self.assertIsNone(card.refusal(mc_l_m=1.2e-7)); self.assertIsNone(card.refusal(family='pfet_core', quantity='ft'))
        for tables, spec in ((self.tables, {}), ({'nfet_core': self.tables['nfet_core']}, SPEC), (dict(self.tables, pfet_core=self.work / 'missing.npz'), SPEC),
                             ({'nfet_core': self.tables['pfet_core'], 'pfet_core': self.tables['nfet_core']}, SPEC)):
            receipt = card.zprobe_card(tables, spec); self.assertEqual((receipt['verdict'], bool(receipt['levers'])), ('FAIL', True), receipt)  # Bad tables and empty inputs never pass.
        with mock.patch.object(card, '_ngspice', side_effect=AssertionError('the simulator must not be consulted')):  # Malformed specs, requests and zero samples get UNSUPPORTED receipts before the simulator is needed.
            for parameters in (dict(spec={'vdd': 1.0}), dict(spec=SPEC | {'gain_db_min': float('nan')}), dict(spec=SPEC, samples=0),
                               dict(spec=SPEC | {'vdd': float('inf')}), dict(spec=SPEC | {'nfet': 'nfet_hvt'}), dict(spec=SPEC, samples=-1), dict(spec=SPEC | {'nfet': ''}),
                               dict(spec=SPEC | {'pfet': 'pmos'}), dict(spec=[1, 2]), dict(spec=SPEC | {3: 1}), dict(spec=SPEC, request=[1]), dict(spec=SPEC, request=dict(bogus=1)), dict(spec=SPEC, request=dict(corner='ss', quantity='ft')), dict(spec=SPEC, corner='ss', request=dict(corner='tt')), *(dict(spec=SPEC, request=dict(quantity=q)) for q in ('gm_iod', 'no_such_quantity', ['flicker_noise'], '', 3)), *(dict(spec=SPEC, request=request) for request in (dict(family='nmos', quantity='ft'), dict(family='missing_core', quantity='ft'), dict(family='missing_core')))):
                with self.subTest(parameters):
                    receipt = card.zprobe_card(self.tables, **parameters); self.assertEqual((receipt['verdict'], bool(receipt['levers'])), ('UNSUPPORTED', True), receipt); self.assertTrue(set(receipt['limit_ids']) <= LIMITS.keys() and receipt['limit_ids'])
            self.assertEqual(card.zprobe_card(list(self.tables), SPEC)['verdict'], 'UNSUPPORTED'); self.assertEqual(card.zprobe_card(self.tables, SPEC, request=dict(mc_l_m=1e308))['summary'].split()[1], 'ANA-MC-LENGTH:')  # Family names, not a mapping.

    def test_controls_reuse_the_verified_bytes_and_never_simulate(self):
        real, nfet = card._controls, self.tables['nfet_core']
        for i, after in enumerate((Path.unlink, lambda path: path.write_text('not a table'))):  # The table is removed or replaced once the card has verified it.
            moved = shutil.copyfile(nfet, self.work / f'moved{i}.npz')
            with mock.patch.object(card, '_controls', lambda *a: (after(moved), real(*a))[1]): receipt = card.zprobe_card(dict(self.tables, nfet_core=moved), SPEC, ngspice='/absent')
            self.assertEqual((receipt['verdict'], validate_receipt(receipt) == receipt, all(c['passed'] for c in receipt['negative_controls'])), ('INCONCLUSIVE', True, True))
        reachable = dict(predicted=dict(gain_db=40., pm_deg=80., i_tail_a=1e-5), devices={'pair': dict(w=1e-6, l=1e-7)}, circuit={})  # What a table with a negative vdsat predicts: a 5 V headroom is reachable.
        with mock.patch.object(card.sizing, '_candidate', lambda *a: reachable), mock.patch.object(subprocess, 'run', side_effect=AssertionError('the control must not simulate')): receipt = card.zprobe_card(self.tables, SPEC, ngspice='/absent')  # Neither the fallback runner nor any other.
        control = {c['control_id']: c for c in receipt['negative_controls']}['impossible_headroom']; self.assertEqual((receipt['verdict'], control['observed'], control['passed']), ('INCONCLUSIVE', 'simulated', False))

    def test_without_ngspice_the_receipt_is_inconclusive_and_the_pure_controls_hold(self):
        with mock.patch.object(card, '_ngspice', side_effect=RuntimeError('pinned ngspice 44.2 is required')): receipt = card.zprobe_card(self.tables, SPEC)
        self.assertEqual(receipt['verdict'], 'INCONCLUSIVE'); self.assertTrue(receipt['indistinguishable_candidates']); controls = {c['control_id']: c for c in receipt['negative_controls']}; self.assertEqual(set(controls), {'tampered_digest', 'flicker_noise', 'hvt_ft', 'mc_l200n', 'impossible_headroom'}); self.assertTrue(all(c['passed'] for c in controls.values()) and controls['impossible_headroom']['observed'] == 'ANA-HEADROOM'); self.assertEqual(receipt['sha256'], sha256(canonical_json({k: v for k, v in receipt.items() if k != 'sha256'})).hexdigest())

    def test_every_simulator_path_checks_the_version_and_the_replay_output(self):
        def script(body): (path := self.work / f'sh{len(list(self.work.iterdir()))}').write_text('#!/bin/sh\n' + body); path.chmod(0o755); return str(path)
        def fake(rows, log=''): (data := self.work / 'rows').write_text(rows); (text := self.work / 'log').write_text(log); return script(f'cat {text}; cp {data} ac.txt')
        for version in ('echo ngspice-0.0', 'echo ngspice-44.2; exit 3'): self.assertRaises(RuntimeError, card._ngspice, script(version))  # A failing version command is no discovery.
        self.assertTrue(os.path.isabs(card._ngspice(os.path.relpath(script('echo ngspice-44.2'))))); self.assertRaises(RuntimeError, card._ngspice, 'absent'); self.assertRaises(RuntimeError, card._run, ['x'], script('echo ok'), True)  # Replays run elsewhere.
        with mock.patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('x', 1)): self.assertRaises(RuntimeError, card._run, ['x'], 'ngspice', False)
        self.assertRaises(RuntimeError, card._response_of, card._run(['x'], fake('1 10 0\n100 0 0\n'), True)[1])  # Finite, but a zero crossing.
        for rows, log in (('1 10 0\n100 0.1 0\n1000 nan 0\n', ''), ('1 inf 0\n10 1 0\n', ''), ('1 10 0\n', ''), ('1 10 0\n1 5 0\n', ''), ('1 10 0\n100 1 0\n', 'Warning: singular matrix\n')):
            with self.subTest(rows=rows, log=log): self.assertRaises(RuntimeError, card._run, ['x'], fake(rows, log), True)
        self.assertEqual(card._run(['x'], fake('1 10 0\n100 1 0\n'), True)[1], [[1, 10, 0], [100, 1, 0]])
        with mock.patch.object(tempfile, 'tempdir', str(scratch := self.work / 'scratch')):  # A private parent: parallel tests cannot add entries.
            scratch.mkdir(); self.assertRaises(RuntimeError, card._run, ['x'], script('exit 3'), False); self.assertEqual(list(scratch.iterdir()), [])

    def test_runners_are_verified_strict_and_private_to_each_call(self):
        seen, pinned = {}, '/pinned/ngspice'; unsupported = dict(status='UNSUPPORTED', limit_id='ANA-LUT-BOUNDS', detail='x')  # The verified binary and the strict runner reach every simulation.
        sizer = lambda simulator: seen.update(sim=simulator) or types.SimpleNamespace(size_ota5t=lambda *a, **k: unsupported); echo = lambda text: mock.patch.object(lut.BatchEvaluator, 'run', lambda *a: subprocess.run(['echo', text], capture_output=True, text=True))
        with echo('Warning: singular matrix'): self.assertRaises(RuntimeError, card._Held(pinned).run, 'c', [], [])
        with echo('fine'): self.assertEqual(card._Held(pinned).run('c', [], []).stdout, 'fine\n')
        with mock.patch.object(card, '_ngspice', return_value=pinned), mock.patch.object(card, 'size_fc', lambda *a: unsupported), mock.patch.object(card, '_inclusion', lambda *a: seen.update(held=a[3]) or ({}, [])), mock.patch.dict(os.environ, NGSPICE='/other'), mock.patch.object(card, '_sizer', sizer), mock.patch.object(card, '_simulate_5t', lambda *a: seen.update(replay=a[3])):
            receipt = card.zprobe_card(self.tables, SPEC, ngspice=pinned); seen['sim']({}, 'lib', 'tt')
        self.assertEqual((seen['held'].executable, seen['replay'], receipt['verdict']), (pinned, pinned, 'UNSUPPORTED')); real, original, calls = subprocess.run, card.sizing.simulate, []  # Overlapping audits and sizings keep their own runners.
        def run(held, *args):  # 'b' is mid-evaluation while 'a' runs to completion and leaves; only then does 'b' simulate.
            if held.executable == 'b': self.assertEqual(card._Held('a').run('c', [], []).stdout, 'fine\n')
            return subprocess.run(['echo', 'Warning: x' if held.executable == 'b' else 'fine'], capture_output=True, text=True)
        with mock.patch.object(lut.BatchEvaluator, 'run', run): self.assertRaises(RuntimeError, card._Held('b').run, 'c', [], [])
        simulator = lambda tag: lambda *args: calls.append(tag) or (_ for _ in ()).throw(RuntimeError(tag)); a, b = card._sizer(simulator('a')), card._sizer(simulator('b')); parts = {'pair': ('nfet_core', 1.2265e-5, 1.225e-7), 'load': ('pfet_core', 6.645e-6, 5.025e-7), 'tail': ('nfet_core', 1.505e-6, 2e-7)}; seen = []  # Widths and lengths whose 1.2x step is off the grid (14,718 nm, 7,974 nm, 1,806 nm, 147 nm, 603 nm).
        circuit = {role: {'model': m, 'w': w, 'l': l} for role, (m, w, l) in parts.items()} | {'ibias_a': 1.}; levers = {tag: szr.measure_levers(circuit, {}, 'tt', 'lib') for tag, szr in (('a', a), ('b', b))}; self.assertEqual((calls, subprocess.run is real, card.sizing.simulate is original, a.measure_levers is card.sizing.measure_levers), (['a'] * 7 + ['b'] * 7, True, True, False)); self.assertTrue(all('error' in v for v in levers['b'].values()) and len(levers['a']) == 7)
        card._sizer(lambda c, lib, corner: seen.append(c) or (_ for _ in ()).throw(RuntimeError('x'))).measure_levers(circuit, {}, 'tt', 'lib'); self.assertTrue(len(seen) == 7 and not any(card._off_grid(c[r][k]) for c in seen for r in parts for k in 'wl')); self.assertEqual({round(c[r]['w'] * 1e12) for c in seen for r in ('pair', 'load')}, {12265000, 6645000, 14717500, 7975000})

    def test_replay_decks_hold_grid_values_and_the_grid_is_read_from_the_technology(self):
        part, deck = {'model': 'nfet_core', 'w': 1.0000000004e-6, 'l': 1.2e-7}, []  # 0.0004 nm off the grid.
        circuit = {role: part for role in ('pair', 'load', 'tail', *card.ROLES)} | dict(vdd=1., vicm=.5, vout=.5, ibias_a=1e-5, cload_f=1e-12, bias=dict(bn1=.5, bp1=.5, bp2=.5, bn2=.5))
        for replay in (lambda: card._simulate_5t(circuit, 'lib', 'tt', 'ng'), lambda: card._replay_fc(circuit, 'lib', 'tt', 'ng')):
            with mock.patch.object(card, '_run', side_effect=lambda lines, *a: deck.append(lines) or (_ for _ in ()).throw(KeyError())): self.assertRaises(KeyError, replay)
        self.assertTrue(all(f'w={400 * card.GRID:.17g}' in ''.join(d) and 'w=1.0000000004e-06' not in ''.join(d) for d in deck) and len(deck) == 2); self.assertEqual(card.GRID, next(r['value'] for r in parse_json((Path(card.ROOT) / 'tech/rules.json').read_bytes())['rules'] if r['id'] == 'GRID.1') / 1e12)

    def test_a_dropped_ratio_comparison_fails_the_audit(self):
        found = lambda ft_error=.001, **count: {'errors': {k: {'saturated': {'count': count.get(k, 37), 'max_relative': ft_error if k == 'ft' else .001}} for k in card.INCLUSION_LIMITS}}
        for counts, failed in (({}, False), (dict(gm_id=36), True), (dict(gm_gds=36), True), (dict(id_w=36), True), (dict(vth=0), True), (dict(ft=36), True), (dict(cgg_w=0), True)):
            with mock.patch.object(lut, 'verify_inclusion', lambda *a, **k: found(**counts)), self.subTest(counts): self.assertEqual(bool(card._inclusion(card.load_table(self.tables['nfet_core']), 8, lut.LIBRARY, None)[1]), failed)
        with mock.patch.object(lut, 'verify_inclusion', lambda *a, **k: found(ft_error=.9)):  # A measured 90 % error in ft or cgg_w alone fails the audit.
            metrics, failures = card._inclusion(card.load_table(self.tables['nfet_core']), 8, lut.LIBRARY, None)
        self.assertEqual((len(failures), metrics['nfet_core_ft_sat_max_rel']), (1, .9))

    def test_perturbed_widths_stay_on_the_grid_and_sensitivity_uses_the_actual_step(self):
        part = lambda w: {'model': 'nfet_core', 'w': w}
        with mock.patch.object(card, '_replay_fc', return_value=dict(gain_db=2., gbw_hz=2., headroom_v=2.)) as replay: grown = card._levers({r: part(1.0025e-6) for r in card.ROLES} | {'tail': part(2e-5), 'pair': part(1.9e-5)}, dict(gain_db=1., gbw_hz=1., headroom_v=1.), 'lib', 'tt', 'ng')
        self.assertEqual([c.args[0][r]['w'] for r, c in zip(card.ROLES[1:], replay.call_args_list)], [2e-5] + [1.2025e-6] * 4); self.assertIn('error', grown['W_tail'])  # Clamped to the 20 um limit; none left above it; the rest rounded to 2.5 nm.
        self.assertAlmostEqual(grown['W_pair']['step'], 1 / 19, places=12); text = card._lever_text([], grown); self.assertIn('W_pair +5.3 %: gain_db goes up (19 per unit increase)', text); self.assertIn('W_tail: measurement unavailable (no legal grid value above the current one)', text); self.assertFalse(any('+20' in t for t in text)); self.assertIn('W_pair +0.025 %', card._lever_text([], {'W_pair': {'step': 20000 / 19995 - 1, 'gain_db': {'direction': 'up', 'sensitivity': 1.}}})[0])  # The clamped 19 um -> 20 um step is labelled by what ran.
        self.assertAlmostEqual(grown['W_pair']['gain_db']['sensitivity'], 19 / 1, places=9); self.assertAlmostEqual(grown['W_src']['gain_db']['sensitivity'], 1.0025 / .2, places=9)

    def test_a_failed_digest_control_write_leaves_an_inconclusive_receipt_and_no_scratch(self):
        def full(path, **arrays): Path(path).write_bytes(b'partial'); raise OSError(errno.ENOSPC, 'No space left on device')
        with mock.patch.object(tempfile, 'tempdir', str(scratch := self.work / 'scratch2')), mock.patch.object(card.np, 'savez', full): scratch.mkdir(); receipt = card.zprobe_card(self.tables, SPEC)
        self.assertEqual((receipt['verdict'], validate_receipt(receipt) == receipt, list(scratch.iterdir()), receipt['next_best_probe']['probe_id']), ('INCONCLUSIVE', True, [], 'tampered_digest_control')); self.assertIn('tampered_digest', receipt['summary'])

    def test_failed_probes_and_the_impossible_control_reach_the_receipt(self):
        errors = [FileNotFoundError('ac.txt'), subprocess.TimeoutExpired('x', 1), ValueError('op'), ZeroDivisionError()]  # Four failed width probes of six.
        with mock.patch.object(card, '_replay_fc', side_effect=errors + [dict(gain_db=2., gbw_hz=2., headroom_v=2.)] * 2): levers = card._levers({role: {'model': 'nfet_core', 'w': 1e-6} for role in card.ROLES}, dict(gain_db=1., gbw_hz=1., headroom_v=1.), 'lib', 'tt', 'ngspice')
        self.assertEqual([('error' in v) for v in levers.values()], [True] * 4 + [False] * 2); self.assertEqual(len([t for t in card._lever_text(['x'], levers) if 'unavailable' in t]), 4); five = dict(status='FAIL', circuit={}, targets={k: SPEC[k] for k in card.TARGETS}, levers={'W_pair': None, 'I_tail': None}); replay, unsupported = dict(gain_db=1., gbw_hz=1e9, pm_deg=80., headroom_v=.1), dict(status='UNSUPPORTED', limit_id='ANA-LUT-BOUNDS', detail='x')
        with mock.patch.object(card, '_ngspice', return_value='ng'), mock.patch.object(card, '_inclusion', lambda *a: ({}, [])), mock.patch.object(card.sizing, 'size_ota5t', lambda *a, **k: five), mock.patch.object(card, '_simulate_5t', lambda *a: replay), mock.patch.object(card, 'size_fc', lambda *a: unsupported): receipt = card.zprobe_card(self.tables, SPEC)
        self.assertEqual(receipt['verdict'], 'FAIL'); self.assertEqual([t for t in receipt['levers'] if 'unavailable' in t], [f'ota5t: {k}: measurement unavailable (the perturbed replay failed)' for k in five['levers']])
        with mock.patch.object(card.sizing, 'size_ota5t', return_value=unsupported) as size: card._controls(self.tables['nfet_core'].read_bytes(), SPEC, {}, 'tt', 'my.lib'); self.assertEqual(size.call_args.kwargs['library'], 'my.lib')

    def test_receipt_is_published_privately_and_unsafe_targets_are_refused(self):
        (out := self.work / 'out').mkdir(mode=0o700); (shared := self.work / 'shared').mkdir(); os.chmod(shared, 0o755); flicker = dict(request=dict(quantity='flicker_noise')); record = card.write_receipt(out / 'r.json', self.tables, SPEC, **flicker); data = (out / 'r.json').read_bytes(); self.assertEqual((stat.S_IMODE((out / 'r.json').stat().st_mode), data, data.count(b'\n')), (0o600, canonical_json(record), 1))
        self.assertRaises(FileExistsError, card.write_receipt, out / 'r.json', self.tables, SPEC, **flicker); (out / 'link.json').symlink_to(out / 'r.json'); self.assertRaises(ValueError, card.write_receipt, out / 'link.json', self.tables, SPEC, **flicker); self.assertRaises(ValueError, card.write_receipt, shared / 'r.json', self.tables, SPEC, **flicker); self.assertEqual(list(shared.iterdir()), [])


ROOT = Path(__file__).resolve().parents[1]
BLOCK = """import json, sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split('.')[0] == 'checks': raise ImportError('blocked ' + name)
sys.meta_path.insert(0, Block())
try: import checks; raise SystemExit('the blocker does not block')
except ImportError: pass
"""


def isolated(code, data):
    """Run `code` on the JSON `data` in a new interpreter where no checks.* module can be imported; return its JSON."""
    done = subprocess.run([sys.executable, '-B', '-c', BLOCK + 'data = json.loads(sys.stdin.read())\n' + code], input=json.dumps(data),
                          cwd=ROOT, env=dict(os.environ, PYTHONPATH=str(ROOT)), capture_output=True, text=True, timeout=120)
    if done.returncode: raise AssertionError(done.stderr)
    return json.loads(done.stdout)


def checks_imports(name):
    tree = ast.parse((ROOT / f'generators/zprobe/{name}.py').read_text(), feature_version=(3, 9))
    found = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names] + [node.module or '' for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    return [module for module in found if module.split('.')[0] == 'checks']


def alien(topology='5t'):
    """A made-up kit's OTA as CDL and its role map: no ZPDK45 model, supply or instance name."""
    table = {'5t': 'MM1 x inp t VNB:pair MM2 out inn t VNB:pair MM3 x x VPWR VPB:load MM4 out x VPWR VPB:load MM5 t bias VGND VNB:tail MM6 bias bias VGND VNB:tail',
             'fc': 'M0 t b1 VGND VNB:tail M1 x1 inp t VNB:pair M2 x2 inn t VNB:pair M3 x1 b2 VPWR VPB:src M4 x2 b2 VPWR VPB:src M5 y b3 x1 VPB:pcas '
                   'M6 out b3 x2 VPB:pcas M7 y b4 z1 VNB:ncas M8 out b4 z2 VNB:ncas M9 z1 y VGND VNB:mir M10 z2 y VGND VNB:mir'}[topology]
    rows = [(part.split(), role) for part, role in re.findall(r'(M\w+(?: \w+){4}):(\w+)', table)]; ports = 'inp inn out VPWR VGND VPB VNB ' + ('bias' if topology == '5t' else 'b1 b2 b3 b4')
    lines = [f'{" ".join(words)} aln_{"p" if role in ("load", "src", "pcas") else "n"}fet_rvt W=1.2u\n+ L = 150n m=2 $ drawn' for words, role in rows]
    roles = dict(grid_pm=5000, supplies=dict(vdd='VPWR', vss='VGND', vpb='VPB', vnb='VNB'), cdl_subckt=None, models=dict(n='aln_nfet_rvt', p='aln_pfet_rvt'), device_roles={words[0]: role for words, role in rows})
    return '\n'.join(['* clean-room fixture', f'.SUBCKT aln_ota {ports}', *lines, '.ENDS aln_ota', '']), roles


class Portable(Base):
    def test_the_module_imports_no_checks_code_and_the_old_path_is_the_same_object(self):
        self.assertEqual(checks_imports('lut_size'), []); self.assertIs(card, sys.modules['generators.zprobe.lut_size'])
        cdl, roles = alien(); seen = isolated("from generators.zprobe import lut_size as m\ncdl, roles = data\nprint(json.dumps([m.audit_cdl_roles(t, roles)['verdict'] for t in "
                        "(cdl, cdl.replace('W=1.2u', 'W=1.2013u', 1), cdl.replace('W=1.2u', 'W={wn}', 1))] + [sorted(n for n in sys.modules if n.startswith('checks'))]))", [cdl, roles])
        self.assertEqual(seen, ['PASS', 'FAIL', 'UNSUPPORTED', []])

    def test_alien_netlists_pass_and_every_defect_is_reported(self):
        for topology in ('5t', 'fc'):
            record = card.zprobe_card(None, None, role_map=alien(topology)[1], cdl_text=alien(topology)[0])
            self.assertEqual((record['verdict'], validate_receipt(record) == record, record['metrics']['waveform_bytes_retained']), ('PASS', True, 0), record); assert_signed(self, record); self.assertEqual([c['passed'] for c in record['negative_controls']], [True, True, True])
        cdl, roles = alien()
        defects = {'W=5e-324 m is off': ('W=1.2u', 'W=5e-324'), 'L=5e-324 m is off': ('L = 150n', 'L=5e-324'), 'off the 5000 pm grid': ('W=1.2u', 'W=1.2013u'), 'positive length': ('L = 150n', 'L = -150n'), 'needs aln_nfet_rvt': ('aln_nfet_rvt', 'nfet_core'),
                   'role load': ('MM4 out x VPWR VPB', 'MM7 out x VPWR VPB'), 'device without a role': ('.ENDS', 'MM9 out x VGND VNB aln_nfet_rvt W=1u L=150n\n.ENDS'), 'floating': ('MM5 t bias', 'MM5 t nowhere'), 'body on': ('MM1 x inp t VNB', 'MM1 x inp t VPB'), 'drain and source': ('MM2 out inn t', 'MM2 t inn t'),
                   'not a port': ('VGND VPB VNB', 'VPB VNB'), 'positive integer': ('m=2', 'm=0')}
        for text, (old, new) in defects.items():
            with self.subTest(text):
                record = card.audit_cdl_roles(cdl.replace(old, new, 1), roles)
                self.assertEqual(record['verdict'], 'FAIL'); self.assertTrue(any(text in lever for lever in record['levers']), record['levers']); assert_signed(self, record)
        rewired = lambda text, *swaps: functools.reduce(lambda made, swap: made.replace(*swap, 1), swaps, text)  # Only connections move.
        island, grounded = (('MM5 t bias VGND', 'MM5 a bias b'), ('MM6 bias bias VGND', 'MM6 b bias a')), (('MM1 x inp t', 'MM1 x inp VGND'), ('MM2 out inn t', 'MM2 out inn VGND'), ('MM5 t bias', 'MM5 bias bias'))
        for text, netlist, mapping in (('port inn', rewired(cdl, ('out inn t', 'out inp t')), roles), *((f'net {g} is SPICE global ground', re.sub(r'\bt\b', g, cdl), roles) for g in ('0', 'gnd')),
                                       ('port out', rewired(cdl, ('MM2 out', 'MM2 x'), ('MM4 out x', 'MM4 x x')), roles), ('topology:', rewired(cdl, *grounded), roles),
                                       ('net a is floating', rewired(cdl, *island), roles), ('topology:', rewired(cdl, ('MM4 out x', 'MM4 out out')), roles), ('topology:', rewired(cdl, ('VGND VPB VNB', 'VGND VPB VNB x'), ('MM4 out x', 'MM4 out out')), roles), ('topology:', rewired(alien('fc')[0], ('M9 z1 y', 'M9 z1 out'), ('M10 z2 y', 'M10 z2 out')), alien('fc')[1])):
            record = card.audit_cdl_roles(netlist, mapping); self.assertEqual(record['verdict'], 'UNSUPPORTED' if text == 'topology:' else 'FAIL', text); self.assertTrue(any(text in lever for lever in record['levers']), record['levers'])
        swapped = rewired(cdl, ('MM1 x inp t', 'MM1 t inp x'), ('.ENDS', 'MM8 out inn t VNB aln_nfet_rvt W=1.2u L=150n\n.ENDS'))  # Source and drain exchanged; a parallel device.
        self.assertEqual(card.audit_cdl_roles(swapped, roles | dict(device_roles=roles['device_roles'] | {'MM8': 'pair'}))['verdict'], 'PASS')
        broken = [(cdl.replace(old, new, 1), roles) for old, new in (('W=1.2u', 'W=1.2um'), ('.ENDS aln_ota', ''), ('.ENDS', 'Rbad out VGND 1k\n.ENDS'), ('MM1 x inp t VNB', 'MM1 x inp t'), ('* clean', '.option scale=1u\n* clean'), ('W=1.2u', 'W=1.2u unknown_param=1'), ('aln_nfet_rvt', '/ aln_nfet_rvt'), ('VNB aln_nfet_rvt W=1.2u', 'W=1.2u VNB aln_nfet_rvt'), ('VNB aln_nfet_rvt W=1.2u', 'VNB W=1.2u aln_nfet_rvt'), ('x inp t VNB aln_nfet_rvt W=1.2u', 'W=1.2u x inp t VNB aln_nfet_rvt'))] + [(re.sub(r'\bt\b', net, cdl), roles) for net in ('(0)', '(VGND)', 't,z')]
        local, named = '.subckt aln_nfet_rvt d g s b\nRopen d s 1T\n.ends\n', roles | dict(cdl_subckt='aln_ota')
        broken += [(cdl.replace('MM5 t', 'XM5 t') + tail, named | dict(device_roles={name.replace('MM5', 'XM5'): role for name, role in roles['device_roles'].items()})) for tail in ('', local)]  # An external or local X call.
        for text in (cdl + local, *(re.sub(r'\bt\b', net, cdl) for net in ('gnd!', 'ground'))): self.assertEqual(card.audit_cdl_roles(text, named)['verdict'], 'PASS', text)  # M cards never call it; both nets are local.
        broken += [(cdl, roles | change) for change in (dict(grid_pm=0), dict(grid_pm=True), dict(cdl_subckt='other'), dict(extra=1), dict(supplies=dict(vdd='a', vss='A')), dict(supplies=dict(vdd='gnd', vss='VGND')), dict(device_roles={'MM1': 'mixer'}))]
        for text, mapping in broken + [(None, roles), (cdl, {k: v for k, v in roles.items() if k != 'grid_pm'}), (cdl, [])]:
            record = card.audit_cdl_roles(text, mapping); self.assertEqual((record['verdict'], bool(record['levers'])), ('UNSUPPORTED', True), record); assert_signed(self, record)
        for parameters in (dict(tables=self.tables, spec=SPEC, role_map=roles, cdl_text=cdl), dict(tables=self.tables, spec=SPEC, cdl_text=cdl)):
            record = card.zprobe_card(**parameters); self.assertEqual(record['verdict'], 'UNSUPPORTED'); assert_signed(self, record)

    def test_role_map_receipts_are_private_and_the_grid_is_resolved_on_first_use(self):
        cdl, roles = alien()
        for mask in (0o022, 0o002):
            self.addCleanup(os.umask, os.umask(mask)); (out := self.work / f'o{mask}').mkdir(); out.chmod(0o700)
            record = card.write_receipt(out / 'r.json', None, None, role_map=roles, cdl_text=cdl); self.assertEqual((stat.S_IMODE((out / 'r.json').stat().st_mode), (out / 'r.json').read_bytes()), (0o600, canonical_json(record)))
            self.assertRaisesRegex(ValueError, r'"\.\."', card.publish, out / '..' / out.name / 'out.json', record); self.assertEqual([f.name for f in out.iterdir()], ['r.json'])
        self.addCleanup(card._grid_pm.cache_clear); card._grid_pm.cache_clear()
        with mock.patch.object(card, 'ROOT', self.work): self.assertEqual((card.GRID_PM, card.GRID), (5, 5e-12))


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned ngspice 44.2')
class Live(Base):  # Real 120 nm tables from ngspice; sizing is confirmed by an independent replay.
    setUp = lambda self: None  # The real tables below are built once for the class.

    @classmethod
    def setUpClass(cls):
        try: card._ngspice()  # The card's own discovery (NGSPICE, TOOLS_PREFIX, PATH) and its 44.2 check.
        except (RuntimeError, OSError, subprocess.SubprocessError): raise unittest.SkipTest('pinned ngspice 44.2 is not discoverable')
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory())); axes = ([5e-7, 1e-6, 2e-6, 5e-6, 1e-5, 2e-5], LENGTHS, [round(.025 * i, 3) for i in range(41)], [0, .1, .2, .3, .4, .5, .6, .8, 1]); cls.tables = {family: cls.work / f'{family}.npz' for family in ('nfet_core', 'pfet_core')}
        for family, path in cls.tables.items(): lut.generate_lut(path, lut.SealedCard(family), *axes, vbs=[-.3, -.2, -.1, 0], batch_mode='dc_alter')

    def test_a_scaled_table_fails_its_held_out_audit_and_nothing_is_sized(self):
        scaled = {family: rewrite(path, self.work / f'scaled_{family}.npz', edit={'gm_id': lambda a: a * 1.2, 'ft': lambda a: a * 1.2}) for family, path in self.tables.items()}; receipt = card.zprobe_card(scaled, SPEC, samples=48)  # gm_id and ft stay consistent, so only the held-out comparison can object.
        self.assertEqual(receipt['verdict'], 'FAIL'); self.assertGreater(receipt['metrics']['nfet_core_gm_id_sat_max_rel'], card.INCLUSION_LIMITS['gm_id']); self.assertFalse(any(key.startswith(('ota5t', 'fc_')) for key in receipt['metrics']))

    def test_a_self_consistent_ft_and_cgg_error_fails_an_ft_request(self):
        bent = {family: rewrite(path, self.work / f'bent_{family}.npz', edit={'ft': lambda a: a / 10, 'cgg_w': lambda a: a * 10}) for family, path in self.tables.items()}; receipt = card.zprobe_card(bent, SPEC, request=dict(quantity='ft'), samples=48); m = receipt['metrics']; self.assertEqual(receipt['verdict'], 'FAIL'); self.assertTrue(all(m[f'nfet_core_{q}_sat_max_rel'] > card.INCLUSION_LIMITS[q] for q in ('ft', 'cgg_w')), m); self.assertFalse(any(key.startswith(('ota5t', 'fc_')) for key in m))

    def test_pass_replays_both_circuits_and_the_pelgrom_offset(self):
        receipt = card.zprobe_card(self.tables, SPEC, samples=96); self.assertEqual(receipt['verdict'], 'PASS', receipt); m = receipt['metrics']
        for key in ('gain_db', 'gbw_hz', 'pm_deg', 'headroom_v'): self.assertGreaterEqual(m[f'fc_{key}'], SPEC[f'{key}_min'])
        self.assertAlmostEqual(m['fc_pelgrom_replay_ratio'], 1, delta=card.PELGROM_TOL); self.assertTrue(all(c['passed'] for c in receipt['negative_controls']) and 'ota5t_gain_db' in m)

    def test_unreachable_specs_and_extrapolation_never_pass_and_name_levers(self):
        for change, verdicts in (dict(gain_db_min=120), ('FAIL', 'UNSUPPORTED')), (dict(headroom_v_min=.5), ('UNSUPPORTED',)), (dict(gbw_hz_min=5e10), ('UNSUPPORTED',)):
            receipt = card.zprobe_card(self.tables, SPEC | change, samples=48); self.assertIn(receipt['verdict'], verdicts); self.assertTrue(receipt['levers'] and set(receipt['limit_ids']) <= LIMITS.keys(), receipt)
            if receipt['verdict'] == 'FAIL': self.assertTrue(any(re.search(r'[+-]\d+\.\d %', text) for text in receipt['levers']), receipt)  # Measured or marked unavailable.
