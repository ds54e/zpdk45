# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the IO_ANA clamp reader with pinned ngspice output."""
import unittest

from checks.io.check import ClampVectorError, read_clamp_table


CLAMP_LOG = (
    '--------------------------------------------------------------------------------\n'
    'Index   i-sweep         v(ana)          \n'
    '--------------------------------------------------------------------------------\n'
    '0\t-1.00000e-06\t-5.77634e-01\t\n'
    '1\t0.000000e+00\t5.000000e-01\t\n'
    '2\t1.000000e-06\t1.577633e+00\t\n'
    '\n\n'
)

VDD_TABLE = (
    '--------------------------------------------------------------------------------\n'
    'Index   i-sweep         v(vdd)          \n'
    '--------------------------------------------------------------------------------\n'
    '0\t-1.00000e-06\t1.000000e+00\t\n'
    '1\t0.000000e+00\t1.000000e+00\t\n'
    '2\t1.000000e-06\t1.000000e+00\t\n'
    '\n\n'
)


class IOClampTable(unittest.TestCase):
    def test_pinned_table(self):
        self.assertEqual(read_clamp_table(CLAMP_LOG), {
            'current_a': [-1e-6, 0.0, 1e-6],
            'pad_voltage_v': [-0.577634, 0.5, 1.577633],
        })

    def test_wrong_voltage_vector(self):
        log = CLAMP_LOG.replace('v(ana)', 'v(other)', 1)
        with self.assertRaisesRegex(ClampVectorError, r'Wrong clamp table vectors: .*v\(other\)'):
            read_clamp_table(log)

    def test_second_table_after_ana(self):
        with self.assertRaisesRegex(AssertionError, r'Second clamp table header: .*v\(vdd\)'):
            read_clamp_table(CLAMP_LOG + VDD_TABLE)

    def test_second_table_before_ana(self):
        with self.assertRaisesRegex(AssertionError, r'Second clamp table header: .*v\(ana\).*first header: .*v\(vdd\)'):
            read_clamp_table(VDD_TABLE + CLAMP_LOG)

    def test_repeated_header_after_form_feed(self):
        log = CLAMP_LOG + '\fIndex   i-sweep         v(ana)          \n'
        with self.assertRaisesRegex(AssertionError, r'Second clamp table header: .*v\(ana\)'):
            read_clamp_table(log)

    def test_duplicate_table_names_second_header(self):
        with self.assertRaisesRegex(AssertionError, r'Second clamp table header: .*Index.*v\(ana\)'):
            read_clamp_table(CLAMP_LOG + CLAMP_LOG)

    def test_underscores_in_numeric_fields(self):
        for original, changed, index in (
            ('-1.00000e-06', '-1.000_00e-06', 0),
            ('5.000000e-01', '5.000_000e-01', 1),
        ):
            with self.subTest(token=changed):
                log = CLAMP_LOG.replace(original, changed, 1)
                with self.assertRaisesRegex(
                        AssertionError, rf'Invalid numeric value in clamp table row {index}: underscores'):
                    read_clamp_table(log)

    def test_trailing_text_is_named(self):
        for log, diagnostic in (
            (CLAMP_LOG.replace('1.577633e+00', '1.577633e+00extra', 1),
             'Invalid numeric value in clamp table row 2'),
            (CLAMP_LOG.replace('1.577633e+00', '1.577633e+00 extra', 1),
             'Clamp table row 2 must have three columns'),
            (CLAMP_LOG.replace('\n\n', '\nextra\n\n', 1),
             'Extra clamp table row after index 2'),
        ):
            with self.subTest(diagnostic=diagnostic):
                with self.assertRaisesRegex(AssertionError, rf'{diagnostic}: .*extra'):
                    read_clamp_table(log)

    def test_duplicate_row_index(self):
        log = CLAMP_LOG.replace('\n1\t', '\n0\t', 1)
        with self.assertRaisesRegex(AssertionError, "row index: expected 1, got '0'"):
            read_clamp_table(log)

    def test_rows_outside_table_do_not_fill_missing_row(self):
        last_row = '2\t1.000000e-06\t1.577633e+00\t\n'
        incomplete = CLAMP_LOG.replace(last_row, '', 1)
        for position, log in (('before', last_row + '\n' + incomplete),
                              ('after', incomplete + last_row)):
            with self.subTest(position=position):
                with self.assertRaisesRegex(AssertionError, 'Missing clamp table row: expected index 2'):
                    read_clamp_table(log)

    def test_extra_table_row(self):
        log = CLAMP_LOG.replace('\n\n', '\n3\t1.000000e-06\t1.577633e+00\t\n\n', 1)
        with self.assertRaisesRegex(AssertionError, 'Extra clamp table row after index 2'):
            read_clamp_table(log)
