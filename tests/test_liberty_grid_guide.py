# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the documented timing grids against the record and preview option."""
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import unittest

from generators.digital.liberty.config import SHIPPED_GRID


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / 'generators/digital/liberty/README.md'
RECORD = ROOT / 'liberty/record.json'
TABLE_HEADER = '| Grid | Input slew | Output load |'
PREVIEW_LABEL = 'Older preview (`--grid shipped`)'


class LibertyGridGuideTests(unittest.TestCase):
    def setUp(self):
        page = GUIDE.read_text(encoding='utf-8')
        _, heading, section = page.partition('\n## Measurement conventions\n')
        self.assertTrue(heading, 'Expected the Measurement conventions section')
        self.lines = re.split(r'\n#{1,2} ', section, maxsplit=1)[0].splitlines()
        self.published = json.loads(RECORD.read_text(encoding='utf-8'), parse_float=Decimal)['grid']
        self.published_label = f'Published (`{self.published["name"]}`)'

    def grid_rows(self, lines):
        self.assertEqual(lines.count(TABLE_HEADER), 1,
                         'Expected one grid table in Measurement conventions')
        start = lines.index(TABLE_HEADER) + 1
        self.assertEqual(lines[start:start + 1], ['| --- | --- | --- |'],
                         'Expected a three-column grid table')
        rows = {}
        for index, line in enumerate(lines[start + 1:], start + 1):
            if not line.startswith('|'):
                break
            cells = [cell.strip() for cell in line.strip('|').split('|')]
            self.assertEqual(len(cells), 3, f'Expected three columns in grid row {line!r}')
            label, slew, load = cells
            self.assertNotIn(label, rows, f'Duplicate grid row {label}')
            rows[label] = index, slew, load
        self.assertCountEqual(rows.keys(), (self.published_label, PREVIEW_LABEL),
                              'Expected the published and older preview grid labels')
        return rows

    def assert_axis(self, label, axis, cell, unit, expected):
        numbers, _, actual_unit = cell.rpartition(' ')
        self.assertEqual(actual_unit, unit, f'{label} {axis} unit')
        try:
            values = tuple(Decimal(number.strip()) for number in numbers.split(','))
        except InvalidOperation:
            self.fail(f'{label} {axis} axis has invalid values {numbers!r}')
        self.assertEqual(values, tuple(Decimal(str(value)) for value in expected),
                         f'{label} {axis} axis')

    def assert_grid_rows(self, lines):
        rows = self.grid_rows(lines)
        for label, slews, loads in (
            (self.published_label, self.published['slews_ps'], self.published['loads_ff']),
            (PREVIEW_LABEL, SHIPPED_GRID.slews_ps, SHIPPED_GRID.loads_ff),
        ):
            _, slew, load = rows[label]
            self.assert_axis(label, 'input slew', slew, 'ps', slews)
            self.assert_axis(label, 'output load', load, 'fF', loads)

    def test_measurement_conventions_match_grid_definitions(self):
        self.assert_grid_rows(self.lines)

    def test_preview_axes_cannot_replace_published_axes(self):
        rows = self.grid_rows(self.lines)
        index, _, _ = rows[self.published_label]
        _, slew, load = rows[PREVIEW_LABEL]
        changed = self.lines.copy()
        changed[index] = f'| {self.published_label} | {slew} | {load} |'
        diagnostic = re.escape(self.published_label) + ' input slew axis'
        with self.assertRaisesRegex(AssertionError, diagnostic):
            self.assert_grid_rows(changed)

    def test_published_load_unit_cannot_be_picofarads(self):
        index, _, _ = self.grid_rows(self.lines)[self.published_label]
        changed = self.lines.copy()
        changed[index], count = re.subn(r'\bfF(?=\s*\|$)', 'pF', changed[index])
        self.assertEqual(count, 1)
        diagnostic = re.escape(self.published_label) + ' output load unit'
        with self.assertRaisesRegex(AssertionError, diagnostic):
            self.assert_grid_rows(changed)
