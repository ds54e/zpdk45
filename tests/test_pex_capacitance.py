# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Physical boundary segmentation, shielding and same-net accounting controls."""
from types import SimpleNamespace
import unittest
from checks.pex.coupling import stacked_area
from generators.pex.capacitance import Shape, tiles, edges, polygon_rectangles, extract


class FakeTables:
    """Synthetic project coefficients to isolate geometry from field accuracy."""
    def environment(self,layer,lower,upper):
        return {},{},SimpleNamespace(plates=lambda width:[width,0])
    def isolated(self,layer,width,lower,upper):
        return dict(edge=[2.,0.],unverified_width=False)
    def pair(self,layer,width,other_width,spacing,lower,upper):
        return dict(delta=[[-.2,0.],[-.2,0.]],mutual=1/spacing)


class CapacitanceGeometryTests(unittest.TestCase):
    def test_stacked_metal1_shields_poly_from_metal2(self):
        result=stacked_area(FakeTables(),[2]*3)
        self.assertTrue(result['passed'])
        self.assertAlmostEqual(result['metal2_metal1_F'],400e-9)
        self.assertEqual(result['metal2_poly_F'],0)
        fault=stacked_area(FakeTables(),[2]*3,farthest_lower=True)
        self.assertFalse(fault['passed'])
        self.assertAlmostEqual(fault['metal2_poly_F'],400e-9)
        self.assertEqual(fault['metal2_metal1_F'],0)

    def test_union_removes_artificial_edges_and_overlapping_area(self):
        a=Shape('a','m1',(0,0,10,10)); b=Shape('a','m1',(5,0,15,10))
        pieces=tiles([a,b])
        self.assertEqual(sum((s.rect[2]-s.rect[0])*(s.rect[3]-s.rect[1]) for s in pieces),150)
        self.assertEqual(sum(e.high-e.low for e in edges(pieces)),50)
        with self.assertRaises(ValueError): tiles([a,Shape('b','m1',b.rect)])
        with self.assertRaises(ValueError): tiles([a,Shape('b','m1',(10,10,15,15))])
        split=tiles([Shape('a','m1',(0,0,10,5)),Shape('a','m1',(0,5,10,10))])
        self.assertEqual(len(edges(split)),4)

    def test_holes_preserve_area_and_diagonal_refusal(self):
        rings=[[(0,0),(10,0),(10,10),(0,10)],[(2,2),(8,2),(8,8),(2,8)]]
        rects=polygon_rectangles(rings)
        self.assertEqual(sum((b-a)*(d-c) for a,c,b,d in rects),64)
        with self.assertRaisesRegex(ValueError,'non-Manhattan'):
            polygon_rectangles([[(0,0),(10,0),(9,10),(0,10)]])

    def test_nearest_neighbor_shield_and_same_net_suppression(self):
        shapes=[Shape(name,'m1',(i*4,0,i*4+2,100)) for i,name in enumerate('abc')]
        _,report=extract(shapes,FakeTables(),'g',['m1']); caps=report['components']
        self.assertFalse(any({r['a'],r['b']}=={'a','c'} and r['kind']=='lateral' for r in caps))
        self.assertEqual(len([r for r in caps if r['kind']=='lateral']),2)
        missing,_=extract([shapes[0],shapes[2]],FakeTables(),'g',['m1'])
        self.assertTrue(any({r['a'],r['b']}=={'a','c'} for r in missing))
        same=[Shape('a',s.layer,s.rect) for s in shapes]
        _,report=extract(same,FakeTables(),'g',['m1']); caps=report['components']
        self.assertFalse(any(r['kind']=='lateral' or r['a']==r['b'] for r in caps))

    def test_partial_vertical_projection_splits_area_and_edges(self):
        shapes=[Shape('a','m2',(0,0,10,100)),Shape('b','m1',(0,0,5,50))]
        caps,report=extract(shapes,FakeTables(),'g',['m1','m2']); components=report['components']
        area={(r['a'],r['b']):r['farads'] for r in components if r['kind'] in ('area','substrate_area')}
        self.assertAlmostEqual(area['a','b']/1e-9,250)
        self.assertAlmostEqual(area['a','g']/1e-9,750)
        self.assertAlmostEqual(area['b','g']/1e-9,250)
        self.assertFalse(report['notices'])
        self.assertTrue(all(r['farads']>0 for r in caps))

    def test_clamp_whole_plane_charge_and_count_intervals(self):
        class StrongShield(FakeTables):
            def pair(self,layer,width,other_width,spacing,lower,upper):
                return dict(delta=[[-3.,0.],[-3.,0.]],mutual=4.)
        # Each isolated plane is plate 2 + fringe 2 = 4. A single pair
        # leaves 1; two independent reductions give -2, clamped to zero.
        shapes=[Shape(name,'m1',(i*4,0,i*4+2,100)) for i,name in enumerate('abc')]
        caps,report=extract(shapes,StrongShield(),'g',['m1'])
        self.assertEqual(report['clamped_intervals'],1)
        self.assertFalse(any({r['a'],r['b']}=={'b','g'} for r in caps))
        self.assertTrue(all(r['farads']>0 for r in caps))
        adjacent=[r for r in caps if {r['a'],r['b']} in ({'a','b'},{'b','c'})]
        self.assertEqual(len(adjacent),2)
        for row in adjacent: self.assertAlmostEqual(row['farads']/1e-9,400.)
        # Removing a shield must restore a positive central plane term.
        caps,report=extract(shapes[:2],StrongShield(),'g',['m1'])
        self.assertEqual(report['clamped_intervals'],0)
        self.assertTrue(any({r['a'],r['b']}=={'b','g'} and r['farads']>0 for r in caps))

    def test_zero_clamp_survives_farads_scaling_roundoff(self):
        class RoundoffShield(FakeTables):
            def environment(self,*args):
                return {},{},SimpleNamespace(plates=lambda width:[1.75638119e-12,0.])
            def isolated(self,*args):return dict(edge=[4.0249628e-11,0.],unverified_width=False)
            def pair(self,*args):return dict(delta=[[-2.2891227e-11,0.]]*2,mutual=6.02127967e-11)
        shapes=[Shape(n,'m1',(i*4,0,i*4+2,106200000)) for i,n in enumerate('abc')]
        caps,report=extract(shapes,RoundoffShield(),'g',['m1'])
        self.assertEqual(report['clamped_intervals'],1)
        self.assertTrue(all(r['farads']>0 for r in caps))
