# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Adjacent Liberty value tokens without a separator are rejected."""
import pathlib
import types
import unittest

from generators.digital.liberty import writer
from generators.digital.liberty.parse import LEX, numbers, parse

ROOT = pathlib.Path(__file__).resolve().parents[1]


def lib(body):
    return parse('library(l) {\n' + body + '\n}')


class LibertySeparatorTests(unittest.TestCase):
    def test_valid_simple_attributes(self):
        g = lib('capacitance : 0.005; x : -0.5; time_unit : "1ps"; '
                'delay_model : table_lookup; y : +1.2e-3; z : .5;')
        self.assertEqual(g.attrs['capacitance'], '0.005')
        self.assertEqual(g.attrs['x'], '-0.5')
        self.assertEqual(g.attrs['time_unit'], '1ps')
        self.assertEqual(g.attrs['delay_model'], 'table_lookup')
        self.assertEqual(g.attrs['y'], '+1.2e-3')

    def test_valid_complex_attributes(self):
        g = lib('values(1, 2, 3); w("1.0, 2.0", "3.0, 4.0"); '
                'capacitive_load_unit(1, pf); c(1 /* c */, 2);')
        self.assertEqual(numbers(g.attrs['values']), [1.0, 2.0, 3.0])
        self.assertEqual(numbers(g.attrs['w']), [1.0, 2.0, 3.0, 4.0])
        self.assertEqual(g.attrs['capacitive_load_unit'], ('1', 'pf'))
        self.assertEqual(numbers(g.attrs['c']), [1.0, 2.0])

    def test_line_continuation_in_quoted_string(self):
        g = lib('values("1.0, \\\n2.0");')
        self.assertEqual(numbers(g.attrs['values']), [1.0, 2.0])

    def test_valid_expressions(self):
        for expr in ('!A', 'A & B', '(A + B) * C', "A'", 'A + 1', 'A | B',
                     'A ^ B', 'A+B', '!(A * B)', 'A * -B'):
            with self.subTest(expr=expr):
                g = lib('function : ' + expr + ';')
                self.assertEqual(g.attrs['function'], ''.join(expr.split()))

    def test_unspaced_and_signed_forms(self):
        for expr in ('A+1', 'B-1', '(A)+1', 'A+1.5e-3', 'A - 1', '1 - 2', 'A + -1', '(-1)'):
            with self.subTest(expr=expr):
                g = lib('expr : ' + expr + ';')
                self.assertEqual(g.attrs['expr'], ''.join(expr.split()))
        g = lib('values(-1, -2); w(+1.5, -2.5e-3); capacitance : -0.5;')
        self.assertEqual(numbers(g.attrs['values']), [-1.0, -2.0])
        self.assertEqual(numbers(g.attrs['w']), [1.5, -2.5e-3])
        self.assertEqual(g.attrs['capacitance'], '-0.5')
        for bad in ('1-2', '1 - 2'):
            with self.assertRaises(ValueError):
                numbers(bad)

    def test_exported_lex_keeps_signed_scalars_single_token(self):
        for scalar in ('+10.0', '-0.5', '+1314.2262', '-1e-3'):
            with self.subTest(scalar=scalar):
                self.assertEqual([m[0] for m in LEX.finditer(scalar)], [scalar])
        self.assertEqual(lib('area : +1314.2262;').attrs['area'], '+1314.2262')

    def test_whitespace_in_quoted_table_data_rejected(self):
        g = lib('values("1 2", "3");')
        with self.assertRaises(ValueError):
            numbers(g.attrs['values'])

    def test_negative_controls(self):
        cases = (
            'values(1 2, 3);',
            'values(1.0 2.0, 3.0);',
            'values(1e-3 2e-3, 3e-3);',
            'values(1 /* comment */ 2, 3);',
            'capacitance : 1 2;',
            'capacitance : 1.0 -2.0;',
            'capacitance : 1 +2;',
            'values("1, 2" "3, 4");',
            'cell(INV_X1 EXTRA) {}',
            'delay_model : table_lookup extra;',
            'values(1 \\\n 2, 3);',
            'values(1 -2);',
            'values(1 -2, 3);',
            'values(1 +2, 3);',
            'values(1 /* c */ -2, 3);',
            'capacitance : 1 -2;',
            'values("a" 1);',
            'values(a "b");',
            'x : "a" b;',
        )
        for body in cases:
            with self.subTest(body=body):
                with self.assertRaisesRegex(ValueError, 'Missing Liberty separator'):
                    lib(body)

    def test_shipped_libs_parse(self):
        files = sorted((ROOT / 'liberty').rglob('*.lib'))
        self.assertTrue(files)
        for path in files:
            with self.subTest(path=path.name):
                parse(path.read_text())

    def test_split_decimal_rejected(self):
        cases = (
            'index_1(1 . 2, 3);',
            'index_1(1 /* c */ . 2, 3);',
            'index_1(1 . /* c */ 2, 3);',
            'index_1(1 /* a */ . /* b */ 2, 3);',
            'index_1(1 \\\n . \\\n 2, 3);',
            'index_1(. 2, 3);',
            'index_1(/* c */ . 2, 3);',
            'index_1(1 ., 3);',
            'index_1(1 . /* c */, 3);',
            'values(+ . 2, 3);',
            'values(- . 2, 3);',
            'values(1 . 2e-3, 3);',
            'values(..2, 3);',
            'capacitance : 1 . 2;',
            'capacitance : . 5;',
            'capacitance : 1 .;',
            'index_1(1 .2, 3);',
            'index_1(1. 2, 3);',
        )
        for body in cases:
            with self.subTest(body=body):
                with self.assertRaisesRegex(ValueError, 'Missing Liberty separator'):
                    lib(body)

    def test_split_decimal_blocked_before_table_axes(self):
        text = 'lu_table_template(t) { index_1(1 . 2, 3); index_2(1, 2); }'
        with self.assertRaisesRegex(ValueError, 'Missing Liberty separator'):
            lib(text)
        template = types.SimpleNamespace(attrs={'index_1': ('1 . 2', '3'), 'index_2': ('1', '2')})
        with self.assertRaises(ValueError):
            writer.table_axes(template)
        good = types.SimpleNamespace(attrs={'index_1': ('1.2', '3'), 'index_2': ('1', '2')})
        self.assertEqual(writer.table_axes(good), ((1200.0, 3000.0), (1000.0, 2000.0)))

    def test_contiguous_decimals_preserved(self):
        g = lib('values(1.2, .5, 1., 0.005, +1.2e-3, -0.5, 1.2e+3); x : A.B; y : 1.;')
        self.assertEqual(numbers(g.attrs['values']),
                         [1.2, 0.5, 1.0, 0.005, 1.2e-3, -0.5, 1200.0])
        self.assertEqual(g.attrs['x'], 'A.B')
        self.assertEqual(g.attrs['y'], '1.')
