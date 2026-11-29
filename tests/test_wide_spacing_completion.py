# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
import unittest

from checks.drc.wide_space import _COMPLETION_TAG, _read_completions


RULES = [{'id': 'METAL1.5'}, {'id': 'METAL2.5'}, {'id': 'METAL3.5'}]
ROWS = [f'{_COMPLETION_TAG} {rule["id"]}' for rule in RULES]


class WideSpacingCompletionTests(unittest.TestCase):
    def test_complete_transcript_with_ordinary_output(self):
        stdout = '\n'.join([
            'Reading fixture',
            ROWS[1],
            f'Deck message mentioning {_COMPLETION_TAG} METAL1.5',
            ROWS[0],
            ROWS[2],
            '',
        ])
        self.assertEqual(_read_completions(0, stdout, RULES), len(RULES))

    def test_silent_success(self):
        with self.assertRaisesRegex(
            AssertionError, r'Missing wide-spacing completion IDs: METAL1\.5, METAL2\.5, METAL3\.5$'
        ):
            _read_completions(0, '', RULES)

    def test_duplicate_replaces_one_id(self):
        stdout = '\n'.join([ROWS[0], ROWS[1], ROWS[0], ''])
        with self.assertRaisesRegex(AssertionError, r'Repeated wide-spacing completion ID: METAL1\.5$'):
            _read_completions(0, stdout, RULES)

    def test_malformed_tagged_row(self):
        for malformed in (_COMPLETION_TAG, ROWS[0] + ' extra text', ' ' + ROWS[0]):
            with self.subTest(row=malformed):
                stdout = '\n'.join([*ROWS, malformed, ''])
                with self.assertRaisesRegex(AssertionError, 'Malformed wide-spacing completion line'):
                    _read_completions(0, stdout, RULES)

    def test_unknown_id(self):
        stdout = '\n'.join([*ROWS, f'{_COMPLETION_TAG} METAL99.5', ''])
        with self.assertRaisesRegex(AssertionError, r'Unexpected wide-spacing completion ID: METAL99\.5$'):
            _read_completions(0, stdout, RULES)

    def test_nonzero_exit_with_complete_transcript(self):
        with self.assertRaisesRegex(AssertionError, 'Wide-spacing comparison exited with status 1'):
            _read_completions(1, '\n'.join([*ROWS, '']), RULES)
