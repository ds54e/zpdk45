# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise both routed power checks against one set of Liberty files."""

from contextlib import redirect_stderr
from functools import partial
from io import StringIO
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import ModuleType
import unittest
from unittest.mock import patch

from checks import run_all
from checks.digital.routed_power import check as counter, inputs
from checks.digital.sram_ctrl import routed_power as sram, score, sta
from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.config import CORNERS, FINAL_CELLS
from generators.digital.rcx import routed
from generators.klayout import release
from generators.pex import generate, layout_rc

PRODUCTION_PIN = '0bd4ae77cc3e0249c4eabcb166a84d4ee933dcf399932b0f3ecd26b1ce65cb1b'
STALE_PIN = '6560725c4288e3d6ce8616fcb762bacee47e3e3538b41a551e3292c60048969d'


class StandaloneRegistrationTests(unittest.TestCase):
    def test_both_power_checks_are_registered(self):
        entries = {'checks/digital/routed_power/check.py', 'checks/digital/sram_ctrl/routed_power.py'}
        self.assertLessEqual(entries, run_all.STANDALONE_SCRIPTS)
        self.assertTrue(run_all.STANDALONE_SCRIPTS.isdisjoint(run_all.SCRIPTS.values()))
        self.assertEqual(run_all.CHECKS.keys(), run_all.SCRIPTS.keys())
        self.assertEqual(len(run_all.SCRIPTS), len(set(run_all.SCRIPTS.values())))
        self.assertEqual(run_all.unregistered(), [])
        self.assertEqual(run_all.missing_children(), [])


class RoutedKitVersionTests(unittest.TestCase):
    def test_routed_extraction_requires_the_selected_supported_kit(self):
        root = Path(__file__).resolve().parents[1]
        work = Path(self.enterContext(TemporaryDirectory()))
        checkout = work/'checkout'
        shutil.copytree(root/'tech', checkout/'tech')
        marker = checkout/'tech/kit.json'
        marker.write_text(json.dumps(release.read(marker) | {
            'version': '1.5', 'selectable_versions': ['1.4', '1.5']}))
        for name in ('devices', 'generators'):
            (checkout/name).symlink_to(root/name, target_is_directory=True)

        kit = work/'kit'
        (kit/'tech').mkdir(parents=True)
        for name, data in release.Projection(checkout/'tech').data.items():
            (kit/'tech'/name).write_text(json.dumps(data))
        (kit/'devices').symlink_to(root/'devices', target_is_directory=True)
        generate.install_corners(kit, selected=(1, 5), owner='1.4')
        generate.install_layout_ports(kit, selected=(1, 5))
        generate.install_layout_rc(kit, selected=(1, 5))
        shutil.copyfile(root/'generators/pex/rules.json', kit/'libs.tech/pex/rules.json')

        select = partial(layout_rc.selected_corner, root=checkout)
        klayout = {'klayout': ModuleType('klayout'), 'klayout.db': ModuleType('klayout.db')}
        with patch.object(layout_rc, 'selected_corner', select), patch.dict('sys.modules', klayout), \
                patch.object(routed.manifest, 'validate_manifest',
                             side_effect=RuntimeError('reached tool validation')) as tools:
            for version, error, diagnostic in (
                ('1.3', ValueError, 'requires kit release 1.4 or later'),
                ('1.4', ValueError, 'installed kit release differs from the checkout'),
                ('1.5', RuntimeError, 'reached tool validation'),
            ):
                with self.subTest(version=version):
                    (kit/'tech/kit.json').write_text(json.dumps({'version': version}))
                    with self.assertRaisesRegex(error, diagnostic):
                        routed.run(kit, work/'flow', 'typ', work/'spef')
            tools.assert_called_once_with()


class SharedPowerReceiptTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.pdk = self.work / 'pdk'
        self.timing = self.pdk / inputs.LIBERTY_PATH
        self.timing.mkdir(parents=True)
        self.candidate = self.work / 'candidate'
        self.candidate.mkdir()
        self.record = self.candidate / 'power-record.json'
        grid = GRIDS['final']
        timing_record = dict(schema=4, views=['min', 'max'],
                             cell_set=dict(name='final', cells=FINAL_CELLS),
                             grid=dict(name='final', slews_ps=list(grid.slews_ps), loads_ff=list(grid.loads_ff)),
                             files={})
        self.power_record = dict(schema=1, scope='production', cells=FINAL_CELLS, files={}, pieces={})
        self.views = {}
        for corner, (voltage, temperature, tag) in CORNERS.items():
            for view in ('min', 'max'):
                name = self.views[corner, view] = f'zpdk45_std__{tag}__{view}.lib'
                header = (f'library ({tag}_{view}) {{ nom_voltage : {voltage}; nom_temperature : {temperature}; '
                          'time_unit : "1ns"; capacitive_load_unit (1, pf); '
                          'voltage_unit : "1V"; leakage_power_unit : "1nW"; ')
                cells = ''.join(f'cell ({master}) {{ area : 1; pin (A) {{ capacitance : 0.01; }} '
                                'pin (Y) { timing () { cell_rise (delay) { values ("0.1"); } } } } '
                                for master in FINAL_CELLS)
                timing = header + cells + '}'
                power = header + 'power_lut_template (energy) {} ' + cells.replace(
                    'area : 1;', 'area : 1; cell_leakage_power : 2; leakage_power () { value : 2; }'
                ).replace('timing ()', 'internal_power () { related_pin : "A"; } timing ()') + '}'
                (self.timing / name).write_text(timing, encoding='ascii')
                (self.candidate / name).write_text(power, encoding='ascii')
                timing_sha = score.digest(timing.encode('ascii'))
                timing_record['files'][name] = dict(corner=corner, view=view, sha256=timing_sha)
                self.power_record['files'][name] = dict(timing_sha256=timing_sha,
                                                       candidate_sha256=score.digest(power.encode('ascii')))
        raw_timing = score.canonical(timing_record)
        (self.timing / 'record.json').write_bytes(raw_timing)
        self.power_record['timing_record_sha256'] = score.digest(raw_timing)
        self.pin = self.write_record()

    def write_record(self):
        raw = score.canonical(self.power_record)
        self.record.write_bytes(raw)
        return score.digest(raw)

    def load_counter(self, pin):
        return inputs.load_candidates(self.pdk, self.candidate, power_record_sha256=pin)

    def load_sram(self, pin):
        return sram.load_libraries(self.candidate, self.timing, FINAL_CELLS, 'zpdk45_std', FINAL_CELLS,
                                   record_sha256=pin)

    def counter_args(self):
        return ['--pdk', str(self.pdk), '--candidate-dir', str(self.candidate),
                '--out', str(self.work / 'counter-out')]

    def test_both_loaders_accept_the_same_six_views(self):
        self.assertEqual(inputs.POWER_RECORD_SHA256, PRODUCTION_PIN)
        _, receipt, views = self.load_counter(self.pin)
        self.assertEqual(receipt.sha, self.pin)
        self.assertEqual({key: source.path for key, source in views.items()}, self.views)
        self.assertEqual(self.load_sram(self.pin),
                         {corner: self.candidate / self.views[corner, 'max'] for corner in CORNERS})

    def test_stale_receipt_pin_is_refused_by_both_loaders(self):
        for load in (self.load_counter, self.load_sram):
            with self.subTest(load=load.__name__):
                with self.assertRaisesRegex(ValueError, r'power-record\.json digest differs'):
                    load(STALE_PIN)

    def test_updated_receipt_cannot_authorize_a_tampered_delay(self):
        path = self.candidate / self.views['tt', 'min']
        path.write_bytes(path.read_bytes().replace(b'values ("0.1")', b'values ("0.2")', 1))
        self.power_record['files'][path.name]['candidate_sha256'] = score.digest(path.read_bytes())
        pin = self.write_record()
        with self.assertRaisesRegex(sta.Rejected, 'timing differs from the parent') as error:
            self.load_counter(pin)
        self.assertEqual(error.exception.category, 'liberty')
        with self.assertRaisesRegex(ValueError, 'timing differs from the parent'):
            self.load_sram(pin)

    def test_counter_cli_accepts_an_explicit_pin(self):
        with patch.object(counter.score, 'lock_identity', side_effect=ValueError('stop before native tools')) as tool, \
                redirect_stderr(StringIO()) as errors:
            self.assertEqual(counter.main([*self.counter_args(), '--power-record-sha256', self.pin]), 1)
        tool.assert_called_once()
        self.assertIn('stop before native tools', errors.getvalue())

    def test_cli_rejects_bad_candidate_pins_before_native_work(self):
        driver = self.work / 'driver'
        sram_args = ['--pdk', str(self.pdk), '--candidate-dir', str(self.candidate), '--driver-dir', str(driver),
                     '--spef-dir', str(self.work / 'spef'), '--out', str(self.work / 'build/sram-out')]
        malformed = '64-character lowercase hexadecimal SHA-256'
        for pin, diagnostic in (('a' * 63, malformed), ('g' * 64, malformed), ('A' * 64, malformed),
                                ('a' * 64 + '\n', malformed), (STALE_PIN, 'digest differs')):
            with self.subTest(pin=pin), patch.object(sram, 'ROOT', self.work):
                with patch.object(counter.score, 'lock_identity') as tool, redirect_stderr(StringIO()) as errors:
                    self.assertEqual(counter.main([*self.counter_args(), '--power-record-sha256', pin]), 1)
                    self.assertIn(diagnostic, errors.getvalue())
                tool.assert_not_called()
                with patch.object(sram.routed_spef, 'bind_physical') as route:
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        sram.main([*sram_args, '--power-record-sha256', pin])
                route.assert_not_called()

    def test_sram_cli_rejects_bad_driver_pin_before_native_work(self):
        driver = self.work / 'driver'
        driver.mkdir()
        (driver / 'power-record.json').write_text('{}', encoding='utf-8')
        with patch.object(sram, 'ROOT', self.work), patch.object(sram.routed_spef, 'bind_physical') as route:
            args = ['--pdk', str(self.pdk), '--candidate-dir', str(self.candidate), '--driver-dir', str(driver),
                    '--spef-dir', str(self.work / 'spef'), '--out', str(self.work / 'build/sram-out'),
                    '--power-record-sha256', self.pin]
            for pin, diagnostic in ((STALE_PIN, 'digest differs'), ('0' * 63, '64-character lowercase')):
                with self.subTest(pin=pin), self.assertRaisesRegex(ValueError, diagnostic):
                    sram.main([*args, '--driver-record-sha256', pin])
        route.assert_not_called()
