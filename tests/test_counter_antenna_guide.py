# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the counter guide's directions for reading the antenna result."""
from pathlib import Path
import unittest


GUIDE = Path(__file__).resolve().parents[1] / 'docs/guide/digital-flow.md'
HEADING = '\n## Read the routed timing results\n'
ROUTE_LOG = 'detailed-route.log'
DETAIL_REPORT = 'antennas.rpt'
CLEAN_COUNT = 'ROUTED_ANTENNA_VIOLATIONS 0'


class CounterAntennaGuideTests(unittest.TestCase):
    def setUp(self):
        _, heading, following = GUIDE.read_text(encoding='utf-8').partition(HEADING)
        self.assertTrue(heading, 'Missing Read the routed timing results section')
        section = following.split('\n## ', 1)[0]
        self.section = ' '.join(section.split())

    def assert_antenna_directions(self, section):
        self.assertIn(
            f'In `build/counter-sim`, look in `{ROUTE_LOG}` for `{CLEAN_COUNT}`',
            section,
            'Expected the zero antenna count in the detailed route log',
        )
        self.assertIn(
            f'Read `{DETAIL_REPORT}` for violation details.',
            section,
            'Expected the antenna report to give violation details',
        )

    def test_guide_names_the_count_and_detail_files(self):
        self.assert_antenna_directions(self.section)

    def test_guide_rejects_swapped_filenames(self):
        swapped = self.section.replace(ROUTE_LOG, '{route log}')
        swapped = swapped.replace(DETAIL_REPORT, ROUTE_LOG).replace('{route log}', DETAIL_REPORT)
        with self.assertRaisesRegex(AssertionError, 'Expected the zero antenna count'):
            self.assert_antenna_directions(swapped)

    def test_guide_rejects_a_positive_clean_count(self):
        positive = self.section.replace(CLEAN_COUNT, 'ROUTED_ANTENNA_VIOLATIONS 1')
        with self.assertRaisesRegex(AssertionError, 'Expected the zero antenna count'):
            self.assert_antenna_directions(positive)
