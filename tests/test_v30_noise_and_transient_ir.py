# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Unit, live ngspice, and receipt tests for the standalone noise and IR tool."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import v30_noise_and_transient_ir as harness


def cli(*args, seed=1):
    return subprocess.run([sys.executable, '-B', '-m', 'tools.v30_noise_and_transient_ir', *map(str, args)],
                          cwd=harness.ROOT, env=harness.single_thread_env(extra={'PYTHONHASHSEED': str(seed)}),
                          text=True, capture_output=True, timeout=120)


class NoiseAndTransientUnitTest(unittest.TestCase):
    def test_exact_resistance_and_temperature_reference(self):
        for width, length, resistance in ((500, 5000, 94), (200, 20000, 796)):
            ohms, power = harness._resistor_reference(width, length, 'typ', 27)
            self.assertEqual(ohms, resistance)
            self.assertAlmostEqual(power / (4 * 1.380649e-23 * 300.15 * resistance), 1)
            hot, _ = harness._resistor_reference(width, length, 'high', 125)
            self.assertAlmostEqual(hot, resistance * 1.1 * (1 + 0.098 + 0.009604))

    def test_log_quadrature_handles_fractional_stop_and_jacobian(self):
        # The transformed integrand is exactly constant for 1/f PSD.
        samples = [(1, 4), (10, 0.4), (100, 0.04)]
        self.assertAlmostEqual(harness._integrate_log_psd(samples, 30), 4 * math.log(30))
        with self.assertRaises(ValueError):
            harness._integrate_log_psd(samples, 101)

    def test_rail_collapse_pairs_rails_at_the_same_time_and_cluster(self):
        times = (0, 1e-12, 2e-12)
        supply = ((0.94, 0.99, 0.96), (0.99, 0.98, 0.99))
        ground = ((0.01, 0, 0.035), (0.045, 0.05, 0.01))
        row = harness._rail_droop_metrics(times, supply, ground)
        self.assertAlmostEqual(row['peak_vdd_droop_mv'], 60)
        self.assertAlmostEqual(row['peak_vss_bounce_mv'], 50)
        self.assertAlmostEqual(row['peak_total_droop_mv'], 75)
        self.assertEqual(row['peak_collapse_cluster'], 0)
        self.assertAlmostEqual(row['peak_collapse_time_ps'], 2)

    def test_static_noise_coverage_and_no_default_parameter_claim(self):
        coverage = harness.audit_library_noise_coverage()
        self.assertEqual(set(coverage), {f'{p}fet_{family}' for p in 'np' for family in ('core', 'hvt', 'thkox')})
        for name, row in coverage.items():
            with self.subTest(name=name):
                if name.endswith('_core'):
                    self.assertEqual(row['status'], 'modeled')
                    self.assertEqual(row['parameters']['fnoimod'], 0)
                    self.assertEqual(row['missing'], [])
                else:
                    self.assertEqual(row['status'], 'unmodeled_gap')
                    self.assertEqual(row['parameters'], {})
                    self.assertCountEqual(row['missing'], ('fnoimod', 'kf', 'af', 'ef'))

    def test_wrong_version_and_invalid_tables_are_refused(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(harness._Spice, '_run', return_value='ngspice-44.20'):
                with self.assertRaisesRegex(ValueError, 'Expected ngspice 44.2'):
                    harness._Spice(root)
            output = root / 'vectors.dat'
            for contents in ('time v(wrong)\n0 1\n', 'time v(out)\n0 nan\n',
                             'time v(out)\n0 1\n0 2\n', 'time v(out)\n0\n'):
                with self.subTest(contents=contents):
                    output.write_text(contents, encoding='ascii')
                    with self.assertRaises(ValueError):
                        harness._table(output, 'time', ('v(out)',))

    def test_controls_refuse_unsafe_paths_permissions_and_json(self):
        with TemporaryDirectory() as folder:
            verdict = harness._hardening_probes(Path(folder))
            self.assertEqual(verdict['status'], 2)
            self.assertEqual(set(verdict['probes']), {
                'existing_output', 'directory_symlink', 'file_symlink', 'world_writable_parent',
                'shared_group_parent', 'file_mode', 'directory_mode', 'utf8', 'duplicate_key', 'nonfinite',
                'boolean_schema_version', 'checksum',
            })
            self.assertEqual(set(verdict['probes'].values()), {2})

    def test_concurrent_publication_keeps_one_complete_receipt(self):
        with TemporaryDirectory() as folder:
            out = Path(folder) / 'receipt'
            candidates = [harness._seal({'schema_version': 1, 'candidate': i}) for i in range(2)]

            def publish(raw):
                try:
                    harness._publish(out, raw)
                except FileExistsError:
                    return 2
                return 0

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertCountEqual(pool.map(publish, candidates), (0, 2))
            self.assertIn(harness._receipt_bytes(out), candidates)
            self.assertEqual(list(Path(folder).iterdir()), [out])

    def test_cli_refusal_is_status_two(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / 'target'
            target.mkdir()
            alias = root / 'alias'
            alias.symlink_to(target, target_is_directory=True)
            result = cli('capture', '--out', alias / 'receipt', '--run-controls')
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('Symlink', result.stderr)
            self.assertEqual(list(target.iterdir()), [])


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'Fast mode runs without native EDA tools')
class LiveNoiseAndTransientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.work = Path(temp.name)
        cls.receipts = [cls.work / f'seed-{seed}' for seed in (1, 42)]
        for seed, path in zip((1, 42), cls.receipts, strict=True):
            result = cli('capture', '--out', path, '--run-controls', seed=seed)
            if result.returncode:
                raise AssertionError(f'Capture seed {seed}: {result.stdout}{result.stderr}')
        cls.raw = (cls.receipts[0] / harness.RECEIPT).read_bytes()
        cls.record = json.loads(cls.raw)

    def test_live_resistor_4ktr_and_monotonicity(self):
        rows = self.record['noise']['resistor']
        self.assertEqual(len(rows), 10)
        for width, length in ((500, 5000), (200, 20000)):
            table = {(row['corner'], row['temp_c']): row for row in rows
                     if (row['width_nm'], row['length_nm']) == (width, length)}
            self.assertEqual(set(table), {('typ', -40), ('typ', 27), ('typ', 125), ('low', 27), ('high', 27)})
            self.assertLessEqual(max(row['max_relative_error'] for row in table.values()), 1e-3)
            psd = {key: value['measured_psd_v2_hz'] for key, value in table.items()}
            self.assertLess(psd['typ', -40], psd['typ', 27])
            self.assertLess(psd['typ', 27], psd['typ', 125])
            self.assertLess(psd['low', 27], psd['typ', 27])
            self.assertLess(psd['typ', 27], psd['high', 27])

    def test_live_area_multiplicity_thermal_and_corner(self):
        for name, result in self.record['noise']['mos'].items():
            with self.subTest(name=name):
                area = result['area']
                self.assertEqual([(row['width_nm'], row['length_nm']) for row in area],
                                 [(400, 100), (800, 200), (1600, 400)])
                for key in ('flicker_psd_10hz', 'corner_hz'):
                    self.assertGreater(area[0][key], area[1][key])
                    self.assertGreater(area[1][key], area[2][key])
                self.assertAlmostEqual(result['area_ratios'][-1]['flicker'] / 16, 1, delta=harness.AREA_RTOL)
                self.assertAlmostEqual(result['area_ratios'][-1]['corner'] / 16, 1, delta=harness.AREA_RTOL)
                self.assertEqual([row['multiplicity'] for row in result['multiplicity']], [1, 4, 16])
                ef = self.record['noise']['coverage'][name]['parameters']['ef']
                for row in area + result['multiplicity']:
                    self.assertLess(row['max_flicker_relative_error'], 0.01)
                    self.assertLess(row['corner_relative_error'], 0.01)
                    self.assertAlmostEqual(row['flicker_slope'] / ef, 1, delta=0.01)
                    self.assertTrue(0.4 <= row['gamma'] <= 3)
                for errors in result['multiplicity_relative_errors']:
                    self.assertLess(max(errors.values()), 0.01)

    def test_live_ota_spectrum_noise_and_operating_point(self):
        ota = self.record['noise']['ota']
        self.assertEqual(ota['common_mode_v'], 0.55)
        self.assertEqual(ota['load_f'], 100e-15)
        self.assertGreater(ota['gain_v_v'], 10)
        self.assertGreater(ota['bandwidth_hz'], 1)
        self.assertLess(ota['bandwidth_hz'], 1e9)
        self.assertEqual(set(ota['operating_points']), {'minp', 'minn', 'mload1', 'mload2', 'mtail', 'mbias'})
        for row in ota['operating_points'].values():
            self.assertGreater(row['abs_vds_v'], row['abs_vdsat_v'])
        self.assertEqual(set(ota['input_density_v_sqrt_hz']), {'10', '100000', '100000000'})
        self.assertTrue(all(x > 0 for x in ota['input_density_v_sqrt_hz'].values()))
        self.assertEqual(len(ota['spectrum']), 181)
        for key, cutoff in (('integrated_to_bandwidth', ota['bandwidth_hz']), ('integrated_to_1ghz', 1e9)):
            row = ota[key]
            self.assertEqual(row['stop_hz'], cutoff)
            self.assertAlmostEqual(row['input_rms_v'] / row['ngspice_inoise_total_v'], 1, delta=0.02)
            dc_referred = row['ngspice_onoise_total_v'] / ota['gain_v_v']
            self.assertAlmostEqual(row['dc_referred_rms_v'] / dc_referred, 1, delta=0.02)
        self.assertLess(ota['tail_and_bias_thermal_fraction'], 0.10)
        self.assertAlmostEqual(ota['thermal_psd_v2_hz'] / ota['analytical_thermal_psd_v2_hz'], 1,
                               delta=harness.OTA_THERMAL_RTOL)

    def test_live_transient_mitigation_and_charge_conservation(self):
        transient = self.record['transient_ir']
        self.assertEqual(transient['resistive_corner'], 'high')
        self.assertEqual(set(transient['resistance']), {'metal1', 'metal2', 'via1'})
        self.assertEqual(len(transient['cluster_rail_nodes']), 4)
        self.assertGreater(transient['mesh_segments'], 0)
        self.assertEqual(transient['input_edge_ps'], 20)
        bank = transient['decap_bank']
        self.assertEqual(bank['cell'], 'DECAP_X8')
        self.assertEqual(bank['provenance'], 'project value')
        self.assertEqual(bank['cells_per_cluster'], 8)
        rows = transient['scenarios']
        self.assertEqual(set(rows), {'sync_no_decap', 'sync_with_decap', 'staggered_no_decap', 'staggered_with_decap'})
        worst = rows['sync_no_decap']['peak_total_droop_mv']
        decap = rows['sync_with_decap']['peak_total_droop_mv']
        staggered = rows['staggered_no_decap']['peak_total_droop_mv']
        combined = rows['staggered_with_decap']['peak_total_droop_mv']
        self.assertLessEqual(decap, 0.85 * worst)
        self.assertLessEqual(staggered, 0.80 * worst)
        self.assertLessEqual(combined, min(decap, staggered, 50))
        for name, row in rows.items():
            with self.subTest(name=name):
                expected_cells = 4 * bank['cells_per_cluster'] if name.endswith('with_decap') else 0
                self.assertEqual(row['decap_count'], expected_cells)
                self.assertEqual(row['skew_ps'], [0, 50, 100, 150] if name.startswith('staggered') else [0]*4)
                self.assertLessEqual(row['peak_total_droop_mv'],
                                     row['peak_vdd_droop_mv'] + row['peak_vss_bounce_mv'] + 1e-12)
                for key in ('switched_charge_c', 'total_supply_charge_c'):
                    self.assertAlmostEqual(row[key] / rows['sync_no_decap'][key], 1, delta=0.05)

    def test_live_planted_faults_fail_at_the_intended_gates(self):
        controls = self.record['controls']
        expected = {
            'noise_kf_tamper': 'mos_flicker_and_corner',
            'resistor_temp_mismatch': 'resistor_4ktr',
            'excessive_pdn_resistance': 'dynamic_ir_limit',
            'disabled_decap_control': 'decap_mitigation',
        }
        self.assertEqual(set(controls), set(expected) | {'hardening_probes'})
        self.assertGreaterEqual(float(controls['excessive_pdn_resistance']['detail'].split()[0]), 65)
        self.assertEqual(controls['disabled_decap_control']['detail'], 'Synchronous decap reduction 0')
        for name, gate in expected.items():
            with self.subTest(name=name):
                self.assertEqual(controls[name]['status'], 1)
                self.assertEqual(controls[name]['gate'], gate)
                result = cli('control', name)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout), controls[name])
        result = cli('control', 'hardening_probes')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), controls['hardening_probes'])

    def test_cli_cross_seed_equivalence_verification_and_modes(self):
        expected_digest = sha256(self.raw).hexdigest()
        for seed, path in zip((1, 42), self.receipts, strict=True):
            with self.subTest(seed=seed):
                file = path / harness.RECEIPT
                self.assertEqual(file.read_bytes(), self.raw)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
                result = cli('verify', '--receipt', path, seed=seed)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(expected_digest, result.stdout)

    def test_live_replay_catches_resealed_measurement_changes(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'changed-receipt'
            record = harness._decode(self.raw)
            record['transient_ir']['scenarios']['sync_no_decap']['peak_total_droop_mv'] = 1
            harness._publish(path, harness._seal(record))
            result = cli('verify', '--receipt', path)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn('receipt_replay', result.stderr)
