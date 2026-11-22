# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent Decimal parse-back oracle for the emitted LEF subset .

The oracle reads raw tech JSON and does not use generator helpers.
"""
import copy
from decimal import Decimal
import importlib.util
import json
from pathlib import Path
import random
import re
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


from checks.techlef.oracle import raw_tech, parse_lef, check_landing_directions, check_lef, generator


class TechLEFTest(unittest.TestCase):
    def setUp(self):
        self.gen = generator()
        self.data = raw_tech()

    def generate_copy(self, data):
        with tempfile.TemporaryDirectory() as folder:
            for name, doc in data.items():
                # Original JSON floats are exactly represented by their Decimal strings.
                text = json.dumps(doc, default=lambda d: float(d))
                Path(folder, name + '.json').write_text(text)
            return self.gen.generate(folder)

    def test_all_numbers_order_geometry_and_determinism(self):
        first = self.gen.generate()
        self.assertEqual(first, self.gen.generate())
        result = check_lef(first)
        self.assertEqual(result['fixed_vias'], 12)
        self.assertEqual(result['width_forced_landings'],
                         ['via1/metal2', 'via3/metal4', 'via6/metal7', 'via8/metal9'])

    def test_counts_follow_parsed_layers_and_stack(self):
        text = self.gen.generate()
        got = parse_lef(text)
        result = check_lef(text,self.data)
        expected_layers = self.data['stack']['rows']
        self.assertEqual(result['layers'],len(got['layers']))
        self.assertEqual(result['layers'],len(expected_layers))
        self.assertEqual(result['routing_layers'],sum(layer['TYPE'] == 'ROUTING'
                                                     for layer in got['layers'].values()))
        self.assertEqual(result['routing_layers'],sum(row['type'] == 'conductor' and row['layer'] != 'poly'
                                                     for row in expected_layers))
        broken = text.replace('TYPE ROUTING ;','TYPE MASTERSLICE ;',1)
        with self.assertRaisesRegex(AssertionError,'routing layers'):
            check_lef(broken,self.data)
        broken = re.sub(r'LAYER poly\n.*?END poly\n','',text,count=1,flags=re.S)
        self.assertNotEqual(broken,text)
        with self.assertRaisesRegex(AssertionError,'stack order'):
            check_lef(broken,self.data)

    def test_metal3_width_control_75(self):
        data = copy.deepcopy(self.data)
        next(r for r in data['rules']['rules'] if r['id'] == 'METAL3.1')['value'] = 75
        changed = self.generate_copy(data)
        self.assertNotEqual(changed, self.gen.generate())
        with self.assertRaisesRegex(AssertionError, r'METAL3\.1'):
            check_lef(changed, self.data)
        check_lef(changed, data)

    def test_every_landing_follows_own_direction_including_h_v_aliases(self):
        from unittest.mock import patch
        for direction in ('HORIZONTAL', 'VERTICAL'):
            with self.subTest(metal1_direction=direction), patch.object(
                    self.gen, 'METAL1_DIRECTION', direction):
                check_landing_directions(self.gen.generate())

    def test_swapped_via2_landings_are_refused_for_both_variants(self):
        text = self.gen.generate()
        for suffix in ('H', 'V'):
            name = 'VIA2_' + suffix
            start, end = text.index('VIA ' + name + '\n'), text.index('END ' + name)
            block = text[start:end]
            # Exchange x/y on both metal rectangles, leaving the square cut intact.
            def swapped(match):
                x1, y1, x2, y2 = match.group(1).split()
                return 'RECT ' + ' '.join((y1, x1, y2, x2)) + ' ;'
            corrupt = re.sub(r'RECT ([^;]+) ;', swapped, block)
            changed = text[:start] + corrupt + text[end:]
            self.assertNotEqual(changed, text)
            with self.subTest(via=name), self.assertRaisesRegex(AssertionError, 'DIRECTION'):
                check_landing_directions(changed)
            with self.assertRaises(AssertionError):
                check_lef(changed)

    def test_missing_antenna_and_all_required_rule_values(self):
        required = [r['id'] for r in self.data['rules']['rules']
                    if r['id'] == 'GRID.1' or r['kind'] in ('wide_space', 'antenna_ratio')
                    or re.fullmatch(r'(METAL\d+\.[1234]|VIA\d+\.[12]|CONTACT\.[12])', r['id'])]
        required.remove('METAL1.3')  # contact landing is outside fixed-via scope
        for key in required:
            for invalid in (None, 'MISSING'):
                with self.subTest(rule=key, value=invalid):
                    data = copy.deepcopy(self.data)
                    next(r for r in data['rules']['rules'] if r['id'] == key)['value'] = invalid
                    with self.assertRaisesRegex(ValueError, re.escape(key)):
                        self.generate_copy(data)
        for key in ('METAL5_ANTENNA', 'METAL3.1'):
            data = copy.deepcopy(self.data)
            data['rules']['rules'] = [r for r in data['rules']['rules'] if r['id'] != key]
            with self.assertRaisesRegex(ValueError, re.escape(key)):
                self.generate_copy(data)

    def test_stack_quantities_fail_closed(self):
        for row in self.data['stack']['rows'][1:]:
            fields = (['via_size_nm', 'via_res_ohm'] if row['type'] == 'dielectric' else
                      ['sheet_res_ohm_sq', 'thickness_nm', 'bottom_nm'])
            for field in fields:
                with self.subTest(row=row['name'], field=field):
                    data = copy.deepcopy(self.data)
                    target = next(r for r in data['stack']['rows'] if r['name'] == row['name'])
                    target[field]['value'] = None
                    with self.assertRaisesRegex(ValueError, re.escape(row['name'])):
                        self.generate_copy(data)

    def test_unrepresentable_landing_fails_without_rounding(self):
        data = copy.deepcopy(self.data)
        next(r for r in data['rules']['rules'] if r['id'] == 'METAL3.1')['value'] = Decimal('72.5')
        with self.assertRaisesRegex(ValueError, 'centred rectangle off GRID.1'):
            self.generate_copy(data)

    def test_checker_deliberate_corruptions(self):
        text = self.gen.generate()
        controls = [text.replace('END metal5\n', '', 1),
                    text.replace('RESISTANCE RPERSQ 0.38', 'RESISTANCE RPERSQ 0.39', 1),
                    text.replace('RECT -0.0675 -0.0325 0.0675 0.0325',
                                 'RECT -0.065 -0.0325 0.065 0.0325', 1),
                    text.replace('RECT -0.035 -0.070 0.035 0.070',
                                 'RECT -0.0325 -0.070 0.0325 0.070', 1)]
        # Explicitly mutate a width-forced landing, independent of decimal formatting.
        via_start = text.index('VIA VIA3_H\n')
        prefix, tail = text[:via_start], text[via_start:]
        tail = re.sub(r'RECT -0\.07\d* -0\.07\d* 0\.07\d* 0\.07\d*',
                      'RECT -0.0675 -0.07 0.0675 0.07', tail, count=1)
        controls[-1] = prefix + tail
        for changed in controls:
            self.assertNotEqual(changed, text)
            with self.assertRaises(AssertionError):
                check_lef(changed)
