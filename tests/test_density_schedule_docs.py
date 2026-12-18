# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that the metal-density docs match the warning-only rule data."""
from pathlib import Path
import unittest

from tools.strict_io import parse_strict_json

ROOT = Path(__file__).resolve().parents[1]
STALE = 'unused schedule for errors from v0.8'


class DensityScheduleDocsTests(unittest.TestCase):
    def test_density_rules_are_warning_only(self):
        rules = parse_strict_json((ROOT / 'tech/rules.json').read_bytes(), 'tech/rules.json')['rules']
        for rule_id in ('PRJ.DENSITY.1', 'PRJ.DENSITY.2'):
            with self.subTest(rule=rule_id):
                severity = next(rule for rule in rules if rule['id'] == rule_id)['severity']
                self.assertEqual(severity, {'v0.5': 'warning'})
                self.assertNotIn('v0.8', severity)

    def test_docs_do_not_claim_a_v08_error_schedule(self):
        for name in ('tech/README.md', 'docs/decisions.md'):
            with self.subTest(path=name):
                text = ' '.join((ROOT / name).read_text(encoding='utf-8').split())
                self.assertNotIn(STALE, text)
                self.assertNotIn('still lists an unused schedule', text)

    def test_decision_log_records_the_schedule_removal(self):
        text = ' '.join((ROOT / 'docs/decisions.md').read_text(encoding='utf-8').split())
        self.assertIn('Release 1.1 removed the v0.8 error schedule for both density rules. Both remain warnings.', text)

    def test_historical_v08_entries_remain(self):
        text = (ROOT / 'docs/decisions.md').read_text(encoding='utf-8')
        for heading in ('Digital cell library for 0.8 (2026-11-20)', 'Liberty views for 0.8 (2026-11-21)'):
            self.assertIn(heading, text)
