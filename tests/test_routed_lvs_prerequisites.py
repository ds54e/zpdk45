# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the route prerequisite and input pair on the KLayout page."""
from pathlib import Path
import re
import shlex
import unittest

from checks.guide.pages import SHELL


PAGE = Path(__file__).resolve().parents[1] / 'generators/klayout/README.md'
LINK = re.compile(r'(?<!!)\[[^\]\n]+\]\((\.\.?/[^)\s]+)\)')
FRACN_LINK = '../../examples/digital/fracn/'
DIVIDER_LINK = '../../examples/digital/divider/'
LAYOUT = 'build/fracn/merged.gds'
CDL = 'build/fracn/routed.cdl'


class RoutedLVSPrerequisitesTests(unittest.TestCase):
    def setUp(self):
        self.page = PAGE.read_text(encoding='utf-8')

    def assert_prerequisites(self, page):
        block = SHELL.search(page)
        self.assertIsNotNone(block, 'Missing the opening shell block')
        directories = [(PAGE.parent / target).resolve()
                       for target in LINK.findall(page[:block.start()])]
        self.assertTrue(
            any((directory / 'fracn.v').is_file() and (directory / 'fracn.sdc').is_file()
                for directory in directories),
            'Expected a link to the fractional-N example directory before the comparison',
        )

        lines = block[1].replace('\\\n', '').splitlines()
        commands = [shlex.split(line, comments=True) for line in lines]
        comparisons = [argv[2:] for argv in commands
                       if argv[:2] == ['python', 'tools/zpdk45_lvs.py']]
        self.assertEqual(len(comparisons), 1, 'Expected one routed LVS command')
        argv, = comparisons
        self.assertEqual(len(argv) % 2, 0, 'Expected options with values in the LVS command')
        options = dict(zip(argv[::2], argv[1::2]))
        self.assertEqual((options.get('--layout'), options.get('--routed-netlist')),
                         (LAYOUT, CDL), 'Routed LVS input pair must come from build/fracn')
        self.assertEqual(options.get('--cell'), 'fracn')
        self.assertEqual(options.get('--report'), 'build/fracn/lvs.rpt')

    def test_published_prerequisites(self):
        self.assert_prerequisites(self.page)

    def test_link_to_existing_divider_directory_fails(self):
        self.assertTrue((PAGE.parent / DIVIDER_LINK).is_dir())
        damaged = self.page.replace(f']({FRACN_LINK})', f']({DIVIDER_LINK})', 1)
        with self.assertRaisesRegex(AssertionError, 'link to the fractional-N example directory'):
            self.assert_prerequisites(damaged)

    def test_cdl_from_divider_fails(self):
        damaged = self.page.replace(f'--routed-netlist {CDL}',
                                    '--routed-netlist build/divider/routed.cdl', 1)
        with self.assertRaisesRegex(AssertionError, 'Routed LVS input pair'):
            self.assert_prerequisites(damaged)
