# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check attribution, native measurements and fail-closed challenge receipts."""
from contextlib import redirect_stderr
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.common import guarded_spice_command
from checks.mixed import counterfactual_f0 as native, f0_extensions as f0


class Attribution(unittest.TestCase):
    def test_interactions_are_split_and_conserved(self):
        values = {0: 7, 1: 9, 2: 4, 3: 12, 4: 11, 5: 5, 6: 18, 7: 30}
        phi, dividends, residual = f0.attribute(values)
        self.assertEqual(dividends, {0: 7, 1: 2, 2: -3, 3: 6, 4: 4, 5: -8, 6: 10, 7: 12})
        self.assertEqual(phi, {'P': 5, 'S': 9, 'W': 9})
        self.assertLessEqual(residual, 1e-12)

    def test_mask_order_is_psw(self):
        self.assertEqual([f0.mask_label(mask) for mask in f0.MASKS],
                         ['000', '100', '010', '110', '001', '101', '011', '111'])

    def test_breaking_mask_000_diagonal_raises(self):
        base = {'dc_v': [0.35, 1, 0, 0, 0], 'self_cap_f': 6e-12}
        masks = {mask: base.copy() for mask in f0.MASKS}
        self.assertEqual(f0.diagonal(masks), {'dc_error_v': 0, 'self_cap_relative_error': 0})
        for change in ({'dc_v': [0.35, 1, 2e-9, 0, 0]}, {'self_cap_f': 6e-12 * (1 + 2e-9)}):
            with self.subTest(change=change):
                masks[0] = base | change
                with self.assertRaisesRegex(ValueError, 'Diagonal invariance failed'):
                    f0.diagonal(masks)

    def setUp(self):
        self.nominal = {'phi_lsb': {'P': -2, 'S': 1, 'W': -.5},
                        'msb_error_lsb': 1.5, 'peak_droop_v': .012}

    def fault(self, **changes):
        return self.nominal | {'phi_lsb': self.nominal['phi_lsb'] | changes}

    def test_dnwell_removed_rejects_disabled_or_insufficient_injection(self):
        for fault in (self.nominal, self.fault(S=-2.99), self.fault(S=3, W=2)):
            with self.subTest(fault=fault), self.assertRaisesRegex(AssertionError, 'dnwell_removed'):
                f0.detect_fault('dnwell_removed', self.nominal, fault)
        result = f0.detect_fault('dnwell_removed', self.nominal, self.fault(S=-3))
        self.assertEqual(result['phi_ratios'], {'P': 1, 'S': 3, 'W': 1})

    def test_kelvin_requires_power_ratio(self):
        with self.assertRaisesRegex(AssertionError, 'kelvin_return_shorted'):
            f0.detect_fault('kelvin_return_shorted', self.nominal, self.fault(P=-2.99))
        result = f0.detect_fault('kelvin_return_shorted', self.nominal, self.fault(P=-3))
        self.assertEqual(result['phi_ratios'], {'P': 1.5, 'S': 1, 'W': 1})

    def test_bottom_plate_requires_worse_msb_error(self):
        fault = self.fault(S=3)
        with self.assertRaisesRegex(AssertionError, 'MSB error did not worsen'):
            f0.detect_fault('cdac_bottom_plate_inverted', self.nominal, fault)
        result = f0.detect_fault('cdac_bottom_plate_inverted', self.nominal, fault | {'msb_error_lsb': 3})
        self.assertEqual(result['msb_error_ratio'], 2)

    def test_decap_requires_both_droop_and_power_attribution(self):
        with self.assertRaisesRegex(AssertionError, 'peak supply droop'):
            f0.detect_fault('pdn_decap_halved', self.nominal, self.fault(P=-4))
        with self.assertRaisesRegex(AssertionError, 'selective P growth'):
            f0.detect_fault('pdn_decap_halved', self.nominal, self.nominal | {'peak_droop_v': .024})
        result = f0.detect_fault('pdn_decap_halved', self.nominal, self.fault(P=-4) | {'peak_droop_v': .024})
        self.assertEqual(result['peak_droop_ratio'], 2)


class NativeF0(unittest.TestCase):
    def test_conductance_diagonal(self):
        rows = dict.fromkeys(native.MASKS, (0., 46.3e-15, .0005))
        self.assertEqual(native.validate_diagonals(dict.fromkeys(rows, (0., 46.3e-15)))['max_dc_delta_v'], 0.)
        self.assertEqual(native.validate_diagonals(rows)['max_relative_conductance_delta'], 0.)
        for g in (.001, 0., -.0005, float('inf'), float('nan')):
            with self.subTest(g=g), self.assertRaisesRegex(ValueError, 'Mask diagonal invariance failed'):
                native.validate_diagonals(rows | {'001': (0., 46.3e-15, g)})

    def test_native_conductance_measurement(self):
        ecf = native.run_die('tt', 0, 'active')['ecf_and_limits.json']
        diagonals = ecf['diagonal_invariance']
        self.assertLessEqual(diagonals['max_relative_conductance_delta'], 1e-9)
        for row in diagonals['masks'].values():
            self.assertAlmostEqual(row['self_conductance_s'], .0005, places=14)

    def test_sar_msb_carry(self):
        build = f0.ROOT/'build'
        build.mkdir(exist_ok=True)
        work = Path(self.enterContext(TemporaryDirectory(dir=build)))
        default = f0.challenges(work)
        self.assertEqual(default['nominal']['masks']['000']['code'], 22)
        binary = f0.executable('ngspice')
        outputs = [work/name for name in ('dc.dat', 'ac.dat', 'transient.dat')]
        codes = []
        for vin in (.73850, .73870, .73872, .73900):
            with patch.object(f0, 'VIN', vin):
                (work/'challenge.cir').write_text(f0.deck(), encoding='ascii')
            guarded_spice_command([binary, '-n', '-b', 'challenge.cir'], work/'ngspice.log',
                                  cwd=work, timeout=60, fresh=outputs)
            codes.append(f0.read_metrics(work)['nominal'][0]['code'])
        self.assertEqual(codes, [31, 31, 32, 32])


class Receipt(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.out = self.parent/'out'
        self.report = {'schema_version': 1, 'runtime_s': 1.25}
        self.run = self.enterContext(patch.object(f0, 'challenges', return_value=self.report))
        self.errors = self.enterContext(redirect_stderr(StringIO()))

    def publish(self, target=None):
        return f0.main(['run-challenges', '--out', str(self.out if target is None else target)])

    def verify(self):
        return f0.main(['verify', '--receipt', str(self.out)])

    def test_private_canonical_receipt_and_tamper(self):
        self.assertEqual(self.publish(), 0)
        self.assertEqual(self.verify(), 0)
        receipt = self.out/f0.RECEIPT
        self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)
        raw = receipt.read_bytes()
        record = json.loads(raw)
        self.assertEqual(record['sha256'], sha256(f0.canonical(self.report)).hexdigest())
        self.assertEqual(raw, f0.canonical(record))
        self.assertEqual(list(self.out.iterdir()), [receipt])
        corrupted = raw.replace(b'1.25', b'1.26', 1)
        self.assertEqual(sum(a != b for a, b in zip(raw, corrupted, strict=True)), 1)
        receipt.write_bytes(corrupted)
        self.assertEqual(self.verify(), 2)
        self.assertIn('seal mismatch', self.errors.getvalue())

    def test_rejects_symlink_parent_before_simulation(self):
        link = self.parent/'symlink'
        link.symlink_to(self.parent, target_is_directory=True)
        self.assertEqual(self.publish(link/'out'), 2)
        self.run.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_rejects_world_writable_parent_before_simulation(self):
        unsafe = self.parent/'world_writable'
        unsafe.mkdir()
        unsafe.chmod(0o777)
        self.assertEqual(self.publish(unsafe/'out'), 2)
        self.run.assert_not_called()
        self.assertFalse((unsafe/'out').exists())

    def test_failed_or_nonfinite_run_leaves_no_receipt(self):
        self.run.side_effect = AssertionError('dnwell_removed')
        self.assertEqual(self.publish(), 2)
        self.assertFalse(self.out.exists())
        self.run.side_effect = None
        self.run.return_value = self.report | {'runtime_s': float('nan')}
        self.assertEqual(self.publish(), 2)
        self.assertFalse(self.out.exists())
        self.assertEqual(list(self.parent.iterdir()), [])
