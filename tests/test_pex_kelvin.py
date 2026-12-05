# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Geometry, analytical and pinned-tool tests for the Kelvin coupons."""
from itertools import combinations
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks.pex import kelvin
from generators.klayout import generate as klayout_generate, release
from generators.pcells.tapvia import Inputs
from generators.pex import corners, extract
from tools.zpdk45_drc import CLIError

ROOT = Path(__file__).resolve().parents[1]


def center_x(rect):
    return (rect[0] + rect[2]) / 2


def measurement_row(wire, via, access, r4):
    return dict(wire_analytic_ohm=wire, via_analytic_ohm=via, access_analytic_ohm=access, analytic_ohm=wire + via,
                r_4t_ohm=r4, r_2t_ohm=r4 + access, r_end_access_ohm=access)


class KelvinDrc(unittest.TestCase):
    def test_rejects_report_with_no_categories_or_items(self):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='kelvin-drc-test-', dir=build) as directory:
            work = Path(directory)
            doc = klayout_generate.load_tech()
            deck = klayout_generate.generate(work, doc=doc)/'drc/zpdk45.drc'
            report = work/'truncated.lyrdb'
            report.write_text('<report-database><categories/><items/></report-database>')
            with self.assertRaisesRegex(CLIError, 'Incomplete DRC report; missing categories: .+'):
                kelvin.check_drc_report(report, deck, doc)


class KelvinGeometry(unittest.TestCase):
    def setUp(self):
        self.inputs = Inputs()
        self.coupons = [kelvin.straight(self.inputs, layer) for layer in kelvin.METALS]
        self.coupons.append(kelvin.via_chain(self.inputs))

    def test_grid_width_and_four_distinct_anchors(self):
        tech = extract.technology()
        for coupon in self.coupons:
            with self.subTest(coupon=coupon.name):
                extract.validate_geometry(coupon.geometry(self.inputs), tech)
                self.assertEqual(tuple(coupon.anchors), kelvin.PINS)
                for rect in [rect for rects in coupon.layers.values() for rect in rects] + [
                        rect for _, rect in coupon.anchors.values()]:
                    self.assertTrue(all(coord % self.inputs.grid == 0 for coord in rect))
                for (layer, a), (other_layer, b) in combinations(coupon.anchors.values(), 2):
                    if layer == other_layer:
                        self.assertTrue(a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])
                for polarity, span in zip(('P', 'N'), (coupon.spans[0], coupon.spans[-1])):
                    layer, _, width = span
                    force_layer, force = coupon.anchors['FORCE_' + polarity]
                    sense_layer, sense = coupon.anchors['SENSE_' + polarity]
                    self.assertEqual(force_layer, layer)
                    self.assertEqual(sense_layer, layer)
                    self.assertGreaterEqual(abs(center_x(force) - center_x(sense)), 4 * width)
                    self.assertEqual(sense[2] - sense[0], self.inputs.value('width', layer))
                    self.assertGreater(sense[1], force[3])
                self.assertTrue(all(length >= 50 * width for _, length, width in coupon.spans))

    def test_via_cut_geometry_matches_the_analytical_spans(self):
        chain = self.coupons[-1]
        tech = extract.technology()
        self.assertEqual(set(chain.layers), {*kelvin.METALS, *kelvin.VIAS})
        boundaries = [center_x(chain.anchors['SENSE_P'][1])]
        for via in kelvin.VIAS:
            cut, = chain.layers[via]
            size = self.inputs.value('cut_size', via)
            self.assertEqual((cut[2] - cut[0], cut[3] - cut[1]), (size, size))
            boundaries.append(center_x(cut))
            for side in ('bottom', 'top'):
                layer = tech['layers'][via][side]
                left, bottom, right, top = chain.layers[layer][0]
                enclosure = self.inputs.value('enclosure_two_opposite_sides', layer, via)
                self.assertGreaterEqual(min(cut[0] - left, cut[1] - bottom, right - cut[2], top - cut[3]),
                                        enclosure)
        boundaries.append(center_x(chain.anchors['SENSE_N'][1]))
        self.assertEqual(tuple(b - a for a, b in zip(boundaries, boundaries[1:])),
                         tuple(length for _, length, _ in chain.spans))

    @unittest.skipUnless(release.kit_version() >= release.version(corners.RELEASE), 'requires installed wire corners')
    def test_independent_wire_via_and_access_at_each_corner(self):
        table, stack = extract.load_inputs()
        rows = {row['layer']: row for row in table['rows']}
        sheet = {row['layer']: row['sheet_res_ohm_sq']['value'] for row in stack['rows'] if row['type'] == 'conductor'}
        cuts = {row['via_layer']: row['via_res_ohm']['value'] for row in stack['rows'] if row['type'] == 'dielectric'}
        declaration = ROOT/'tech'/corners.FILENAME
        selected = corners.parse_corners(declaration.read_bytes(), declaration)
        for coupon in self.coupons:
            if coupon.name == 'via_chain':
                wire_typ = 50 * sum(sheet[layer] for layer in kelvin.METALS)
                via_typ = sum(cuts[layer] for layer in kelvin.VIAS)
                access_typ = 4 * (sheet['metal1'] + sheet['metal4'])
            else:
                wire_typ, via_typ, access_typ = 100 * sheet[coupon.name], 0, 8 * sheet[coupon.name]
            results = {}
            for name in kelvin.CORNERS:
                with self.subTest(coupon=coupon.name, corner=name):
                    corner = selected[name]
                    sheet_factor = float(corner.metal_sheet_r_multiplier)
                    expected = (wire_typ * sheet_factor, via_typ * float(corner.via_r_per_cut_multiplier),
                                access_typ * sheet_factor)
                    parts = kelvin.analytical_parts(coupon, rows, corner)
                    for actual, target in zip(parts, expected):
                        self.assertAlmostEqual(actual, target, delta=1e-14)
                    wire, via, access = parts
                    self.assertEqual(kelvin.analytical(coupon, rows, corner), wire + via)
                    results[name] = measurement_row(wire, via, access, wire + via)
            kelvin.require_monotonic(results, coupon.name)

    def test_acceptance_rejects_bad_agreement_access_and_corner_order(self):
        row = measurement_row(100, 0, 20, 100)
        kelvin.require_kelvin(row, 'fixture')
        with self.assertRaisesRegex(AssertionError, 'within 2.0%'):
            kelvin.require_kelvin(dict(row, r_4t_ohm=103), 'fixture')
        with self.assertRaisesRegex(AssertionError, 'R_2t > R_4t > 0'):
            kelvin.require_kelvin(dict(row, r_4t_ohm=120), 'fixture')
        with self.assertRaisesRegex(AssertionError, 'end access'):
            kelvin.require_kelvin(dict(row, r_end_access_ohm=20.6, r_2t_ohm=120.6), 'fixture')
        with self.assertRaisesRegex(AssertionError, 'low < typ < high'):
            kelvin.require_monotonic(dict.fromkeys(kelvin.CORNERS, row), 'fixture')

    def test_single_via_faults_pass_total_and_fail_residual(self):
        cases = (
            ('unscaled via1 low', 49.05, 13.6, 2.124, 63.55),
            ('unscaled via2 or via3 low', 49.05, 13.6, 2.124, 63.4),
            ('unscaled via1 high', 59.95, 18.4, 2.596, 77.45),
            ('via2 or via3 +25% typ', 54.5, 16, 2.36, 71.75),
            ('via2 or via3 +10% typ', 54.5, 16, 2.36, 71.0),
        )
        for label, wire, via, access, r4 in cases:
            with self.subTest(fault=label):
                row = measurement_row(wire, via, access, r4)
                self.assertLessEqual(abs(r4 / row['analytic_ohm'] - 1), .02)
                with self.assertRaisesRegex(AssertionError, r'via residual: .*within 2\.0%'):
                    kelvin.require_kelvin(row, label)

    def test_via_residual_requires_finite_positive_value(self):
        # A small via contribution lets a zero or negative residual pass total agreement.
        for r4, wire in ((54.5, 54.5), (54.4, 54.5), (54.5, float('nan')), (54.5, float('-inf'))):
            with self.subTest(r4=r4, wire=wire):
                row = dict(measurement_row(54.5, 1, 2.36, r4), wire_analytic_ohm=wire)
                with self.assertRaisesRegex(AssertionError, r'via residual: requires R_4t - wire > 0'):
                    kelvin.require_kelvin(row, 'fixture')

    def test_via_tolerance_includes_both_endpoints(self):
        for r4 in (198, 202):
            with self.subTest(r4=r4):
                kelvin.require_kelvin(measurement_row(100, 100, 2, r4), 'fixture')
        for r4 in (197.99, 202.01):
            with self.subTest(r4=r4), self.assertRaisesRegex(AssertionError, 'via residual'):
                kelvin.require_kelvin(measurement_row(100, 100, 2, r4), 'fixture')

    def test_reported_residual_must_match_subtraction(self):
        row = measurement_row(54.5, 16, 2.36, 70.5)
        kelvin.require_kelvin(dict(row, measured_via_ohm=16), 'fixture')
        with self.assertRaisesRegex(AssertionError, 'via residual: reported value disagrees'):
            kelvin.require_kelvin(dict(row, measured_via_ohm=16.001), 'fixture')

    def test_acceptance_requires_measurement_and_analytical_fields(self):
        row = measurement_row(54.5, 16, 2.36, 70.5)
        for key in row:
            with self.subTest(key=key):
                incomplete = row.copy()
                del incomplete[key]
                with self.assertRaises(KeyError):
                    kelvin.require_kelvin(incomplete, 'fixture')

    def test_monotonicity_rejects_tied_via_residual_and_end_access(self):
        rows = {'low': measurement_row(49.05, 13.6, 2.124, 65.05),
                'typ': measurement_row(54.5, 16, 2.36, 70.5),
                'high': measurement_row(59.95, 18.4, 2.596, 78.35)}
        with self.assertRaisesRegex(AssertionError, 'via residual: requires low < typ < high'):
            kelvin.require_monotonic(rows, 'fixture')
        rows['low'] = dict(measurement_row(49.05, 13.6, 2.124, 62.65), r_end_access_ohm=2.36)
        with self.assertRaisesRegex(AssertionError, 'end access: requires low < typ < high'):
            kelvin.require_monotonic(rows, 'fixture')


@unittest.skipUnless(release.kit_version() >= release.version(corners.RELEASE), 'requires installed wire corners')
class KelvinLive(unittest.TestCase):
    def test_all_coupons_corners_and_controls(self):
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('the Kelvin operating-point check requires native tools')
        from generators.klayout.pdk import install_inputs
        from generators.pex import generate

        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='kelvin-test-', dir=build) as directory:
            work = Path(directory)
            kit = work/'kit'
            selected = release.kit_version()
            install_inputs(kit)
            generate.install_corners(kit, selected=selected, owner=corners.RELEASE)
            generate.install_layout_ports(kit, selected=selected)
            generate.install_layout_rc(kit, selected=selected)
            (kit/'libs.tech/pex/rules.json').write_bytes((ROOT/'generators/pex/rules.json').read_bytes())
            with patch.object(kelvin, 'check_drc_report', wraps=kelvin.check_drc_report) as check_report:
                result = kelvin.run(work, kit)
            self.assertEqual(check_report.call_count, 9)
            self.assertEqual({call.args[0].stem for call in check_report.call_args_list},
                             {*kelvin.METALS, 'via_chain', 'double_length', 'double_width',
                              'collapsed_sense', 'missing_via'})

        self.assertEqual(result['counts'], {'coupons': 5, 'corners': 3, 'operating points': 15, 'negative controls': 5})
        self.assertEqual(result['tool_versions'], {'klayout': '0.30.7', 'ngspice': '44.2'})
        self.assertEqual(set(result['measurements']), {*kelvin.METALS, 'via_chain'})
        expected_vias = dict(zip(kelvin.CORNERS, (13.6, 16.0, 18.4)))
        for coupon, rows in result['measurements'].items():
            self.assertEqual(tuple(rows), kelvin.CORNERS)
            for corner, row in rows.items():
                with self.subTest(coupon=coupon, corner=corner):
                    self.assertEqual(set(row['pairwise_ohm']),
                                     {f'{a}-{b}' for a, b in combinations(kelvin.PINS, 2)})
                    self.assertGreater(row['r_end_access_ohm'], 0)
                    self.assertLessEqual(abs(row['r_4t_ohm'] / row['analytic_ohm'] - 1), .02)
                    self.assertLessEqual(abs(row['r_end_access_ohm'] / row['access_analytic_ohm'] - 1), .02)
                    if coupon == 'via_chain':
                        self.assertAlmostEqual(row['via_analytic_ohm'], expected_vias[corner], delta=1e-14)
                        self.assertLessEqual(abs(row['measured_via_ohm'] / row['via_analytic_ohm'] - 1), .02)
                    else:
                        self.assertEqual(row['via_analytic_ohm'], 0)
                        self.assertNotIn('measured_via_ohm', row)
        controls = result['controls']
        self.assertEqual(set(controls),
                         {'double_length', 'double_width', 'collapsed_sense', 'missing_via', 'unscaled_via1_low'})
        base = result['measurements']['metal1']['typ']
        self.assertAlmostEqual(controls['double_length']['r_end_access_ohm'], base['r_end_access_ohm'])
        self.assertEqual(controls['collapsed_sense']['r_end_access_ohm'], 0)
        self.assertIn('requires R_2t > R_4t > 0', controls['collapsed_sense']['refusal'])
        self.assertEqual(controls['missing_via']['refusal'], 'no path between ports')
        unscaled = controls['unscaled_via1_low']
        self.assertAlmostEqual(unscaled['r_4t_ohm'], 63.55)
        self.assertAlmostEqual(unscaled['measured_via_ohm'], 14.5)
        self.assertIn('via residual', unscaled['refusal'])
