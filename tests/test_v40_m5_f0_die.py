# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Counterfactual calculations, receipt refusals and a pinned ngspice coupon."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from tools import zpdk45_f0_die as f0


class F0UnitTests(unittest.TestCase):
    def test_exact_interactions_and_shares(self):
        interactions = dict(zip(f0.MASKS, (0, 5, -2, 4, 3, 2, -4, 6), strict=True))
        errors = {mask: sum(term for key, term in interactions.items()
                           if int(key, 2) & int(mask, 2) == int(key, 2)) for mask in f0.MASKS}
        result = f0.decompose(errors)
        self.assertEqual(result['mobius_interactions_lsb'], interactions)
        self.assertEqual(result['shapley_lsb'], {'P': 4, 'S': 0, 'W': 10})
        self.assertEqual(result['conservation_residual_lsb'], 0)
        with self.assertRaises(ValueError):
            f0.decompose({**errors, '010': float('nan')})

    def test_parameters_and_common_random_numbers(self):
        for seed, banks in ((0, 1), (1, 8), (2**32 - 1, 16)):
            with self.subTest(seed=seed, banks=banks):
                config = f0.Experiment('tt', seed, banks)
                decks = f0.mask_decks(config, isolated=True)
                self.assertEqual(decks, f0.mask_decks(config, isolated=True))
                self.assertEqual(len(set(decks.values())), 8)
                self.assertEqual(decks['111'].count('Xfirst'), banks)
                self.assertEqual(decks['111'].count('Xslice'), 4)
                quiet = f0.die_circuit(config, '111', aggressor='quiet_schedule')
                for first, later in zip(decks['111'].splitlines(), quiet.splitlines(), strict=True):
                    if first != later:
                        self.assertTrue(first.startswith(('Vlogic', 'Vdata', 'Vword')))
        self.assertNotEqual(f0.Experiment(seed=0).draws(), f0.Experiment(seed=1).draws())
        for config in ({'corner': 'ss'}, {'banks': 0}, {'banks': 17},
                       {'seed': -1}, {'seed': 2**32}, {'seed': True}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                f0.Experiment(**config)

    def test_mask_zero_netlist_corruptions_fail_closed(self):
        die_circuit = f0.die_circuit
        for line, replacement in (('Vref ref 0 .50', 'Vref ref 0 .51'),
                                  ('Cwire sample wire_plate 8f', 'Cwire sample wire_plate 9f')):
            def corrupt(experiment, mask, **kwargs):
                deck = die_circuit(experiment, mask, **kwargs)
                self.assertIn(line, deck)
                return deck.replace(line, replacement) if mask == '000' else deck
            with self.subTest(line=line), patch.object(f0, 'die_circuit', side_effect=corrupt):
                with self.assertRaisesRegex(ValueError, 'more than the mutual transfer gains'):
                    f0.mask_decks(f0.Experiment(), isolated=True)

    def test_duplicate_edge_with_another_owner_or_name(self):
        edge = f0.LEDGER.edges[0]
        for duplicate in (replace(edge, owner='S'), replace(edge, element='Rother',
                                                           nodes=edge.nodes[::-1])):
            ledger = f0.ParasiticOwnershipLedger((*f0.LEDGER.edges, duplicate))
            with self.assertRaisesRegex(ValueError, 'Double-counted'):
                ledger.record()

    def test_refuses_symlinks_and_world_writable_output_paths(self):
        f0.BUILD.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(prefix='f0-test-', dir=f0.BUILD) as directory:
            root = Path(directory)
            private = root / 'private'
            private.mkdir(0o700)
            public = root / 'public'
            public.mkdir()
            public.chmod(0o777)
            link = root / 'link'
            link.symlink_to(private, target_is_directory=True)
            with patch.object(f0, 'simulate', side_effect=AssertionError('unexpected simulation')):
                for path in (link, link / 'out', public, public / 'out'):
                    with self.subTest(path=path), redirect_stderr(StringIO()):
                        with self.assertRaises(SystemExit) as caught:
                            f0.main(['run', '--out', str(path)])
                        self.assertEqual(caught.exception.code, 2)
            self.assertEqual(list(private.iterdir()), [])
            self.assertEqual(list(public.iterdir()), [])

    def test_interrupted_publication_leaves_no_receipt(self):
        f0.BUILD.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(prefix='f0-test-', dir=f0.BUILD) as directory:
            root = Path(directory)
            out = root / 'receipt'
            records = {name: {} for name in f0.ARTIFACTS}
            actual_write = f0.write_private_file

            def interrupted_write(path, data):
                if path.name == f0.MANIFEST:
                    self.assertFalse(out.exists())
                    raise OSError('injected write failure')
                actual_write(path, data)

            with (patch.object(f0, 'Spice'), patch.object(f0, 'simulate', return_value=records),
                  patch.object(f0, 'write_private_file', side_effect=interrupted_write)):
                with self.assertRaisesRegex(OSError, 'injected write failure'):
                    f0.run_experiment(f0.Experiment(), out)
            self.assertEqual(list(root.iterdir()), [])


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'coupon requires pinned ngspice')
class LiveF0Coupon(unittest.TestCase):
    def check_rejected_switch(self, mutate_sampler):
        sampler = f0.sampler
        f0.BUILD.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(prefix='f0-test-', dir=f0.BUILD) as directory:
            spice = f0.Spice(Path(directory), monotonic() + 10)
            with patch.object(f0, 'sampler', side_effect=lambda *args: mutate_sampler(sampler(*args))):
                points = f0.measure_switch(spice)
            with self.assertRaisesRegex(ValueError, 'Bootstrap hold sweep failed'):
                f0.analyze_bootstrap(points)

    def test_disconnected_switch_fails_hold_sweep(self):
        self.check_rejected_switch(lambda deck: ''.join(
            line for line in deck.splitlines(keepends=True) if not line.startswith('Msample')))

    def test_permanently_enabled_switch_fails_hold_sweep(self):
        self.check_rejected_switch(lambda deck: deck.replace('v(track)', '1'))

    def test_live_coupon_receipt_and_negative_controls(self):
        f0.BUILD.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(prefix='f0-test-', dir=f0.BUILD) as directory:
            experiment = f0.Experiment(banks=1)
            out = Path(directory) / 'receipt'
            start = monotonic()
            records = f0.run_experiment(experiment, out, wall_limit_s=10)
            self.assertLess(monotonic() - start, 10)
            self.assertEqual(f0.verify_receipt(out), records)
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)
            for artifact in out.iterdir():
                self.assertEqual(stat.S_IMODE(artifact.stat().st_mode), 0o600)
            causal, sensitivity, evidence, _ = [records[name] for name in f0.ARTIFACTS]
            self.assertEqual(causal['simulator']['ngspice_version'], '44.2')
            self.assertEqual(set(causal['active']), set(f0.MASKS))
            self.assertGreater(causal['quiet_recovery_ratio'], 0)
            self.assertGreater(sensitivity['isolation']['substrate_magnitude_ratio'], 2)
            self.assertLess(evidence['bootstrap']['endpoint_inl_lsb'], .002)
            with self.assertRaisesRegex(ValueError, 'did not selectively worsen'):
                f0.analyze_isolation(causal, causal)
            for observable, node, change in (('dc_v', 'sample', .001),
                                             ('diagonal_f', 'sample_ac_f', 1e-14)):
                corrupted = deepcopy(causal['active'])
                corrupted['000'][observable][node] += change
                with self.assertRaisesRegex(ValueError, 'invariance failed'):
                    f0.analyze_cases(experiment, corrupted, isolated=True)
            self.check_tampering(out, records)

    def check_tampering(self, out, records):
        command = [sys.executable, '-B', str(f0.ROOT / 'tools/zpdk45_f0_die.py'),
                   'verify', '--receipt', str(out)]
        self.assertEqual(subprocess.run(command, capture_output=True).returncode, 0)
        causal_name, assumption_name, _, ledger_name = f0.ARTIFACTS
        path = out / causal_name
        sealed = path.read_bytes()
        path.write_bytes(b'[' + sealed[1:])
        status = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(status.returncode, 2)
        self.assertIn('SHA-256 manifest mismatch', status.stderr)
        path.write_bytes(sealed)
        path.chmod(0o777)
        with self.assertRaisesRegex(ValueError, 'private ownership'):
            f0.verify_receipt(out)
        path.chmod(0o600)

        for name, key, value, message in (
                (assumption_name, 'undeclared_bsim4_default_pct', 0.1, 'Undeclared BSIM4 defaults'),
                (ledger_name, 'edges', records[ledger_name]['edges'] * 2, 'double-counted'),
                (causal_name, 'conservation_residual_lsb', .1, 'derived values are inconsistent')):
            with self.subTest(name=name):
                changed = dict(records)
                changed[name] = {**records[name], key: value}
                encoded = {file: f0.canonical(record) for file, record in changed.items()}
                (out / name).write_bytes(encoded[name])
                (out / f0.MANIFEST).write_bytes(f0.canonical(f0.manifest(encoded)))
                with self.assertRaisesRegex(ValueError, message):
                    f0.verify_receipt(out)
                (out / name).write_bytes(f0.canonical(records[name]))
        (out / f0.MANIFEST).write_bytes(f0.canonical(f0.manifest(
            {name: f0.canonical(record) for name, record in records.items()})))
        with redirect_stdout(StringIO()):
            self.assertIsNone(f0.main(['verify', '--receipt', str(out)]))
