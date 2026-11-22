# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Contract-domain and independent union/rule checks for layout-only tap rings."""
import itertools
import json
from pathlib import Path
import random
from sampling_support import fast
import shutil
import tempfile
import unittest
from dataclasses import replace
from fractions import Fraction

from generators.pcells.tapvia import guard_ring, generate
from test_devices import resolve, tap_layers, validate, load_inputs
from test_pcell_tapvia import (GeometryOracle, covered_box, nearby_pairs,
                              connected_indices, covering_indices)

ROOT = Path(__file__).resolve().parents[1]


class RingOracle(GeometryOracle):
    def violations(self, rectangles, parameters):
        errors, grouped = set(), {}
        def require(value, rule):
            if not value: errors.add(rule)
        for r in rectangles:
            name = self.names.get((r.layer,r.datatype))
            require(name is not None, 'LAYER')
            grouped.setdefault(name,[]).append(r)
            require(all(type(v) is int and v % self.grid == 0 for v in (r.x1,r.y1,r.x2,r.y2)), 'GRID.1')
            require(r.x2 > r.x1 and r.y2 > r.y1, 'AREA')
        parts = tap_layers(parameters['kind'], self.layers, self.derived)
        require(set(grouped) == {'active','metal1','contact',*parts.values()}, 'LAYERS')
        w,l,t = (Fraction(str(parameters[k]))/self.dbu for k in ('inner_W','inner_L','ring_width'))
        active, metal, cuts = (grouped.get(k,[]) for k in ('active','metal1','contact'))
        implant, well = (grouped.get(parts[k],[]) for k in ('implant','well'))
        expected = [(-t,-t,w+t,0), (-t,l,w+t,l+t), (-t,-t,0,l+t), (w,-t,w+t,l+t)]
        for layer in (active,implant):
            require(all(covered_box(b,layer) for b in expected), 'RING_CLOSURE')
            require(all(-t <= r.x1 < r.x2 <= w+t and -t <= r.y1 < r.y2 <= l+t
                        and not (r.x2 > 0 and r.x1 < w and r.y2 > 0 and r.y1 < l)
                        for r in layer), 'INNER_RECTANGLE')
        # The metal union must be a closed annulus; a missing side cannot
        # pass merely because the remaining three sides are connected.
        if metal:
            x1,y1,x2,y2 = (min(r.x1 for r in metal),min(r.y1 for r in metal),
                            max(r.x2 for r in metal),max(r.y2 for r in metal))
            width = self.lookup('width','metal1')
            outlines = [(x1,y1,x2,y1+width),(x1,y2-width,x2,y2),
                        (x1,y1,x1+width,y2),(x2-width,y1,x2,y2)]
            require(all(covered_box(b,metal) for b in outlines), 'RING_CLOSURE')
        require(len(set(connected_indices(metal))) == 1, 'METAL_CONNECTED')
        require(len(well) == 1, 'SHARED_WELL')
        require(len(cuts) == 4, 'CONTACT_COUNT')
        require(all(covered_box((r.x1,r.y1,r.x2,r.y2),active) for r in metal), 'METAL_ON_RING')
        for rule in self.rules:
            names = {'well': [parts['well']], 'implant': [parts['implant']]}
            items = [r for n in rule['layers'] for alias in names.get(n,[n]) for r in grouped.get(alias,[])]
            kind, identifier = rule['kind'], rule['id']
            if kind == 'width':
                require(all(min(r.x2-r.x1,r.y2-r.y1) >= self.units(rule) for r in items), identifier)
            if kind == 'cut_size':
                require(all((r.x2-r.x1,r.y2-r.y1) == (self.units(rule),)*2 for r in items), identifier)
            if kind == 'space' and not rule.get('relative_to'):
                spacing = self.units(rule)
                for i,j in nearby_pairs(items,spacing):
                    a,b = items[i],items[j]
                    dx,dy = max(a.x1-b.x2,b.x1-a.x2,0),max(a.y1-b.y2,b.y1-a.y2,0)
                    zero_ok='contact' not in rule['layers']
                    require((zero_ok and dx*dx+dy*dy == 0) or dx*dx+dy*dy >= spacing*spacing, identifier)
            if kind in ('enclosure','enclosure_two_opposite_sides'):
                children = [r for n in rule.get('relative_to',[]) for r in grouped.get(n,[])]
                if not items or not children: continue
                parents = covering_indices(items,children,self.units(rule),kind.endswith('opposite_sides'))
                require(all(parents.values()), identifier)
        require(all(covering_indices(active,cuts,self.units(self.by_id['CONTACT.4'])).values()), 'CONTACT.4')
        require(all(covering_indices(implant,cuts,self.units(self.by_id['IMPLANT.2'])).values()), 'IMPLANT.2')
        require(all(covering_indices(well,active,self.units(self.by_id['ACTIVE.3'])).values()), 'ACTIVE.3')
        # Every side, rather than merely the annulus as a whole, has a contact.
        require(all(any(self.covers(replace(rectangles[0],x1=b[0],y1=b[1],x2=b[2],y2=b[3]),c)
                        for c in cuts) for b in expected), 'CONTACT_DISTRIBUTION')
        require(min(w,l)/2 <= self.units(self.by_id['PRJ.WELL.TAP.1']), 'PRJ.WELL.TAP.1')
        return sorted(errors)


def ring_points():
    rules = load_inputs()[1]
    doc = json.loads((ROOT/'devices/guard_ring.json').read_text())
    axes = {k: tuple(resolve(s[x],rules) for x in ('min','max','grid'))
            for k,s in doc['parameters'].items() if s['type'] != 'enum'}
    result = []
    for kind in doc['parameters']['kind']['values']:
        points = list(itertools.product(*[(low,high) for low,high,grid in axes.values()]))
        grid_axes = [[low+(int((high-low)/grid)*f//4)*grid for f in (1,2,3)]
                     for low,high,grid in axes.values()]
        if not fast():
            points.extend(itertools.product(*grid_axes))
        rng = random.Random(206451)
        points.extend(tuple(low+rng.randrange(int((high-low)/grid)+1)*grid
                            for low,high,grid in axes.values()) for _ in range(3 if fast() else 50))
        for point in points:
            yield dict(kind=kind,**dict(zip(axes,point)))


class GuardRingTests(unittest.TestCase):
    def test_corners_grid_and_seeded_range(self):
        oracle = RingOracle()
        for p in ring_points():
            with self.subTest(**p):
                self.assertEqual(oracle.violations(guard_ring(**p),p),[])
                self.assertEqual(generate('guard_ring',**p),guard_ring(**p))

    def test_each_numeric_axis_grid_transitions(self):
        oracle = RingOracle()
        # Exercise the contact/metal centring parity on successive grid points
        # at both ends and at each regular interior point of every dimension.
        rules = load_inputs()[1]
        doc = json.loads((ROOT/'devices/guard_ring.json').read_text())
        for kind in ('ptap','ntap'):
            p = dict(kind=kind,inner_W=200,inner_L=200,ring_width=115)
            for key,s in doc['parameters'].items():
                if s['type']=='enum': continue
                low,high,grid = (resolve(s[k],rules) for k in ('min','max','grid'))
                steps = int((high-low)/grid)
                for step in sorted({0,1,2,steps-2,steps-1,steps,steps//4,steps//2,3*steps//4}):
                    q = dict(p,**{key:low+step*grid})
                    self.assertEqual(oracle.violations(guard_ring(**q),q),[])

    def test_contract_and_every_refusal(self):
        layers,rules,derived = load_inputs()
        doc = json.loads((ROOT/'devices/guard_ring.json').read_text())
        validate(doc,'guard_ring',layers,rules,derived)
        p = dict(kind='ptap',inner_W=200,inner_L=200,ring_width=115)
        for key,spec in doc['parameters'].items():
            if spec['type']=='enum':
                values = ('unknown','',None,True,1,[],{})
            else:
                low,high,grid = (resolve(spec[k],rules) for k in ('min','max','grid'))
                values = (low-grid,high+grid,low+grid/2,True,None,'200',float('nan'),float('inf'))
            for value in values:
                with self.subTest(key=key,value=value),self.assertRaises(ValueError):
                    guard_ring(**dict(p,**{key:value}))
        with self.assertRaises(TypeError): guard_ring(**p,unknown=1)
        for key in p:
            q = dict(p); del q[key]
            with self.assertRaises(TypeError): guard_ring(**q)

    def test_closure_and_rule_negative_controls(self):
        oracle = RingOracle()
        p = dict(kind='ptap',inner_W=200,inner_L=200,ring_width=115)
        good = guard_ring(**p)
        self.assertEqual(oracle.violations(good,p),[])
        for layer in ('active','pimplant','metal1'):
            indices = [i for i,r in enumerate(good) if (r.layer,r.datatype)==oracle.layers[layer]]
            for i in indices:
                bad = good[:i]+good[i+1:]
                self.assertIn('RING_CLOSURE',oracle.violations(bad,p))
        cut = next(i for i,r in enumerate(good) if (r.layer,r.datatype)==oracle.layers['contact'])
        bad = list(good); bad[cut]=replace(bad[cut],x2=bad[cut].x2-oracle.grid)
        self.assertIn('CONTACT.1',oracle.violations(bad,p))
        bad = [replace(r,x1=r.x1+oracle.grid) if (r.layer,r.datatype)==oracle.layers['pwell'] else r for r in good]
        self.assertIn('ACTIVE.3',oracle.violations(bad,p))

    def test_contract_rules_and_layer_identity_are_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for folder in ('tech','devices'): shutil.copytree(ROOT/folder,root/folder)
            p = dict(kind='ntap',inner_W=200,inner_L=200,ring_width=115)
            path=root/'devices/guard_ring.json'
            doc=json.loads(path.read_text()); doc['parameters']['inner_W']['max']=1000
            path.write_text(json.dumps(doc))
            with self.assertRaises(ValueError): guard_ring(root=root,**dict(p,inner_W=1002.5))
            path=root/'tech/rules.json'; doc=json.loads(path.read_text())
            for r in doc['rules']:
                if r['id']=='CONTACT.1': r['value']+=5
            path.write_text(json.dumps(doc))
            with self.assertRaises(ValueError): guard_ring(root=root,**p)
            p['ring_width']=120
            self.assertEqual(RingOracle(root).violations(guard_ring(root=root,**p),p),[])
