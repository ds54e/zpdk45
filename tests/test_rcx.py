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


def active_commands(text):
    for line in text.splitlines():
        fields = line.split()
        if fields and not fields[0].startswith('#'):
            yield line, fields


def check_command_units(text):
    expected_units = {'-resistance': 'ohm', '-capacitance': 'pF', '-distance': 'um'}
    found_units = False
    for _, fields in active_commands(text):
        if fields[0] == 'set_cmd_units':
            if found_units:
                raise ValueError('Duplicate RC units declaration')
            options = dict(zip(fields[1::2], fields[2::2]))
            if len(fields) != 1 + 2 * len(expected_units) or options != expected_units:
                raise ValueError('RC units must be resistance in ohm, capacitance in pF and distance in um')
            found_units = True
        elif fields[0] == 'set_layer_rc' and not found_units:
            raise ValueError('RC units must be declared before the first set_layer_rc command')
    if not found_units:
        raise ValueError('Missing RC units declaration')


def commands(text):
    values = {}
    for line, fields in active_commands(text):
        if fields[0] == 'set_cmd_units':
            continue
        if fields[0] != 'set_layer_rc' or len(fields) % 2 == 0:
            raise ValueError(f'Malformed RC command: {line}')

        names = fields[1::2]
        options = dict(zip(names, fields[2::2]))
        selector = '-layer' if '-layer' in options else '-via'
        required = {selector, '-resistance'}
        if selector == '-layer':
            required.add('-capacitance')
        if len(options) != len(names) or options.keys() != required:
            raise ValueError(f'Invalid RC command options: {line}')

        target = options[selector]
        if (target, 'R') in values:
            raise ValueError(f'Duplicate RC assignment for {target}')
        values[target, 'R'] = float(options['-resistance'])
        if selector == '-layer':
            values[target, 'C'] = float(options['-capacitance'])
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
        check_command_units(text)
        values = commands(text)
        self.assertEqual(len(values), 30)
        self.assertEqual(compare(receipt(values), self.nominal), [])
        for key, value in self.nominal.items():
            self.assertAlmostEqual(values[key], value, delta=abs(value)*1e-14)

        via_rows = '\n'.join(line for line in text.splitlines() if '-via' in line.split())
        cut_keys = {(row['via_layer'], 'R') for row in self.stack['rows']
                    if row['type'] == 'dielectric'}
        self.assertEqual(commands(via_rows).keys(), cut_keys)

    def test_command_units(self):
        text = generate()
        units = next(line for line, fields in active_commands(text) if fields[0] == 'set_cmd_units')
        command, *options = units.split()
        reordered = ' '.join([command, *options[2:], *options[:2]])
        check_command_units(text.replace(units, reordered, 1))

        values = commands(text)
        order_error = 'RC units must be declared before the first set_layer_rc command'
        mutations = {
            'commented': (text.replace(units, '  # ' + units, 1), order_error),
            'late': (text.replace(units + '\n', '', 1) + units + '\n', order_error),
            'overridden': (
                text.replace(units, units + '\nset_cmd_units -capacitance fF', 1),
                'Duplicate RC units declaration',
            ),
            'wrong capacitance': (
                text.replace(units, units.replace('pF', 'fF'), 1),
                'RC units must be resistance in ohm, capacitance in pF and distance in um',
            ),
        }
        for mutation, (script, error_pattern) in mutations.items():
            with self.subTest(mutation=mutation):
                self.assertEqual(commands(script), values)
                with self.assertRaisesRegex(ValueError, error_pattern):
                    check_command_units(script)

    def test_metal_quantity_options(self):
        text = generate()
        prefix = 'set_layer_rc -layer metal1 '
        row = next(line for line in text.splitlines() if line.startswith(prefix))
        r_option, resistance, c_option, capacitance = row.removeprefix(prefix).split()
        self.assertNotEqual(float(resistance), float(capacitance))

        swapped = f'{prefix}{c_option} {resistance} {r_option} {capacitance}'
        values = commands(text.replace(row, swapped, 1))
        self.assertEqual(compare(receipt(values), self.nominal), ['metal1.R', 'metal1.C'])

        reordered = f'{prefix}{c_option} {capacitance} {r_option} {resistance}'
        values = commands(text.replace(row, reordered, 1))
        self.assertEqual(values, commands(text))
        self.assertEqual(compare(receipt(values), self.nominal), [])

    def test_missing_and_duplicate_command_options(self):
        missing = 'set_layer_rc -layer metal1 -resistance 2'
        valid = f'{missing} -capacitance 0.25'
        duplicate = f'{valid} -resistance 2'
        for mutation, row in (('missing', missing), ('duplicate', duplicate)):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                commands(row)

    def test_duplicate_targets(self):
        text = generate()
        check_command_units(text)
        values = commands(text)
        metal = next(line for line in text.splitlines()
                     if line.startswith('set_layer_rc -layer metal1 '))
        via = next(line for line in text.splitlines()
                   if line.startswith('set_layer_rc -via via1 '))
        fields = metal.split()
        resistance = fields.index('-resistance') + 1
        fields[resistance] = str(2 * float(fields[resistance]))
        for target, row, repeated in (('metal1', metal, ' '.join(fields)), ('via1', via, via)):
            with self.subTest(target=target):
                commented = text.replace(row, f'\n  # {repeated}\n{row}', 1)
                check_command_units(commented)
                self.assertEqual(commands(commented), values)

                script = text.replace(row, f'{repeated}\n{row}', 1)
                check_command_units(script)
                with self.assertRaisesRegex(ValueError, rf'\b{target}\b'):
                    commands(script)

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
