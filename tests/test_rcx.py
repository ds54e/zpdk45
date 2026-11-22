# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Nominal RC generator source perturbations and read-back refusal controls."""
from copy import deepcopy
from functools import cache
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from generators.digital.rcx.generate import generate, ROOT
from generators.pex import coefficients
from generators.pex.coefficients import Coefficients
from generators.pex.rules import plate_capacitance
from checks.digital.platform.rc import compare, expected, RELATIVE_TOLERANCE


def receipt(values):
    return '\n'.join(f'RC_VALUE {layer} {kind} {value}' for (layer,kind),value in values.items())


def commands(text):
    values = {}
    for line in text.splitlines():
        if not line or line.startswith(('#', 'set_cmd_units ')):
            continue
        fields = line.split()
        assert fields[0] == 'set_layer_rc'
        values[fields[2], 'R'] = float(fields[4])
        if fields[1] == '-layer':
            values[fields[2], 'C'] = float(fields[6])
    return values


class RCGeneratorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nominal = expected()

    def setUp(self):
        self.stack = json.loads((ROOT/'tech/stack.json').read_text())
        self.rules = json.loads((ROOT/'tech/rules.json').read_text())

    def copy_tech(self, directory, stack=None, rules=None):
        Path(directory,'stack.json').write_text(json.dumps(stack or self.stack))
        Path(directory,'rules.json').write_text(json.dumps(rules or self.rules))

    def test_all_values_and_determinism(self):
        text = generate()
        self.assertEqual(text, generate())
        self.assertIn("set_cmd_units -resistance ohm -capacitance pF -distance um", text)
        values = commands(text)
        self.assertEqual(len(values), 30)
        self.assertEqual(compare(receipt(values), self.nominal), [])
        for key, value in self.nominal.items():
            self.assertAlmostEqual(values[key], value, delta=abs(value)*1e-14)

    def test_capacitance_matches_pex_and_detects_area_only(self):
        values = commands(generate())
        area_only = values.copy()
        pex = Coefficients()
        lower = 'poly'
        for layer, kind in values:
            if kind != 'C':
                continue
            item, _, _ = pex.environment(layer, lower)
            width = item['minimum_width']
            total = pex.isolated(layer, width, lower, 'open')['total'] * 1e6
            self.assertAlmostEqual(values[layer, kind], total, delta=total*1e-12)
            area_only[layer, kind] = plate_capacitance(self.stack, lower, layer, 1000, width)*1e12
            lower = layer
        self.assertEqual(compare(receipt(area_only), self.nominal),
                         [f'metal{n}.C' for n in range(1,11)])
        values['metal3', 'C'] = area_only['metal3', 'C']
        self.assertEqual(compare(receipt(values), self.nominal), ['metal3.C'])

    def test_source_variations(self):
        # Each reference reloads its own stack and rules. Reuse a numerical
        # solution only when the complete section geometry is the same.
        self.enterContext(patch.object(coefficients, '_solve_request',
                                       cache(coefficients._solve_request)))
        rng = random.Random(85)
        for layer in ('metal'+str(n) for n in range(1,11)):
            for scale in (0.5, 2, rng.uniform(0.5,2)):
                stack, rules = deepcopy(self.stack), deepcopy(self.rules)
                rows = stack['rows']
                index = next(i for i, row in enumerate(rows) if row.get('layer') == layer)
                rows[index]['sheet_res_ohm_sq']['value'] *= scale
                thickness_delta = 20 if scale > 1 else -20
                rows[index]['thickness_nm']['value'] += thickness_delta
                rows[index]['top_nm']['value'] += thickness_delta
                for row in rows[index + 1:]:
                    row['bottom_nm']['value'] += thickness_delta
                    row['top_nm']['value'] += thickness_delta
                width_delta = rng.choice((-5,0,5))
                next(r for r in rules['rules'] if r['id'] == layer.upper()+'.1')['value'] += width_delta
                with self.subTest(layer=layer,scale=scale), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    tech = root/'tech'
                    tech.mkdir()
                    self.copy_tech(tech, stack, rules)
                    varied = commands(generate(tech))
                    self.assertEqual(compare(receipt(varied), expected(root)), [])
                    self.assertNotAlmostEqual(varied[layer, 'C'], self.nominal[layer, 'C'],
                                              delta=self.nominal[layer, 'C']*RELATIVE_TOLERANCE)

    def test_invalid_inputs_fail_closed(self):
        for layer in ('metal'+str(n) for n in range(1,11)):
            for invalid in (0, -1, None, 'MISSING', True, float('nan'), float('inf')):
                with self.subTest(layer=layer,invalid=invalid), tempfile.TemporaryDirectory() as directory:
                    stack = deepcopy(self.stack)
                    next(r for r in stack['rows'] if r.get('layer') == layer)['sheet_res_ohm_sq']['value'] = invalid
                    self.copy_tech(directory,stack)
                    with self.assertRaises(ValueError):
                        generate(directory)
                    rules = deepcopy(self.rules)
                    next(r for r in rules['rules'] if r['id'] == layer.upper()+'.1')['value'] = invalid
                    self.copy_tech(directory,rules=rules)
                    with self.assertRaises(ValueError):
                        generate(directory)

    def test_fixed_tolerance_each_value(self):
        self.assertEqual(RELATIVE_TOLERANCE, 1e-6)
        for key in self.nominal:
            for scale, fails in ((1.000000999, False),(1.000001001, True)):
                values = self.nominal.copy()
                values[key] *= scale
                self.assertEqual(compare(receipt(values), self.nominal), ['.'.join(key)] if fails else [])

    def test_bad_receipts(self):
        text = receipt(self.nominal)
        for bad in (text+'\n'+text.splitlines()[0], '\n'.join(text.splitlines()[:-1]),
                    text.replace('metal1 R','metal11 R'),text.replace(text.split()[3],'nan',1),
                    text.replace(text.split()[3],'0',1)):
            with self.assertRaises(ValueError):
                compare(bad, self.nominal)
