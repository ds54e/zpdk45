# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent MOS geometry oracle: inputs are tech JSON and the public API."""

import itertools
import json
import random
from sampling_support import points, shard
import shutil
import sys
import tempfile
import unittest
from bisect import bisect_right
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from generators.pcells import mos, nfet_core, pfet_core
from test_pcell_tapvia import GeometryOracle, nearby_pairs, connected_indices, covering_indices


def intersection(a, b):
    box = (max(a.x1, b.x1), max(a.y1, b.y1), min(a.x2, b.x2), min(a.y2, b.y2))
    return replace(a, x1=box[0], y1=box[1], x2=box[2], y2=box[3]) if box[0] < box[2] and box[1] < box[3] else None


def distance2(a, b):
    return max(a.x1 - b.x2, b.x1 - a.x2, 0) ** 2 + max(a.y1 - b.y2, b.y1 - a.y2, 0) ** 2


def subtract(a, b):
    cut = intersection(a, b)
    if cut is None:
        return [a]
    boxes = [(a.x1, a.y1, cut.x1, a.y2), (cut.x2, a.y1, a.x2, a.y2),
             (cut.x1, a.y1, cut.x2, cut.y1), (cut.x1, cut.y2, cut.x2, a.y2)]
    return [replace(a, x1=x1, y1=y1, x2=x2, y2=y2) for x1, y1, x2, y2 in boxes if x1 < x2 and y1 < y2]


def components(rectangles):
    """Connected union, counting shared edges but excluding corner-only contact."""
    remaining, result = list(rectangles), []
    def touches(a, b):
        dx = min(a.x2, b.x2) - max(a.x1, b.x1)
        dy = min(a.y2, b.y2) - max(a.y1, b.y1)
        return dx >= 0 and dy >= 0 and (dx > 0 or dy > 0)
    while remaining:
        group, pending = [], [remaining.pop()]
        while pending:
            a = pending.pop()
            group.append(a)
            adjacent = [b for b in remaining if touches(a, b)]
            remaining = [b for b in remaining if b not in adjacent]
            pending.extend(adjacent)
        result.append(group)
    return result


class MOSOracle(GeometryOracle):
    def violations(self, geometry, device, parameters):
        errors, grouped = [], {}
        def require(condition, rule):
            if not condition:
                errors.append(rule)
        for r in geometry.rectangles:
            name = self.names.get((r.layer, r.datatype))
            require(name is not None, 'LAYER')
            grouped.setdefault(name, []).append(r)
            require(all(type(v) is int and v % self.grid == 0 for v in (r.x1, r.y1, r.x2, r.y2)), 'GRID.1')
            require(r.x2 > r.x1 and r.y2 > r.y1, 'AREA')
        contract = json.loads((self.root / ('devices/' + device + '.json')).read_text())
        require(set(grouped) == set(contract['layers']), 'LAYERS')
        active, poly, cuts, metal = (grouped.get(n, []) for n in ('active', 'poly', 'contact', 'metal1'))
        well_name = next(t['layer'] for t in contract['terminals'] if t['name'] == 'B')
        well = grouped.get(well_name, [])
        implants = grouped.get('nimplant', []) + grouped.get('pimplant', [])
        require(len(components(active)) == 1, 'ACTIVE_CONNECTED')
        require(len(components(poly)) == 1, 'GATE_CONNECTED')
        # The derived gate is literally poly intersect active, not metadata.
        gates = sorted(set(g for a in active for p in poly if (g := intersection(a, p))), key=lambda r: r.x1)
        require(len(gates) == parameters['NF'], 'GATE_COUNT')
        w, length = (Fraction(str(parameters[k])) / self.dbu for k in ('W', 'L'))
        require(all(g.x2 - g.x1 == length and g.y2 - g.y1 == w for g in gates), 'CHANNEL_DIMENSIONS')
        require(sum((g.x2 - g.x1) * (g.y2 - g.y1) for g in gates) == parameters['NF'] * w * length, 'GATE_AREA')
        for a, b in itertools.combinations(gates, 2):
            require(distance2(a, b) >= self.units(self.by_id['POLY.2']) ** 2, 'POLY.2')
        for gate in gates:
            arms = [p for p in poly if p.x1 <= gate.x1 and p.x2 >= gate.x2 and p.y1 <= gate.y1 and p.y2 >= gate.y2]
            require(any(gate.y1 - p.y1 >= self.units(self.by_id['POLY.3']) and p.y2 - gate.y2 >= self.units(self.by_id['POLY.3']) for p in arms), 'POLY.3')
            # Channel-side active extension is measured along current flow.
            require(any(a.y1 <= gate.y1 and a.y2 >= gate.y2 and gate.x1 - a.x1 >= self.units(self.by_id['POLY.4']) and a.x2 - gate.x2 >= self.units(self.by_id['POLY.4']) for a in active), 'POLY.4')
        # Noncrossing poly/active pairs include the narrow-device lobes. Gate
        # endcaps share the active boundary intentionally and are checked above.
        for p in poly:
            for a in active:
                if not intersection(p, a):
                    require(distance2(p, a) >= self.units(self.by_id['POLY.5']) ** 2, 'POLY.5')
        diffusions = list(active)
        for gate in gates:
            diffusions = [part for a in diffusions for part in subtract(a, gate)]
        regions = sorted(components(diffusions), key=lambda group: min(r.x1 for r in group))
        require(len(regions) == parameters['NF'] + 1, 'DIFFUSION_COUNT')
        active_cuts, poly_cuts = [], []
        for cut in cuts:
            require((cut.x2 - cut.x1, cut.y2 - cut.y1) == (self.units(self.by_id['CONTACT.1']),) * 2, 'CONTACT.1')
            on_active = any(self.covers(a, cut) for a in active)
            on_poly = any(self.covers(p, cut) for p in poly)
            require(on_active != on_poly, 'CONTACT.3')
            if on_active:
                require(any(self.covers(a, cut, self.units(self.by_id['CONTACT.4'])) for a in active), 'CONTACT.4')
            if on_poly:
                require(any(self.covers(p, cut, self.units(self.by_id['CONTACT.5'])) for p in poly), 'CONTACT.5')
            (active_cuts if on_active else poly_cuts).append(cut)
            require(any(self.covers(m, cut, self.units(self.by_id['METAL1.3']), opposite=True) for m in metal), 'METAL1.3')
            for gate in gates:
                rule = 'CONTACT.6' if on_active else 'CONTACT.7'
                require(distance2(cut, gate) >= self.units(self.by_id[rule]) ** 2, rule)
        require(bool(poly_cuts), 'GATE_CONTACT')
        for group in regions:
            require(any(any(self.covers(a, c) for a in group) for c in active_cuts), 'DIFFUSION_CONTACT')
        # Read all applicable width/space rules, including conditional M1 tiers.
        for rule in self.rules:
            names = rule['layers']
            items = [r for n in names for r in grouped.get(n, [])]
            if rule['kind'] == 'width':
                require(all(min(r.x2 - r.x1, r.y2 - r.y1) >= self.units(rule) for r in items), rule['id'])
            if rule['kind'] in ('space', 'wide_space') and not rule.get('relative_to'):
                for a, b in itertools.combinations(items, 2):
                    if distance2(a, b) == 0:
                        # Connected overlaps/edges are not spaces. Contacts and
                        # separate M1 accesses must remain separate.
                        require(names[0] not in ('contact', 'metal1'), rule['id'])
                        continue
                    if rule['kind'] == 'wide_space':
                        cond = rule['conditions']
                        width = Fraction(str(cond['width_gt_nm'])) / self.dbu
                        run = Fraction(str(cond['length_gt_nm'])) / self.dbu
                        if not any(min(r.x2-r.x1, r.y2-r.y1) > width and max(r.x2-r.x1, r.y2-r.y1) > run for r in (a, b)):
                            continue
                    require(distance2(a, b) >= self.units(rule) ** 2, rule['id'])
        for a in active:
            require(any(self.covers(parent, a, self.units(self.by_id['ACTIVE.3'])) for parent in well), 'ACTIVE.3')
            require(any(self.covers(parent, a) for parent in implants), 'IMPLANT_COVERAGE')
        for gate in gates:
            require(any(self.covers(parent, gate, self.units(self.by_id['IMPLANT.1'])) for parent in implants), 'IMPLANT.1')
        for c in active_cuts:
            require(any(self.covers(parent, c, self.units(self.by_id['IMPLANT.2'])) for parent in implants), 'IMPLANT.2')
        for marker in grouped.get('vtg', []):
            require(any(self.covers(parent, marker) for parent in well), 'VT.1')
        require(all(any(self.covers(marker, g) for marker in grouped.get('vtg', [])) for g in gates), 'VTG_REQUIRED')
        require(set(geometry.terminals) == {t['name'] for t in contract['terminals']}, 'TERMINALS')
        for terminal in contract['terminals']:
            accesses = geometry.terminals.get(terminal['name'], ())
            require(bool(accesses) and all(a in grouped.get(terminal['layer'], []) for a in accesses), 'TERMINAL_LAYER')
        for i, group in enumerate(regions):
            name = 'S' if i % 2 == 0 else 'D'
            region_cuts = [c for c in active_cuts if any(self.covers(a, c) for a in group)]
            require(any(any(self.covers(m, c) for m in geometry.terminals.get(name, ())) for c in region_cuts), 'TERMINAL_SD')
        require(all(any(self.covers(m, c) for m in geometry.terminals.get('G', ())) for c in poly_cuts), 'TERMINAL_G')
        require(len(geometry.terminals.get('S', ())) + len(geometry.terminals.get('D', ())) == len(regions), 'TERMINAL_COUNT')
        return sorted(set(errors))


def sample_points():
    # Eight corners, 27 regular interior points and 50 random points per device.
    corners = list(itertools.product((90, 20000), (50, 20000), (1, 64)))
    regular = list(itertools.product((5000, 10000, 15000), (5000, 10000, 15000), (16, 32, 48)))
    rng = random.Random(45110)
    random_points = [(rng.randrange(36, 8001) * 2.5, rng.randrange(20, 8001) * 2.5, rng.randrange(1, 65)) for _ in range(50)]
    return points(corners, regular, random_points)


class MOSGeometryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.oracle = MOSOracle()

    def test_range_geometry(self):
        for device in ('nfet_core', 'pfet_core'):
            for w, length, nf in sample_points():
                p = dict(W=w, L=length, NF=nf, M=1)
                with self.subTest(device=device, **p):
                    self.assertEqual(self.oracle.violations(mos(device, **p), device, p), [])

    def test_contract_ranges(self):
        for device in ('nfet_core', 'pfet_core'):
            contract = json.loads((ROOT / f'devices/{device}.json').read_text())
            expected = {'W': (90, 20000), 'L': (50, 20000), 'NF': (1, 64), 'M': (1, 100)}
            self.assertEqual(set(contract['parameters']), set(expected))
            for name, bounds in expected.items():
                spec = contract['parameters'][name]
                self.assertEqual((spec['min'], spec['max']), bounds)
            self.assertEqual(contract['spice_model'], device)

    def test_multiplier(self):
        for device in ('nfet_core', 'pfet_core'):
            self.assertEqual(mos(device, W=90, L=50, NF=64, M=1), mos(device, W=90, L=50, NF=64, M=100))

    def test_fail_closed(self):
        for device in ('nfet_core', 'pfet_core'):
            for key, values in {'W': (87.5, 20002.5, 91), 'L': (47.5, 20002.5, 51), 'NF': (0, 65, 1.5), 'M': (0, 101, 1.5)}.items():
                for value in values + (True, None, '1', float('nan'), float('inf')):
                    p = dict(W=90, L=50, NF=1, M=1)
                    p[key] = value
                    with self.subTest(device=device, key=key, value=value), self.assertRaises(ValueError):
                        mos(device, **p)
        with self.assertRaises(ValueError):
            mos('unknown', W=90, L=50, NF=1, M=1)
        with self.assertRaises(TypeError):
            nfet_core(W=90, L=50, NF=1, M=1, extra=1)
        self.assertEqual(nfet_core(W=90, L=50, NF=1, M=1), mos('nfet_core', W=90, L=50, NF=1, M=1))
        self.assertEqual(pfet_core(W=90, L=50, NF=1, M=1), mos('pfet_core', W=90, L=50, NF=1, M=1))

    def test_negative_controls(self):
        p = dict(W=90, L=50, NF=2, M=1)
        original = pfet_core(**p)
        names = self.oracle.names
        grid = self.oracle.grid
        for mutation, expected in [('extension', 'POLY.3'), ('spacing', 'CONTACT.6'), ('cut_size', 'CONTACT.1'), ('well', 'ACTIVE.3')]:
            shapes = list(original.rectangles)
            if mutation == 'extension':
                i = next(i for i, r in enumerate(shapes) if names[r.layer, r.datatype] == 'poly')
                shapes[i] = replace(shapes[i], y1=shapes[i].y1 + grid)
            elif mutation in ('spacing', 'cut_size'):
                i = next(i for i, r in enumerate(shapes) if names[r.layer, r.datatype] == 'contact')
                if mutation == 'cut_size':
                    shapes[i] = replace(shapes[i], x2=shapes[i].x2-grid)
                else:
                    gate = next(r for r in shapes if names[r.layer, r.datatype] == 'poly')
                    # Keep size fixed; move the cut to one grid inside CONTACT.6.
                    x2 = gate.x1 - self.oracle.units(self.oracle.by_id['CONTACT.6']) + grid
                    shapes[i] = replace(shapes[i], x1=x2-(shapes[i].x2-shapes[i].x1), x2=x2)
            else:
                shapes = [r for r in shapes if names[r.layer, r.datatype] != 'nwell']
            with self.subTest(mutation=mutation):
                self.assertIn(expected, self.oracle.violations(replace(original, rectangles=tuple(shapes)), 'pfet_core', p))

    def test_tech_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in ('tech', 'devices'):
                shutil.copytree(ROOT / folder, root / folder)
            p = dict(W=90, L=50, NF=2, M=1)
            original = nfet_core(**p)
            path = root / 'tech/rules.json'
            data = json.loads(path.read_text())
            for rule in data['rules']:
                if rule['id'] == 'POLY.3':
                    rule['value'] += 5
            path.write_text(json.dumps(data))
            changed = nfet_core(root=root, **p)
            self.assertNotEqual(original.rectangles, changed.rectangles)
            self.assertEqual(MOSOracle(root).violations(changed, 'nfet_core', p), [])
            self.assertIn('POLY.3', MOSOracle(root).violations(original, 'nfet_core', p))


class LayoutOracle(MOSOracle):
    """Check actual copy cores, array spacing and three routed electrical nets.

    Sweeps make the M=100/NF=64 corners practical without subsampling shapes.
    Cores must be identical translations; the existing rule oracle checks one
    representative core, while all shapes, copies, vias and nets are checked.
    """
    def violations(self, geometry, device, parameters, dummies=False):
        if parameters['M'] <= 2:
            return self._adjacent_violations(geometry,device,parameters,dummies)
        # Prove exact repetition of every non-shared rectangle (including
        # routing stems/vias) before reducing repeated rule/graph work. With
        # disjoint copy bounding boxes, more distant copies can only be farther
        # apart than adjacent ones. The three shared buses are solid rectangles
        # of fixed minimum width; their full endpoints are retained by trimming
        # exactly the proven repeat distance. This is not shape subsampling.
        names=self.names
        body='pwell' if device=='nfet_core' else 'nwell'
        implant='nimplant' if device=='nfet_core' else 'pimplant'
        active=sorted((r for r in geometry.rectangles if names.get((r.layer,r.datatype))=='active'),key=lambda r:r.x1)
        spans=[]
        for r in active:
            if not spans or r.x1 > spans[-1][1]: spans.append([r.x1,r.x2])
            else: spans[-1][1]=max(spans[-1][1],r.x2)
        m=parameters['M']
        if len(spans)!=m: return ['COPY_COUNT']
        origins=[a for a,b in spans]
        pitch=origins[1]-origins[0]
        if any(b-a!=pitch for a,b in zip(origins,origins[1:])) or len({b-a for a,b in spans})!=1:
            return ['COPY_PITCH']
        width=spans[0][1]-spans[0][0]
        shared=[r for r in geometry.rectangles if names.get((r.layer,r.datatype)) in (body,implant)]
        if len(shared)!=2 or {names[r.layer,r.datatype] for r in shared}!={body,implant}: return ['SHARED_BODY']
        for name in ('S','G'):
            pads=geometry.terminals.get(name,())
            if len(pads)!=1 or geometry.rectangles.count(pads[0])!=1: return ['TERMINAL_LAYER']
            if pads[0].y2-pads[0].y1!=self.units(self.by_id['METAL1.1']): return ['BUS_WIDTH']
            shared.extend(pads)
        low=geometry.terminals['S'][0].y1
        drain_bus=[r for r in geometry.rectangles if names.get((r.layer,r.datatype))=='metal2'
                   and r.y1==low and r.y2-r.y1==self.units(self.by_id['METAL2.1'])]
        if len(drain_bus)!=1: return ['DRAIN_BUS']
        shared.extend(drain_bus)
        shared_set=set(shared)
        copies=[[] for _ in range(m)]
        for r in geometry.rectangles:
            if any(type(v) is not int or v % self.grid for v in (r.x1,r.y1,r.x2,r.y2)): return ['GRID.1']
            if r.x1>=r.x2 or r.y1>=r.y2: return ['AREA']
            if r in shared_set: continue
            j=(r.x1+r.x2-2*origins[0]-width+pitch)//(2*pitch)
            if not 0<=j<m: return ['COPY_GEOMETRY']
            copies[j].append(r)
        def key(r,x): return (r.layer,r.datatype,r.x1-x,r.y1,r.x2-x,r.y2)
        from collections import Counter
        first=Counter(key(r,origins[0]) for r in copies[0])
        if not first or any(Counter(key(r,origins[j]) for r in group)!=first for j,group in enumerate(copies)):
            return ['COPY_GEOMETRY']
        if max(r.x2 for r in copies[0])-min(r.x1 for r in copies[0])>pitch: return ['COPY_PITCH']
        trim=origins[-1]-origins[1]
        shortened={r:replace(r,x2=r.x2-trim) for r in shared}
        terminals={k:tuple(shortened.get(r,r) for r in pads) for k,pads in geometry.terminals.items()}
        reduced=replace(geometry,rectangles=tuple(copies[0]+copies[1]+list(shortened.values())),terminals=terminals)
        return self._adjacent_violations(reduced,device,dict(parameters,M=2),dummies)

    def _adjacent_violations(self, geometry, device, parameters, dummies=False):
        errors, grouped = set(), {}
        def require(value, rule):
            if not value: errors.add(rule)
        for r in geometry.rectangles:
            name = self.names.get((r.layer,r.datatype))
            require(name is not None,'LAYER')
            grouped.setdefault(name,[]).append(r)
            require(all(type(v) is int and v % self.grid == 0 for v in (r.x1,r.y1,r.x2,r.y2)), 'GRID.1')
            require(r.x1 < r.x2 and r.y1 < r.y2,'AREA')
        body = 'pwell' if device=='nfet_core' else 'nwell'
        implant = 'nimplant' if device=='nfet_core' else 'pimplant'
        require(set(grouped)=={'active','poly','contact','metal1','metal2','via1','vtg',body,implant}, 'LAYERS')
        require(len(grouped.get(body,[]))==len(grouped.get(implant,[]))==1, 'SHARED_BODY')
        active = grouped.get('active',[])
        # Active x components have a genuine gap; every finger group is one.
        core_active = []
        for r in sorted(active,key=lambda r:r.x1):
            if not core_active or r.x1 > max(a.x2 for a in core_active[-1]): core_active.append([])
            core_active[-1].append(r)
        require(len(core_active)==parameters['M'],'COPY_COUNT')
        origins=[min(r.x1 for r in group) for group in core_active]
        edges=[max(r.x2 for r in group) for group in core_active]
        if len(origins)>1:
            pitches=[b-a for a,b in zip(origins,origins[1:])]
            require(len(set(pitches))==1,'COPY_PITCH')
        for layer in (body,implant):
            parents=grouped.get(layer,[])
            margin=self.units(self.by_id['ACTIVE.3']) if layer==body else 0
            require(all(covering_indices(parents,active,margin).values()),'ACTIVE.3' if layer==body else 'IMPLANT_COVERAGE')
        for rule in self.rules:
            items=[r for name in rule['layers'] for r in grouped.get(name,[])]
            if rule['kind']=='width':
                require(all(min(r.x2-r.x1,r.y2-r.y1)>=self.units(rule) for r in items),rule['id'])
            if rule['kind']=='cut_size':
                require(all((r.x2-r.x1,r.y2-r.y1)==(self.units(rule),)*2 for r in items),rule['id'])
            if rule['kind'] in ('space','wide_space') and not rule.get('relative_to'):
                spacing=self.units(rule)
                for i,j in nearby_pairs(items,spacing):
                    a,b=items[i],items[j]
                    if rule['kind']=='wide_space':
                        cond=rule['conditions']
                        if not any(min(r.x2-r.x1,r.y2-r.y1)*self.dbu>cond['width_gt_nm']
                                   and max(r.x2-r.x1,r.y2-r.y1)*self.dbu>cond['length_gt_nm'] for r in (a,b)):
                            continue
                    zero_ok=not any(n in ('contact','via1') for n in rule['layers'])
                    require((zero_ok and distance2(a,b)==0) or distance2(a,b)>=spacing*spacing,rule['id'])
        # All conductor rectangles form one graph. Vias join layer components;
        # contacts identify alternating diffusions and the real/dummy gates.
        metal1,metal2=grouped.get('metal1',[]),grouped.get('metal2',[])
        metals=metal1+metal2
        m1ids,m2ids=connected_indices(metal1),connected_indices(metal2)
        parents=list(range(len(metals)))
        def find(i):
            while parents[i]!=i:
                parents[i]=parents[parents[i]]; i=parents[i]
            return i
        def join(i,j): parents[find(j)]=find(i)
        for i,root in enumerate(m1ids): join(i,root)
        for i,root in enumerate(m2ids): join(i+len(metal1),root+len(metal1))
        vias=grouped.get('via1',[])
        via1=covering_indices(metal1,vias,self.units(self.by_id['METAL1.4']),True)
        via2=covering_indices(metal2,vias,self.units(self.by_id['METAL2.3']),True)
        require(all(via1.values()) and all(via2.values()),'VIA_ENCLOSURE')
        for i in range(len(vias)):
            for a in via1[i]:
                for b in via2[i]: join(a,b+len(metal1))
        terminals={}
        for key in ('S','D','G'):
            pads=geometry.terminals.get(key,())
            require(len(pads)==1 and pads[0] in metal1,'TERMINAL_LAYER')
            if pads and pads[0] in metal1: terminals[key]=find(metal1.index(pads[0]))
        require(len(set(terminals.values()))==3,'PARALLEL_NETS')
        require(set(find(i) for i in range(len(metals)))==set(terminals.values()),'FLOATING_METAL')
        require(geometry.terminals.get('B')==tuple(grouped.get(body,[])),'BODY_TERMINAL')
        cuts=grouped.get('contact',[])
        ac=covering_indices(active,cuts,self.units(self.by_id['CONTACT.4']))
        pc=covering_indices(grouped.get('poly',[]),cuts,self.units(self.by_id['CONTACT.5']))
        mc=covering_indices(metal1,cuts,self.units(self.by_id['METAL1.3']),True)
        ic=covering_indices(grouped.get(implant,[]),cuts,self.units(self.by_id['IMPLANT.2']))
        require(all(mc.values()),'METAL1.3')
        cut_cores=[[] for _ in core_active]
        dummy_cuts=[]
        for i,c in enumerate(cuts):
            require(bool(ac[i]) != bool(pc[i]),'CONTACT.3')
            if ac[i]: require(bool(ic[i]),'IMPLANT.2')
            group=bisect_right(origins,c.x1)-1
            if group>=0 and c.x2<=edges[group]: cut_cores[group].append(i)
            else: dummy_cuts.append(i)
        require(len(dummy_cuts)==(2*parameters['M'] if dummies else 0),'DUMMY_COUNT')
        for i in dummy_cuts:
            require(bool(pc[i]) and all(find(m)==terminals.get('S') for m in mc[i]),'DUMMY_SOURCE')
        poly=grouped.get('poly',[])
        poly_cuts=covering_indices(poly,cuts)
        poly_components=connected_indices(poly)
        nets={}
        for i,indices in poly_cuts.items():
            for j in indices:
                nets.setdefault(poly_components[j],set()).update(find(m) for m in mc[i])
        require(all(len(nets.get(c,set()))==1 for c in set(poly_components)),'POLY_CONNECTED')
        cores=[]
        # Assign poly/marker shapes to cores once; dummy field poly is outside.
        poly_by_core=[[] for _ in core_active]; marks=[[] for _ in core_active]; field=[]
        for key,target in (('poly',poly_by_core),('vtg',marks)):
            for r in grouped.get(key,[]):
                i=bisect_right(origins,r.x1)-1
                if i>=0 and r.x2<=edges[i]: target[i].append(r)
                elif key=='poly': field.append(r)
        pad_width=self.units(self.by_id['CONTACT.1'])+2*self.units(self.by_id['METAL1.3'])
        pads=[r for r in metal1 if r.x2-r.x1==r.y2-r.y1==pad_width]
        pad_cuts=covering_indices(pads,cuts,self.units(self.by_id['METAL1.3']))
        for j,group in enumerate(core_active):
            indices=cut_cores[j]
            sd=sorted((i for i in indices if ac[i]),key=lambda i:cuts[i].x1)
            gc=[i for i in indices if pc[i]]
            require(len(sd)==parameters['NF']+1 and len(gc)==1,'CONTACT_COUNT')
            for k,i in enumerate(sd):
                require(bool(mc[i]) and all(find(m)==terminals.get('S' if k%2==0 else 'D') for m in mc[i]),'PARALLEL_NETS')
            for i in gc:
                require(bool(mc[i]) and all(find(m)==terminals.get('G') for m in mc[i]),'PARALLEL_NETS')
            core_pads=[pads[m] for i in indices for m in pad_cuts[i]]
            shapes=group+poly_by_core[j]+[cuts[i] for i in indices]+core_pads+marks[j]
            signature=sorted((r.layer,r.datatype,r.x1-origins[j],r.y1,r.x2-origins[j],r.y2) for r in shapes)
            cores.append(signature)
            if j==0 and sd and gc and all(pad_cuts[i] for i in indices):
                accesses={name:tuple(pads[pad_cuts[i][0]] for i in subset)
                          for name,subset in (('S',sd[::2]),('D',sd[1::2]),('G',gc))}
                accesses['B']=tuple(grouped.get(body,[]))
                core=replace(geometry,rectangles=tuple(shapes+grouped.get(body,[])+grouped.get(implant,[])),terminals=accesses)
                errors.update(super().violations(core,device,parameters))
        require(bool(cores) and all(c==cores[0] for c in cores),'COPY_GEOMETRY')
        # Field dummies remain outside every active component by POLY.5.
        for r in field:
            k=bisect_right(origins,r.x1)
            for j in range(max(0,k-2),min(len(core_active),k+1)):
                require(all(distance2(r,a)>=self.units(self.by_id['POLY.5'])**2 for a in core_active[j]),'POLY.5')
        return sorted(errors)


def layout_points():
    corners=list(itertools.product((90,20000),(50,20000),(1,64),(2,100)))
    regular=[(w,l,nf,(25,50,75)[i%3]) for i,(w,l,nf) in enumerate(itertools.product(
        (5000,10000,15000),(5000,10000,15000),(16,32,48)))]
    rng=random.Random(206045)
    randoms=[(rng.randrange(36,8001)*2.5,rng.randrange(20,8001)*2.5,rng.randrange(1,65),rng.randrange(2,101)) for _ in range(50)]
    counts=[(90,50,1+(m-2)%64,m) for m in range(2,101)]
    return points(corners, regular, randoms, counts)


class MOSLayoutTests(unittest.TestCase):
    def test_drawn_m_range_and_dummies(self):
        oracle=LayoutOracle()
        cases = itertools.product(('nfet_core','pfet_core'), ('off','on'), layout_points())
        for device, dummies, (w,l,nf,m) in shard(cases):
            p=dict(W=w,L=l,NF=nf,M=m)
            with self.subTest(device=device,dummies=dummies,**p):
                geometry=mos(device,**p,drawn_m='on',dummies=dummies)
                self.assertEqual(oracle.violations(geometry,device,p,dummies=='on'),[])

    def test_one_group_dummies_and_default_off(self):
        oracle=LayoutOracle()
        for device in ('nfet_core','pfet_core'):
            for w,l,nf in sample_points():
                p=dict(W=w,L=l,NF=nf,M=1)
                old=mos(device,**p)
                self.assertEqual(old,mos(device,**p,drawn_m='off',dummies='off'))
                self.assertEqual(old,mos(device,**p,drawn_m='on'))
                geometry=mos(device,**p,dummies='on')
                self.assertEqual(oracle.violations(geometry,device,p,True),[])
                self.assertEqual(geometry,mos(device,**dict(p,M=100),dummies='on'))

    def test_every_layout_option_and_multiplier_refusal(self):
        for device in ('nfet_core','pfet_core'):
            p=dict(W=90,L=50,NF=1,M=2)
            for option in ('drawn_m','dummies'):
                for bad in (True,False,None,0,1,1.5,'ON','yes','',[],{}):
                    with self.subTest(option=option,bad=bad),self.assertRaises(ValueError):
                        mos(device,**p,**{option:bad})
            for option in ('off','on'):
                for bad in (0,101,1.5,True,None,float('nan'),float('inf')):
                    with self.assertRaises(ValueError): mos(device,**dict(p,M=bad),drawn_m=option,dummies='on')

    def test_one_grid_short_pitch_and_parallel_short_are_detected(self):
        oracle=LayoutOracle()
        p=dict(W=90,L=50,NF=1,M=2)
        good=mos('nfet_core',**p,drawn_m='on')
        self.assertEqual(oracle.violations(good,'nfet_core',p),[])
        active=[r for r in good.rectangles if (r.layer,r.datatype)==oracle.layers['active']]
        spines=sorted(active,key=lambda r:r.x2-r.x1,reverse=True)[:2]
        left,right=sorted(spines,key=lambda r:r.x1)
        boundary=(left.x2+right.x1)//2
        bad=tuple(replace(r,x1=r.x1-oracle.grid,x2=r.x2-oracle.grid) if r.x1>=boundary else r for r in good.rectangles)
        self.assertIn('METAL1.2',oracle.violations(replace(good,rectangles=bad),'nfet_core',p))
        size=oracle.units(oracle.by_id['CONTACT.1'])+2*oracle.units(oracle.by_id['METAL1.3'])
        pads=[r for r in good.rectangles if (r.layer,r.datatype)==oracle.layers['metal1']
              and r.x2-r.x1==r.y2-r.y1==size and r.y1<=0<r.y2]
        a,b=sorted(pads,key=lambda r:r.x1)[:2]
        short=replace(a,x2=b.x2)
        self.assertIn('PARALLEL_NETS',oracle.violations(replace(good,rectangles=good.rectangles+(short,)),'nfet_core',p))
