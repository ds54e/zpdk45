# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Live receipt, gate, publication and native library controls."""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.common import single_thread_env
from models.fit import v40_lib_builder as builder
from models.fit import v40_pipeline as pipeline
from models.fit.run import parse_library
from tools.strict_io import parse_strict_json

# Explicit effective values, including the integer selectors, from ngspice.
DEFAULTS = dict(ados=1.0, k3=80.0, lpe0=1.74e-7, ndep=1.7e17, noff=1.0,
                nsub=6e16, tnom=27.0, ua=1e-9, vbm=-3.0, vfb=-1.0, w0=2.5e-6, xt=1.55e-7,
                binunit=1, diomod=1, fnoimod=1, paramchk=1, permod=1)
THERMAL = dict(nfet_core=0.95, pfet_core=0.96, nfet_hvt=0.93, pfet_hvt=0.94,
               nfet_thkox=0.98, pfet_thkox=0.98)


def canonical(record):
    return json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def fixture():
    cards = {}
    for suffix in ('', '_hvt', '_thkox'):
        source = (builder.LIB_DIR / f'zpdk45{suffix}.lib').read_text()
        for name, body in re.findall(r'(?ms)^\.model (\S+) \w+ \(\n(.*?)^\+ \)', source):
            family = name.split('.')[0]
            mos, rail = builder.FAMILIES[family]
            p = DEFAULTS | {key: float(value) for key, value in re.findall(r'(\w+)\s*=\s*(\S+)', body)}
            low, high = p.pop('lmin', 180e-9), p.pop('lmax', 1800e-9)
            if suffix == '_thkox':
                p.update(toxm=3e-9, toxp=3e-9)
            p.update(vsat=min(p['vsat'], 1.6e5 if mos == 'nmos' else 1e5),
                     dsub=min(1.45, max(0.55, p.get('dsub', 0.56))), capmod=2, xpart=0.5,
                     tnoimod=0, ntnoi=THERMAL[family], igcmod=0, cf=5e-9)
            params = p if family != 'nfet_core' else dict(l_split_m=7.2e-7, bin_short=p.copy(), bin_long=p)
            cards[family] = dict(schema='zpdk45-v40-m1-candidate-v1', family=family, mos_type=mos,
                                 vdd_v=rail, l_range_m=[low, high], seed=2, max_rel_err=0.05, params=params,
                                 bin_mode='single' if params is p else 'ks3_2bin')
    return cards


class LibraryBuilder(unittest.TestCase):
    def setUp(self):
        build = builder.ROOT / 'build'
        build.mkdir(exist_ok=True)
        self.scratch = Path(self.enterContext(TemporaryDirectory(prefix='test-v40-', dir=build)))
        self.inbox = self.scratch / 'candidates'
        self.inbox.mkdir()
        self.cards = fixture()
        for card in self.cards.values():
            self.write(card)
        self.out = self.scratch / 'handoff'

    def write(self, card, stem=None):
        card['card_sha256'] = sha256(canonical(card['params'])).hexdigest()
        (self.inbox / f"{stem or card['family']}.json").write_bytes(canonical(card))

    def cli(self, seed=1, expected=0):
        command = [sys.executable, '-B', '-m', 'models.fit.v40_lib_builder', str(self.inbox), '--out', str(self.out)]
        result = subprocess.run(command, cwd=builder.ROOT, capture_output=True, text=True, timeout=240,
                                env=single_thread_env(extra={'PYTHONHASHSEED': str(seed)}))
        if result.returncode != expected:
            self.fail(f'exit {result.returncode} (expected {expected}): {result.stdout}{result.stderr}')
        return result.stderr

    def refused(self, message):
        self.assertIn(message, self.cli(expected=2))
        self.assertFalse(self.out.exists())

    def test_round_trip(self):
        core = self.cards['nfet_core']
        geometry = dict(dmcgt=0, geomod=0, permod=1, dwj=0)
        for key in (*builder.diffusion_defaults(), 'permod'):
            del core['params']['bin_short'][key]
        core['params']['bin_long'].update(geometry)
        self.write(core)
        thick = self.cards['nfet_thkox']
        alternative = thick | dict(seed=17, params=thick['params'] | {'kf': 0.0})
        self.write(alternative, 'alternative')
        expected = min((self.cards['nfet_thkox'], alternative), key=lambda card: card['card_sha256'])
        bad = deepcopy(self.cards['nfet_core'])
        bad['params']['bin_long']['u0'] *= 1.2
        self.write(bad | {'max_rel_err': 0.01}, 'seam_failure')
        ranked = self.cards['pfet_hvt']
        self.write(ranked | dict(target_passed=1, target_total=100, max_rel_err=0.1))
        self.write(ranked | dict(target_passed=99, target_total=100, max_rel_err=0.5), 'ranked')
        outputs = []
        for seed in (1, 42):
            self.out = self.scratch / f'sealed-{seed}'
            self.cli(seed)
            self.assertEqual({stat.S_IMODE(path.stat().st_mode) for path in self.out.iterdir()}, {0o600})
            outputs.append({path.name: path.read_bytes() for path in self.out.iterdir()})
        self.assertEqual(outputs[0], outputs[1])
        manifest = parse_strict_json(outputs[0].pop('m1_reseal_handoff.json'), 'handoff')
        self.assertEqual(manifest.pop('handoff_sha256'), sha256(canonical(manifest)).hexdigest())
        self.assertEqual(manifest['files'], {name: sha256(raw).hexdigest() for name, raw in outputs[0].items()})
        self.assertEqual(manifest['schema'], 'zpdk45-v40-m1-m2-handoff-v1')
        self.assertEqual(manifest['base_sha'], '6c21760021413d494ff2c85a3bea91c279dfe07c')
        self.assertEqual(manifest['ngspice_version'], '44.2')
        self.assertEqual(manifest['winners']['nfet_thkox']['seed'], expected['seed'])
        winner = manifest['winners']['pfet_hvt']
        self.assertEqual((winner['target_passed'], winner['target_total'], winner['max_rel_err']), (99, 100, 0.5))
        self.assertEqual(manifest['winners']['nfet_core']['card_sha256'], self.cards['nfet_core']['card_sha256'])
        bins = parse_strict_json(outputs[0]['model_form_limits.json'], 'limits')['families'].values()
        self.assertTrue(all(math.isfinite(m['gate_row_sd_asymmetry']) for family in bins for m in family['bins']))
        self.assertTrue(all(card['gates_passed'] for card in manifest['winners'].values()))
        ledger = parse_strict_json(outputs[0]['default_dominance_ledger.json'], 'ledger')
        self.assertEqual(ledger['undeclared_dominant_count'], 0)
        self.assertTrue(all(audit['undeclared'] for audits in ledger['families'].values() for audit in audits))

        path = self.out / 'zpdk45_v40.lib'
        builder.assert_hoisted_lib(path.read_text())
        lines, probes = ['v4.0 native library', f'.lib "{path}" tt'], []
        instances = [(name, '180n' if 'thkox' in name else '720n') for name in self.cards]
        instances.extend((name + '_x', '180n' if 'thkox' in name else '50n') for name in self.cards)
        instances.extend([('nfet_core', '719n'), ('nfet_core', '721n'), ('nfet_thkox_x', '1800n')])
        for i, (name, length) in enumerate(instances):
            rail = self.cards[name.removesuffix('_x')]['vdd_v'] * (-1 if name.startswith('p') else 1)
            kind = 'x' if name.endswith('_x') else 'm'
            lines.extend([f'vd{i} d{i} 0 {rail}', f'vg{i} g{i} 0 {0.7 * rail}',
                          f'{kind}{i} d{i} g{i} 0 0 {name} w=1u l={length}'])
            probes.append(f'i(vd{i})')
        lines += ['vdwide dwide 0 1', 'xwide dwide dwide 0 0 nfet_core_x w=2u l=50n']
        probes.append('i(vdwide)')
        lines.extend(['.control', 'op', 'print ' + ' '.join(probes), 'quit', '.endc', '.end'])
        sim = builder.Ngspice(self.scratch)
        values = builder.measure(sim.run('-b', '\n'.join(lines) + '\n'), probes)
        self.assertTrue(all(abs(current) > 1e-12 for current in values.values()))
        for name, width, length in [('nfet_core_x', '1001n', '50n'), ('pfet_hvt_x', '1u', '51n'),
                                    ('pfet_thkox_x', '1u', '181n')]:
            deck = (f'Wrapper geometry refusal\n.lib "{path}" tt\n'
                    f'x1 d 0 0 0 {name} w={width} l={length}\nvd d 0 0\n.op\n.end\n')
            with self.subTest(name=name), self.assertRaisesRegex(builder.Rejected, 'zpdk45_refuse_'):
                sim.run('-b', deck)
        families = set()
        for family, body in re.findall(r'(?ms)^\.model (\w+)\.\d+ [np]mos \(\n(.*?)^\+ \)', path.read_text()):
            families.add(family)
            params = {name: float(value) for name, value in re.findall(r'(?m)^\+ (\w+)=(\S+)$', body)}
            with self.subTest(family=family, low=params['lmin']):
                card = pipeline.Card(family, params)
                self.assertEqual((card.parameters['igcmod'], card.parameters['igbmod']), (1, 1))
                self.assertEqual((params['dmcg'], params['dmci']), (1.075e-7, 5.75e-8))
                if family == 'nfet_core' and params['lmin'] == builder.L_SPLIT:
                    self.assertEqual({key: params[key] for key in geometry}, geometry)
                elif family == 'nfet_core':
                    self.assertTrue(geometry.keys().isdisjoint(params))
                else:
                    self.assertNotIn('dmcgt', params)
                for key in ('vtho', 'lvtho', 'lvsat', 'wvsat', 'pdsub'):
                    with self.assertRaisesRegex(ValueError, rf'{key} is controlled'):
                        pipeline.Card(family, params | {key: 1e6})
                with self.assertRaisesRegex(ValueError, 'finite'):
                    pipeline.Card(family, params | {'wmax': float('nan')})
        self.assertEqual(families, builder.FAMILIES.keys())

    def test_direct_core_diffusion_capacitance(self):
        source = builder.LIB_DIR / 'zpdk45.lib'
        params = parse_library(source.read_text())['n']
        params['dsub'] = 0.56
        for name in ('dmcg', 'dmci'):
            del params[name]
        low, high = params['lmin'], params['lmax']
        card = builder.Candidate('nfet_core', 'nmos', 1, 1, 'single', 0, '',
                                 (builder.ModelBin(params, low, high),))
        staged = self.scratch / 'staged.lib'
        staged.write_bytes(builder.emit_library({card.family: card}))
        control = self.scratch / 'missing_diffusion.lib'
        control.write_text(re.sub(r'(?m)^\+ dm(?:cg|ci)=.*\n', '', staged.read_text()))
        sim = builder.Ngspice(self.scratch)
        commands, probes = builder.capacitance_drive('d', 'd')
        def cdd(path, instance='m0 d g s 0 nfet_core'):
            deck = '\n'.join([
                'Core zero-bias capacitance', f'.temp {builder.TEMPERATURE_C}',
                '.options wnflag=1 reltol=1e-9 abstol=1e-20 vntol=1e-11',
                f'.lib "{path}" tt', 'vg g 0 0', 'vd d 0 0', 'vs s 0 0',
                f'{instance} w=1u l=50n', '.control', 'set numdgt=17',
                *commands, 'quit', '.endc', '.end', '',
            ])
            output = sim.run('-b', deck)
            return builder.measure(output, probes)['cdd']
        expected = cdd(source)
        direct = cdd(staged)
        self.assertAlmostEqual(direct * 1e18, expected * 1e18, places=1)
        self.assertAlmostEqual(cdd(staged, 'x0 d g s 0 nfet_core_x') * 1e18, direct * 1e18, places=1)
        self.assertLess(cdd(control) / expected, 0.7)

    def test_rejects_unpublishable_bins(self):
        for changes, error in ((dict(dmcg=0), 'dmcg conflicts'), (dict(dmci=0), 'dmci conflicts'),
                               (dict(dmcg=0, dmci=0), 'dmcg conflicts'),
                               (dict(dmcgt=1.65e-7), 'dmcgt conflicts'),
                               (dict(geomod=8), 'geomod conflicts'), (dict(geomod=3), 'geomod conflicts'),
                               (dict(permod=0), 'permod conflicts'), (dict(dwj=50e-9), 'dwj conflicts'),
                               (dict(xw=50e-9), 'xw conflicts'), (dict(dwc=50e-9), 'dwj conflicts'),
                               (dict(wint=50e-9), 'dwj conflicts'),
                               (dict(wl=2.5e-15), 'wlc conflicts'), (dict(wlc=2.5e-15), 'wlc conflicts'),
                               (dict(ww=5e-14), 'wwc conflicts'), (dict(wwc=5e-14), 'wwc conflicts'),
                               (dict(wwl=2.5e-21), 'wwlc conflicts'), (dict(wwlc=2.5e-21), 'wwlc conflicts'),
                               (dict(wmin=1e-6, wmax=1e-6), 'invalid native model bin bounds'),
                               (dict(vtho=.9), 'vtho is controlled'), (dict(lvsat=1e6), 'lvsat is controlled')):
            with self.subTest(changes=changes):
                card = deepcopy(self.cards['nfet_core'])
                for name in ('bin_short', 'bin_long'):
                    card['params'][name].update(changes)
                self.write(card)
                self.refused(error)
                candidate = builder.load_candidate(self.inbox / 'nfet_core.json')
                with self.assertRaisesRegex(builder.Rejected, error):
                    builder.emit_library({candidate.family: candidate})
                self.assertEqual(list(self.scratch.glob('.stage-receipt-*')), [])

    def test_bad_receipts(self):
        path = self.inbox / 'pfet_core.json'
        path.unlink()
        self.refused('missing families: pfet_core')
        path.write_text('[' * 10000)
        self.refused('recursion')
        card = self.cards['pfet_core']
        for key, value in [('vsat', 709152.5), ('capmod', 1), ('diomod', 1.5), ('paramchk', 1.5), ('permod', 1.5)]:
            self.write(card | {'params': card['params'] | {key: value}})
            self.refused(key)
        path = self.inbox / 'nfet_core.json'
        for name in ('bin_short', 'bin_long'):
            card = deepcopy(self.cards['nfet_core'])
            card['params'][name]['diomod'] = 1.0
            self.write(card)
            path.write_bytes(path.read_bytes().replace(b'"diomod":1.0,', b'"diomod":1.00000000000000001,'))
            self.assertRaisesRegex(builder.Rejected, 'diomod must be an exact integer', builder.load_candidate, path)

    def test_default_dominance_controls(self):
        sim = builder.Ngspice(self.scratch)
        card = builder.load_candidate(self.inbox / 'nfet_core.json')
        model = card.bins[0]
        params = {k: v for k, v in model.params.items() if k not in ('diomod', 'vfb')}
        _, audit = builder.default_ledger(sim, card, replace(model, params=params))
        self.assertEqual(audit['undeclared_dominant_count'], 0)
        self.assertEqual(audit['derived_from_declared'], {'vfb': 'vth0'})
        self.assertEqual(audit['discrete_selectors']['diomod'], 1)
        for key, dominant in [('vth0', 'vfb'), ('u0', 'u0')]:
            omitted = {k: v for k, v in params.items() if k != key}
            with self.assertRaisesRegex(builder.Rejected, 'undeclared dominant parameters: .*' + dominant):
                builder.default_ledger(sim, card, replace(model, params=omitted))

    def test_nonperturbable_readback(self):
        card = builder.load_candidate(self.inbox / 'nfet_core.json')
        model, baseline = card.bins[0], {'id_sat': 1.0}
        for key, value in [('diomod', 1.5), ('unknownflag', 1)]:
            query = f'@dut[{key}]'
            table = f' BSIM4 models\n model dut\n {key} {value}\n\n'
            box = ''.join(f'@dut[{k}] = {model.params[k]}\n' for k in ('capmod', 'xpart', 'vsat', 'dsub'))
            readback = f'{query} = {value}\n'
            omitted = replace(model, params={k: v for k, v in model.params.items() if k != key})
            with (patch.object(builder, 'ledger_observables', side_effect=[(baseline, table), (baseline, readback)]),
                  patch.object(builder.Ngspice, 'bench', return_value=box + readback),
                  self.assertRaisesRegex(builder.Rejected, r'\+1% perturbation did not apply')):
                builder.default_ledger(builder.Ngspice(self.scratch), card, omitted)

    def test_invalid_pass_counts(self):
        for passed, total in [(True, 1), (0, False), (1.0, 2), ('0', 2), (None, 2), (2, 1),
                              (0, 0), (-1, 2), (0, -1), (..., 1), (0, ...)]:
            counts = {k: v for k, v in [('target_passed', passed), ('target_total', total)] if v is not ...}
            self.write(self.cards['nfet_core'] | counts)
            with self.assertRaisesRegex(builder.Rejected, 'target_passed'):
                builder.load_candidate(self.inbox / 'nfet_core.json')

    def test_live_measurement_controls(self):
        sim = builder.Ngspice(self.scratch)
        card = builder.load_candidate(self.inbox / 'nfet_core.json')
        self.assertRaisesRegex(builder.Rejected, 'no model bins', builder.verify_candidate, sim, replace(card, bins=()))
        self.assertRaisesRegex(builder.Rejected, 'at least one measurement', builder.measure, '', ())
        long = card.bins[-1]
        with self.assertRaisesRegex(builder.Rejected, 'gate-driven S/D capacitance symmetry residual'):
            builder.charge_and_capacitance(sim, card, replace(long, params=long.params | dict(cgso=1e-8)))
        params = long.params | dict(rdsmod=1, rswmin=1000, rdwmin=1000, ntnoi=1.1504153801835675)
        del params['cf']
        with self.assertRaisesRegex(builder.Rejected, r'FDT tnoimod=0 residual 0\.174706'):
            builder.verify_candidate(sim, replace(card, bins=(replace(long, params=params),), bin_mode='single'))
        measure = builder.measure
        def drift(output, names):
            changes = {'qg8': 1e-15, 'qb8': -1e-15}
            return {key: value + changes.get(key, 0) for key, value in measure(output, names).items()}
        with patch.object(builder, 'measure', drift), self.assertRaisesRegex(builder.Rejected, 'closed-loop'):
            builder.charge_and_capacitance(sim, card, long)
        samples = [f'i(vd) = {value}' for value in (-2, -1, -0.5, 2, 1, 0.5)]
        with (patch.object(sim, 'bench', side_effect=samples),
              self.assertRaisesRegex(builder.Rejected, 'current=2, slope=0')):
            builder.check_seam(sim, card)

    def test_output_controls(self):
        with self.assertRaisesRegex(ValueError, 'embedded .model'):
            builder.assert_hoisted_lib('.subckt x d g s b\n  .MoDeL local nmos level=54\n.ends x\n')
        parent, link = self.inbox, self.scratch / 'link'
        link.symlink_to(parent, target_is_directory=True)
        for directory, mode, error in [(link, 0o700, 'Symlink'), (parent, 0o777, 'Unsafe receipt parent')]:
            parent.chmod(mode)
            self.out = directory / 'handoff'
            self.refused(error)
