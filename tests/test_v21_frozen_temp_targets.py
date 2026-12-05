# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the frozen v2.1 TT temperature targets and reject the shipped models.

Cold thick-oxide leakage ratios use terminal currents at ngspice's default
gmin of 1e-12 S. Lowering gmin requires resealing the targets. Schema v1 covers
one geometry per family, 50 nm HVT and 180 nm thick-oxide at W = 1 um.
Multi-geometry holdout and numeric SS/ZTC targets are deferred to v2.
"""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import artifact_ledger, v21_temp_autofit as autofit
from tools import v21_temp_qualification_diag as diagnostics

ROOT = Path(__file__).resolve().parents[1]
TARGET_DIR = ROOT / 'models/targets/v21_temp'
DEVICES = ('nfet_hvt', 'nfet_thkox', 'pfet_hvt', 'pfet_thkox')
FIT = (-40.0, -10.0, 27.0, 40.0, 70.0, 125.0)
HOLDOUT = (0.0, 60.0, 85.0, 100.0)
IOFF_BANDS = {
    -40.0: (0.005, 0.35), -10.0: (0.02, 0.55), 0.0: (0.05, 0.70), 27.0: (0.99, 1.01),
    40.0: (1.1, 4.5), 60.0: (1.5, 12.0), 70.0: (1.8, 20.0), 85.0: (2.5, 35.0),
    100.0: (3.5, 65.0), 125.0: (5.0, 150.0),
}
HVT_ION_BANDS = {-40.0: (1.02, 1.22), 85.0: (0.84, 0.97), 100.0: (0.82, 0.96), 125.0: (0.80, 0.95)}
THKOX_ION_BANDS = {-40.0: (1.20, 1.65), 85.0: (0.78, 0.96), 100.0: (0.75, 0.94), 125.0: (0.72, 0.92)}
THKOX_AT_MAX = {'nfet_thkox': 16000.0, 'pfet_thkox': 7200.0}


class FrozenTemperatureTargetsTests(unittest.TestCase):
    def load_frozen_specs(self):
        filenames = [f'{device}.json' for device in DEVICES]
        self.assertCountEqual([path.name for path in TARGET_DIR.iterdir()], ['SHA256SUMS', *filenames])
        entries = (TARGET_DIR / 'SHA256SUMS').read_text(encoding='ascii').splitlines()
        self.assertEqual(len(entries), len(filenames))
        specs = {}
        for device, entry in zip(DEVICES, entries, strict=True):
            self.assertRegex(entry, rf'\A[0-9a-f]{{64}}  {device}\.json\Z')
            digest, filename = entry.split('  ')
            spec = autofit.load_target_spec(TARGET_DIR / filename, digest)
            self.assertEqual(spec['device'], device)
            specs[device] = spec
        return specs

    def test_sealed_specs_match_the_approved_policy(self):
        for device, spec in self.load_frozen_specs().items():
            with self.subTest(device=device):
                is_hvt = device.endswith('_hvt')
                self.assertEqual(spec['schema_version'], 1)
                self.assertEqual(spec['fit_temperatures_c'], FIT)
                self.assertEqual(spec['holdout_temperatures_c'], HOLDOUT)
                self.assertEqual((spec['supply_v'], spec['length_nm'], spec['width_nm']),
                                 (1.0, 50.0, 1000.0) if is_hvt else (1.8, 180.0, 1000.0))
                at_bounds = (5000.0, 33000.0) if is_hvt else (500.0, THKOX_AT_MAX[device])
                self.assertEqual(spec['param_bounds'], dict(kt1=(-0.65, -0.15), ute=(-2.2, -1.0),
                                                           at=at_bounds, ua1=(-5e-9, 5e-9), ub1=(-5e-18, 5e-18)))
                slope = (-1.20e-3, -0.45e-3) if is_hvt else (-1.40e-3, -0.35e-3)
                ion_bands = HVT_ION_BANDS if is_hvt else THKOX_ION_BANDS
                for temp, row in (spec['targets'] | spec['holdout_targets']).items():
                    with self.subTest(temperature_c=temp):
                        expected = dict(ioff_ratio_range=IOFF_BANDS[temp], ion_monotonic_tt=True,
                                        vsat_zero_min_c=150.0 if is_hvt else 350.0)
                        if temp != 27.0:
                            expected['vth_slope_range_v_per_c'] = slope
                        if temp in ion_bands:
                            expected['ion_ratio_range'] = ion_bands[temp]
                        self.assertEqual(row, expected)

    def test_thick_oxide_has_vsat_headroom_at_the_at_upper_bounds(self):
        specs = self.load_frozen_specs()
        for device, limit in THKOX_AT_MAX.items():
            with self.subTest(device=device):
                spec = specs[device]
                source, declaration = autofit._shipped_library(device)
                audit = diagnostics.audit_model_temperature_params(source, declaration['spice_model'],
                                                                   length_nm=spec['length_nm'])
                at_min, at_max = spec['param_bounds']['at']
                self.assertLess(0, at_min)
                self.assertLessEqual(at_max, limit)
                # With positive nominal Vsat, the zero temperature is lowest at maximum at.
                tnom = audit['tnom_eff_c']
                vsat = audit['vsat_eff_m_s']
                self.assertEqual(tnom, 27.0)
                self.assertGreater(vsat, 0)
                zero_c = tnom + vsat * (tnom + 273.15) / at_max
                self.assertGreater(zero_c, 350.0)
                self.assertGreaterEqual(1 - (125 - tnom) / (zero_c - tnom), 0.70)

    def test_target_data_only_invalidates_release_status(self):
        for device in DEVICES:
            with self.subTest(device=device):
                target = TARGET_DIR / f'{device}.json'
                impact = artifact_ledger.affected_artifacts([target.relative_to(ROOT)])
                self.assertEqual(impact['direct'], ['release_status'])
                self.assertEqual(impact['transitive'], [])
                self.assertEqual(impact['reseal_order'], ['release_status'])

    def test_shipped_devices_fail_measurable_targets(self):
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('The live negative controls require the pinned ngspice tool')
        spice = autofit._pinned_ngspice()
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='v21-frozen-temp-', dir=build) as folder:
            for device, spec in self.load_frozen_specs().items():
                with self.subTest(device=device):
                    self.check_shipped_device(spec, spice, Path(folder) / device)

    def test_pfet_thkox_default_scratch_fit_passes_the_entrance_gate(self):
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('The live feasibility fit requires the pinned ngspice tool')
        device = 'pfet_thkox'
        spec = self.load_frozen_specs()[device]
        source, declaration = autofit._shipped_library(device)
        base = source.read_bytes()
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='v21-frozen-temp-fit-', dir=build) as folder:
            work = Path(folder)
            shipped = work / source.name
            shipped.write_bytes(base)
            jobs = min(4, int(os.environ.get('ZPDK45_JOBS', '6')))
            with patch.object(autofit, '_shipped_library', return_value=(shipped, declaration)):
                receipt = autofit.fit_temperature_params(
                    TARGET_DIR / f'{device}.json', target_spec_sha256=spec['target_spec_sha256'],
                    out=work / 'candidate', jobs=jobs)
            self.assertEqual(shipped.read_bytes(), base)
            self.assertEqual((receipt['starts'], receipt['max_nfev']), (4, 30))
            for split, temperatures in (('fit_metrics', FIT), ('holdout_metrics', HOLDOUT)):
                self.assertEqual(tuple(row['temperature_c'] for row in receipt[split]), temperatures)
                for row in receipt[split]:
                    self.assertEqual(row['failed_targets'], [])
                    self.assertGreaterEqual(row['t_vsat_zero_c'], 350.0)
            gate = receipt['gate_verdict']
            self.assertEqual(gate['status'], 'pass')
            self.assertEqual(gate['reasons'], [])
            self.assertEqual(gate['metrics']['failed_temperatures_c'], [])
            intervals = gate['metrics']['vth_intervals_v_per_c']
            self.assertIn((25.0, 27.0), {(row['lo_c'], row['hi_c']) for row in intervals})
            self.assertIn((27.0, 40.0), {(row['lo_c'], row['hi_c']) for row in intervals})
        self.assertFalse(work.exists())
        self.assertEqual(source.read_bytes(), base)

    def check_shipped_device(self, spec, spice, directory):
        device = spec['device']
        source, declaration = autofit._shipped_library(device)
        probe = autofit.Probe(device, declaration, spice, spec['supply_v'], spec['length_nm'], spec['width_nm'])
        audit = diagnostics.audit_model_temperature_params(source, declaration['spice_model'],
                                                           length_nm=probe.length_nm)
        directory.mkdir()
        fit = spec['fit_temperatures_c']
        holdout = spec['holdout_temperatures_c']
        temperatures = sorted(set(fit + holdout) | set(diagnostics.REQUIRED_TEMPERATURES))
        samples = autofit._measure(probe, source, temperatures, directory)
        _, _, fit_metrics = autofit._target_metrics(samples, fit, spec['targets'], audit)
        _, _, holdout_metrics = autofit._target_metrics(samples, holdout, spec['holdout_targets'], audit)
        failed = {row['temperature_c']: row['failed_targets'] for row in fit_metrics + holdout_metrics}

        # The evaluator has TT data only. Require measurable failures in both splits.
        vsat_abort_temperatures = (100.0, 125.0) if device == 'pfet_thkox' else ()
        for temp, sample in samples.items():
            with self.subTest(temperature_c=temp):
                if temp in vsat_abort_temperatures:
                    self.assertIn('convergence', failed[temp])
                    self.assertRegex(sample['error_summary'], diagnostics.VSAT_ABORT)
                else:
                    self.assertTrue(diagnostics.dc_succeeded(sample), sample)
        self.assertIn('vth_slope_range_v_per_c', failed[85.0])
        if device == 'pfet_thkox':
            self.assertIn('vsat_zero_min_c', failed[27.0])
        else:
            self.assertIn('vth_slope_range_v_per_c', failed[-40.0])
