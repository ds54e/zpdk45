# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Controls for the noise and true Gummel gates and S4 publication."""
from contextlib import redirect_stderr
import io
import json
import math
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from checks.models.noise.equations import measured_corner
from models.fit import v40_noise_gummel as oracle


def fixture(family='nfet_core', corner='tt', temp=27):
    gds = 1e-3
    sid = 4 * 1.380649e-23 * (temp + 273.15) * gds
    grid = [10**(i * 10 / 45) for i in range(46)]
    return dict(family=family, corner=corner, temperature_C=temp,
                fdt=dict(gds_s=gds, sid_a2_hz=sid),
                noise=[[f, 1e-18 / f] for f in grid],
                gummel=[[i * 1e-6, i * 1e-9] for i in range(-2, 3)],
                gm_id=[{'vgs_V': 0.6, 'gm_Id_V_inv': 12}])


class PhysicalGates(unittest.TestCase):
    def test_measured_corner_at_first_sample_and_between_samples(self):
        white_floor = [(1e4, 0.03), (1e5, 0.01)]
        self.assertEqual(measured_corner([(100.0, 1.0), (1000.0, 0.1), *white_floor]), 100.0)
        self.assertAlmostEqual(measured_corner([(10.0, 2.0), (1000.0, 0.5), *white_floor]), 100.0)
        self.assertEqual(measured_corner([(10.0, 2.0), (100.0, 1.0), *white_floor]), 100.0)

    def test_measured_corner_rejects_nonmonotone_spectra(self):
        white_floor = [(1e4, 0.02), (1e5, 0.01)]
        for samples in (
            [(10.0, 0.01), (20.0, 0.02), (1000.0, 2.0), (2000.0, 0.5)],
            [(10.0, 2.0), (100.0, 0.5), (500.0, 1.5), (1000.0, 0.2), *white_floor],
            [(10.0, 1.0), (100.0, 1.0), (1000.0, 1.0)],
            [(10.0, 1.0), (100.0, 1.0), *white_floor],
            [(10.0, 2.0), (100.0, 0.5), (1000.0, 0.6), *white_floor],
            [(10.0, 2.0), (100.0, 0.5), (1000.0, 1.0), *white_floor],
        ):
            with self.subTest(samples=samples), self.assertRaises((AssertionError, ValueError)):
                measured_corner(samples)

    def test_measured_corner_requires_two_white_floor_samples(self):
        with self.assertRaisesRegex(AssertionError, 'unresolved measured white floor'):
            measured_corner([(10.0, 2.0), (100.0, 1.0), (1000.0, 0.05)])
        self.assertEqual(measured_corner([(10.0, 2.0), (100.0, 1.0),
                                          (1000.0, 0.05), (1e4, 0.01)]), 100.0)

    def test_fdt_inclusive_limit_and_two_percent_fault(self):
        for temp in (-40, 27, 125):
            with self.subTest(temp=temp):
                sid = fixture(temp=temp)['fdt']['sid_a2_hz']
                self.assertEqual(oracle.verify_fdt(temp, 1e-3, sid)['delta_percent'], 0)
                for factor in (0.99, 1.01):
                    oracle.verify_fdt(temp, 1e-3, factor * sid)
                for factor in (0.98, 1.02):
                    with self.assertRaisesRegex(ValueError, 'FDT'):
                        oracle.verify_fdt(temp, 1e-3, factor * sid)

    def test_gummel_odd_fault_and_c1_fault(self):
        rows = fixture()['gummel']
        self.assertEqual(oracle.verify_gummel(rows)['odd_residual'], 0)
        rows[-1][1] *= 1.001
        with self.assertRaisesRegex(ValueError, 'Gummel odd symmetry'):
            oracle.verify_gummel(rows)
        cusp = [(vx, math.copysign(math.sqrt(abs(vx)), vx)) for vx, _ in rows]
        with self.assertRaisesRegex(ValueError, 'Gummel C1'):
            oracle.verify_gummel(cusp)

    def test_flicker_slope_positivity_and_grid(self):
        rows = fixture()['noise']
        self.assertAlmostEqual(oracle.verify_flicker(rows)['min_decay_exponent'], 1.0)
        with self.assertRaisesRegex(ValueError, '46 increasing frequencies'):
            oracle.verify_flicker(rows[:-1])
        rows[1][1] = rows[0][1]
        with self.assertRaisesRegex(ValueError, 'flicker slope'):
            oracle.verify_flicker(rows)
        rows[1][1] = 0
        with self.assertRaisesRegex(ValueError, 'flicker positivity'):
            oracle.verify_flicker(rows)


class Receipts(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.input = self.root / 's4'
        self.input.mkdir()
        self.out = self.root / 's4_audit_summary.json'

    def write(self, name, data):
        (self.input / name).write_text(json.dumps(data), encoding='utf-8')

    def fill_cube(self, *, faults=False):
        for i in reversed(range(120)):
            family = oracle.FAMILIES[i % 6]
            row = fixture(family, f'corner-{i // 18}', oracle.TEMPERATURES[i // 6 % 3])
            if faults and i == 0:
                row['fdt']['sid_a2_hz'] *= 1.02
            if faults and i == 1:
                row['noise'][-1][1] = 0
            if faults and i == 2:
                row['gummel'] = [[x, math.copysign(x**2, x)] for x, _ in row['gummel']]
            self.write(f'{i:03}.json', dict(family=family, rows=[row]) if i == 3 else row)

    def invoke(self, out):
        return oracle.main(['--s4-dir', str(self.input), '--out', str(out)])

    def test_full_sorted_private_repeatable_receipt(self):
        self.fill_cube()
        self.assertEqual(self.invoke(self.out), 0)
        original = self.out.read_bytes()
        receipt = json.loads(original)
        self.assertTrue(receipt['passed'])
        self.assertEqual(receipt['file_count'], 120)
        cases = receipt['cases']
        self.assertEqual({row['source'] for row in cases}, {path.name for path in self.input.iterdir()})
        order = [(row['family'], row['corner'], row['temperature_C']) for row in cases]
        self.assertEqual(order, sorted(order))
        self.assertEqual(original, oracle.canonical(receipt))
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
        self.assertEqual(self.invoke(self.out), 0)
        self.assertEqual(self.out.read_bytes(), original)

    def test_physical_violations_identify_case(self):
        self.fill_cube(faults=True)
        self.assertEqual(self.invoke(self.out), 1)
        receipt = json.loads(self.out.read_bytes())
        self.assertFalse(receipt['passed'])
        bad = {row['source']: row for row in receipt['cases'] if row['violations']}
        self.assertEqual({name: row['violations'] for name, row in bad.items()},
                         {'000.json': ['FDT gate failed'], '001.json': ['flicker positivity gate failed'],
                          '002.json': ['Gummel C1 gate failed']})
        self.assertEqual(bad['000.json']['family'], 'nfet_core')
        self.assertEqual(bad['000.json']['temperature_C'], -40)
        self.assertEqual(bad['000.json']['corner'], 'corner-0')

    def test_s4_negative_or_nonfinite_psd_is_invalid(self):
        for psd, message in ((-1e-20, 'Negative flicker PSD'), (math.nan, 'non-finite JSON')):
            with self.subTest(psd=psd):
                row = fixture()
                row['noise'][1][1] = psd
                self.write('fault.json', row)
                with self.assertRaisesRegex(ValueError, message):
                    oracle.aggregate_s4(self.input)
        self.assertFalse(self.out.exists())

    def test_incomplete_and_duplicate_key_cubes_are_invalid(self):
        self.write('case.json', fixture())
        with self.assertRaisesRegex(ValueError, 'Expected 120 S4 files'):
            oracle.aggregate_s4(self.input)
        (self.input / 'case.json').write_text('{"noise": [], "noise": []}', encoding='ascii')
        with self.assertRaisesRegex(ValueError, 'duplicate JSON key'):
            oracle.aggregate_s4(self.input)

    def test_unsafe_output_parents_and_symlink_are_refused(self):
        self.fill_cube()
        alias = self.root / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        world = self.root / 'world'
        world.mkdir()
        world.chmod(0o777)
        linked_output = self.root / 'linked.json'
        linked_output.symlink_to(self.out)
        for out, message in ((alias / self.out.name, 'Symlink'),
                             (world / self.out.name, 'Unsafe receipt parent'),
                             (linked_output, 'Symlink')):
            with self.subTest(out=out.name), redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as caught:
                    self.invoke(out)
                self.assertEqual(caught.exception.code, 2)
                self.assertIn(message, stderr.getvalue())
        self.assertFalse(self.out.exists())
        self.assertEqual(list(world.iterdir()), [])

    @unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'Requires pinned ngspice')
    def test_live_core_fixture_and_shipped_models(self):
        fixture_lib = self.root / 'fixture.lib'
        # BSIM defaults with project values for mobility, resistance and noise.
        card = 'level=54 version=4.8 rdsw=0 u0=0.01 ntnoi=0.98 kf=1e-25'
        fixture_lib.write_text(f'.lib tt\n.model nfet_core nmos {card}\n.model pfet_core pmos {card}\n.endl tt\n')
        args = ['--family', 'nfet_core', '--family', 'pfet_core', '--out', str(self.out)]
        for library, code, bounds in ((fixture_lib, 0, (-0.5, 0.5)),
                                      (oracle.FIXTURES['core'][0], 1, (2.05, 3.42))):
            with self.subTest(library=library.name), patch.dict(oracle.FIXTURES, core=(library, 100)):
                started = monotonic()
                self.assertEqual(oracle.main(args), code)
                self.assertLess(monotonic() - started, 5)
                receipt = json.loads(self.out.read_bytes())
                self.assertEqual((receipt['simulator'], receipt['omp_thread_limit']), ('ngspice-44.2', 1))
                self.assertEqual(len(receipt['cases']), 6)
                for case in receipt['cases']:
                    self.assertEqual(case['violations'], ['FDT gate failed'] if code else [])
                    limits = case['model_form_limits']
                    self.assertIn('bsim4_8_zero_vds_intrinsic_capacitances', limits)
                    self.assertEqual(limits['zero_vds_fdt_delta_percent'], case['fdt']['delta_percent'])
                    self.assertTrue(bounds[0] <= case['fdt']['delta_percent'] <= bounds[1], case)
                    self.assertEqual(case['flicker']['points'], 46)
                    self.assertLessEqual(case['gummel']['odd_residual'], 1e-9)
