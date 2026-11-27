# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exact category sets require an explicit, independently reasoned declaration."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch
from checks.drc.expectations import COMBINED, validate_expected
from checks.drc.fixtures import all_cases
from checks.drc.verify import verify
from checks.pcells.passive.cases import EXPECTED


class ExpectationTests(unittest.TestCase):
    def test_all_combined_sets_are_listed_with_reasons(self):
        sets = [c['expected'] for bad in (False, True) for c in all_cases(bad)] + list(EXPECTED.values())
        for expected in sets:
            validate_expected(expected)
        self.assertEqual({tuple(sorted(s)) for s in sets if len(s)>1}, set(COMBINED))

    def test_unlisted_combination_is_rejected_even_when_report_matches(self):
        location = dict(rule='ACTIVE.3',case_id='control',expected=['ACTIVE.3','ACTIVE.4'],bbox_um=[0,0,10,10])
        markers = [dict(rule=r,values=['box: (1,1;2,2)']) for r in location['expected']]
        verify(markers,[location])
        with patch.dict(COMBINED, {}, clear=True), self.assertRaisesRegex(ValueError,'Unlisted'):
            verify(markers,[location])
        for bad in (markers[:-1], markers+[dict(rule='VT.1',values=['box: (1,1;2,2)'])],
                    [dict(rule=m['rule'],values=['box: (20,20;21,21)']) for m in markers]):
            with self.assertRaises(AssertionError): verify(bad,[location])

    def test_tiles_expecting_the_same_rule_require_separate_markers(self):
        rule = 'METAL1.1'
        left = dict(rule=rule, case_id='left', expected=[rule], bbox_um=[0, 0, 10, 10])
        right = dict(rule=rule, case_id='right', expected=[rule], bbox_um=[20, 0, 30, 10])
        left_marker = dict(rule=rule, values=['box: (4,4;6,6)'])
        right_marker = dict(rule=rule, values=['box: (24,4;26,6)'])

        self.assertEqual(verify([left_marker, right_marker], [left, right]),
                         {'left': [rule], 'right': [rule]})
        with self.assertRaises(AssertionError) as error:
            verify([left_marker], [left, right])
        self.assertEqual(json.loads(str(error.exception))['case_mismatches'], [
            dict(case='right', target=rule, expected=[rule], observed=[],
                 missing=[rule], unexpected=[]),
        ])
        with self.assertRaisesRegex(AssertionError, "Duplicate DRC case identity: 'left'"):
            verify([left_marker], [left, dict(right, case_id='left')])

    def test_explicit_identity_cannot_duplicate_rule_fallback_in_empty_report(self):
        left = dict(rule='METAL2.1', case_id='METAL1.1', expected=[], bbox_um=[0, 0, 10, 10])
        right = dict(rule='METAL1.1', expected=[], bbox_um=[20, 0, 30, 10])
        with self.assertRaisesRegex(AssertionError, r"Duplicate DRC case identity: 'METAL1\.1'"):
            verify([], [left, right])
