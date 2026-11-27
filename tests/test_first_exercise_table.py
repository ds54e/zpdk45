# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the headings and row of the first exercise's measurement table."""
from pathlib import Path
import re
from unittest import TestCase

from checks.guide.pages import ID_ROW, id_claim


PAGE = Path(__file__).resolve().parents[1] / 'docs/guide/first-exercise.md'
CURRENT = 'Drain current (µA)'
ALLOWANCE = 'Absolute allowance (µA)'
ROW = '| 0.60 | 23 | 0.5 |'
UNRELATED_TABLE = (
    '| Length | Width | Height |\n'
    '| --- | --- | --- |\n'
    '| 1 | 2 | 3 |\n\n'
)


class FirstExerciseTable(TestCase):
    def setUp(self):
        self.page = PAGE.read_text(encoding='utf-8')

    def test_published_measurement(self):
        self.assertEqual(id_claim(self.page), (0.6, 23.0, 0.5))

    def test_wrong_units_are_rejected_for_each_column(self):
        for heading, changed in ((CURRENT, 'Drain current (mA)'),
                                 (ALLOWANCE, 'Absolute allowance (V)')):
            with self.subTest(heading=heading):
                page = self.page.replace(heading, changed)
                with self.assertRaisesRegex(AssertionError, re.escape(heading)):
                    id_claim(page)

    def test_measurement_table_is_found_after_an_unrelated_table(self):
        page = UNRELATED_TABLE + self.page
        self.assertEqual(id_claim(page), (0.6, 23.0, 0.5))
        for index, heading, changed in ((2, CURRENT, 'Drain current (mA)'),
                                        (3, ALLOWANCE, 'Absolute allowance (V)')):
            with self.subTest(heading=heading):
                mismatch = f'in column {index}, expected {heading!r}, found {changed!r}'
                with self.assertRaisesRegex(AssertionError, re.escape(mismatch)):
                    id_claim(page.replace(heading, changed))

    def test_unrelated_table_alone_has_no_measurement(self):
        with self.assertRaisesRegex(AssertionError, 'missing measurement row'):
            id_claim(UNRELATED_TABLE)

    def test_swapped_current_headings_are_rejected(self):
        page = self.page.replace(f'{CURRENT} | {ALLOWANCE}', f'{ALLOWANCE} | {CURRENT}')
        with self.assertRaisesRegex(AssertionError, 'column mismatch'):
            id_claim(page)

    def test_detached_measurement_is_rejected(self):
        page = self.page.replace(ROW, f'\nAn intervening paragraph.\n\n{ROW}')
        with self.assertRaisesRegex(AssertionError, 'missing measurement row'):
            id_claim(page)

    def test_extra_measurement_row_is_rejected(self):
        page = self.page.replace(ROW, f'{ROW}\n| 0.61 | 24 | 0.5 |')
        with self.assertRaisesRegex(AssertionError, 'expected one measurement row'):
            id_claim(page)

    def test_wrong_current_control_can_find_the_table_values(self):
        page = '| 1 | 2 | 3 |\n\n' + self.page.replace(ROW, '| +.60 | 2.3e1 | 5.E-1 |')
        self.assertEqual(id_claim(page), (0.6, 23.0, 0.5))
        self.assertEqual(ID_ROW.search(page).groupdict(),
                         {'gate': '+.60', 'current': '2.3e1', 'allowance': '5.E-1'})
