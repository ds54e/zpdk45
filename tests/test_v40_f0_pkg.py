# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast controls for the F0 deck, analysis and receipt command."""
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.mixed import counterfactual_f0 as f0
from generators.zprobe import ms_check
from models.fit import assume


class AssumptionTests(unittest.TestCase):
    def test_declared_technology_bands_in_si(self):
        bands = assume.load_profile(f0.F0_PROFILE, tech=f0.ROOT/'tech')
        for key, nominal in (('package_r_ohm', .15), ('package_l_h', 1e-9),
                             ('package_c_f', .4e-12), ('substrate_r_ohm', 30.)):
            self.assertEqual(bands[key], dict(low=nominal/2, nominal=nominal, high=nominal*2))
        self.assertEqual(bands['wire_coupling_f'], f0.F0_PROFILE['parameters']['wire_coupling_f'])

    def test_run_die_stamps_live_bands_and_series_decap(self):
        write_deck = f0.write_deck
        def check_deck(work, corner, seed, bands, **options):
            self.assertEqual(bands, assume.load_profile(f0.F0_PROFILE, tech=f0.ROOT/'tech'))
            ownership, points, config = write_deck(work, corner, seed, bands, **options)
            self.assertEqual(ownership['double_counted_edges'], 0)
            for tag in ('nom', 'control', *(f'a{i}' for i in range(len(points)))):
                for prefix, nodes, value in [('r', [f'pkg{tag}', f'decap{tag}'], 1.5),
                                             ('c', [f'decap{tag}', '0'], 50e-12)]:
                    self.assertEqual(ownership['edges'][f'{prefix}decap{tag}'],
                                     dict(owner='on_die_decap', terminals=nodes, value_si=value))
            return ownership, points, config
        with (tempfile.TemporaryDirectory() as work, patch.object(f0, 'BUILD', Path(work)),
              patch.object(f0, 'spice_version', return_value='44.2'),
              patch.object(f0, 'executable', return_value='ngspice'),
              patch.object(f0, 'write_deck', side_effect=check_deck),
              patch.object(f0, 'guarded_spice_command', side_effect=InterruptedError),
              self.assertRaises(InterruptedError)):
            f0.run_die('ss', 13, 'active')

    def test_exact_factorial_variance_includes_interactions(self):
        band = {'low': 1., 'nominal': 2., 'high': 3.}
        bands = {'R': band, 'L': band}
        data = {(l, r): {'offset': 20 + 2*l + r + 3*l*r, 'constant': 42}
                for (l, r), _ in assume.factorial_points(bands)}
        metrics = assume.variance_contributions(bands, data)['metrics']
        self.assertEqual(metrics['offset']['mean'], 20)
        self.assertEqual(metrics['offset']['variance'], 14)
        self.assertAlmostEqual(metrics['offset']['fraction_by_parameter']['L'], 8.5/14)
        self.assertAlmostEqual(metrics['offset']['fraction_by_parameter']['R'], 5.5/14)
        self.assertEqual(metrics['offset']['terms'][-1],
                         {'parameters': ['L', 'R'], 'fraction': 9/14})
        self.assertEqual(metrics['constant']['fraction_by_parameter'], {'L': 0., 'R': 0.})
        del data[-1, -1]
        with self.assertRaisesRegex(ValueError, 'every endpoint'):
            assume.variance_contributions(bands, data)

    def test_tech_merge_and_explicit_profile(self):
        fallback = f0.F0_PROFILE
        tech = Path(self.enterContext(tempfile.TemporaryDirectory()))
        band = {'low': 1., 'nominal': 2., 'high': 3.}
        for name, parameter in (('package', 'package_r_ohm'), ('substrate', 'substrate_r_ohm')):
            (tech/f'{name}.json').write_text(json.dumps({'parameters': {parameter: band}}))
        loaded = assume.load_profile(fallback, tech=tech)
        self.assertEqual(loaded, dict(fallback['parameters'], package_r_ohm=band, substrate_r_ohm=band))
        explicit = {'parameters': {'wire_coupling_f': band}}
        self.assertEqual(assume.load_profile(fallback, tech=tech, profile=explicit), explicit['parameters'])
        for bad in (0.01, float('nan'), False, -1):
            explicit['undeclared_bsim4_default_pct'] = bad
            with self.assertRaisesRegex(ValueError, 'undeclared_bsim4_default_pct'):
                assume.load_profile(fallback, tech=tech, profile=explicit)
        for value in ('0.01,"undeclared_bsim4_default_pct":0', '1e-999', 'NaN'):
            (tech/'package.json').write_text('{"parameters":{},"undeclared_bsim4_default_pct":'+value+'}')
            with self.assertRaises(ValueError):
                assume.load_profile(fallback, tech=tech)


class MaskTests(unittest.TestCase):
    def test_adjacent_cdac_code_uses_reference_swing(self):
        low = f0.front_end('tt', 8, .5)
        high = f0.front_end('tt', 9, .5)
        changed, = [after for before, after in zip(low, high, strict=True) if before != after]
        self.assertTrue(changed.startswith('Vdac0 '))
        swing = float(changed.split('PULSE(0 ')[1].split()[0])
        self.assertEqual(f0.LSB_V, swing/16)

    def test_shapley_handles_joint_effects(self):
        values = {mask: 2*int(mask[0]) - int(mask[1]) + 3*(mask == '111') for mask in f0.MASKS}
        phi, residual = f0.shapley(values)
        self.assertEqual(phi, {'P': 3., 'S': 0., 'W': 1.})
        self.assertEqual(residual, 0)
        del values['111']
        with self.assertRaises(ValueError):
            f0.shapley(values)

    def test_diagonal_control_on_mask_000(self):
        rows = dict.fromkeys(f0.MASKS, (.25, 4e-14))
        self.assertEqual(f0.validate_diagonals(rows)['max_dc_delta_v'], 0)
        for dc, cap in ((.25 + 2e-9, 4e-14), (.25, 4e-14 * (1 + 2e-9))):
            rows['000'] = dc, cap
            with self.assertRaisesRegex(ValueError, 'diagonal invariance'):
                f0.validate_diagonals(rows)

    def test_guard_control_requires_selective_worsening(self):
        guarded = {'P': .003, 'S': -.001, 'W': .002}
        unguarded = dict(guarded, S=-.002)
        f0.validate_guard(guarded, unguarded)
        with self.assertRaisesRegex(ValueError, 'increase substrate coupling'):
            f0.validate_guard(guarded, guarded)
        with self.assertRaisesRegex(ValueError, 'changed another pathway'):
            f0.validate_guard(guarded, dict(unguarded, W=.003))

    def test_masks_and_guard_keep_victim_edges(self):
        bands = assume.load_profile(f0.F0_PROFILE, tech=f0.ROOT/'tech')
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            guarded, points, config = f0.write_deck(work, 'tt', 13, bands)
            self.assertEqual(config['cdac_lsb_v'], f0.LSB_V)
            unguarded, _, _ = f0.write_deck(work, 'tt', 13, bands, guard=False)
            self.assertEqual(len(points), 32)
            self.assertEqual(guarded['double_counted_edges'], 0)
            self.assertEqual(unguarded['edges'],
                             {name: guarded['edges'][name] for name in unguarded['edges']})
            self.assertTrue(any(edge['owner'] == 'guard_ring' for edge in guarded['edges'].values()))
            self.assertFalse(any(edge['owner'] == 'guard_ring' for edge in unguarded['edges'].values()))
            deck = (work/'f0.cir').read_text()
            for mask in f0.MASKS:
                self.assertIn(f'Iac{mask} 0 victim{mask} dc 0 ac 1', deck)
                for path, bit, source in zip(f0.PATHWAYS, mask, ('pkgnom', 'subnom', 'dig0_1'),
                                             strict=True):
                    self.assertIn(f'E{path}{mask} plate{path}{mask} 0 '
                                  f'{source if bit == "1" else "0"} 0 1', deck)
            self.assertEqual(f0.model_for('ff_125c')[1:], ('ff', 125))


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))/'receipt'
        runs = {}
        for schedule, scale in (('active', 1/1024), ('quiet_schedule', 1/2048)):
            masks = {mask: int(mask, 2)*scale for mask in f0.MASKS}
            runs[schedule] = dict(masks=masks, shapley_v=dict(P=4*scale, S=2*scale, W=scale),
                                  conservation_residual_v=0., comparator_output_v=dict.fromkeys(f0.MASKS, 0.))
        diagonals = f0.validate_diagonals(dict.fromkeys(f0.MASKS, (.25, 4e-14)))
        self.documents = {
            'causal_receipt.json': dict(schema_version=2, corner='tt', seed=13, mask_order=f0.PATHWAYS,
                                        runs=runs, quiet_recovery_ratio=.5),
            'ecf_and_limits.json': {'diagonal_invariance': diagonals},
            'assumption_sensitivity.json': {'undeclared_bsim4_default_pct': 0.0},
            'parasitic_ownership_ledger.json': {'double_counted_edges': 0, 'edges': {}},
        }
        self.run_args = ['run', '--corner', 'tt', '--seed', '13', '--aggressor', 'active',
                         '--out', str(self.out)]

    def verify_cli(self):
        script = 'from checks.mixed.counterfactual_f0 import main; raise SystemExit(main())'
        return subprocess.run([sys.executable, '-B', '-c', script, 'verify', '--receipt', str(self.out)],
                              capture_output=True, text=True, timeout=5)

    def test_private_canonical_roundtrip_and_single_byte_control(self):
        self.out.mkdir()
        with patch.object(f0, 'run_die', return_value=self.documents) as run:
            self.assertEqual(f0.main(self.run_args), 0)
            run.assert_called_once_with('tt', 13, 'active')
        documents = f0.verify(self.out)
        self.assertEqual(documents, self.documents)
        self.assertEqual(ms_check._sample(documents['causal_receipt.json'], 'tt')['disturbance_v'], 7/1024)
        for path in self.out.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.verify_cli().returncode, 0)
        path = self.out/'causal_receipt.json'
        with self.assertRaises(OSError):
            f0.seal(self.out, self.documents)
        path.write_bytes(path.read_bytes().replace(b'"seed":13', b'"seed":14'))
        result = self.verify_cli()
        self.assertEqual(result.returncode, 2)
        self.assertIn('causal_receipt.json SHA-256 mismatch', result.stderr)

    def test_disclosure_faults_exit_two_without_publishing(self):
        for name, field, value in (
                ('assumption_sensitivity.json', 'undeclared_bsim4_default_pct', 0.1),
                ('parasitic_ownership_ledger.json', 'double_counted_edges', 1)):
            with self.subTest(field=field):
                bad = self.documents | {name: {field: value}}
                with patch.object(f0, 'run_die', return_value=bad), redirect_stderr(StringIO()):
                    self.assertEqual(f0.main(self.run_args), 2)
                self.assertFalse(self.out.exists())

        ledger = f0.ParasiticOwnershipLedger()
        ledger.add('Cpk', 'package', ('a', 'b'), 1e-12)

        def duplicate(*_):
            ledger.add('cpk', 'wire', ('b', 'a'), 1e-12)

        with patch.object(f0, 'run_die', side_effect=duplicate), redirect_stderr(StringIO()) as stderr:
            self.assertEqual(f0.main(self.run_args), 2)
        self.assertIn('Double-counted parasitic edge', stderr.getvalue())
        self.assertFalse(self.out.exists())

    def test_refuses_unsafe_receipt_parents(self):
        real = self.out.parent/'real'
        real.mkdir()
        alias = self.out.parent/'alias'
        alias.symlink_to(real, target_is_directory=True)
        with patch.object(f0, 'run_die', return_value=self.documents), redirect_stderr(StringIO()):
            for parent, mode in ((alias, 0o700), (real, 0o777), (real, 0o1777)):
                real.chmod(mode)
                self.assertEqual(f0.main(self.run_args[:-1] + [str(parent/'receipt')]), 2)
        self.assertEqual(list(real.iterdir()), [])
