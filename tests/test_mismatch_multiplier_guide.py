# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the guide's explanation of the mismatch multiplier."""
from pathlib import Path
import re
import unittest

from checks.guide.pages import INVERTER_VARIATION


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / 'docs/guide' / INVERTER_VARIATION
MODEL_NOTES = ROOT / 'models/mc/README.md'
HEADING = '## Sample local mismatch'
SECTION = re.compile(rf'^{HEADING}[ \t]*\n(.*?)(?=^#{{1,2}}[ \t]+|\Z)', re.M | re.S)
NON_PROSE = re.compile(
    r'^ {0,3}(?P<fence>(?P<marker>[`~])(?P=marker){2,})(?!(?P=marker))[^\n]*\n'
    r'.*?(?:^ {0,3}(?P=fence)(?P=marker)*[ \t]*$|\Z)'
    r'|<!--.*?-->|^[ \t]*\|[^\n]*$',
    re.M | re.S,
)
MODEL_LINK = re.compile(r'\[mismatch model notes\]\(([^()\s]+)\)')
MULTIPLIER_ERROR = 'Missing multiplier explanation'
MODEL_LINK_ERROR = 'Mismatch model link must resolve to models/mc/README.md'


class MismatchMultiplierGuideTests(unittest.TestCase):
    def setUp(self):
        self.page = GUIDE.read_text(encoding='utf-8')

    def assert_guide(self, page):
        section = SECTION.search(NON_PROSE.sub('\n', page))
        self.assertIsNotNone(section, f'{MULTIPLIER_ERROR}: expected {HEADING}')
        prose = ' '.join(section[1].split())
        for detail in (
            '`m=2` gives two parallel copies of the transistor with independent mismatch draws',
            'Their currents add',
            'doubling the current from `m=1` can give a different result even with the same seed',
            'Changing `m` changes the number of copies in one circuit',
            'Changing the seed between runs draws new offsets for the same circuit',
        ):
            self.assertIn(detail, prose, f'{MULTIPLIER_ERROR}: expected {detail!r}')

        link = MODEL_LINK.search(prose)
        self.assertIsNotNone(link, MODEL_LINK_ERROR)
        target = Path(link[1])
        self.assertFalse(target.is_absolute(), MODEL_LINK_ERROR)
        resolved = (GUIDE.parent / target).resolve()
        self.assertEqual(resolved, MODEL_NOTES, MODEL_LINK_ERROR)
        self.assertTrue(resolved.is_file(), MODEL_LINK_ERROR)

    def test_published_section_explains_the_multiplier_and_links_model_notes(self):
        self.assert_guide(self.page)

    def test_rejects_one_shared_draw(self):
        changed = self.page.replace('independent mismatch draws', 'one shared mismatch draw', 1)
        with self.assertRaisesRegex(AssertionError, MULTIPLIER_ERROR):
            self.assert_guide(changed)

    def test_rejects_explanation_moved_outside_the_section(self):
        before, heading, after = self.page.partition(f'\n{HEADING}\n')
        paragraph = next(part for part in after.split('\n\n')
                         if 'independent mismatch draws' in part)
        without_paragraph = after.replace(paragraph + '\n\n', '', 1)
        changed = f'{before}\n{paragraph}\n{heading}{without_paragraph}'
        with self.assertRaisesRegex(AssertionError, MULTIPLIER_ERROR):
            self.assert_guide(changed)

    def test_rejects_broken_model_link(self):
        changed = MODEL_LINK.sub('[mismatch model notes](../../models/mc/missing.md)',
                                 self.page, count=1)
        with self.assertRaisesRegex(AssertionError, re.escape(MODEL_LINK_ERROR)):
            self.assert_guide(changed)
