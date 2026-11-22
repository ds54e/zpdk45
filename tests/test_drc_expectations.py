# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exact category sets require an explicit, independently reasoned declaration."""
from copy import deepcopy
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
