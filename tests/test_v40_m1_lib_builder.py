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
        instances.extend([('nfet_core', '719n'), ('nfet_core', '721n'), ('nfet_thkox_x', '1800n')])
        for i, (name, length) in enumerate(instances):
            rail = self.cards[name.removesuffix('_x')]['vdd_v'] * (-1 if name.startswith('p') else 1)
            kind = 'x' if name.endswith('_x') else 'm'
            lines.extend([f'vd{i} d{i} 0 {rail}', f'vg{i} g{i} 0 {0.7 * rail}',
                          f'{kind}{i} d{i} g{i} 0 0 {name} w=1u l={length}'])
            probes.append(f'i(vd{i})')
        lines.extend(['.control', 'op', 'print ' + ' '.join(probes), 'quit', '.endc', '.end'])
        values = builder.measure(builder.Ngspice(self.scratch).run('-b', '\n'.join(lines) + '\n'), probes)
        self.assertTrue(all(abs(current) > 1e-12 for current in values.values()))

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
