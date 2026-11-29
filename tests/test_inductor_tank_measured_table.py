# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the tank example's printed ngspice readings against SI measurements."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from generators.klayout.release import kit_version


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class TankMeasuredTableTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.examples.tank import check

        cls.check = check
        cls.lines = check.read_measured_table(check.ROOT/check.TANK_README)

    def setUp(self):
        self.measurements = dict(
            measured=dict(peak_hz=2_879_541_234.0, peak_ohm=79.664491,
                          period_s=3.54871e-10, decay_s=1.94749e-10),
            expected=dict(peak_hz=2_880_071_234.0, peak_ohm=79.664511,
                          period_s=3.54721e-10, decay_s=1.94661e-10),
            low_loss_hz=2_935_309_200.0,
            ideal_hz=2_935_312_003.0,
        )

    def test_published_readings_and_peak_control(self):
        self.assertEqual(self.check.measured_table_disagreements(self.lines, self.measurements), {})
        self.assertEqual(
            self.check.check_measured_table(self.lines, self.measurements),
            'Impedance peak frequency (ngspice): printed 2.88007 GHz, expected 2.87954 GHz',
        )

    def test_each_last_printed_digit(self):
        for index, (key, quantity, original, replacement) in enumerate((
            ('peak_hz', 'Impedance peak frequency', '2.87954 GHz', '2.87955 GHz'),
            ('peak_ohm', 'Peak impedance magnitude', '79.66449 Ω', '79.66448 Ω'),
            ('period_s', 'Ring-down period', '354.87 ps', '354.88 ps'),
            ('decay_s', 'Amplitude decay time', '194.75 ps', '194.76 ps'),
            ('low_loss_hz', 'Low-loss peak frequency', '2.93531 GHz', '2.93532 GHz'),
        ), start=43):
            with self.subTest(quantity=quantity):
                changed = self.lines.copy()
                suffix = f'{original} |'
                self.assertTrue(changed[index].endswith(suffix), changed[index])
                changed[index] = changed[index].removesuffix(suffix) + f'{replacement} |'
                self.assertEqual(self.check.measured_table_disagreements(changed, self.measurements), {
                    key: f'{quantity} (ngspice): printed {replacement}, expected {original}',
                })
        self.assertEqual(self.check.measured_table_disagreements(self.lines, self.measurements), {})

    def test_low_loss_uses_its_own_measurement(self):
        changed = dict(self.measurements, low_loss_hz=2_935_320_000.0)
        self.assertEqual(self.check.measured_table_disagreements(self.lines, changed), {
            'low_loss_hz': 'Low-loss peak frequency (ngspice): printed 2.93531 GHz, expected 2.93532 GHz',
        })
        self.assertEqual(self.check.measured_table_disagreements(self.lines, self.measurements), {})

    def test_equation_cell_is_independent(self):
        changed = self.lines.copy()
        changed[43] = changed[43].replace('2.88007 GHz', '2.88008 GHz')
        self.assertNotEqual(changed[43], self.lines[43])
        self.assertEqual(self.check.measured_table_disagreements(changed, self.measurements), {})

    def test_unicode_line_separator_cannot_join_table_rows(self):
        changed = self.lines.copy()
        changed[43:45] = ['\u2028'.join(changed[43:45])]
        with TemporaryDirectory() as directory:
            page = Path(directory)/'README.md'
            page.write_text('\n'.join(changed), encoding='utf-8', newline='\n')
            lines = self.check.read_measured_table(page)
        with self.assertRaisesRegex(AssertionError, 'expected the end of the five-row table'):
            self.check.measured_table_disagreements(lines, self.measurements)

    def test_equation_cell_requires_single_space_padding(self):
        for equation in (' 2.88007 GHz', '2.88007 GHz '):
            with self.subTest(equation=equation):
                changed = self.lines.copy()
                changed[43] = changed[43].replace('2.88007 GHz', equation)
                with self.assertRaisesRegex(AssertionError, ':44: expected the Impedance peak frequency row'):
                    self.check.measured_table_disagreements(changed, self.measurements)

    def test_changed_prefix_cannot_be_replaced_by_a_later_table(self):
        changed = self.lines.copy()
        changed[1] = changed[1].replace('2026', '2027')
        changed.extend(['', *self.lines[:63]])
        with self.assertRaisesRegex(AssertionError, 'expected fixed lines 1–43'):
            self.check.measured_table_disagreements(changed, self.measurements)

    def test_fixed_table_and_boundary(self):
        for index, replacement, diagnostic in (
            (41, '| Quantity | ngspice | Circuit equation |', 'expected fixed lines 1–43'),
            (42, '| --- | --- | --- |', 'expected fixed lines 1–43'),
            (43, '| Peak frequency | 2.88007 GHz | 2.87954 GHz |', 'expected the Impedance peak frequency row'),
            (48, self.lines[47], 'expected the end of the five-row table'),
            (62, '## Other limits', 'expected the end of the five-row table'),
        ):
            with self.subTest(line=index + 1):
                changed = self.lines.copy()
                changed[index] = replacement
                with self.assertRaisesRegex(AssertionError, diagnostic):
                    self.check.measured_table_disagreements(changed, self.measurements)
        self.assertEqual(self.check.measured_table_disagreements(self.lines, self.measurements), {})
