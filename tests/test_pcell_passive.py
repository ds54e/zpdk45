# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent technology-driven geometry checks over all five passive ranges."""
import itertools
import json
import random
import shutil
import tempfile
import sys
import unittest
from dataclasses import replace
from fractions import Fraction
from functools import cache, lru_cache
from pathlib import Path
from types import MappingProxyType, ModuleType
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from generators.pcells import MOSGeometry, cap_mom, dio_np, dio_pn, res_poly, var_nmos
from test_devices import resolve, tap_layers
from test_pcell_tapvia import GeometryOracle
from test_pcell_mos import MOSOracle, intersection, distance2, components


APIS = dict(res_poly=res_poly, cap_mom=cap_mom, var_nmos=var_nmos, dio_np=dio_np, dio_pn=dio_pn)


from checks.pcells.passive.sampling import numeric_specs, resolved_specs, categories, samples as full_samples
from sampling_support import fast


def reuse_passive_cases(test):
    from checks.pcells.passive import cases

    # The unsplit and split jobs draw the same MOM geometries before placing
    # their separate case lists.
    mom = lru_cache(maxsize=None, typed=True)(cases.APIS['cap_mom'])
    test.enterContext(patch.dict(cases.APIS, cap_mom=mom))
    return cache(cases.all_cases)


def samples(name):
    if not fast():
        return full_samples(name)
    rows = full_samples(name)
    selected = []
    for category in categories(name):
        subset = [p for p in rows if all(p[k] == v for k, v in category.items())]
        axes = len(resolved_specs(name, category))
        corners, grid = 2**axes, 3**axes
        selected.extend(subset[:corners] + subset[corners+grid:corners+grid+3])
    return selected



def diode_tap_reach_bound(root=ROOT):
    """Necessary bound only: a centre cannot reach an outside, separated tap.

    Diode/tap implants are coextensive with their active rectangles. Contact
    border affects minimum tap size, not the closest point in the tap region.
    Well enclosure can extend/merge around both regions in the same well;
    adding it to the inter-active gap would incorrectly overstate the bound.
    """
    rules = {r['id']: r for r in json.loads((Path(root)/'tech/rules.json').read_text())['rules']}
    def nm(rule_id):
        rule = rules[rule_id]
        return Fraction(str(rule['value'])) / (1000 if rule['unit'] == 'pm' else 1)
    gap = max(nm('ACTIVE.2'), nm('IMPLANT.4'))
    border = max(nm('CONTACT.4'), nm('IMPLANT.2'))
    reach = nm('PRJ.WELL.TAP.1')
    return dict(gap_nm=gap, reach_nm=reach, max_short_side_not_excluded_nm=2*(reach-gap),
                contact_border_nm=border,
                minimum_tap_side_nm=max(nm('ACTIVE.1'), nm('CONTACT.1')+2*border),
                shared_well_enclosure_nm=nm('ACTIVE.3'), grid_nm=nm('GRID.1'))


def diode_tap_unreachable_samples(name):
    """Exact ordered sample list proven unreachable by the necessary bound."""
    bound = diode_tap_reach_bound()
    def number(value):
        return int(value) if value.denominator == 1 else float(value)
    failed = []
    for index, point in enumerate(samples(name)):
        distance = min(point['W'], point['L'])/2 + bound['gap_nm']
        if distance > bound['reach_nm']:
            failed.append(dict(sample_index=index, W_nm=number(point['W']), L_nm=number(point['L']),
                               center_to_any_tap_lower_bound_nm=number(distance)))
    return failed


class PassiveOracle(GeometryOracle):
    def __init__(self, root=ROOT):
        super().__init__(root)
        self.wide_rules = {layer: [r for r in self.rules
                                  if r['kind'] == 'wide_space' and layer in r['layers']]
                           for layer in self.layers}

    def wide_violations(self, a, b, layer):
        errors = []
        for rule in self.wide_rules[layer]:
            cond = rule['conditions']
            width = Fraction(str(cond['width_gt_nm']))/self.dbu
            run = Fraction(str(cond['length_gt_nm']))/self.dbu
            if any(min(r.x2-r.x1, r.y2-r.y1) > width and max(r.x2-r.x1, r.y2-r.y1) > run
                   for r in (a, b)) and distance2(a, b) < self.units(rule)**2:
                errors.append(rule['id'])
        return errors

    def resistor(self, g, p):
        errors=[]
        def check(ok, rule):
            if not ok: errors.append(rule)
        grouped={}
        for r in g.rectangles:
            name=self.names.get((r.layer,r.datatype)); grouped.setdefault(name,[]).append(r)
            check(all(type(v) is int and not v%self.grid for v in (r.x1,r.y1,r.x2,r.y2)), 'GRID.1')
            check(r.x2>r.x1 and r.y2>r.y1,'AREA')
        check(set(grouped)=={'poly','polyres','contact','metal1'},'LAYERS')
        if any(len(grouped.get(k,[]))!=n for k,n in [('poly',1),('polyres',1),('contact',2),('metal1',2)]): return errors+['COUNT']
        poly=grouped['poly'][0]; marker=grouped['polyres'][0]
        body=intersection(poly,marker)
        check(body is not None and body.x2-body.x1==Fraction(p['L'])/self.dbu and body.y2-body.y1==Fraction(p['W'])/self.dbu,'BODY')
        margin=self.units(self.by_id['PRJ.POLYRES.1'])
        check(poly.y1-marker.y1>=margin and marker.y2-poly.y2>=margin,'PRJ.POLYRES.1')
        for layer in ('poly','polyres','metal1'):
            width=self.lookup('width',layer)
            check(all(min(r.x2-r.x1,r.y2-r.y1)>=width for r in grouped[layer]),'WIDTH_'+layer)
        for c in grouped['contact']:
            check((c.x2-c.x1,c.y2-c.y1)==(self.lookup('cut_size','contact'),)*2,'CONTACT.1')
            check(self.covers(poly,c,self.units(self.by_id['CONTACT.5'])),'CONTACT.5')
            check(distance2(c,marker)>=self.units(self.by_id['PRJ.POLYRES.2'])**2,'PRJ.POLYRES.2')
            check(intersection(c,marker) is None,'PRJ.POLYRES.3')
            check(any(self.covers(m,c,self.units(self.by_id['METAL1.3']),opposite=True) for m in grouped['metal1']),'METAL1.3')
        for layer in ('contact','metal1'):
            for a,b in itertools.combinations(grouped[layer],2):
                check(distance2(a,b)>=self.lookup('space',layer)**2,'SPACE_'+layer)
        check(set(g.terminals)=={'A','B'},'TERMINALS')
        check(all(len(g.terminals.get(n,()))==1 and g.terminals[n][0] in grouped['metal1'] for n in ('A','B')),'ACCESS')
        check(g.terminals.get('A')!=g.terminals.get('B'),'DISTINCT')
        return sorted(set(errors))

    def varactor(self,g,p):
        errors=[]
        nw=[r for r in g.rectangles if (r.layer,r.datatype)==self.layers['nwell']]
        if len(nw)!=1:return ['NWELL']
        bus=g.terminals.get('NW',())
        if len(bus)!=1 or bus[0] not in g.rectangles:return ['NW_ACCESS']
        shapes=[r for r in g.rectangles if r!=bus[0]]
        active=[r for r in shapes if (r.layer,r.datatype)==self.layers['active']]
        cuts=sorted([r for r in shapes if (r.layer,r.datatype)==self.layers['contact'] and any(self.covers(a,r) for a in active)],key=lambda r:r.x1)
        metal=[r for r in shapes if (r.layer,r.datatype)==self.layers['metal1']]
        sd=[next((m for m in metal if self.covers(m,c)),None) for c in cuts]
        if None in sd:return ['SD_CONTACT']
        if not all(self.covers(bus[0],m) for m in sd):errors.append('NW_CONNECTED')
        if len(components([*sd,bus[0]]))!=1:errors.append('NW_CONNECTED')
        gate=g.terminals.get('G',())
        if not gate or distance2(bus[0],gate[0])<self.lookup('space','metal1')**2:errors.append('NW_GATE_SPACE')
        for rule in self.rules:
            if rule['kind']=='wide_space' and 'metal1' in rule['layers']:
                cond=rule['conditions']
                threshold=Fraction(str(cond['width_gt_nm']))/self.dbu
                run=Fraction(str(cond['length_gt_nm']))/self.dbu
                if any(min(r.x2-r.x1,r.y2-r.y1)>threshold and max(r.x2-r.x1,r.y2-r.y1)>run for r in (*bus,*gate)):
                    if any(distance2(bus[0],g)<self.units(rule)**2 for g in gate):errors.append(rule['id'])
        # Interpret the unchanged MOS portion independently with the existing
        # full technology oracle; only body polarity and joined SD differ.
        well=replace(nw[0],layer=self.layers['pwell'][0],datatype=self.layers['pwell'][1])
        shapes=[well if r==nw[0] else r for r in shapes]
        normalized=MOSGeometry(tuple(shapes),MappingProxyType(dict(S=tuple(sd[::2]),D=tuple(sd[1::2]),G=gate,B=(well,))))
        errors+=MOSOracle().violations(normalized,'nfet_core',dict(p,M=1))
        return sorted(set(errors))


    def common(self, geometry, name, p):
        errors = []
        contract = json.loads((ROOT/f'devices/{name}.json').read_text())
        for r in geometry.rectangles:
            layer = self.names.get((r.layer, r.datatype))
            if layer not in contract['layers']:
                errors.append('LAYER')
            if not all(type(v) is int and v % self.grid == 0 for v in (r.x1, r.y1, r.x2, r.y2)):
                errors.append('GRID.1')
            if r.x2 <= r.x1 or r.y2 <= r.y1:
                errors.append('AREA')
        if set(geometry.terminals) != {t['name'] for t in contract['terminals']}:
            errors.append('TERMINALS')
        for terminal in contract['terminals']:
            accesses = geometry.terminals.get(terminal['name'], ())
            layer = terminal.get('layer') or p[terminal['layer_parameter']]
            if not accesses or not all(r in geometry.rectangles and (r.layer, r.datatype) == self.layers[layer] for r in accesses):
                errors.append('TERMINAL_ACCESS')
        return errors

    def annulus(self, rectangles):
        """Certify a four-strip rectangular ring by exact union decomposition.

        Every elementary rectangle of the 3x3 coordinate partition must be
        covered except the central hole. This rejects an opening or any
        alternative topology before the closed-form Euclidean calculation.
        """
        xs = sorted({v for r in rectangles for v in (r.x1, r.x2)})
        ys = sorted({v for r in rectangles for v in (r.y1, r.y2)})
        if len(rectangles) != 4 or len(xs) != 4 or len(ys) != 4:
            raise ValueError('Only a closed rectangular four-side ring is supported')
        for i, (x1, x2) in enumerate(zip(xs, xs[1:])):
            for j, (y1, y2) in enumerate(zip(ys, ys[1:])):
                covered = any(r.x1 <= x1 < x2 <= r.x2 and r.y1 <= y1 < y2 <= r.y2
                              for r in rectangles)
                if covered != ((i, j) != (1, 1)):
                    raise ValueError('Ring has an opening, filled hole or unsupported topology')
        return replace(rectangles[0], x1=xs[1], y1=ys[1], x2=xs[2], y2=ys[2])

    def diode_parts(self, geometry, name):
        grouped = {}
        for r in geometry.rectangles:
            grouped.setdefault(self.names.get((r.layer, r.datatype)), []).append(r)
        kind = 'ptap' if name == 'dio_np' else 'ntap'
        variant = tap_layers(kind, self.layers, self.derived)
        other = tap_layers('ntap' if kind == 'ptap' else 'ptap', self.layers, self.derived)
        expected = {'active', 'contact', 'metal1', variant['well'], variant['implant'], other['implant']}
        if set(grouped) != expected:
            raise ValueError('POLARITY_LAYERS')
        wells = grouped[variant['well']]
        if len(wells) != 1:
            raise ValueError('SHARED_WELL')
        # Classify actual tap regions from tech's active AND well AND implant,
        # not from the rectangle order or generator terminal labels.
        taps = [a for a in grouped['active'] if self.covers(wells[0], a)
                and any(self.covers(i, a) for i in grouped[variant['implant']])]
        junctions = [a for a in grouped['active'] if self.covers(wells[0], a)
                     and any(self.covers(i, a) for i in grouped[other['implant']])]
        if len(junctions) != 1 or len(taps) != 4 or len(grouped['active']) != 5:
            raise ValueError('TAP_KIND')
        return grouped, variant, other, junctions[0], taps

    def exact_tap_reach(self, geometry, name):
        """Exact maximum over the junction of distance to the ring boundary.

        Inside a rectangular hole the nearest tap is the minimum of the
        four perpendicular side distances. The largest attainable x and y
        distances are attained at each axis midpoint clamped to the junction;
        independent axes make the maximum their minimum. No sampling of the
        junction interior or generator reach formula is used.
        """
        _, _, _, junction, taps = self.diode_parts(geometry, name)
        hole = self.annulus(taps)
        if not self.covers(hole, junction):
            raise ValueError('Junction must be inside the ring hole')
        radii = []
        for h1, h2, j1, j2 in ((hole.x1, hole.x2, junction.x1, junction.x2),
                               (hole.y1, hole.y2, junction.y1, junction.y2)):
            midpoint = Fraction(h1+h2, 2)
            at = min(max(midpoint, j1), j2)
            radii.append(min(at-h1, h2-at))
        return min(radii)*self.dbu

    def diode(self, geometry, name, p):
        try:
            grouped, variant, other, junction, taps = self.diode_parts(geometry, name)
            hole = self.annulus(taps)
        except ValueError as error:
            return [str(error), 'DIODE_TOPOLOGY']
        errors = []
        def check(ok, rule):
            if not ok: errors.append(rule)
        dimensions = Fraction(p['W'])/self.dbu, Fraction(p['L'])/self.dbu
        check((junction.x2-junction.x1, junction.y2-junction.y1) == dimensions, 'JUNCTION_AREA')
        check(len(grouped[other['implant']]) == 1 and
              self.covers(grouped[other['implant']][0], junction) and
              self.covers(junction, grouped[other['implant']][0]), 'JUNCTION_AREA')
        check(sorted((r.x1,r.y1,r.x2,r.y2) for r in taps) ==
              sorted((r.x1,r.y1,r.x2,r.y2) for r in grouped[variant['implant']]), 'RING_IMPLANT')
        gaps = (junction.x1-hole.x1, junction.y1-hole.y1,
                hole.x2-junction.x2, hole.y2-junction.y2)
        check(len(set(gaps)) == 1 and gaps[0] == max(self.units(self.by_id[k])
              for k in ('ACTIVE.2','IMPLANT.4')), 'RING_GAP')
        check(all(g >= self.units(self.by_id['ACTIVE.2']) for g in gaps), 'ACTIVE.2')
        check(all(g >= self.units(self.by_id['IMPLANT.4']) for g in gaps), 'IMPLANT.4')
        well = grouped[variant['well']][0]
        check(all(self.covers(well, a, self.units(self.by_id['ACTIVE.3']))
                  for a in grouped['active']), 'ACTIVE.3')
        check(all(min(a.x2-a.x1,a.y2-a.y1) >= self.lookup('width','active')
                  for a in grouped['active']), 'ACTIVE.1')
        for layer in (variant['well'], variant['implant'], other['implant'], 'metal1'):
            check(all(min(r.x2-r.x1,r.y2-r.y1) >= self.lookup('width',layer)
                      for r in grouped[layer]), 'WIDTH_'+layer)
        cuts = grouped['contact']
        check(len(cuts) == 5, 'CONTACT_COUNT')
        border = max(self.units(self.by_id[k]) for k in ('CONTACT.4','IMPLANT.2'))
        check(sum(self.covers(junction, c, border) for c in cuts) == 1, 'JUNCTION_CONTACT')
        # Certify one separately bordered contact on every active side.
        check(all(any(self.covers(a,c,border) for c in cuts) for a in taps), 'RING_CONTACT_SIDES')
        for c in cuts:
            check((c.x2-c.x1,c.y2-c.y1) == (self.lookup('cut_size','contact'),)*2, 'CONTACT.1')
            check(any(self.covers(a,c,self.units(self.by_id['CONTACT.4']))
                      for a in grouped['active']), 'CONTACT.4')
            check(any(self.covers(i,c,self.units(self.by_id['IMPLANT.2']))
                      for layer in (variant['implant'],other['implant']) for i in grouped[layer]), 'IMPLANT.2')
            check(any(self.covers(m,c,self.units(self.by_id['METAL1.3']),opposite=True)
                      for m in grouped['metal1']), 'METAL1.3')
        for a,b in itertools.combinations(cuts,2):
            check(distance2(a,b) >= self.lookup('space','contact')**2, 'CONTACT.2')
        nets = components(grouped['metal1'])
        check(len(nets) == 2, 'AK_SHORT')
        if len(nets) == 2:
            junction_cuts = [c for c in cuts if self.covers(junction,c)]
            own = [net for net in nets if any(self.covers(m,c) for m in net for c in junction_cuts)]
            if len(own) != 1:
                return sorted(set(errors+['JUNCTION_METAL']))
            jm = own[0]
            rm = next(net for net in nets if net != jm)
            try:
                self.annulus(rm)
            except ValueError:
                errors.append('RING_METAL_TOPOLOGY')
            for a in jm:
                for b in rm:
                    check(distance2(a,b) >= self.lookup('space','metal1')**2, 'METAL1.2')
                    errors += self.wide_violations(a,b,'metal1')
            check(all(any(self.covers(m,c) for m in rm) for c in cuts if c not in junction_cuts), 'RING_METAL_CONTACT')
            check(not any(any(distance2(m,c) == 0 for m in jm) and any(distance2(m,c) == 0 for m in rm)
                          for c in cuts), 'CUT_AK_SHORT')
            for terminal, net in (('A',rm if name=='dio_np' else jm),
                                  ('K',jm if name=='dio_np' else rm)):
                check(set(geometry.terminals.get(terminal,())) == set(net), 'TERMINAL_MAPPING')
        try:
            reach = self.exact_tap_reach(geometry,name)
            check(reach <= self.units(self.by_id['PRJ.WELL.TAP.1'])*self.dbu, 'PRJ.WELL.TAP.1')
        except ValueError:
            errors.append('TAP_TOPOLOGY')
        return sorted(set(errors))

    def mom(self, geometry, p):
        errors, grouped = [], {}
        for r in geometry.rectangles:
            grouped.setdefault(self.names.get((r.layer, r.datatype)), []).append(r)
        metals = tuple(range(int(p['bottom'][5:]), int(p['top'])+1))
        count, length = int(p['fingers']), Fraction(p['L'])/self.dbu
        expected = {f'metal{i}' for i in metals} | {f'via{i}' for i in metals[:-1]} | {'momcap'}
        if set(grouped) != expected:
            return ['MOM_LAYERS']
        markers = grouped['momcap']
        if len(markers) != 1:
            return ['MOM_MARKER_COUNT']
        marker = markers[0]
        # Resolve the approved extent from rules independently of the PCell.
        layers = [f'metal{i}' for i in metals]
        widths = {layer: self.lookup('width', layer) for layer in layers}
        spaces = {layer: self.lookup('space', layer) for layer in layers}
        max_width = max(widths.values())
        gap = resolve({'mom_minimum': True}, self.by_id, metals)/self.dbu - max_width
        finger_right = max(count*(widths[layer]+spaces[layer])-spaces[layer] for layer in layers)
        if (marker.x1, marker.y1, marker.x2, marker.y2) != (0, 0, finger_right, length+gap):
            errors.append('MOM_MARKER_EXTENT')
        bus_by_layer = {}
        for layer in layers:
            items = grouped[layer]
            if len(items) != count+2:
                return ['FINGER_COUNT']
            # Buses are uniquely the lowest and highest rectangles in y.
            bottom = min(items, key=lambda r: r.y1)
            top = max(items, key=lambda r: r.y2)
            bus_by_layer[layer] = (bottom, top)
            if any(intersection(marker, bus) is not None for bus in (bottom, top)):
                errors.append('MOM_MARKER_BUS_OVERLAP')
            if marker.y1 != bottom.y2 or marker.y2 != top.y1:
                errors.append('MOM_MARKER_BUS_EDGES')
            fingers = sorted([r for r in items if r not in (bottom, top)], key=lambda r: r.x1)
            if len(fingers) != count:
                return ['FINGER_COUNT']
            width, space = widths[layer], spaces[layer]
            for bus in (bottom, top):
                if min(bus.x2-bus.x1, bus.y2-bus.y1) < width:
                    errors.append('BUS_WIDTH')
            for k, finger in enumerate(fingers):
                if not self.covers(marker, finger):
                    errors.append('MOM_MARKER_FINGER_COVERAGE')
                if (finger.x2-finger.x1, finger.y2-finger.y1) != (width, length):
                    errors.append('FINGER_DIMENSIONS')
                own, other = (bottom, top) if k % 2 == 0 else (top, bottom)
                joins = finger.y1 == own.y2 if k % 2 == 0 else finger.y2 == own.y1
                if not joins or min(finger.x2, own.x2) <= max(finger.x1, own.x1):
                    errors.append('ALTERNATION')
                if distance2(finger, other) < space**2:
                    errors.append('AB_SHORT_OR_SPACE')
                # Independently evaluate every conditional metal-space rule.
                errors += self.wide_violations(finger, other, layer)
            # Ordered, equal-width fingers have no distant-pair overlap if
            # each consecutive x gap is legal. Every finger overlaps the next
            # in y by at least the largest selected rule width.
            for a, b in zip(fingers, fingers[1:]):
                if b.x1-a.x2 != space:
                    errors.append('FINGER_SPACE')
                errors += self.wide_violations(a, b, layer)
                if min(a.y2, b.y2)-max(a.y1, b.y1) < max_width:
                    errors.append('INTERDIGITATION')
            if distance2(bottom, top) < space**2:
                errors.append('AB_BUS_SPACE')
            errors += self.wide_violations(bottom, top, layer)
        for i in metals[:-1]:
            cut_layer = f'via{i}'
            cuts = grouped[cut_layer]
            if len(cuts) != 2:
                return ['VIA_COUNT']
            if any(intersection(marker, cut) is not None for cut in cuts):
                errors.append('MOM_MARKER_VIA_OVERLAP')
            size = self.lookup('cut_size', cut_layer)
            if any((c.x2-c.x1, c.y2-c.y1) != (size, size) for c in cuts):
                errors.append('VIA_SIZE')
            if distance2(*cuts) < self.lookup('space', cut_layer)**2:
                errors.append('VIA_SPACE')
            # Exactly one via array connects A and one B, with no via bridging
            # unlike nets on either landing layer (including shared edges).
            for net_index, cut in enumerate(sorted(cuts, key=lambda r: r.y1)):
                for layer in (f'metal{i}', f'metal{i+1}'):
                    rules = [r for r in self.rules if r['kind'] in ('enclosure', 'enclosure_two_opposite_sides')
                             and layer in r['layers'] and cut_layer in r.get('relative_to', [])]
                    margin = max((self.units(r) for r in rules), default=0)
                    own, other = bus_by_layer[layer][net_index], bus_by_layer[layer][1-net_index]
                    if not self.covers(own, cut, margin):
                        errors.append('VIA_ENCLOSURE')
                    if distance2(other, cut) == 0:
                        errors.append('VIA_AB_SHORT')
        for name, index in (('A', 0), ('B', 1)):
            if geometry.terminals.get(name) != (bus_by_layer[p['bottom']][index],):
                errors.append('BUS_TERMINAL')
        return sorted(set(errors))

    def violations(self, geometry, name, p):
        errors = self.common(geometry, name, p)
        if name == 'res_poly':
            errors += self.resistor(geometry, p)
        elif name == 'var_nmos':
            errors += self.varactor(geometry, p)
        elif name == 'cap_mom':
            errors += self.mom(geometry, p)
        else:
            errors += self.diode(geometry, name, p)
        return sorted(set(errors))


class PassiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.oracle=PassiveOracle()

    def test_ranges(self):
        for name, api in APIS.items():
            for p in samples(name):
                with self.subTest(device=name, **p):
                    self.assertEqual(self.oracle.violations(api(**p), name, p), [])

    def test_mom_marker_negative_controls(self):
        # Exercise every stack and sampled range point, including even/odd
        # finger counts, so no marker fault can hide behind a physical check.
        pair = self.oracle.layers['momcap']
        for p in samples('cap_mom'):
            geometry = cap_mom(**p)
            marker = next(r for r in geometry.rectangles if (r.layer, r.datatype) == pair)
            grid = self.oracle.grid
            for label, mutated, expected in (
                    ('short_x', replace(marker, x2=marker.x2-grid), 'MOM_MARKER_FINGER_COVERAGE'),
                    ('short_y', replace(marker, y2=marker.y2-grid), 'MOM_MARKER_FINGER_COVERAGE'),
                    ('bus_a', replace(marker, y1=marker.y1-grid), 'MOM_MARKER_BUS_OVERLAP'),
                    ('bus_b', replace(marker, y2=marker.y2+grid), 'MOM_MARKER_BUS_OVERLAP'),
                    ('missing', None, 'MOM_LAYERS'),
                    ('wrong_gds', replace(marker, layer=239), 'MOM_LAYERS'),
                    ('wrong_datatype', replace(marker, datatype=1), 'MOM_LAYERS')):
                shapes = tuple(mutated if r == marker else r for r in geometry.rectangles
                               if r != marker or mutated is not None)
                bad = replace(geometry, rectangles=shapes)
                with self.subTest(control=label, **p):
                    errors = self.oracle.violations(bad, 'cap_mom', p)
                    self.assertIn(expected, errors)
            duplicate = replace(geometry, rectangles=geometry.rectangles+(marker,))
            self.assertIn('MOM_MARKER_COUNT', self.oracle.mom(duplicate, p))

    def test_mom_marker_reads_tech_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('tech', 'devices'):
                shutil.copytree(ROOT/name, root/name)
            path = root/'tech/layers.json'
            layers = json.loads(path.read_text())
            next(layer for layer in layers['layers'] if layer['name'] == 'momcap')['gds_layer'] = 132
            path.write_text(json.dumps(layers))
            p = dict(bottom='metal1', top=5, fingers=3, L=1000)
            original = cap_mom(**p)
            changed = cap_mom(**p, root=root)
            old_pair = self.oracle.layers['momcap']
            physical = tuple(r for r in original.rectangles if (r.layer, r.datatype) != old_pair)
            self.assertEqual(changed.rectangles[:-1], physical)
            self.assertEqual(changed.terminals, original.terminals)
            self.assertEqual(changed.rectangles[-1], replace(original.rectangles[-1], layer=132))
            self.assertEqual(PassiveOracle(root).violations(changed, 'cap_mom', p), [])
            # The ID layer is not a GRID.1 rule subject; exact structural grid
            # validation still rejects an off-grid coordinate on every axis.
            for axis in ('x1', 'y1', 'x2', 'y2'):
                marker = original.rectangles[-1]
                off_grid = replace(marker, **{axis: getattr(marker, axis)+1})
                bad = replace(original, rectangles=original.rectangles[:-1]+(off_grid,))
                with self.subTest(axis=axis):
                    self.assertIn('GRID.1', self.oracle.violations(bad, 'cap_mom', p))

    def test_fail_closed(self):
        for name, api in APIS.items():
            for category in categories(name):
                specs = resolved_specs(name, category)
                base = dict(category, **{k: low for k, (_, low, _, _) in specs.items()})
                for key, (kind, low, high, grid) in specs.items():
                    for value in (low-grid, high+grid, low+Fraction(1, 2), True, None, '1', float('nan'), float('inf'), -float('inf')):
                        with self.subTest(device=name, key=key, value=value, **category), self.assertRaises(ValueError):
                            api(**dict(base, **{key: value}))
                with self.assertRaises(TypeError):
                    api(**dict(base, unknown=1))
            with self.assertRaises(TypeError):
                api()
        good = samples('cap_mom')[0]
        for key, values in {'bottom': ('metal0', 'metal5', 'metal6', 'poly', 'metal1,metal3', [1, 3], None, True, float('nan')),
                            'top': (0, 1, 6, 2.5, True, None, '2', float('nan'), float('inf'))}.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    cap_mom(**dict(good, **{key: value}))
        for bottom in range(1, 5):
            for top in range(0, 7):
                if bottom < top <= 5:
                    continue
                with self.subTest(bottom=bottom, top=top), self.assertRaises(ValueError):
                    cap_mom(bottom=f'metal{bottom}', top=top, fingers=2, L=50000)
        # An explicit layer list cannot silently bypass contiguous connections.
        with self.assertRaises(TypeError):
            cap_mom(**dict(good, layers=['metal1', 'metal3']))


    def test_symbolic_source_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for name in ('tech','devices'):
                shutil.copytree(ROOT/name,root/name)
            path=root/'devices/nfet_core.json'
            contract=json.loads(path.read_text())
            contract['parameters']['W']['max']=1000
            path.write_text(json.dumps(contract))
            self.assertTrue(var_nmos(W=1000,L=50,NF=1,root=root).rectangles)
            with self.assertRaises(ValueError):var_nmos(W=1002.5,L=50,NF=1,root=root)
            rules_path = root/'tech/rules.json'
            technology = json.loads(rules_path.read_text())
            metal_rule = next(r for r in technology['rules'] if r['id'] == 'METAL2.1')
            metal_rule['value'] += 5  # a different legal on-grid input, no production rule edit
            rules_path.write_text(json.dumps(technology))
            rules = {r['id']: r for r in technology['rules']}
            minimum = resolve({'mom_minimum': True}, rules, (1, 2))
            p = dict(bottom='metal1', top=2, fingers=2, L=minimum)
            geometry = cap_mom(**p, root=root)
            self.assertEqual(PassiveOracle(root).violations(geometry, 'cap_mom', p), [])
            with self.assertRaises(ValueError):
                cap_mom(**dict(p, L=minimum-Fraction(5, 2)), root=root)


    def test_diode_exact_reach_and_construction_controls(self):
        from generators.pcells.passive import DiodeInputs, _diode_geometry
        inputs = DiodeInputs(ROOT)
        grid = inputs.grid
        high = resolved_specs('dio_np')['W'][2]
        low = resolved_specs('dio_np')['W'][1]
        bound = diode_tap_reach_bound()
        self.assertEqual(high, 39840)
        for name in ('dio_np','dio_pn'):
            for point in samples(name):
                g = APIS[name](**point)
                self.assertLessEqual(self.oracle.exact_tap_reach(g,name), bound['reach_nm'])
            p = dict(W=high,L=100000)
            good = APIS[name](**p)
            self.assertEqual(self.oracle.exact_tap_reach(good,name), high/2+bound['gap_nm'])
            def raw(w=high, gap=None):
                return replace(good,rectangles=_diode_geometry(inputs,name,w/inputs.dbu_nm,
                                     Fraction(p['L'])/inputs.dbu_nm,gap=gap))
            bad_gap = raw(gap=(bound['gap_nm']-bound['grid_nm'])/inputs.dbu_nm)
            self.assertIn('ACTIVE.2',self.oracle.diode(bad_gap,name,p))
            _, variant, other, junction, taps = self.oracle.diode_parts(good,name)
            opened = replace(good,rectangles=tuple(r for r in good.rectangles if r != taps[0]))
            with self.assertRaises(ValueError): self.oracle.exact_tap_reach(opened,name)
            wrong = replace(good,rectangles=tuple(replace(r,layer=self.oracle.layers[other['implant']][0])
                      if (r.layer,r.datatype)==self.oracle.layers[variant['implant']] else r for r in good.rectangles))
            self.assertIn('POLARITY_LAYERS',self.oracle.diode(wrong,name,p))
            oversized = raw(w=high+bound['grid_nm'])
            self.assertGreater(self.oracle.exact_tap_reach(oversized,name),bound['reach_nm'])
            self.assertIn('PRJ.WELL.TAP.1',self.oracle.diode(oversized,name,dict(p,W=high+bound['grid_nm'])))
            # Bridge ring to the junction with a drawn metal shape, independently
            # of terminal metadata, so the union must become one component.
            metals = [r for r in good.rectangles if (r.layer,r.datatype)==self.oracle.layers['metal1']]
            jm = metals[0]; left = min(metals[1:],key=lambda r:r.x1)
            bridge = replace(jm,x1=left.x1,x2=jm.x2)
            short = replace(good,rectangles=good.rectangles+(bridge,))
            self.assertIn('AK_SHORT',self.oracle.diode(short,name,p))
        # A gap with a missing middle segment must be refused even if all four
        # nominal sides are still represented by rectangles.
        point=dict(W=low,L=low);good=dio_np(**point)
        _,_,_,_,taps=self.oracle.diode_parts(good,'dio_np')
        cut = replace(taps[0],x1=taps[0].x1+grid)
        with self.assertRaises(ValueError): self.oracle.annulus([cut,*taps[1:]])

    def test_diode_bound_source_dependency(self):
        from generators.pcells.passive import DiodeInputs
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for name in ('tech','devices'): shutil.copytree(ROOT/name,root/name)
            path=root/'tech/rules.json'; original=json.loads(path.read_text())
            for rule_id,value,expected in (('PRJ.WELL.TAP.1',10000,19840),('ACTIVE.2',100,39800)):
                document=json.loads(json.dumps(original))
                next(r for r in document['rules'] if r['id']==rule_id)['value']=value
                path.write_text(json.dumps(document))
                inputs=DiodeInputs(root)
                self.assertEqual(inputs.resolve({'tap_reach_maximum':True}),expected)
                p=dict(W=expected,L=100000)
                self.assertEqual(PassiveOracle(root).violations(dio_np(**p,root=root),'dio_np',p),[])
                with self.assertRaises(ValueError):dio_np(**dict(p,W=expected+Fraction(5,2)),root=root)
            document=json.loads(json.dumps(original))
            next(r for r in document['rules'] if r['id']=='PRJ.WELL.TAP.1')['value']=100
            path.write_text(json.dumps(document))
            for api in (dio_np,dio_pn):
                with self.assertRaisesRegex(ValueError,'Empty diode range'):api(W=115,L=115,root=root)

    def test_native_harness_registration_and_controls(self):
        from checks.pcells.passive.cases import placement, EXPECTED
        from checks.pcells.passive.verify import classify, exact_sets, density_by_layer, union_area
        from generators.pcells.passive import DiodeInputs
        all_cases = reuse_passive_cases(self)
        inputs=DiodeInputs(ROOT)
        counts={'diode':(130,4,4),'res_var':(148,2,0),'mom':(630,2,0)}
        registered=set()
        for family,expected in counts.items():
            cases=all_cases(family)
            self.assertEqual(tuple(sum(c['kind']==kind for c in cases)
                                   for kind in ('positive','negative','cause')),expected)
            locations,tiling=placement(cases,inputs)
            self.assertEqual(tiling['rows']*tiling['columns'],len(cases))
            self.assertGreater(tiling['clearance_dbu'],inputs.rule('PRJ.WELL.TAP.1'))
            for case,location in zip(cases,locations):
                if case['kind']!='positive':registered.add(case['case_id'])
                dx,dy=location['offset_dbu']
                x1,y1,x2,y2=[v*1000/inputs.dbu_nm for v in location['bbox_um']]
                self.assertTrue(all(x1<r.x1+dx<r.x2+dx<x2 and y1<r.y1+dy<r.y2+dy<y2
                                    for r in case['geometry'].rectangles))
            if family=='diode':
                for case in cases:
                    if case['kind']=='cause':
                        self.assertGreater(self.oracle.exact_tap_reach(case['geometry'],case['device']),20000)
                # Synthetic markers exercise attribution/set checks without
                # importing or pretending to run the KLayout application.
                first=locations[0]
                marker={'rule':'ACTIVE.2','values':['box: (1,1;2,2)']}
                table,density,violations=classify([marker],locations)
                self.assertEqual(table['observed'][first['case_id']],['ACTIVE.2'])
                with self.assertRaises(AssertionError):exact_sets([marker],locations)
                with self.assertRaises(AssertionError):classify([dict(marker,values=['box: (-2,-2;-1,-1)'])],locations)
                # All ten metals are sparse in one isolated first-tile window.
                box=first['bbox_um']; value='box: (%s,%s;%s,%s)'%tuple(float(v) for v in box)
                warnings=[dict(rule='PRJ.DENSITY.1',values=[value]) for _ in range(10)]
                d=density_by_layer(warnings,cases,locations,inputs)
                self.assertEqual(sum(d['per_rule_layer_counts']['PRJ.DENSITY.1'].values()),10)
                with self.assertRaises(AssertionError):density_by_layer(warnings[:-1],cases,locations,inputs)
        self.assertEqual(registered,set(EXPECTED))
        self.assertEqual(union_area([(0,0,10,10),(5,5,15,15)],(0,0,15,15)),175)
        self.assertEqual(union_area([(0,0,10,10),(0,0,10,10)],(5,5,15,15)),25)
        # Split jobs partition the exact same positive index set and controls.
        low=all_cases('mom-low'); high=all_cases('mom-high')
        self.assertEqual(sum(c['kind']=='positive' for c in low),252)
        self.assertEqual(sum(c['kind']=='positive' for c in high),378)
        self.assertFalse({c['case_id'] for c in low}&{c['case_id'] for c in high})
        self.assertEqual({c['case_id'] for c in low+high},
                         {c['case_id'] for c in all_cases('mom')})
        with self.assertRaises(ValueError):all_cases('unknown')

    def test_native_writer_exact_integer_dbu_adapter(self):
        from checks.pcells.passive.cases import FAMILIES, placement, write_layout, _integer_dbu
        from generators.pcells.passive import DiodeInputs
        all_cases = reuse_passive_cases(self)
        inputs=DiodeInputs(ROOT)
        test=self
        for value in (0,5,-5,Fraction(10,1),Fraction(-15,1),20.0):
            encoded=_integer_dbu(value,inputs.grid)
            self.assertIs(type(encoded),int)
            self.assertEqual(Fraction(encoded),Fraction(value))
        for bad in (Fraction(1,2),Fraction(-1,2),1,6,True,False,None,'5',
                    float('nan'),float('inf'),-float('inf')):
            with self.subTest(coordinate=bad),self.assertRaises(ValueError):
                _integer_dbu(bad,inputs.grid)

        def check_writer(cases):
            expected_locations,expected_tiling=placement(cases,inputs)
            expected_boxes=iter((case['case_id'],(r.layer,r.datatype),
                                 tuple(Fraction(v) for v in (r.x1,r.y1,r.x2,r.y2)))
                                for case in cases for r in case['geometry'].rectangles)
            expected_instances=iter((index,tuple(location['offset_dbu']))
                                    for index,location in enumerate(expected_locations,1))
            writes=[]; actual_box_count=0; created=[]
            class Sink:
                def __init__(self,cell,layer):self.cell,self.layer=cell,layer
                def insert(self,box):
                    nonlocal actual_box_count
                    test.assertEqual((self.cell,self.layer,box),next(expected_boxes))
                    actual_box_count+=1
            class Cell:
                def __init__(self,name,index):self.name,self.index=name,index
                def cell_index(self):return self.index
                def shapes(self,layer):return Sink(self.name,layer)
                def insert(self,instance):test.assertEqual(instance,next(expected_instances))
            class Layout:
                def __init__(self):self.cells=[];created.append(self)
                def create_cell(self,name):
                    cell=Cell(name,len(self.cells));self.cells.append(cell);return cell
                def layer(self,layer,datatype):return layer,datatype
                def write(self,path):
                    test.assertIsNone(next(expected_boxes,None))
                    test.assertIsNone(next(expected_instances,None))
                    writes.append(path)
            # Deliberately as strict as the native integer constructors. Without
            # the adapter the Fraction-bearing resistor/MOM controls fail here.
            def integer_constructor(*coordinates):
                if any(type(value) is not int for value in coordinates):
                    raise TypeError('Strict fake native constructor requires Python ints')
                return coordinates
            db=ModuleType('klayout.db')
            db.Layout=Layout;db.Box=integer_constructor;db.Trans=integer_constructor
            db.CellInstArray=lambda index,trans:(index,trans)
            package=ModuleType('klayout');package.__path__=[];package.db=db
            with patch.dict(sys.modules,{'klayout':package,'klayout.db':db}):
                locations,tiling=write_layout(cases,Path('not-written.gds'),inputs)
            test.assertEqual(locations,expected_locations)
            test.assertEqual(tiling,expected_tiling)
            test.assertEqual(actual_box_count,sum(len(c['geometry'].rectangles) for c in cases))
            test.assertEqual(created[0].dbu,float(inputs.dbu_nm/1000))
            test.assertEqual(writes,['not-written.gds'])

        for family in FAMILIES:
            with self.subTest(family=family):check_writer(all_cases(family))
        # The writer must refuse each nonintegral or off-grid rectangle axis,
        # rather than silently rounding before the binding sees the value.
        case=all_cases('diode')[0]
        first=case['geometry'].rectangles[0]
        for axis in ('x1','y1','x2','y2'):
            for delta in (Fraction(1,2),1):
                rectangle=replace(first,**{axis:getattr(first,axis)+delta})
                bad=dict(case,geometry=replace(case['geometry'],rectangles=(rectangle,*case['geometry'].rectangles[1:])))
                with self.subTest(axis=axis,delta=delta),self.assertRaises(ValueError):check_writer([bad])

    def test_varactor_missing_well_rule_entailment(self):
        from checks.pcells.passive.cases import all_cases
        case=next(c for c in all_cases('res_var') if c['case_id']=='N_varactor_nwell')
        good=var_nmos(**case['parameters']); bad=case['geometry']
        layers=json.loads((ROOT/'tech/layers.json').read_text())
        derived={d['name']:d['expression'] for d in layers['derived']}
        well_names=derived['well'].split(' OR ')
        self.assertEqual(set(well_names),{'nwell','pwell'})
        well_pairs={self.oracle.layers[name] for name in well_names}
        vt=next(r for r in self.oracle.rules if r['id']=='VT.1')
        self.assertEqual((vt['kind'],vt['relative_to']),('inside',['well']))
        vt_pairs={self.oracle.layers[name] for name in vt['layers']}
        markers=lambda g:[r for r in g.rectangles if (r.layer,r.datatype) in vt_pairs]
        self.assertTrue(markers(good))
        self.assertEqual(markers(good),markers(bad))
        self.assertTrue(all(r.x1<r.x2 and r.y1<r.y2 for r in markers(bad)))
        self.assertEqual(bad.rectangles,tuple(r for r in good.rectangles
                         if (r.layer,r.datatype)!=self.oracle.layers['nwell']))

        def entailed_well_checks(geometry):
            wells=[r for r in geometry.rectangles if (r.layer,r.datatype) in well_pairs]
            failed=[]
            for rule in self.oracle.rules:
                if rule['kind']=='inside' and rule.get('relative_to')==['well']:
                    subject_names=rule['layers']; margin=0
                elif (rule['kind']=='enclosure' and rule['layers']==['well']
                      and rule.get('relative_to')==['active']):
                    subject_names=rule['relative_to']; margin=self.oracle.units(rule)
                else:continue
                subjects={self.oracle.layers[name] for name in subject_names}
                rectangles=[r for r in geometry.rectangles if (r.layer,r.datatype) in subjects]
                if any(not any(self.oracle.covers(well,r,margin) for well in wells)
                       for r in rectangles):failed.append(rule['id'])
            return sorted(failed)

        self.assertEqual(entailed_well_checks(good),[])
        self.assertFalse(any((r.layer,r.datatype) in well_pairs for r in bad.rectangles))
        self.assertEqual(entailed_well_checks(bad),case['expected'])
        # The former two-ID registration must fail this rule-derived check.
        self.assertNotEqual(entailed_well_checks(bad),['ACTIVE.3','ACTIVE.4'])
        # VT.1 depends on the retained marker, not a hard-coded observation.
        unmarked=replace(bad,rectangles=tuple(r for r in bad.rectangles
                         if (r.layer,r.datatype) not in vt_pairs))
        self.assertEqual(entailed_well_checks(unmarked),['ACTIVE.3','ACTIVE.4'])
        self.assertNotEqual(entailed_well_checks(unmarked),case['expected'])

    def test_declared_ranges(self):
        for name in ('cap_mom', 'dio_np', 'dio_pn'):
            contract = json.loads((ROOT/f'devices/{name}.json').read_text())
            self.assertIn('PROJECT_VALUE', contract['range_policy'])
            if name == 'cap_mom':
                self.assertNotIn('MISSING', contract['range_policy'])
            else:
                self.assertIn('MISSING', contract['range_policy'])
            self.assertNotIn('spice_model', contract)
        mom = json.loads((ROOT/'devices/cap_mom.json').read_text())
        self.assertEqual((mom['parameters']['fingers']['min'], mom['parameters']['fingers']['max']), (2, 128))
        self.assertEqual(mom['parameters']['L']['max'], 50000)
        self.assertEqual(len(categories('cap_mom')), 10)
        for name in ('dio_np', 'dio_pn'):
            contract = json.loads((ROOT/f'devices/{name}.json').read_text())
            self.assertEqual(contract['parameters']['W']['max'], {'tap_reach_maximum': True})
            self.assertEqual(contract['parameters']['L']['max'], 100000)

    def test_negative_controls(self):
        p=dict(W=100,L=500);g=res_poly(**p)
        shapes=list(g.rectangles);idx=next(i for i,r in enumerate(shapes) if (r.layer,r.datatype)==self.oracle.layers['polyres'])
        shapes[idx]=replace(shapes[idx],y1=shapes[idx].y1+self.oracle.grid)
        self.assertIn('PRJ.POLYRES.1',self.oracle.resistor(replace(g,rectangles=tuple(shapes)),p))
        p=dict(W=90,L=50,NF=2);g=var_nmos(**p)
        shapes=tuple(r for r in g.rectangles if (r.layer,r.datatype)!=self.oracle.layers['nwell'])
        self.assertIn('NWELL',self.oracle.varactor(replace(g,rectangles=shapes),p))

        p = samples('dio_np')[0]
        geometry = dio_np(**p)
        bad = tuple(replace(r, layer=self.oracle.layers['pimplant'][0])
                    if (r.layer, r.datatype) == self.oracle.layers['nimplant'] else r for r in geometry.rectangles)
        self.assertIn('POLARITY_LAYERS', self.oracle.violations(replace(geometry, rectangles=bad), 'dio_np', p))
        p = dict(bottom='metal1', top=2, fingers=3, L=1000)
        geometry = cap_mom(**p)
        fingers = [r for r in geometry.rectangles if (r.layer, r.datatype) == self.oracle.layers['metal1']
                   and r.y2-r.y1 == Fraction(p['L'])/self.oracle.dbu]
        finger = sorted(fingers, key=lambda r: r.x1)[1]
        bad = tuple(replace(r, x1=r.x1-self.oracle.grid, x2=r.x2-self.oracle.grid)
                    if r == finger else r for r in geometry.rectangles)
        self.assertIn('FINGER_SPACE', self.oracle.violations(replace(geometry, rectangles=bad), 'cap_mom', p))
        top = max((r for r in geometry.rectangles if (r.layer, r.datatype) == self.oracle.layers['metal1']), key=lambda r: r.y2)
        finger = sorted(fingers, key=lambda r: r.x1)[0]
        bad = tuple(replace(r, y2=top.y1) if r == finger else r for r in geometry.rectangles)
        self.assertIn('AB_SHORT_OR_SPACE', self.oracle.violations(replace(geometry, rectangles=bad), 'cap_mom', p))
