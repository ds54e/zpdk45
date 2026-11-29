# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check isolated-cell reports when the selection has no measurements."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from checks.digital.paths.hold_cells import characterize
from generators.digital.stdcells.generate import build, cdl


REASON = 'fewer than two logic inputs'
EXCLUSION = f'- INV_X1 ({REASON}).'


class IsolatedCellReportTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.pdk = root/'pdk'
        library = self.pdk/'libs.ref/zpdk45_std/cdl'
        library.mkdir(parents=True)
        (library/'zpdk45_std.cdl').write_text(cdl(build('INV_X1')))
        self.out = root/'out'
        self.out.mkdir()
        self.json_path = self.out/'cells.json'
        self.markdown_path = self.out/'cells.md'

    def unexpected_simulation(self, *args, **kwargs):
        self.fail('An excluded cell must not invoke the simulator')

    def characterize_cell(self, cell):
        characterize(self.out, self.pdk, self.unexpected_simulation, ('tt',), (cell,), jobs=1)

    def assert_json_report(self):
        self.assertTrue(self.json_path.is_file())
        report = json.loads(self.json_path.read_text())
        self.assertEqual(report['measure'], [])
        self.assertEqual(report['classification'], {'INV_X1': {'included': False, 'reason': REASON}},
                         'Missing the inverter exclusion reason in JSON')

    def assert_markdown_report(self):
        self.assertTrue(self.markdown_path.is_file())
        lines = self.markdown_path.read_text().splitlines()
        table = [line for line in lines if line.startswith('|')]
        self.assertEqual(len(table), 2)
        self.assertTrue(table[0].startswith('| Corner | Cell |'))
        self.assertTrue(table[1].startswith('| --- |'))
        self.assertIn(EXCLUSION, lines, 'Missing the inverter exclusion reason in Markdown')

    def test_excluded_inverter_writes_empty_reports(self):
        self.characterize_cell('INV_X1')
        self.assert_json_report()
        self.assert_markdown_report()

    def test_unknown_cell_is_rejected(self):
        with self.assertRaisesRegex(ValueError, '^Unknown shipped cell$'):
            self.characterize_cell('UNKNOWN_X1')

    def test_detects_missing_json_exclusion_reason(self):
        self.characterize_cell('INV_X1')
        self.assert_json_report()
        report = json.loads(self.json_path.read_text())
        del report['classification']['INV_X1']['reason']
        self.json_path.write_text(json.dumps(report))
        with self.assertRaisesRegex(AssertionError, 'Missing the inverter exclusion reason in JSON'):
            self.assert_json_report()

    def test_detects_missing_markdown_exclusion_reason(self):
        self.characterize_cell('INV_X1')
        self.assert_markdown_report()
        report = self.markdown_path.read_text()
        self.markdown_path.write_text(report.replace(EXCLUSION + '\n', '', 1))
        with self.assertRaisesRegex(AssertionError, 'Missing the inverter exclusion reason in Markdown'):
            self.assert_markdown_report()
