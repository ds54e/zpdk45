# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the converter's published supply budget fraction."""
from unittest import TestCase
from unittest.mock import patch

from checks.mixed import converter
from examples.mixed.converter.supply_budget import plate_budget_lines


class ConverterBudgetLabel(TestCase):
    def test_fraction_uses_ramp_slope_and_clock_period(self):
        self.assertIn('below 20% of a code (6.25 mV).', ' '.join(plate_budget_lines()))
        for setting, value, percent in (('SLOPE_V_NS', .025, 10), ('PERIOD_PS', 1250, 40)):
            with self.subTest(setting=setting), patch.object(converter, setting, value):
                self.assertIn(f'below {percent}% of a code (6.25 mV).', ' '.join(plate_budget_lines()))
