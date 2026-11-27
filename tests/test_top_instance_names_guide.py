# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the top placement guide's instance name examples without EDA tools."""
from pathlib import Path
import unittest

from checks.guide.pages import one
from generators.io.frame import Frame
from generators.top.description import ring


TOP_README = Path(__file__).resolve().parents[1] / 'generators/top/README.md'


class TopInstanceNamesGuideTests(unittest.TestCase):
    def setUp(self):
        readme = TOP_README.read_text(encoding='utf-8')
        placement = readme.partition('\n## Describe the placement\n')[2]
        section = placement.partition('\n## ')[0]
        self.table = one(
            r'^\| Conflicting user name \| Generated instance \| Working replacement \|\n'
            r'\| --- \| --- \| --- \|\n((?:\|[^\n]+\|\n)+)', section)
        self.pitch = Frame().pitch

    def placements(self, instance):
        pad = dict(instance=instance, cell='IO_VDD', side='north', slot=0)
        side = 3 * self.pitch
        return ring((side, side), [pad], self.pitch)

    def check_table(self, table):
        kinds = []
        for row in table.splitlines():
            conflict, generated, replacement = (
                field.strip().strip('`') for field in row[1:-1].split('|'))
            generated_names = {p.instance for p in self.placements(conflict)
                               if p.cell != 'IO_VDD'}
            self.assertIn(generated, generated_names,
                          f'Generated instance {generated} is absent for {conflict}')
            self.assertEqual(conflict.lower(), generated.lower(),
                             f'Generated instance {generated} does not match {conflict}')
            kinds.append(generated.partition('_')[0])
            names = [p.instance.lower() for p in self.placements(replacement)]
            self.assertEqual(len(names), len(set(names)),
                             f'Working replacement {replacement} for {conflict} leaves a duplicate')
        self.assertCountEqual(kinds, ['corner', 'fill'],
                              'Expected exactly one corner and one filler example')

    def test_placement_examples(self):
        self.check_table(self.table)

    def test_reject_wrong_generated_filler(self):
        table = self.table.replace('| `fill_west_0` |', '| `fill_west_1` |')
        with self.assertRaisesRegex(AssertionError, 'Generated instance fill_west_1 .* FILL_west_0'):
            self.check_table(table)

    def test_reject_conflicting_replacement(self):
        table = self.table.replace('`north_supply` |', '`Corner_North` |', 1)
        with self.assertRaisesRegex(AssertionError, 'Working replacement Corner_North .* duplicate'):
            self.check_table(table)

    def test_reject_two_filler_examples(self):
        filler, = (row for row in self.table.splitlines(keepends=True)
                   if row.split('|')[2].strip().startswith('`fill_'))
        with self.assertRaisesRegex(AssertionError, 'Expected exactly one corner and one filler example'):
            self.check_table(filler * 2)

    def test_reject_wrong_generated_corner_case(self):
        table = self.table.replace('| `corner_north` |', '| `CORNER_NORTH` |')
        with self.assertRaisesRegex(AssertionError, 'Generated instance CORNER_NORTH .* Corner_North'):
            self.check_table(table)
