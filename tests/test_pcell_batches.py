# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Batching preserves every sample and isolates it beyond every rule distance."""
from fractions import Fraction
import unittest
from checks.pcells.batches import partition, clearance
from generators.klayout.generate import load_tech, rules_v05


class BatchTests(unittest.TestCase):
    def test_all_samples_appear_once_and_in_order(self):
        rows=[(dict(id='sample_'+str(n)),None,[]) for n in range(37)]
        batches=partition(rows)
        self.assertEqual([row for batch in batches for row in batch],rows)
        self.assertEqual(list(map(len,batches)),[12,12,12,1])
        self.assertEqual(partition([]),[])
        with self.assertRaisesRegex(ValueError,'Duplicate'):partition(rows+[rows[0]])
        for size in (0,-1,True,1.5):
            with self.assertRaises(ValueError):partition(rows,size)

    def test_clearance_follows_rule_data_and_grid(self):
        doc=load_tech(); gap=clearance(doc)
        dbu=Fraction(str(doc['layers.json']['database_unit_nm']['value']))
        rules=rules_v05(doc)
        values={r['id']:Fraction(str(r['value']))/(1000 if r['unit']=='pm' else 1)
                for r in rules if r['unit'] in ('nm','pm') and type(r['value']) in (int,float)}
        self.assertGreaterEqual(gap*dbu,2*max(values.values()))
        self.assertEqual((gap*dbu/2)%values['GRID.1'],0)
        next(r for r in doc['rules.json']['rules'] if r['id']=='PRJ.WELL.TAP.1')['value']*=2
        self.assertGreater(clearance(doc),gap)
