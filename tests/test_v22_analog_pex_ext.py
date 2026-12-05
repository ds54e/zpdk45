# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check coupon geometry, fail-closed validators, and the pinned native flow."""
import sys

sys.dont_write_bytecode = True
from env.python_requirement import require_python
require_python()

import json
import math
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.pex import kelvin
from generators.pcells import zpdk45_pcells
from generators.pcells.tapvia import Inputs
from generators.pex import extract
from tools import v22_analog_pex_ext as coupons


class KelvinMath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = Inputs()
        rules, _ = extract.load_inputs()
        cls.rules = {row['layer']: row for row in rules['rows']}
        cls.corners = coupons.extraction_corners()

    def sheet(self, layer):
        return self.rules[layer]['sheet_res_ohm_sq']['value']

    def test_upper_bars_have_one_hundred_squares_and_eight_access_squares(self):
        for layer in coupons.METALS[-2:]:
            coupon = kelvin.straight(self.inputs, layer)
            _, length, width = coupon.spans[0]
            self.assertEqual(length / width, 100)
            for name in coupons.CORNERS:
                with self.subTest(layer=layer, corner=name):
                    corner = self.corners[name]
                    row = coupons.analytic_parts(coupon, self.rules, corner)
                    sheet = self.sheet(layer) * float(corner.metal_sheet_r_multiplier)
                    self.assertAlmostEqual(row['analytic_ohm'], 100 * sheet)
                    self.assertAlmostEqual(row['access_analytic_ohm'], 8 * sheet)
                    self.assertEqual(row['via_analytic_ohm'], 0)

    def test_full_chain_has_fifty_squares_per_layer_and_one_rule_sized_cut_per_via(self):
        chain = coupons.chain_coupon(self.inputs)
        self.assertEqual(tuple(name for name, _, _ in chain.spans), coupons.METALS)
        self.assertTrue(all(length == 50 * width for _, length, width in chain.spans))
        for via in coupons.VIAS:
            (x0, y0, x1, y1), = chain.layers[via]
            expected = self.rules[via]['via_size_nm']['value']
            self.assertEqual((x1 - x0) * self.inputs.dbu_nm, expected)
            self.assertEqual((y1 - y0) * self.inputs.dbu_nm, expected)
        for corner in self.corners.values():
            with self.subTest(corner=corner.selector):
                row = coupons.analytic_parts(chain, self.rules, corner)
                wire = 50 * sum(self.sheet(layer) for layer in coupons.METALS)
                via = sum(self.rules[layer]['res_per_cut_ohm']['value'] for layer in coupons.VIAS)
                access = 4 * (self.sheet('metal1') + self.sheet('metal6'))
                sheet_factor = float(corner.metal_sheet_r_multiplier)
                self.assertAlmostEqual(row['wire_analytic_ohm'], wire * sheet_factor)
                self.assertAlmostEqual(row['via_analytic_ohm'], via * float(corner.via_r_per_cut_multiplier))
                self.assertAlmostEqual(row['access_analytic_ohm'], access * sheet_factor)
                self.assertAlmostEqual(row['analytic_ohm'], row['wire_analytic_ohm'] + row['via_analytic_ohm'])

    def test_poly_has_independent_force_and_sense_anchors_and_uses_marked_squares(self):
        coupon = coupons.poly_coupon(self.inputs)
        self.assertEqual(set(coupon.anchors), set(kelvin.PINS))
        self.assertEqual(len(set(coupon.anchors.values())), 4)
        for corner in self.corners.values():
            with self.subTest(corner=corner.selector):
                row = coupons.analytic_parts(coupon, self.rules, corner)
                expect = self.sheet('poly') * coupons.POLY_L / coupons.POLY_W
                self.assertAlmostEqual(row['analytic_ohm'], expect * float(corner.metal_sheet_r_multiplier))

    def test_total_tolerance_alone_accepts_the_unscaled_via5(self):
        low = self.corners['low']
        row = coupons.analytic_parts(coupons.chain_coupon(self.inputs), self.rules, low)
        extra = self.rules['via5']['res_per_cut_ohm']['value'] * (1 - float(low.via_r_per_cut_multiplier))
        actual = row['analytic_ohm'] + extra
        row.update(r_4t_ohm=actual, r_2t_ohm=actual + row['access_analytic_ohm'],
                   r_end_access_ohm=row['access_analytic_ohm'])
        kelvin.compare(actual, row['analytic_ohm'], 'total')
        self.assertEqual(coupons.VIA_RELATIVE_TOLERANCE, 0.02)
        with self.assertRaisesRegex(coupons.ViaResidualError, 'via residual'):
            coupons.require_kelvin(row, 'unscaled')

    def test_kelvin_refuses_collapsed_probes_and_equal_corner_readings(self):
        with self.assertRaisesRegex(AssertionError, 'R_2t > R_4t'):
            coupons.require_kelvin(dict(r_2t_ohm=2, r_4t_ohm=2), 'collapsed')
        row = dict(r_4t_ohm=1, r_end_access_ohm=1, via_analytic_ohm=1, measured_via_ohm=1)
        high = dict(row, r_4t_ohm=3, r_end_access_ohm=3, measured_via_ohm=3)
        typ = dict(row, r_4t_ohm=2, r_end_access_ohm=2, measured_via_ohm=2)
        coupons.require_kelvin_order(dict(low=row, typ=typ, high=high), 'chain')
        for field in ('r_4t_ohm', 'r_end_access_ohm', 'measured_via_ohm'):
            with self.subTest(field=field), self.assertRaisesRegex(AssertionError, field):
                coupons.require_kelvin_order(dict(low=row, typ={**typ, field: 1}, high=high), 'chain')


class Scaling(unittest.TestCase):
    def test_gate_strap_scaling_refuses_monotonic_but_out_of_tolerance_resistance(self):
        rows = {nf: {'gate_strap_ohm': 32 / nf} for nf in coupons.FINGERS}
        coupons.require_gate_scaling(rows)

        # 10 Ω still lies between the NF=2 and NF=8 readings, but is 25% high for NF=4.
        rows[4]['gate_strap_ohm'] = 10
        with self.assertRaisesRegex(AssertionError, 'NF=4 gate strap inverse scaling'):
            coupons.require_gate_scaling(rows)

    def test_current_bounds_are_strict_and_reject_two_disconnected_fingers(self):
        for ratio in (math.nextafter(0.90, 1), 0.98, 1, math.nextafter(1.01, 1)):
            self.assertEqual(coupons.current_ratio(4 * ratio, 1, 4), ratio)
        for ratio in (float('nan'), float('inf'), -1, 0.5, 0.90, 1.01):
            with self.subTest(ratio=ratio), self.assertRaises(coupons.FingerScalingError):
                coupons.current_ratio(4 * ratio, 1, 4)
        for reference in (0, float('inf')):
            with self.assertRaises(coupons.FingerScalingError):
                coupons.current_ratio(4, reference, 4)

    def test_unshorted_mom_coupons_match_shipped_pcell_geometry(self):
        inputs = Inputs()
        for count in (4, 8, 16):
            with self.subTest(fingers=count):
                coupon = coupons.mom_coupon(inputs, count)
                expected = zpdk45_pcells.geometry(
                    inputs.root, 'cap_mom', dict(bottom='metal2', top=4, fingers=count, L=coupons.MOM_L))
                drawn = [inputs.rectangle(layer, rect) for layer, rects in coupon.layers.items() for rect in rects]
                self.assertCountEqual(drawn, expected)

    def test_mom_geometry_reaches_all_layers_and_bridge_joins_the_anchors(self):
        import klayout.db as db

        inputs = Inputs()
        tech = extract.technology()
        gds_tech = {**tech, 'layers': {**tech['layers'], 'momcap': {'min_width_nm': tech['grid_nm']}}}
        with patch.dict(sys.modules, pya=db):
            for count in coupons.MOM_FINGERS:
                with self.subTest(fingers=count):
                    coupon = coupons.mom_coupon(inputs, count)
                    self.assertEqual(set(coupon.anchors), {'PLUS', 'MINUS'})
                    self.assertTrue(all(len(coupon.layers[layer]) == count + 2 for layer in coupons.MOM_METALS))
                    self.assertEqual(tuple(len(coupon.layers[via]) for via in ('via2', 'via3')), (2, 2))
                    geo = extract.regions(coupon.geometry(inputs), gds_tech)
                    section = coupons.mom_section(coupon, geo, tech, count)
                    self.assertEqual(len(section['wires']), 3 * count)
                    self.assertGreater(section['overlap_nm'], 0)

            short = coupons.mom_coupon(inputs, 4, shorted=True)
            geo = extract.regions(short.geometry(inputs), gds_tech)
            with self.assertRaisesRegex(coupons.MomShortError, 'PLUS and MINUS'):
                coupons.mom_section(short, geo, tech, 4)

    def test_mom_scaling_refuses_nonfinite_caps_bad_corners_and_bad_ratios(self):
        values = {n: {corner: {'capacitance_f': n * k} for corner, k in
                      zip(coupons.CAP_CORNERS, (0.95e-15, 1e-15, 1.05e-15))} for n in coupons.MOM_FINGERS}
        coupons.require_mom_scaling(values)
        for bad, reason in (((float('inf'),) * 3, 'positive min'), ((8e-15,) * 3, 'positive min'),
                            ((12e-15, 13e-15, 14e-15), 'N=8/N=4')):
            changed = {**values, 8: {corner: {'capacitance_f': value}
                                     for corner, value in zip(coupons.CAP_CORNERS, bad)}}
            with self.subTest(bad=bad), self.assertRaisesRegex(AssertionError, reason):
                coupons.require_mom_scaling(changed)

    def test_negative_control_must_raise_the_expected_failure(self):
        with self.assertRaisesRegex(AssertionError, 'negative control was accepted'):
            coupons.expect_refusal(coupons.MomShortError, lambda: None, 'test control')

        def unrelated_failure():
            raise ValueError('unrelated')

        with self.assertRaisesRegex(ValueError, 'unrelated'):
            coupons.expect_refusal(coupons.MomShortError, unrelated_failure, 'test control')


class Receipt(unittest.TestCase):
    def test_receipt_fsyncs_file_and_directory_and_cleans_failed_replacement(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / coupons.RECEIPT
            with patch.object(coupons.os, 'fsync', wraps=os.fsync) as sync:
                coupons.publish_receipt(path, {'schema_version': 1})
            self.assertEqual(sync.call_count, 2)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
            original = path.read_bytes()
            with patch.object(coupons.os, 'replace', side_effect=OSError('replacement failed')):
                with self.assertRaisesRegex(OSError, 'replacement failed'):
                    coupons.publish_receipt(path, {'schema_version': 2})
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_failed_coupon_run_cleans_work_and_does_not_publish(self):
        with TemporaryDirectory() as directory, patch.object(coupons, 'run_coupons',
                                                             side_effect=ValueError('bad coupon')):
            output = Path(directory)
            with self.assertRaisesRegex(ValueError, 'bad coupon'):
                coupons.run(output)
            self.assertEqual(list(output.iterdir()), [])


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'Fast mode runs without native EDA applications')
class LiveCoupons(unittest.TestCase):
    def test_all_families_and_four_controls_in_pinned_tools(self):
        with TemporaryDirectory() as directory:
            output = Path(directory)
            receipt = coupons.run(output)
            self.assertEqual(receipt, output / coupons.RECEIPT)
            self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o644)
            data = json.loads(receipt.read_text(encoding='utf-8'))
            self.assertEqual(list(output.iterdir()), [receipt])
            self.assertEqual(data['tool_versions'], dict(klayout='0.30.7', ngspice='44.2'))
            expected_gds = {f'{d}_{n}' for d in coupons.MOS_DEVICES for n in coupons.FINGERS}
            expected_gds.update(f'cap_mom_{n}' for n in coupons.MOM_FINGERS)
            expected_gds.update(('res_poly', 'metal5', 'metal6', 'm1_m6', 'missing_via5',
                                 'shorted_cap_mom', 'wrong_finger_count'))
            self.assertEqual(set(data['drc']), expected_gds)
            self.assertTrue(all(row['violations'] == 0 for row in data['drc'].values()))

            self.assertEqual(set(data['mos']), set(coupons.MOS_DEVICES))
            for device_rows in data['mos'].values():
                self.assertEqual(set(device_rows), set(map(str, coupons.FINGERS)))
                rows = {int(n): row for n, row in device_rows.items()}
                coupons.require_current_scaling(rows)
                coupons.require_gate_scaling(rows)
            self.assertEqual(set(data['mom']), set(map(str, coupons.MOM_FINGERS)))
            coupons.require_mom_scaling({int(n): row for n, row in data['mom'].items()})

            self.assertEqual(set(data['kelvin']), {'res_poly', 'metal5', 'metal6', 'm1_m6'})
            for name, rows in data['kelvin'].items():
                self.assertEqual(set(rows), set(coupons.CORNERS))
                coupons.require_kelvin_order(rows, name)
                for row in rows.values():
                    coupons.require_kelvin(row, name)
                    if name == 'm1_m6':
                        self.assertEqual(row['measured_via_ohm'], row['r_4t_ohm'] - row['wire_analytic_ohm'])
            controls = data['controls']
            self.assertEqual({name: row['error'] for name, row in controls.items()},
                             dict(missing_via5='OpenCircuit', unscaled_via5_low='ViaResidualError',
                                  shorted_cap_mom='MomShortError', wrong_finger_count='FingerScalingError'))
            unscaled = controls['unscaled_via5_low']
            kelvin.compare(unscaled['r_4t_ohm'], unscaled['analytic_ohm'], 'unscaled via5 total')
            self.assertGreater(abs(unscaled['measured_via_ohm'] / unscaled['via_analytic_ohm'] - 1), 0.02)
            self.assertAlmostEqual(controls['wrong_finger_count']['normalized_id'], 0.5, delta=0.05)
        self.assertFalse(output.exists())
