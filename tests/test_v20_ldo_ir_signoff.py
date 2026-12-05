# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Test the coupled LDO checker, including its four native fault controls."""

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks import run_all
from checks.top import v20_ldo_ir_signoff as coupled
from checks.top import v20_power_ir_check as grid


BUILD = coupled.ROOT/'build'


def load_tests(loader, tests, pattern):
    # The repository discovers Python-only tests for check-fast. Explicitly
    # loading this module also selects the task's native tool controls.
    if pattern is not None:
        return loader.loadTestsFromTestCase(FastTests)
    return tests


class FastTests(unittest.TestCase):
    def test_no_unregistered_entry_point(self):
        self.assertNotIn('checks/top/v20_ldo_ir_signoff.py', run_all.unregistered())

    def test_acquisition_cleans_partial_tables_on_timeout(self):
        BUILD.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=BUILD) as directory:
            fixture = coupled.Fixture(Path(directory), None, None, None, 'ngspice', '44.2')

            def timeout(command, *, cwd, **options):
                self.assertEqual(options['timeout'], 300)
                self.assertEqual(options['env']['OMP_NUM_THREADS'], '1')
                for name in ('op.dat', 'wave.dat'):
                    (cwd/name).write_text('partial data')
                raise subprocess.TimeoutExpired(command, 300)

            with patch.object(coupled, 'deck', return_value='test deck'), patch.object(
                    coupled.subprocess, 'run', side_effect=timeout):
                with self.assertRaises(subprocess.TimeoutExpired):
                    coupled.acquire(fixture, {'corner': 'tt'}, None, 1, coupled.COUT_F, 5e-6)
            self.assertEqual(list(Path(directory).rglob('*.dat')), [])


class NativeDeterminism(unittest.TestCase):
    def test_standalone_receipt_matches_across_hash_seeds(self):
        BUILD.mkdir(parents=True, exist_ok=True)
        command = ('import sys; from checks.top.v20_ldo_ir_signoff import main; '
                   'raise SystemExit(main(["--out", sys.argv[1]]))')
        with TemporaryDirectory(dir=BUILD) as directory:
            receipts = []
            for seed in ('1', '42'):
                out = Path(directory)/f'{seed}.json'
                result = subprocess.run([sys.executable, '-c', command, str(out)], cwd=coupled.ROOT,
                                        env=dict(os.environ, PYTHONHASHSEED=seed), timeout=900,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                receipts.append(out.read_bytes())
        self.assertEqual(*receipts)


class NativeControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        installed = BUILD/'pdk'
        power = coupled.power_grid(installed)
        high = power['resistance_ohm']
        cls.series = coupled.Series(high['VDDC'], high['VSSC'], high['VDD_ANALOG'])
        BUILD.mkdir(parents=True, exist_ok=True)
        scratch = TemporaryDirectory(prefix='v20-ldo-controls-', dir=BUILD)
        cls.addClassCleanup(scratch.cleanup)
        cls.work = Path(scratch.name)
        cls.fixture = coupled.prepare_ldo(installed, cls.work)
        cls.conditions = {case['corner']: case for case in cls.fixture.spec['cases']}

    def reject_case(self, name, corner, series, esr, *, cout=coupled.COUT_F):
        out = self.work/f'{name}.json'
        with patch.object(coupled, 'run', side_effect=lambda: coupled.run_case(
                self.fixture, self.conditions[corner], series, esr, cout=cout)):
            self.assertEqual(coupled.main(['--out', str(out)]), 1)
        report = json.loads(out.read_text())
        self.assertEqual(report['status'], 'fail')
        self.assertIn('ac', report, report)
        self.assertEqual(list(self.work.rglob('*.dat')), [])
        print(f"{name}: {', '.join(report['failed_checks'])}", flush=True)
        return report

    def test_insufficient_decoupling(self):
        report = self.reject_case('insufficient_decoupling', 'tt', self.series, .25, cout=50e-12)
        margins = [row['phase_margin_deg'] for row in report['ac']]
        self.assertTrue(any(check.startswith('ac_phase_margin/') for check in report['failed_checks']))
        minimum = min(margin for margin in margins if margin is not None)
        self.assertLess(minimum, 45)
        print(f'50 pF minimum phase margin: {minimum:.6f} degrees', flush=True)

    def test_starved_analog_trunk(self):
        series = replace(self.series, analog_ohm=500)
        report = self.reject_case('starved_analog_trunk', 'tt', series, 1.0)
        self.assertIn('comparator_dc_accuracy', report['failed_checks'])
        self.assertIn('analog_trunk_ir', report['failed_checks'])
        self.assertGreater(report['maximum_dc_error_v'], .020)
        self.assertGreater(report['maximum_analog_drop_v'], .010)
        print(f"500 ohm trunk DC error: {report['maximum_dc_error_v']*1e3:.6f} mV, "
              f"trunk drop: {report['maximum_analog_drop_v']*1e3:.6f} mV", flush=True)

    def test_upstream_supply_starvation(self):
        series = replace(self.series, vddc_ohm=50)
        report = self.reject_case('upstream_supply_starvation', 'ss', series, 1.0)
        self.assertIn('ldo_headroom', report['failed_checks'])
        self.assertIn('core_supply_ir', report['failed_checks'])
        self.assertLess(report['minimum_headroom_v'], .750)
        self.assertIn('comparator_dc_accuracy', report['failed_checks'])
        full_load = max(report['ac'], key=lambda row: row['operating_point']['load_a'])
        self.assertLess(full_load['operating_point']['load_v'], .730)
        self.assertIn('transient_rise_recovery', report['failed_checks'])
        self.assertIn('transient_fall_recovery', report['failed_checks'])
        print(f"50 ohm VDDC minimum headroom: {report['minimum_headroom_v']:.6f} V, "
              f"DC error: {report['maximum_dc_error_v']*1e3:.6f} mV, transient excursion: "
              f"{report['transient']['maximum_excursion_v']*1e3:.6f} mV", flush=True)


class NativeIsolationControl(unittest.TestCase):
    def test_comparator_supply_short_to_io_is_rejected_before_ldo_preparation(self):
        draw_fixture = grid.draw_fixture

        def short_fixture(inputs, cells, fault=None):
            router, *_ = draw_fixture(inputs, cells, fault)
            spur = grid.Routing(inputs, router.die)
            # Pass above the VSSIO network and rejoin the analog trunk on metal9.
            grid.add_trace(spur, 'VDDIO', ((522_000, 250_000), (522_000, 380_000),
                                        (800_000, 380_000), (800_000, 250_000)), 'metal9', 8)
            occupied = router.occupied | {
                'metal9': router.occupied['metal9'] + spur.occupied['metal9'],
            }
            grid.audit_isolation(occupied)
            self.fail('the planted cross-domain spur passed the real isolation audit')

        BUILD.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=BUILD) as directory, patch.object(
                grid, 'draw_fixture', side_effect=short_fixture), patch.object(
                coupled, 'prepare_ldo') as prepare:
            out = Path(directory)/'short.json'
            self.assertEqual(coupled.main(['--out', str(out)]), 1)
            prepare.assert_not_called()
            report = json.loads(out.read_text())
        self.assertEqual(report['status'], 'fail')
        self.assertEqual(report['guard'], 'domain_isolation')
        self.assertIn('VDD_ANALOG and VDDIO touch on metal9', report['diagnostic'])
