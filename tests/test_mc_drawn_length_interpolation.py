# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check external Monte Carlo length scaling against the library interpolation rule."""
import unittest
from unittest.mock import patch
from uuid import UUID

import numpy as np

from models.mc import generate
from tools import zpdk45_mc as mc


LENGTHS_NM = (50, 100, 120, 200, 400, 1000, 20000)


def device(nm, family='nfet_core', index=1):
    return UUID(int=1), UUID(int=index), 0, family, 400e-9, nm / 1e9, 0., 0.


def reference(points, nm):
    columns = zip(*(points[k] for k in (50, 120, 400)))
    return [generate.interpolate(generate.terms(values), nm) for values in columns]


class DrawnLengthTests(unittest.TestCase):
    def test_coefficients_match_library_rule(self):
        lengths = np.array(LENGTHS_NM) / 1e9
        for corner in generate.CORNERS:
            for family, points in zip(mc.FAMILIES, mc._variation(None, corner)[1]):
                with self.subTest(corner=corner, family=family):
                    actual = mc._interpolate_coefficients(points, lengths)
                    expected = [reference(points, nm) for nm in LENGTHS_NM]
                    np.testing.assert_allclose(actual, expected, rtol=1e-12, atol=0)
                    for nm, values in points.items():
                        np.testing.assert_array_equal(actual[LENGTHS_NM.index(nm)], values)
                    for nm in (1000, 20000):
                        np.testing.assert_array_equal(actual[LENGTHS_NM.index(nm)], points[400])
                    for nm, lo, hi in ((100, 50, 120), (200, 120, 400)):
                        linear = points[lo][0] + (points[hi][0] - points[lo][0]) * (nm - lo) / (hi - lo)
                        self.assertNotAlmostEqual(actual[LENGTHS_NM.index(nm), 0], linear, delta=1e-12)

    def test_native_corrections_continue_past_python_clamp(self):
        lengths = np.array([400, 1000, 20000])
        # A unit mobility draw and zero independent threshold draw isolate the mixing term.
        library = generate.render(kit_version=(6, 0), deterministic=True)
        body = [f'.lib {mc.LIBRARY_NAME.format(0)} tt_mc', '.options klu', 'Vdd dd 0 1', 'Vg g 0 0.5']
        vectors = []
        for family, source in zip(mc.FAMILIES, ('0', 'dd')):
            for nm in lengths:
                name = f'x{family[0]}{nm}'
                body.append(f'{name} g g {source} {source} {family}_x w=400n l={nm}n z=1')
                vectors.extend(f'@m.{name}.m.xc1.mc1[{key}]' for key in ('delvto', 'mulu0'))
        deck = mc._deck('\n'.join(body), ['op', 'setscale v(g)', 'wrdata draw.dat ' + ' '.join(vectors)])
        row, = mc.spice_output('ngspice', deck, lambda work, log: mc.read_table(work / 'draw.dat', 'g', vectors),
                               libraries=[library])
        draws = row[1:].reshape(len(mc.FAMILIES), len(lengths), 2)
        with patch.object(mc.release, 'kit_version', return_value=(6, 0)):
            tables = mc._variation(None, 'tt')[1]
        targets = generate.targets.load()
        for family, points, draw in zip(mc.FAMILIES, tables, draws, strict=True):
            with self.subTest(family=family):
                for quantity in ('vt', 'beta'):
                    for nm in lengths[1:]:
                        self.assertEqual(generate.target_value(targets, family[0], nm, quantity),
                                         targets[family[0]][400][quantity])
                log_mu = np.log(draw[:, 1])
                native = np.column_stack((log_mu * np.sqrt(2 * .4 * lengths / 1000), -draw[:, 0] / log_mu))
                external = mc._interpolate_coefficients(points, lengths * 1e-9)[:, 1:3]
                self.assertTrue(np.isfinite(native).all())
                np.testing.assert_allclose(native[0], external[0], rtol=1e-11)
                self.assertFalse(np.isclose(native[0], native[1], rtol=1e-3, atol=0).any())
                np.testing.assert_allclose(native[1], native[2], rtol=1e-11)
                np.testing.assert_array_equal(external, [external[0]] * len(lengths))

    def test_mixed_draws_use_actual_area(self):
        tables = dict(zip(mc.FAMILIES, mc._variation(None, 'tt')[1]))
        cases = [(nm, family) for nm in LENGTHS_NM for family in mc.FAMILIES]
        rows = [device(nm, family, i) for i, (nm, family) in enumerate(cases)]
        with patch.object(mc, '_normal_pair', return_value=(1., 1.)), \
                patch.object(mc, '_field', return_value=np.zeros((len(rows), 2))):
            draws = mc.draw_devices(rows, 'tt', 13, wafer_origin_mm=(0., 0.))
        for row, (nm, family) in zip(rows, cases):
            draw = draws[row[0].hex, row[1].hex, 0]
            vt, mu, mixing, _, _ = reference(tables[family], nm)
            scale = np.sqrt(2 * .4 * nm / 1000)
            np.testing.assert_allclose([draw.delvto, np.log(draw.mulu0)],
                                       [(vt - mixing * mu) / scale, mu / scale], rtol=1e-12)

    def test_single_and_unsorted_two_knot_tables(self):
        low, high = np.arange(5.), np.arange(5.) + 2
        lengths = np.array([50e-9, 200e-9, 1e-6])
        np.testing.assert_array_equal(mc._interpolate_coefficients({100: low}, lengths), [low] * 3)
        actual = mc._interpolate_coefficients({400: high, 100: low}, lengths)
        np.testing.assert_allclose(actual, [low, (low + high) / 2, high], rtol=1e-12)

    def test_geometry_rejected_before_interpolation(self):
        for nm in (40, 25000, 101):
            with self.subTest(nm=nm), self.assertRaisesRegex(
                    ValueError, '^Nonfinite coordinate or MOS geometry outside the device contract$'):
                mc.draw_devices([device(nm)], 'tt', 13, wafer_origin_mm=(0., 0.))

    def test_invalid_calibration_lengths(self):
        for nm in (None, 0, -50, np.inf, np.nan):
            with self.subTest(nm=nm):
                points = {} if nm is None else {50: (1.,) * 5, nm: (2.,) * 5}
                with self.assertRaises(ValueError):
                    mc._interpolate_coefficients(points, np.array([50e-9]))
                parameters = mc.read_json(mc.ROOT / 'tech/variation.json')
                table = parameters['local']['mos']['nfet_core']['by_drawn_length_nm']
                if nm is None:
                    table.clear()
                else:
                    table[str(nm)] = table.pop('50')
                with self.assertRaises(ValueError):
                    mc.draw_devices([device(50)], 'tt', 13, parameters, wafer_origin_mm=(0., 0.))
