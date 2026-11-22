# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the public contributor guide and export-rule parsing."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]

RULE_TITLES = (
    'Single source', 'Fail closed', 'Negative controls', 'Clean-room models',
    'Targets stay put', 'Sources', 'Claims', 'Privacy', 'Tools are not redistributed',
)


def export_rules(text):
    rules = []
    for line in text.splitlines():
        fields = line.split()
        if fields and not fields[0].startswith('#'):
            pattern, *attributes = fields
            rules.extend((pattern, attribute) for attribute in attributes
                         if attribute.lstrip('-!').partition('=')[0] == 'export-ignore')
    return rules


def repeated_rule_titles(text):
    return [title for title in RULE_TITLES if re.search(
        rf'(?im)^[ \t]*(?:#+[ \t]+(?:\d+\.[ \t]+)?|\d+\.[ \t]+)'
        rf'(?:\*\*)?{re.escape(title)}\b', text)]


def normalized_quotation(text):
    return ' '.join(text.strip().strip("'\"‘’“”").split())


class PublicTreeTests(unittest.TestCase):
    def test_export_rules_include_additions_and_overrides(self):
        self.assertEqual(export_rules(
            '/notes/ export-ignore\n/notes/ -export-ignore\n'
            '/notes/ !export-ignore\n/notes/ export-ignore=false\n'
            '# /comment/ export-ignore\n*.py text\n'
        ), [('/notes/', attribute) for attribute in (
            'export-ignore', '-export-ignore', '!export-ignore', 'export-ignore=false')])

    def test_rule_titles_are_defined_in_the_contributor_guide(self):
        contributing = (ROOT/'CONTRIBUTING.md').read_text(encoding='utf-8')
        self.assertEqual(re.findall(r'^### (\d+)\. (.+)$', contributing, re.M),
                         [(str(number), title) for number, title in enumerate(RULE_TITLES, 1)])

    def test_repeated_rule_title_controls(self):
        self.assertEqual(repeated_rule_titles('1. **Single source.** Text\n### 7. Claims\n'),
                         ['Single source', 'Claims'])

    def rule_four_wording(self):
        contributing = (ROOT/'CONTRIBUTING.md').read_text(encoding='utf-8')
        section = contributing.split('### 4. Clean-room models\n', 1)[1].split('\n### ', 1)[0]
        sentences = re.search(r'In any change,[^.]+\.[^.]+\.', section)
        self.assertIsNotNone(sentences, 'Missing operative sentences in rule 4')
        return normalized_quotation(sentences[0])

    def assert_rule_four_quotation(self, text, wording):
        quotations = []
        for block in re.findall(r'(?m)(?:^[ \t]*>[^\n]*(?:\n|$))+', text):
            content = re.sub(r'(?m)^[ \t]*>[ \t]*', '', block)
            quote = normalized_quotation(content)
            if quote.startswith('In any change,'):
                quotations.append(quote)
        self.assertEqual(quotations, [wording], 'Rule 4 quotation differs')

    def test_rule_four_quotations_match_the_contributor_guide(self):
        wording = self.rule_four_wording()
        for path in (
            'models/fit/README.md',
            'models/fit/log/shipped/method-read-log.md',
            'models/fit/log/shipped/read-log.md',
            'docs/decisions.md',
        ):
            with self.subTest(path=path):
                self.assert_rule_four_quotation((ROOT/path).read_text(encoding='utf-8'), wording)

    def test_rule_four_quotation_control(self):
        wording = self.rule_four_wording()
        wrapped = '  > “' + wording.replace(' ', '\n  > ', 1) + '”\n'
        self.assert_rule_four_quotation(wrapped, wording)
        changed = wrapped.replace('never open', 'always open', 1)
        with self.assertRaisesRegex(AssertionError, 'Rule 4 quotation differs'):
            self.assert_rule_four_quotation(changed, wording)
