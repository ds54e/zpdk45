# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent rectangle-set oracle; standard library, integer coordinates only."""
from fractions import Fraction
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def inputs(root=ROOT):
    root = Path(root)
    layers = json.loads((root/'tech/layers.json').read_text())
    names = {item['name']: (item['gds_layer'], item['purposes']['drawing']) for item in layers['layers']}
    dbu = Fraction(str(layers['database_unit_nm']['value']))
    rule = next(r for r in json.loads((root/'tech/rules.json').read_text())['rules'] if r['id'] == 'GRID.1')
    step = Fraction(str(rule['value']))/(1000 if rule['unit'] == 'pm' else 1)/dbu
    return names, dbu, int(step)


def union_area(rectangles):
    xs = sorted({v for r in rectangles for v in (r[0],r[2])})
    area = 0
    for x1,x2 in zip(xs,xs[1:]):
        intervals = sorted((r[1],r[3]) for r in rectangles if r[0] <= x1 and r[2] >= x2)
        if not intervals:
            continue
        lo, hi = intervals[0]
        covered = 0
        for a,b in intervals[1:]:
            if a > hi:
                covered += hi-lo
                lo,hi = a,b
            else:
                hi = max(hi,b)
        area += (x2-x1)*(covered+hi-lo)
    return area


def drawn_parameters(rectangles, root=ROOT):
    names, _, _ = inputs(root)
    active = [r for r in rectangles if (r.layer,r.datatype) == names['active']]
    poly = [r for r in rectangles if (r.layer,r.datatype) == names['poly']]
    intersections = set()
    for a in active:
        for p in poly:
            r = max(a.x1,p.x1),max(a.y1,p.y1),min(a.x2,p.x2),min(a.y2,p.y2)
            if r[0]<r[2] and r[1]<r[3]:
                intersections.add(r)
    components = []
    while intersections:
        group = {intersections.pop()}
        pending = True
        while pending:
            pending = False
            for r in tuple(intersections):
                if any(max(r[0],s[0]) <= min(r[2],s[2]) and max(r[1],s[1]) <= min(r[3],s[3]) for s in group):
                    intersections.remove(r); group.add(r); pending = True
        components.append(group)
    dimensions = []
    for group in components:
        x1,y1 = min(r[0] for r in group),min(r[1] for r in group)
        x2,y2 = max(r[2] for r in group),max(r[3] for r in group)
        if union_area(group) != (x2-x1)*(y2-y1):
            raise ValueError('NONRECTANGULAR_GATE')
        # Determine the two full S/D edges independently from the active union.
        probes = [(x1-1,y1,x1,y2),(x2,y1,x2+1,y2),(x1,y1-1,x2,y1),(x1,y2,x2,y2+1)]
        sides = []
        for index,p in enumerate(probes):
            clips = [(max(a.x1,p[0]),max(a.y1,p[1]),min(a.x2,p[2]),min(a.y2,p[3])) for a in active]
            clips = [r for r in clips if r[0]<r[2] and r[1]<r[3]]
            if union_area(clips) == (p[2]-p[0])*(p[3]-p[1]):
                sides.append(index)
        if sides == [0,1]:
            dimensions.append((y2-y1,x2-x1))
        elif sides == [2,3]:
            dimensions.append((x2-x1,y2-y1))
        else:
            raise ValueError('GATE_SD_EDGES')
    if not dimensions or len(set(dimensions)) != 1:
        raise ValueError('AMBIGUOUS_GATE_DIMENSIONS')
    w,length = dimensions[0]
    return dict(W_dbu=w,L_dbu=length,NF=len(dimensions))


def expected_parameters(parameters, root=ROOT):
    _,dbu,_ = inputs(root)
    result = {}
    for key in ('W','L'):
        value = Fraction(str(parameters[key]))/dbu
        if value.denominator != 1:
            raise ValueError('NOT_DBU')
        result[key+'_dbu'] = int(value)
    result['NF'] = parameters['NF']
    return result
