# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Field-oxide exclusion and retained poly shielding, including a missing-mask control."""
import unittest
from checks.pex.field_native import mask_checks
from generators.pex.capacitance import extract,Shape
from tests.test_pex_capacitance import FakeTables

class DeviceRegionTests(unittest.TestCase):
    def test_gate_stays_shield_but_field_substrate_area_is_excluded(self):
        shapes=[Shape('gate','poly',(0,0,2,100)),Shape('wire','metal1',(0,0,2,100))]
        _,report=extract(shapes,FakeTables(),'body',['poly','metal1'],[(0,20,2,80)])
        components=report['components']
        def value(a,b,kind):
            return sum(r['farads'] for r in components if {r['a'],r['b']}=={a,b} and r['kind']==kind)/1e-9
        self.assertAlmostEqual(value('gate','body','substrate_area'),80)
        self.assertAlmostEqual(value('gate','wire','area'),200)
        self.assertEqual(value('wire','body','substrate_area'),0)
        # Missing the mask must be detectable independently of table values.
        _,unmasked=extract(shapes,FakeTables(),'body',['poly','metal1'])
        area=sum(r['farads'] for r in unmasked['components'] if r['kind']=='substrate_area')/1e-9
        self.assertAlmostEqual(area,200)
        self.assertNotEqual(area,value('gate','body','substrate_area'))

    def test_partial_width_mask_and_invalid_masks(self):
        shapes=[Shape('wire','metal1',(0,0,2,100))]
        _,report=extract(shapes,FakeTables(),'body',['metal1'],[(0,20,1,80)])
        area=sum(r['farads'] for r in report['components'] if r['kind']=='substrate_area')/1e-9
        self.assertAlmostEqual(area,140)
        for mask in ((0,0,0,1),(0,0,1,float('nan'))):
            with self.assertRaises(ValueError):
                extract(shapes,FakeTables(),'body',['metal1'],[mask])

    def test_active_edge_control_detects_an_edge_even_when_area_is_masked(self):
        shapes = [Shape('wire', 'metal1', (0, 0, 2, 100))]
        # The mask covers the inside of the left edge and only abuts the right
        # edge from outside the wire.
        masks = [(0, 20, 1, 80), (2, 20, 3, 80)]
        tiles, masked, unmasked = [], [], []
        extract(shapes, FakeTables(), 'body', ['metal1'], masks,
                area_tiles=tiles, substrate_edges=masked)
        extract(shapes, FakeTables(), 'body', ['metal1'], substrate_edges=unmasked)
        self.assertTrue(mask_checks(tiles, masked, set(), masks)['substrate_edge_active_pass'])
        fault = mask_checks(tiles, unmasked, set(), masks)
        self.assertTrue(fault['substrate_active_pass'])
        self.assertFalse(fault['substrate_edge_active_pass'])
        self.assertEqual([(row['coordinate'], row['overlap'])
                          for row in fault['substrate_edge_over_active']], [(0, (20, 80))])

