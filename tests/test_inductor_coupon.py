# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure Python geometry, squares-count and report checks for the fixed coupons."""

from copy import deepcopy
import unittest
from unittest.mock import patch

from checks.models.inductor.check import (
    check_bend_coupon, check_layout, compare_bend_coupon, validate_coupon_controls,
)
from examples.inductor.coupon import generate as gen
from generators.pex import extract
from generators.pex.rules import load_stack


def overlap(a, b):
    return (max(0, min(a[2], b[2]) - max(a[0], b[0]))
            * max(0, min(a[3], b[3]) - max(a[1], b[1])))


class CouponTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tech = extract.technology()
        cls.cut = cls.tech['layers']['via9']['cut_size_nm']
        cls.nominal = gen.nominal_coupons(cls.cut)
        cls.spiral = cls.nominal['spiral'][0]
        cls.faults = gen.fault_coupons(cls.spiral)

    def test_all_layouts_pass_pure_geometry_validation(self):
        layouts = {**{name: row[0] for name, row in self.nominal.items()}, **self.faults}
        self.assertEqual(set(layouts), {'spiral', 'straight_metal9', 'straight_metal10',
                                       'bend', 'via9', 'open', 'bridge'})
        for name, geometry in layouts.items():
            with self.subTest(coupon=name):
                extract.validate_geometry(geometry, self.tech)
                for layer, port in geometry['ports']:
                    self.assertIn(1200**2, [overlap(port, box) for box in geometry['layers'][layer]])

    def test_spiral_ports_landing_and_crossover(self):
        self.assertEqual(self.spiral['ports'], (('metal10', (-600, -600, 600, 600)),
                                               ('metal9', (5000, -4600, 6200, -3400))))
        layers = self.spiral['layers']
        winding = layers['metal10']
        self.assertEqual(len(winding), 8)
        self.assertEqual((min(r[0] for r in winding), min(r[1] for r in winding),
                          max(r[2] for r in winding), max(r[3] for r in winding)),
                         (-600, -600, 14600, 14600))
        for i, box in enumerate(winding):
            touching_runs = [j for j, other in enumerate(winding) if i != j and overlap(box, other)]
            self.assertEqual(touching_runs, [j for j in (i - 1, i + 1) if 0 <= j < 8])
        underpass, = layers['metal9']
        self.assertEqual(underpass, (5000, -4600, 6200, 3400))
        self.assertEqual([i for i, box in enumerate(winding) if overlap(box, underpass)], [3, 7])
        cut, = layers['via9']
        half = self.cut / 2
        self.assertEqual(cut, (5600 - half, 2800 - half, 5600 + half, 2800 + half))
        self.assertEqual(overlap(underpass, cut), self.cut**2)
        self.assertEqual(overlap(winding[-1], cut), self.cut**2)
        self.assertEqual(overlap(winding[3], cut), 0)

    def test_faults_change_only_the_intended_connection(self):
        for fault in self.faults.values():
            self.assertEqual(fault['ports'], self.spiral['ports'])
        layers = self.spiral['layers']
        self.assertEqual(self.faults['open']['layers'], {k: layers[k] for k in ('metal9', 'metal10')})
        bridged = self.faults['bridge']['layers']
        self.assertEqual(bridged['metal9'], layers['metal9'])
        self.assertEqual(bridged['via9'], layers['via9'])
        self.assertEqual(bridged['metal10'][:-1], layers['metal10'])
        bridge = bridged['metal10'][-1]
        self.assertEqual([i for i, box in enumerate(layers['metal10']) if overlap(box, bridge)], [1, 5])

    def test_squares_counts(self):
        expected = {
            'spiral': ({'metal10': (86800, 7), 'metal9': (6800, 0)}, 1, 2.84),
            'straight_metal9': ({'metal9': (60000, 0)}, 0, 1.5),
            'straight_metal10': ({'metal10': (60000, 0)}, 0, 1.5),
            'bend': ({'metal10': (60000, 1)}, 0, 1.5),
            'via9': ({'metal10': (6000, 0), 'metal9': (6000, 0)}, 1, 0.8),
        }
        stack = load_stack()
        for name, (lengths, cuts, ohms) in expected.items():
            with self.subTest(coupon=name):
                geometry, paths = self.nominal[name]
                count = gen.squares_count(paths, len(geometry['layers'].get('via9', ())), stack)
                self.assertEqual(count['cuts'], cuts)
                self.assertEqual(count['via_ohm'], 0.5 * cuts)
                self.assertEqual(count['conductors'].keys(), lengths.keys())
                for layer, (length, corners) in lengths.items():
                    row = count['conductors'][layer]
                    self.assertEqual((row['centreline_nm'], row['corners']), (length, corners))
                    self.assertAlmostEqual(row['straight_squares'], length / 1200 - corners)
                    self.assertAlmostEqual(row['squares'], length / 1200)
                self.assertAlmostEqual(count['total_ohm'], ohms)

    def test_invalid_segment_and_oversize_cut_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Manhattan segment'):
            gen.trace(((0, 0), (1200, 1200)))
        with self.assertRaisesRegex(ValueError, 'fit the coincident landing squares'):
            gen.nominal_coupons(1600)


class CouponReportTests(unittest.TestCase):
    def setUp(self):
        self.result = {'controls': {
            'open': {'detected': True, 'diagnostic': 'Open circuit'},
            'bridge': {'detected': True, 'native_ohm': 1.8, 'relative_drop': 0.4},
        }}

    def test_both_detections_with_measurements(self):
        self.assertEqual(validate_coupon_controls(self.result), ('open', 'bridge'))

    def test_missing_or_malformed_controls(self):
        for result in ({}, {'controls': None}, {'controls': []}, {'controls': 'controls'}):
            with self.subTest(result=result):
                with self.assertRaisesRegex(AssertionError, r'^controls must be a JSON object$'):
                    validate_coupon_controls(result)

    def test_empty_controls(self):
        with self.assertRaisesRegex(AssertionError, r'^controls\.open must be a JSON object$'):
            validate_coupon_controls({'controls': {}})

    def test_missing_or_malformed_records(self):
        for name in ('open', 'bridge'):
            other = {key: value for key, value in self.result['controls'].items() if key != name}
            for controls in (other, {**other, name: []}):
                with self.subTest(name=name, controls=controls):
                    with self.assertRaisesRegex(AssertionError, rf'^controls\.{name} must be a JSON object$'):
                        validate_coupon_controls({'controls': controls})

    def test_missing_or_malformed_detection_flags(self):
        for name in ('open', 'bridge'):
            for record in ({}, {'detected': False}, {'detected': 1}, {'detected': 'false'}):
                with self.subTest(name=name, record=record):
                    controls = {**self.result['controls'], name: record}
                    with self.assertRaisesRegex(AssertionError, rf'^controls\.{name}\.detected must be true$'):
                        validate_coupon_controls({'controls': controls})

    def test_failed_detection_retains_measurements_without_credit(self):
        self.result['controls']['bridge']['detected'] = 'false'
        for relative in (0.0, 0.02):
            with self.subTest(relative=relative):
                completed = ['scale']
                worst = {'relative': relative}
                records, errors = check_layout(self.result, [worst], worst, completed)
                self.assertEqual(records, {
                    'open': {'detected': True, 'diagnostic': 'Open circuit'},
                    'bridge': {'detected': 'false', 'native_ohm': 1.8, 'relative_drop': 0.4},
                })
                self.assertEqual(completed, ['scale'])
                expected = ['controls.bridge.detected must be true']
                if relative:
                    expected.append(str(worst))
                self.assertEqual(errors, expected)

    def test_second_reader_failure_credits_neither_probe(self):
        def accept_string_bridge(result):
            bridge = result['controls']['bridge']
            if bridge['detected'] == 'false':
                return ('open', 'bridge')
            return validate_coupon_controls(result)

        completed = ['scale']
        worst = {'relative': 0.0}
        with patch('checks.models.inductor.check.validate_coupon_controls', side_effect=accept_string_bridge):
            records, errors = check_layout(self.result, [worst], worst, completed)
        self.assertEqual(records, self.result['controls'])
        self.assertEqual(completed, ['scale'])
        self.assertEqual(errors, ['layout-reader-string-bridge escaped detection at controls.bridge.detected'])


class BendCouponTests(unittest.TestCase):
    def setUp(self):
        self.report = {'coupons': {'bend': {
            'native_ohm': 1.5115888308335965,
            'squares_count': {'total_ohm': 1.5},
            'delta_ohm': 0.0115888308335965,
        }}, 'controls': {'open': {'detected': True}, 'bridge': {'detected': True}}}
        self.claim = 'The extractor gave 0.38629 squares on the\n1.2 µm bend coupon.'
        self.limits = (
            'The square spiral is a nominal series R–L model for DC and low frequency.\n'
            "The extractor's formula for a right-angle metal10 bend adds\n"
            f'2·ln(2) − 1 = 0.38629 squares. {self.claim}\n'
        )
        self.sheet = 0.03

    def test_bend_raw_resistance_control_and_restored_report(self):
        original = deepcopy(self.report)
        controls = []
        measurement, errors = check_bend_coupon(self.report, self.limits, self.sheet, controls)
        self.assertEqual(errors, [])
        self.assertEqual(controls, ['bend-coupon-raw-resistance'])
        probe = measurement.pop('raw_resistance_control')
        self.assertEqual(measurement, {
            'native_ohm': 1.5115888308335965, 'total_ohm': 1.5, 'sheet_ohm_per_square': 0.03,
            'stated_squares': '0.38629', 'computed_squares': '0.38629',
        })
        self.assertEqual(probe, dict(measurement, native_ohm=1.5116188308335965,
                                     computed_squares='0.38729', diagnostic=(
                                         'docs/limits.md gives 0.38629 squares for the bend coupon. '
                                         'The coupon measured 0.38729 squares.')))
        self.assertEqual(self.report, original)

    def test_bend_stated_measurement_control_and_restored_page(self):
        changed = self.limits.replace('The extractor gave 0.38629', 'The extractor gave 0.38630')
        measurement, error = compare_bend_coupon(self.report, changed, self.sheet)
        self.assertEqual(measurement['stated_squares'], '0.38630')
        self.assertEqual(measurement['computed_squares'], '0.38629')
        self.assertEqual(error, 'docs/limits.md gives 0.38630 squares for the bend coupon. '
                                'The coupon measured 0.38629 squares.')
        restored = changed.replace('The extractor gave 0.38630', 'The extractor gave 0.38629')
        self.assertEqual(restored, self.limits)
        _, error = compare_bend_coupon(self.report, restored, self.sheet)
        self.assertIsNone(error)

    def test_bend_requires_one_five_place_measurement_in_spiral_paragraph(self):
        claim = self.claim
        for replacement in ('', '\n\n' + claim, claim + '\n' + claim, claim.replace('0.38629', '0.3863')):
            with self.subTest(replacement=replacement):
                limits = self.limits.replace(claim, replacement)
                with self.assertRaisesRegex(AssertionError, 'Expected one five-place bend coupon measurement'):
                    compare_bend_coupon(self.report, limits, self.sheet)

    def test_bend_rejects_second_measurement_with_different_punctuation(self):
        second = 'The extractor gave 0.38630 squares on the 1.2 µm bend coupon'
        for ending in (', using the same stack.', '!', '?'):
            with self.subTest(ending=ending):
                with self.assertRaisesRegex(AssertionError, 'Expected one five-place bend coupon measurement'):
                    compare_bend_coupon(self.report, self.limits + second + ending, self.sheet)

    def test_bend_ignores_commented_measurement(self):
        commented = self.limits.replace(self.claim, f'<!-- {self.claim} -->')
        with self.assertRaisesRegex(AssertionError, 'Expected one five-place bend coupon measurement'):
            compare_bend_coupon(self.report, commented, self.sheet)

    def test_bend_stops_at_a_heading_without_a_blank_line(self):
        for heading in ('## Other limits', 'Other limits\n------------'):
            with self.subTest(heading=heading):
                moved = self.limits.replace(self.claim, f'\n{heading}\n{self.claim}')
                with self.assertRaisesRegex(AssertionError, 'Expected one .* (paragraph|measurement)'):
                    compare_bend_coupon(self.report, moved, self.sheet)

    def test_bend_wrong_page_does_not_credit_raw_resistance_control(self):
        changed = self.limits.replace(self.claim, self.claim.replace('0.38629', '0.38630'))
        controls = []
        measurement, errors = check_bend_coupon(self.report, changed, self.sheet, controls)
        self.assertEqual(controls, [])
        self.assertEqual(measurement['computed_squares'], '0.38629')
        self.assertEqual(errors, ['docs/limits.md gives 0.38630 squares for the bend coupon. '
                                  'The coupon measured 0.38629 squares.'])

    def test_bend_requires_both_raw_resistances(self):
        for field in ('native_ohm', 'squares_count'):
            with self.subTest(field=field):
                report = deepcopy(self.report)
                del report['coupons']['bend'][field]
                with self.assertRaisesRegex(AssertionError, r'coupon/resistance\.json requires coupons\.bend'):
                    compare_bend_coupon(report, self.limits, self.sheet)
