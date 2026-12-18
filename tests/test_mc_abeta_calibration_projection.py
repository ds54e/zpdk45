# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify release-specific Monte Carlo calibration against the frozen library."""
from copy import deepcopy
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.common import single_thread_env
from generators.klayout import pdk
from generators.klayout.manifest import executable
from generators.symbols import schematic
from generators.zprobe.cli import _sar_case
from models.mc import generate, local_variation
from models.passive import generate as passive_generate
from tech.schemas_v40 import _validate_variation
from tools import mc_yield_sensitivity as sensitivity, zpdk45_mc
from tools.strict_io import canonical_json, parse_strict_json


ROOT = generate.ROOT
VARIATION = 'tech/variation.json'
LEGACY_LIBRARY = ROOT / 'models/lib/zpdk45_mc.lib'
INSTALLED_LIBRARY = 'libs.tech/ngspice/zpdk45_mc.lib'
VARIATION_SHA256 = 'cbe3753af2e71a8fde3621ad488cb502e5ca9c092f22b870aa4f2e127778b3c5'
LENGTHS = (50, 120, 400)
GEOMETRIES = ((120, 50), (360, 120), (1200, 400))
SEEDS = range(1, 151)


class EquilibriumTests(unittest.TestCase):
    def test_zero_tangents_are_not_crossings(self):
        for rising, sign in ((True, -1.0), (False, 1.0)):
            for zeros in ([0.0], [0.0, 0.0]):
                values = [sign, *zeros, sign]
                with self.subTest(rising=rising, values=values):
                    self.assertEqual(sensitivity.zero_crossings(range(len(values)), values, rising), [])
        self.assertEqual(sensitivity.zero_crossings([0.0, 1.0], [0.0, 0.0], rising=True), [])

    def test_crossings_at_interior_points_and_both_boundaries(self):
        for rising, sign in ((True, 1.0), (False, -1.0)):
            for axis, values, roots in (
                ([0.0, 1.0], [0.0, 1.0], [0.0]),
                ([0.0, 1.0], [-1.0, 0.0], [1.0]),
                ([0.0, 1.0, 2.0], [0.0, 0.0, 1.0], [0.0]),
                ([0.0, 1.0, 2.0], [-1.0, 0.0, 0.0], [2.0]),
                ([0.0, 1.0], [0.0, -1.0], []),
                ([0.0, 1.0], [1.0, 0.0], []),
                ([0.0, 3.0], [-1.0, 2.0], [1.0]),
                ([0.0, 1.0, 3.0], [-1.0, 0.0, 1.0], [1.0]),
                ([0.0, 1.0, 3.0, 4.0], [-1.0, 0.0, 0.0, 1.0], [2.0]),
                ([0.0, 1.0, 2.0], [1.0, 0.0, -1.0], []),
            ):
                with self.subTest(rising=rising, values=values):
                    self.assertEqual(sensitivity.zero_crossings(axis, [sign * v for v in values], rising), roots)

    def test_read_currents_at_both_sweep_endpoints(self):
        axis = [0.0, 0.25, 0.5, 0.75, 1.0]
        transfer = [1.0, 1.0, 0.5, 0.0, 0.0]
        currents = [-10e-6] * 5
        self.assertEqual(sensitivity.read_currents(axis, transfer, transfer, currents, currents), (10e-6, 10e-6))
        left = [-1e-6, -2e-6, -3e-6, -4e-6, -5e-6]
        right = [-6e-6, -7e-6, -8e-6, -9e-6, -10e-6]
        self.assertEqual(sensitivity.read_currents(axis, transfer, transfer, left, right), (5e-6, 10e-6))


class CalibrationProjectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = (ROOT / VARIATION).read_bytes()
        cls.variation = json.loads(cls.raw)
        cls.legacy = LEGACY_LIBRARY.read_bytes()
        cls.data = generate.load()
        cls.calibrated = generate.render(data=cls.data, kit_version=(6, 0)).encode('ascii')

    def scratch(self):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        return Path(self.enterContext(TemporaryDirectory(dir=build)))

    def test_frozen_release_bytes(self):
        self.assertEqual(sha256(self.raw).hexdigest(), VARIATION_SHA256)
        self.assertEqual(local_variation.LEGACY_VARIATION_SHA256, VARIATION_SHA256)
        for selected in (None, (4, 5), (5, 0), (5, 5)):
            with self.subTest(selected=selected):
                self.assertEqual(generate.render(data=self.data, kit_version=selected).encode('ascii'), self.legacy)
                if selected is not None:
                    self.assertIs(local_variation.project_variation(self.variation, selected), self.variation)

    def test_projected_coefficients_and_schema(self):
        expected = deepcopy(self.variation)
        mos = expected['local']['mos']
        for family, values in (('nfet_core', (0.56, 0.74, 0.95)), ('pfet_core', (0.53, 0.63, 0.60))):
            for length, beta in zip(LENGTHS, values):
                mos[family]['by_drawn_length_nm'][str(length)]['A_beta_pct_um'] = beta
        for family, beta in (('nfet_hvt', 0.75), ('pfet_hvt', 0.70), ('nfet_thkox', 0.80), ('pfet_thkox', 0.75)):
            mos[family]['A_beta_pct_um'] = beta
        for selected in ((6, 0), (6, 1)):
            with self.subTest(selected=selected):
                projected = local_variation.project_variation(self.variation, selected)
                self.assertEqual(projected, expected)
                _validate_variation(projected)
                self.assertIsNot(projected['spatial'], self.variation['spatial'])
        self.assertEqual(self.variation, json.loads(self.raw))

    def test_nominal_and_threshold_invariance(self):
        nominal = rb'(?ms)^\.lib tt\n.*?^\.endl tt\n'
        expected = re.search(nominal, self.legacy)[0]
        for polarity in (b'n', b'p'):
            prefix = b'\n.subckt ' + polarity + b'fet_core_x d g s b '
            old_header = prefix + b'w=9.0E-8 l=5.0E-8 '
            self.assertEqual(expected.count(old_header), 1)
            expected = expected.replace(old_header, prefix + b'w=-1 l=-1 ')
        later = generate.render(data=self.data, kit_version=(6, 1)).encode('ascii')
        for selected, library in (((6, 0), self.calibrated), ((6, 1), later)):
            with self.subTest(selected=selected):
                self.assertEqual(re.search(nominal, library)[0], expected)
        self.assertIn(b'* Release 6.0 A_beta calibration (Table 1 / 10 per docs/decisions.md).\n', self.calibrated)
        self.assertNotEqual(self.calibrated, self.legacy)
        targets = generate.targets.load()
        for corner in generate.CORNERS:
            for polarity in 'np':
                with self.subTest(corner=corner, polarity=polarity):
                    vt, beta = generate.sigmas(self.data, targets, polarity, corner)
                    projected_vt, projected_beta = generate.sigmas(
                        self.data, targets, polarity, corner, abeta_divisor=10)
                    self.assertEqual(projected_vt, vt)
                    self.assertNotEqual(projected_beta, beta)

    def test_install_projection(self):
        out = self.scratch()
        projected = local_variation.project_variation(self.variation, (6, 0))
        # Reuse the directory to verify that switching back restores legacy bytes.
        for selected, library, variation in (
            ((4, 5), self.legacy, self.raw),
            ((6, 0), self.calibrated, canonical_json(projected)),
            ((4, 5), self.legacy, self.raw),
        ):
            with self.subTest(selected=selected):
                schematic.install(out, selected=selected)
                pdk.install_release_assets(out, selected=selected)
                for path in (out / INSTALLED_LIBRARY, out / LEGACY_LIBRARY.relative_to(ROOT)):
                    self.assertEqual(path.read_bytes(), library)
                self.assertEqual((out / VARIATION).read_bytes(), variation)

    def test_installed_sar_bundle_replays_and_refuses_a_changed_library(self):
        out = self.scratch()
        kit = pdk.build(out / 'kit', selected=(6, 0))
        source = ROOT / 'examples/mixed/bundle_sar_write/fixture.py'
        fixture = kit / source.relative_to(ROOT)
        library = kit / INSTALLED_LIBRARY
        reference = kit / LEGACY_LIBRARY.relative_to(ROOT)
        self.assertEqual(reference.read_bytes(), self.calibrated)
        self.assertEqual(library.read_bytes(), self.calibrated)
        case, digest, _ = _sar_case(fixture.read_bytes())
        data = parse_strict_json(case.encode('utf-8'), 'installed CASE')
        legacy_case, _, _ = _sar_case(source.read_bytes())
        expected = parse_strict_json(legacy_case.encode('utf-8'), 'source CASE')
        expected['models_sha256'][library.name] = sha256(self.calibrated).hexdigest()
        passive = passive_generate.render(kit_version=(6, 0)).encode('ascii')
        expected['models_sha256']['zpdk45_passive.lib'] = sha256(passive).hexdigest()
        self.assertEqual(data, expected)
        self.assertEqual(case.encode('utf-8'), canonical_json(data))
        self.assertEqual(digest, sha256(case.encode('utf-8')).hexdigest())

        scratch = out / 'replay'
        scratch.mkdir()

        def replay(code):
            run = subprocess.run([kit / 'bin/zprobe', 'ms-check', '--bundle', fixture.parent, '--pdk', kit],
                                 cwd=out, env=single_thread_env(extra={'PYTHONPATH': '', 'TMPDIR': str(scratch)}),
                                 capture_output=True, text=True, timeout=600)
            if run.returncode != code:
                self.fail(f'Expected exit {code}, got {run.returncode}\n{run.stdout}{run.stderr}')
            self.assertEqual(list(scratch.iterdir()), [])
            return run

        def expect_pass():
            receipt = parse_strict_json(replay(0).stdout.encode('utf-8'), 'replay receipt')
            self.assertEqual(receipt['verdict'], 'PASS')
            self.assertEqual(receipt['metrics']['states_agreed'], 3)
            self.assertEqual(receipt['metrics']['waveform_bytes_retained'], 0)
            self.assertEqual(receipt['negative_controls'], [
                {'control_id': 'injected', 'expected': 'FAIL', 'observed': 'FAIL', 'passed': True}])

        expect_pass()
        changed = self.calibrated + b'* changed\n'
        library.write_bytes(changed)
        self.assertIn('differs from the bundle case', replay(4).stderr)
        data['models_sha256'][library.name] = sha256(changed).hexdigest()
        case = canonical_json(data)
        fixture.write_text(f'CASE = {case.decode("utf-8")!r}\nDIGEST = {sha256(case).hexdigest()!r}\n',
                           encoding='utf-8')
        receipt = parse_strict_json(replay(2).stdout.encode('utf-8'), 'replay receipt')
        self.assertEqual(receipt['verdict'], 'UNSUPPORTED')
        self.assertIn('model library of this ZPDK45 release', receipt['summary'])
        self.assertEqual(receipt['metrics']['waveform_bytes_retained'], 0)

        pdk.build(kit, selected=(5, 5))
        fixture_55 = fixture.read_bytes()
        self.assertEqual(sha256(fixture_55).hexdigest(),
                         'bcf6e61c0eb1657467fa376637077c3bca9181533e197a928a72903a1e51b12f')
        self.assertNotEqual(fixture_55, source.read_bytes())
        self.assertEqual(reference.read_bytes(), self.legacy)
        self.assertEqual(library.read_bytes(), self.legacy)
        self.assertEqual((kit / VARIATION).read_bytes(), self.raw)
        expect_pass()

    def test_default_and_explicit_variation_are_calibrated_once(self):
        with patch.object(zpdk45_mc.release, 'kit_version', return_value=(6, 0)):
            source = zpdk45_mc._variation(None, 'tt')
            # Explicit even when it contains the frozen, unprojected values.
            legacy = zpdk45_mc._variation(self.variation, 'tt')
        with patch.object(zpdk45_mc.release, 'kit_version', return_value=(4, 5)):
            self.assertEqual(zpdk45_mc._variation(None, 'tt'), legacy)
        for original, projected in zip(legacy[1], source[1]):
            for nm in LENGTHS:
                self.assertEqual(projected[nm][0], original[nm][0])
                self.assertAlmostEqual(projected[nm][1] / original[nm][1], 0.1)
                self.assertEqual(projected[nm][2:], original[nm][2:])

        installed = self.scratch()
        pdk.install_release_assets(installed, selected=(6, 0))
        (installed / 'tech/kit.json').write_text('{"version":"6.0"}\n', encoding='utf-8')
        projected = json.loads((installed / VARIATION).read_bytes())
        gains = zpdk45_mc._sensitivity('tt')
        with (patch.object(zpdk45_mc, 'ROOT', installed),
              patch.object(zpdk45_mc, '_sensitivity', return_value=gains)):
            self.assertEqual(zpdk45_mc._variation(projected, 'tt'), source)
            self.assertEqual(zpdk45_mc._variation(None, 'tt'), source)

    def measure_mismatch(self, spice, out, width, length):
        payload = ['Matched-pair drain current at 27 C', '.lib "mc.lib" tt_mc', '.temp 27', 'Vg g 0 1.0',
                   'Vda da 0 50m', 'Vdb db 0 50m',
                   f'Xa da g 0 0 nfet_core_x w={width}n l={length}n',
                   f'Xb db g 0 0 nfet_core_x w={width}n l={length}n']
        (out / 'pair.cir').write_text('\n'.join([*payload, '.end', '']), encoding='ascii')

        driver = ['Seeded mismatch sweep', '.control', 'set numdgt=17']
        for seed in SEEDS:
            driver += [f'setseed {seed}', 'source pair.cir', 'op',
                       'let mismatch = 2*(i(vda)-i(vdb))/(i(vda)+i(vdb))',
                       'print mismatch', 'destroy $curplot', 'remcirc']
        (out / 'sweep.cir').write_text('\n'.join([*driver, 'quit', '.endc', '.end', '']), encoding='ascii')
        run = subprocess.run([spice, '-n', '-Dno_spinit', '-b', 'sweep.cir'], cwd=out, env=single_thread_env(),
                             check=True, capture_output=True, text=True, timeout=60)
        self.assertNotRegex(run.stderr + run.stdout, r'(?im)\b(?:warning|error|fatal)\b')
        samples = re.findall(r'(?m)^mismatch\s*=\s*([-+eE.\d]+)\s*$', run.stdout)
        self.assertEqual(len(samples), len(SEEDS), run.stderr)
        values = list(map(float, samples))
        self.assertTrue(all(map(math.isfinite, values)))
        return 100 * statistics.stdev(values)

    def test_ngspice_matched_pair_mismatch(self):
        spice = executable('ngspice')
        banner = subprocess.run([spice, '--version'], check=True, capture_output=True, text=True, timeout=5)
        self.assertRegex(banner.stdout, r'\bngspice-44\.2(?![\w.-])')
        out = self.scratch()
        sweeps = []
        # Give each geometry the same sequence of random draws.
        for library in (self.legacy, self.calibrated):
            (out / 'mc.lib').write_bytes(library)
            sweeps.append([self.measure_mismatch(spice, out, *geometry) for geometry in GEOMETRIES])
        for geometry, before, after, floor, band in zip(
            GEOMETRIES, *sweeps, (40, 20, 8), ((5, 12), (2.5, 6), (0.9, 2.5))
        ):
            with self.subTest(width_length_nm=geometry, legacy_pct=before, calibrated_pct=after):
                if os.environ.get('ZPDK45_TEST_MODE') != 'fast':
                    print(f'{geometry[0]}/{geometry[1]} nm sigma(dId/Id) = {before:.3f}% / {after:.3f}%')
                self.assertGreater(before, floor)
                self.assertGreaterEqual(after, band[0])
                self.assertLessEqual(after, band[1])
                self.assertGreater(before, 4 * after)
