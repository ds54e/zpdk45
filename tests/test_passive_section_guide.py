# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the inverter guide's passive-section claim against ngspice logs."""
from decimal import Decimal
from pathlib import Path
import re
import unittest

from checks.guide.pages import INVERTER_VARIATION, NUMBER


GUIDE = Path(__file__).resolve().parents[1] / 'docs/guide' / INVERTER_VARIATION
RESISTOR_WARNING = 'Warning: redefinition of .subckt res_poly, ignored'
CROSSING = re.compile(rf'^trip_v[ \t]+=[ \t]+({NUMBER})[ \t]*$', re.M)

# Excerpts from the TT, 27 °C, seed 1 runs with the installed 1.1 kit.
SINGLE_LOGS = {
    'typ': 'trip_v              =  3.528284e-01\n',
    'high': 'trip_v              =  3.616691e-01\n',
}
DOUBLE_LOGS = {
    ('typ', 'high'): (
        'Warning: redefinition of .subckt res_poly, ignored\n'
        'Warning: redefinition of .subckt cap_mom, ignored\n'
        'trip_v              =  3.528284e-01\n'
    ),
    ('high', 'typ'): (
        'Warning: redefinition of .subckt res_poly, ignored\n'
        'Warning: redefinition of .subckt cap_mom, ignored\n'
        'trip_v              =  3.616691e-01\n'
    ),
}


class PassiveSectionGuideTests(unittest.TestCase):
    def read_crossing(self, log):
        values = CROSSING.findall(log)
        self.assertEqual(len(values), 1, 'expected exactly one measured crossing')
        return Decimal(values[0])

    def assert_first_section_retained(self, log, first, second):
        self.assertIn(RESISTOR_WARNING, log.splitlines(), 'missing resistor redefinition warning')
        first_crossing = self.read_crossing(SINGLE_LOGS[first])
        second_crossing = self.read_crossing(SINGLE_LOGS[second])
        self.assertNotEqual(first_crossing, second_crossing, 'single-section crossings must differ')
        crossing = self.read_crossing(log)
        self.assertEqual(crossing, first_crossing, 'crossing did not match the first section')
        self.assertNotEqual(crossing, second_crossing)

    def test_guide_describes_the_measured_result_in_both_orders(self):
        guide = ' '.join(GUIDE.read_text(encoding='utf-8').split())
        self.assertIn('In this inverter, if you select both `typ` and `high`', guide)
        self.assertIn("uses the first section's resistor definition", guide)
        self.assertIn("crossing matches that section's single-section run", guide)
        self.assertIn(f'`build/inverter-variation/<run>.log` for `{RESISTOR_WARNING}`', guide)
        for (first, second), log in DOUBLE_LOGS.items():
            with self.subTest(first=first, second=second):
                self.assert_first_section_retained(log, first, second)

    def test_other_warning_does_not_replace_the_resistor_warning(self):
        for (first, second), log in DOUBLE_LOGS.items():
            with self.subTest(first=first, second=second):
                changed = log.replace(RESISTOR_WARNING + '\n', '')
                with self.assertRaisesRegex(AssertionError, 'missing resistor redefinition warning'):
                    self.assert_first_section_retained(changed, first, second)

    def test_second_sections_crossing_is_rejected(self):
        for (first, second), log in DOUBLE_LOGS.items():
            with self.subTest(first=first, second=second):
                changed = log.replace(SINGLE_LOGS[first], SINGLE_LOGS[second])
                with self.assertRaisesRegex(AssertionError, 'crossing did not match the first section'):
                    self.assert_first_section_retained(changed, first, second)

    def test_warning_alone_does_not_supply_a_crossing(self):
        for (first, second), log in DOUBLE_LOGS.items():
            with self.subTest(first=first, second=second):
                changed = log.replace(SINGLE_LOGS[first], '')
                with self.assertRaisesRegex(AssertionError, 'expected exactly one measured crossing'):
                    self.assert_first_section_retained(changed, first, second)
