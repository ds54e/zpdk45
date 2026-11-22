# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Current native sensitivity guards, independent of stale calibration failures."""
import copy
import json
import statistics
import unittest

from models.mc import generate as gen


class ModMCGuardTests(unittest.TestCase):
    def setUp(self):
        self.data=gen.load()
        self.reference=json.loads((gen.ROOT/gen.SOURCE).read_text())

    def test_reference_accepted_by_both_unchanged_calls(self):
        self.assertEqual(gen.rederive_cross(self.reference),self.data['cross'])
        for corner in gen.CORNERS:
            for polarity in 'np':
                self.assertEqual(len(gen.ratios(self.data,polarity,corner)),2)

    def test_in_memory_diagonal_negative_control_is_accepted(self):
        for length in gen.LENGTHS:
            candidate=copy.deepcopy(self.data)
            s=candidate['cross']['tt']['n'][str(length)]
            s['S_bm']*=2
            with self.assertRaisesRegex(ValueError,'diagonal_mismatch'):
                gen.ratios(candidate,'n')
            s['S_bm']=gen.interpolate(self.data['diagonal']['tt']['n']['beta'],length)
            self.assertEqual(len(gen.ratios(candidate,'n')),2)

    def test_in_memory_width_negative_control_is_accepted(self):
        for length in gen.LENGTHS:
            source=copy.deepcopy(self.reference)
            row,=[r for r in source['rows'] if (r['corner'],r['polarity'],r['length_nm'])==('tt','n',length)]
            mean=statistics.mean(g['one_sigma']['S_bv'] for g in row['geometries'])
            row['geometries'][0]['one_sigma']['S_bv']=2*(1+abs(mean))
            with self.assertRaisesRegex(ValueError,'width_spread'):
                gen.rederive_cross(source)
            for g in row['geometries']:
                g['one_sigma']['S_bv']=mean
            self.assertEqual(gen.rederive_cross(source)['tt']['n'][str(length)]['S_bv'],mean)
