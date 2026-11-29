# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Score the fixed seven-elbow winding against the single-bend coupon."""

from copy import deepcopy
import unittest
from unittest.mock import patch

from generators.klayout import release


# Ownership scans device files. Check the owning layer before those reads.
SPIRAL_SELECTED = release.reached(
    next(row['release'] for row in release.read(release.ROOT / 'tech/layers.json')['layers']
         if row['name'] == 'inductor'), release.kit_version())


@unittest.skipUnless(SPIRAL_SELECTED and release.includes('devices/ind_spiral.json'),
                     'Spiral inductor is absent in this release')
class CouponTransferTests(unittest.TestCase):
    def setUp(self):
        from examples.inductor.coupon.generate import compare_elbow_transfer

        self.compare = compare_elbow_transfer
        self.bend = dict(native_ohm=1.5115888308335965, delta_ohm=0.0115888308335965,
                         squares_count=dict(total_ohm=1.5, conductors={'metal10': {'corners': 1}}))
        self.spiral = dict(native_ohm=2.921122, delta_ohm=0.081122,
                           squares_count=dict(total_ohm=2.84, conductors={'metal10': {'corners': 7}}))

    def test_missing_elbow_disagrees_even_when_bridge_drop_passes(self):
        clean, diagnostic = self.compare(self.bend, self.spiral)
        self.assertIsNone(diagnostic)
        self.assertEqual(f"{clean['predicted_ohm']:.6f}", '2.921122')

        specimen = deepcopy(self.spiral)
        specimen['native_ohm'] -= clean['bend_excess_ohm']
        missing, diagnostic = self.compare(self.bend, specimen)
        self.assertEqual(f"{missing['native_ohm']:.6f}", '2.909533')
        self.assertEqual(missing['predicted_ohm'], clean['predicted_ohm'])
        self.assertEqual(diagnostic, 'spiral resistance disagreement: 7 metal10 elbows, '
                         'squares count 2.840000 Ω, measured 2.909533 Ω, predicted 2.921122 Ω, '
                         'absolute bound 0.0000005 Ω')
        drop = 1 - 1.723513 / specimen['native_ohm']
        self.assertEqual(f'{drop:.2%}', '40.76%')
        self.assertGreater(drop, 0.20)
        self.assertEqual(self.compare(self.bend, self.spiral), (clean, None))

    def test_absolute_resistance_bound(self):
        predicted = 2.921122
        excess = self.bend['native_ohm'] - self.bend['squares_count']['total_ohm']
        self.spiral['squares_count']['total_ohm'] = predicted - 7 * excess
        for sign in (-1, 1):
            with self.subTest(sign=sign):
                self.spiral['native_ohm'] = predicted + sign * 4e-7
                self.assertIsNone(self.compare(self.bend, self.spiral)[1])
                self.spiral['native_ohm'] = predicted + sign * 6e-7
                self.assertIsNotNone(self.compare(self.bend, self.spiral)[1])

    def test_accepts_readings_across_a_six_place_rounding_boundary(self):
        self.bend['native_ohm'] = 1.515625  # Binary-exact excess keeps the prediction below the boundary.
        boundary = 2.9211215
        excess = self.bend['native_ohm'] - self.bend['squares_count']['total_ohm']
        self.spiral['squares_count']['total_ohm'] = boundary - 5e-16 - 7 * excess
        self.spiral['native_ohm'] = boundary + 5e-16

        measurement, diagnostic = self.compare(self.bend, self.spiral)
        measured, predicted = measurement['native_ohm'], measurement['predicted_ohm']
        self.assertAlmostEqual(measured - predicted, 1e-15, delta=5e-16)
        self.assertNotEqual(f'{measured:.6f}', f'{predicted:.6f}')
        self.assertIsNone(diagnostic)

    def test_missing_elbow_control_rejects_foreign_diagnostic(self):
        from examples.inductor.coupon import generate

        rows = dict(bend=self.bend, spiral=self.spiral)
        errors = []
        control = generate.check_elbow_transfer(rows, errors)['missing_elbow_control']
        self.assertTrue(control['detected'])
        self.assertEqual(errors, [])
        foreign = control['diagnostic'].replace('predicted 2.921122', 'predicted 2.921123')

        def compare(bend, spiral):
            measurement, diagnostic = self.compare(bend, spiral)
            return measurement, foreign if diagnostic else None

        with patch.object(generate, 'compare_elbow_transfer', side_effect=compare):
            control = generate.check_elbow_transfer(rows, errors)['missing_elbow_control']
        self.assertEqual(control['diagnostic'], foreign)
        self.assertFalse(control['detected'])
        self.assertEqual(control['restored_native_ohm'], self.spiral['native_ohm'])
        self.assertEqual(errors, ['Spiral resistance comparison missed the missing elbow contribution'])

    def test_uses_both_raw_readings_and_both_totals(self):
        for row, field, value in (
                (self.bend, 'native_ohm', 1.512),
                (self.bend['squares_count'], 'total_ohm', 1.501),
                (self.spiral['squares_count'], 'total_ohm', 2.841)):
            with self.subTest(field=field, value=value):
                original = row[field]
                row[field] = value
                try:
                    measurement, diagnostic = self.compare(self.bend, self.spiral)
                    self.assertIsNotNone(diagnostic)
                    predicted = (self.spiral['squares_count']['total_ohm'] +
                                 7 * (self.bend['native_ohm'] - self.bend['squares_count']['total_ohm']))
                    self.assertEqual(measurement['predicted_ohm'], predicted)
                    updated = {**self.spiral, 'native_ohm': predicted}
                    self.assertIsNone(self.compare(self.bend, updated)[1])
                finally:
                    row[field] = original

    def test_requires_fixed_elbow_counts(self):
        for name, row, actual, expected in (('bend', self.bend, 2, 1), ('spiral', self.spiral, 6, 7)):
            with self.subTest(coupon=name):
                row['squares_count']['conductors']['metal10']['corners'] = actual
                with self.assertRaisesRegex(ValueError, f'{name}: expected {expected} metal10 elbows'):
                    self.compare(self.bend, self.spiral)
                row['squares_count']['conductors']['metal10']['corners'] = expected

    def test_requires_positive_finite_resistances_and_positive_bend_excess(self):
        for name, row in (('bend', self.bend), ('spiral', self.spiral)):
            for record, key, label in (
                    (row, 'native_ohm', 'measured'), (row['squares_count'], 'total_ohm', 'counted')):
                original = record[key]
                for invalid in (0, -1, float('inf'), float('nan')):
                    with self.subTest(coupon=name, field=key, value=invalid):
                        record[key] = invalid
                        with self.assertRaisesRegex(ValueError, f'{name}: expected positive finite {label}'):
                            self.compare(self.bend, self.spiral)
                record[key] = original
        for value in (1.5, 1.49):
            with self.subTest(bend=value):
                self.bend['native_ohm'] = value
                with self.assertRaisesRegex(ValueError, 'bend: expected positive resistance excess'):
                    self.compare(self.bend, self.spiral)
