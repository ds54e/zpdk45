# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Light geometry/mapping tests: no KLayout import or native claims."""
from copy import deepcopy
import json
import math
from pathlib import Path
import random
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from generators.pex.extract import (application_version, coupon_geometry, load_inputs, technology,
                                     validate_geometry, validate_rect, write_gds)


class ExtractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.table, cls.stack = load_inputs()
        cls.tech = technology(cls.table)
        cls.coupons = json.loads((ROOT / 'generators/pex/coupons.json').read_text())['coupons']

    def test_exact_application_version_labels(self):
        for label in ['0.30.7', 'KLayout 0.30.7']:
            self.assertEqual(application_version(label), '0.30.7')
        for label in ['KLayout 0.30.70', '0.30.8', 'KLayout 0.30.7 dev',
                      'garbage 0.30.7', '0.30.7\n']:
            with self.assertRaises(ValueError):
                application_version(label)

    def test_mapping_all_layers_and_units(self):
        layers = {r['name']: r for r in json.loads((ROOT / 'tech/layers.json').read_text())['layers']}
        self.assertEqual(len(self.tech['layers']), 21)
        self.assertEqual(self.tech['dbu_nm'], 0.5)
        self.assertEqual(self.tech['grid_nm'], 2.5)
        for i, row in enumerate(self.table['rows']):
            name = row['layer']
            item = self.tech['layers'][name]
            self.assertEqual(item['id'], i)
            self.assertEqual(item['gds'], [layers[name]['gds_layer'], layers[name]['purposes']['drawing']])
            if row['type'] == 'conductor':
                self.assertEqual(item['resistance'], row['sheet_res_ohm_sq']['value'])
                self.assertEqual(item['algorithm'], 'SquareCounting')
            else:
                self.assertEqual(item['resistance'], row['res_per_cut_ohm']['value'] * (row['via_size_nm']['value']/1000)**2)
                self.assertEqual(item['bottom'], self.table['rows'][i-1]['layer'])
                self.assertEqual(item['top'], self.table['rows'][i+1]['layer'])
                self.assertEqual(item['merge_distance'], 0)
        self.assertEqual(self.tech['layers']['contact']['bottom'], 'poly')
        v9 = self.tech['layers']['via9']
        self.assertEqual(v9['resistance'] / (v9['cut_size_nm']/1000)**2, 0.5)

    def test_all_66_exact_geometries(self):
        counts = {}
        for coupon in self.coupons:
            if coupon['status'] != 'EVALUABLE':
                with self.assertRaisesRegex(ValueError, 'STI MISSING'):
                    coupon_geometry(coupon, self.tech)
                continue
            with self.subTest(coupon=coupon['id']):
                geo = coupon_geometry(coupon, self.tech)
                validate_geometry(geo, self.tech)
                counts[coupon['kind']] = counts.get(coupon['kind'], 0) + 1
                spec = coupon['geometry']
                if coupon['kind'] == 'wire_resistance':
                    length, width = spec['length_nm'], spec['width_nm']
                    self.assertEqual(geo['layers'][spec['layer']][0], [0, 0, length, width])
                    self.assertEqual(geo['ports'], [(spec['layer'], [-width, 0, 0, width]),
                                     (spec['layer'], [length, 0, length+width, width])])
                elif coupon['kind'] == 'plate_capacitance':
                    for rects in geo['layers'].values():
                        self.assertEqual(rects, [[0, 0, spec['length_nm'], spec['width_nm']]])
                        x0,y0,x1,y1 = rects[0]
                        self.assertEqual((x1-x0)*(y1-y0), spec['length_nm']*spec['width_nm'])
                else:
                    cuts = geo['layers'][spec['layer']]
                    self.assertEqual(len(cuts), 20)
                    self.assertEqual(len(geo['straps']), 19)
                    via = self.tech['layers'][spec['layer']]
                    for i, cut in enumerate(cuts):
                        self.assertEqual(cut[2]-cut[0], spec['cut_size_nm'])
                        self.assertEqual(cut[3]-cut[1], spec['cut_size_nm'])
                        if i < 19:
                            strap = geo['straps'][i]
                            self.assertEqual(strap['ports'], [cut, cuts[i+1]])
                            self.assertEqual(strap['layer'], via['top'] if i % 2 == 0 else via['bottom'])
                            # Same-layer nonadjacent links cannot short around a cut.
                            self.assertLess(strap['rect'][2], cuts[min(i+2, 19)][0] if i < 18 else math.inf)
        self.assertEqual(counts, {'wire_resistance': 11, 'via_chain_resistance': 10, 'plate_capacitance': 45})

    def test_range_corners_grid_and_seeded_points(self):
        rng = random.Random(60)
        for name, item in self.tech['layers'].items():
            minimum = item['min_width_nm']
            values = [minimum, minimum+2.5, minimum*2, 100000]
            values += [minimum + 2.5*rng.randrange(10000) for _ in range(25)]
            for width in values:
                for length in (minimum, 100000):
                    validate_rect(name, [-5, 2.5, length-5, width+2.5], self.tech)
            for invalid in (0, -2.5, minimum-2.5):
                with self.assertRaises(ValueError):
                    validate_rect(name, [0, 0, 100000, invalid], self.tech)
            for shift in [0.5, 1, 2] + [2.5*rng.randrange(1000)+0.5 for _ in range(25)]:
                with self.assertRaises(ValueError):
                    validate_rect(name, [shift, 0, shift+100000, minimum], self.tech)
        for value in [True, float('nan'), float('inf'), '50', None]:
            with self.assertRaises(ValueError):
                validate_rect('metal1', [0, 0, 100000, value], self.tech)

    def test_fail_closed_before_native_or_write(self):
        coupon = next(c for c in self.coupons if c['id'] == 'wire_metal1')
        mutations = [('layer', 'active'), ('width_nm', 62.5), ('length_nm', 0), ('length_nm', 100001)]
        with patch('generators.pex.extract._pya', side_effect=AssertionError('native reached')):
            for key, value in mutations:
                bad = deepcopy(coupon)
                bad['geometry'][key] = value
                with self.assertRaises(ValueError):
                    coupon_geometry(bad, self.tech)
            for geo in [{'layers': {'bogus': [[0, 0, 100, 100]]}},
                        {'layers': {'metal1': [[0, 0, 100, 62.5]]}},
                        {'layers': {'metal1': [[0.5, 0, 100, 100]]}}]:
                with self.assertRaises(ValueError):
                    write_gds(geo, 'must-not-be-written.gds', self.tech)

    def test_invalid_chain_and_plate_contracts(self):
        chain = next(c for c in self.coupons if c['id'] == 'chain_via1')
        for key, values in [('cuts_in_series', [0, -1, 1.5, True]),
                            ('cut_size_nm', [0, -1, 66, float('nan')]),
                            ('layer', ['unknown', 'metal1'])]:
            for value in values:
                bad = deepcopy(chain)
                bad['geometry'][key] = value
                with self.assertRaises(ValueError):
                    coupon_geometry(bad, self.tech)
        plate = next(c for c in self.coupons if c['id'] == 'area_metal2_metal4')
        for lower, upper in [('metal4', 'metal2'), ('metal2', 'metal2'),
                             ('active', 'metal4'), ('via1', 'metal4')]:
            bad = deepcopy(plate)
            bad['geometry'].update(lower=lower, upper=upper)
            with self.assertRaises(ValueError):
                coupon_geometry(bad, self.tech)

    def test_geometry_ignores_reference(self):
        for coupon in self.coupons:
            if coupon['status'] == 'EVALUABLE':
                bad = deepcopy(coupon)
                bad['expected'] = -999
                self.assertEqual(coupon_geometry(bad, self.tech), coupon_geometry(coupon, self.tech))
