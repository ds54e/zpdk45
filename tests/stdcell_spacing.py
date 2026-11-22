# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Light rectilinear spacing and enclosure checks, without layout tools.

Union boundaries come from rectangle interval sweeps, not the native deck.
All distances/conditions are read from tech/rules.json through Inputs. This
checks geometry, not electrical connectivity, density, antenna or tap reach.
"""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from fractions import Fraction
from math import isqrt

from generators.pcells.tapvia import Inputs, ROOT


def union(intervals):
    out=[]
    for a,b in sorted(intervals):
        if out and a<=out[-1][1]: out[-1]=(out[-1][0],max(b,out[-1][1]))
        else: out.append((a,b))
    return out


def subtract(first, second):
    out=[]
    for a,b in first:
        for c,d in second:
            if a<c<b: out.append((a,c))
            if c<=a<d: a=d
            elif a<c<b: a=d
            if a>=b: break
        if a<b: out.append((a,b))
    return out


def edges(boxes):
    """(axis, coordinate, interval start/end, outward sign) of merged union."""
    result = []
    for axis in (0, 1):
        # Update the occupied intervals only at the ends of each rectangle.
        starts, ends = defaultdict(list), defaultdict(list)
        coordinates = set()
        other_axis = 1 - axis
        for box in boxes:
            start, end = box[axis], box[axis + 2]
            coordinates.update((start, end))
            if start < end:
                interval = (box[other_axis], box[other_axis + 2])
                starts[start].append(interval)
                ends[end].append(interval)
        active = Counter()
        before = []
        for coordinate in sorted(coordinates):
            for interval in ends.get(coordinate, ()):
                active[interval] -= 1
                if not active[interval]:
                    del active[interval]
            active.update(starts.get(coordinate, ()))
            after = union(active.elements())
            result.extend((axis, coordinate, a, b, 1) for a, b in subtract(before, after))
            result.extend((axis, coordinate, a, b, -1) for a, b in subtract(after, before))
            before = after
    return result


class BoxIndex:
    """Return candidates from closed x buckets in their original order."""

    def __init__(self, boxes):
        self.boxes = boxes
        self.buckets = defaultdict(list)
        left = min((min(box[0], box[2]) for box in boxes), default=0)
        right = max((max(box[0], box[2]) for box in boxes), default=0)
        # Bound the number of buckets for long shapes spanning a whole row.
        self.width = int((right - left) // max(1, isqrt(len(boxes)))) + 1
        self.first = int(left // self.width)
        self.last = int(right // self.width)
        for index, box in enumerate(boxes):
            for column in self.columns(box[0], box[2]):
                self.buckets[column].append(index)

    def columns(self, start, end):
        left, right = sorted((start, end))
        first = max(self.first, int(left // self.width))
        last = min(self.last, int(right // self.width))
        return range(first, last + 1)

    def candidates(self, start, end):
        indices = {index for column in self.columns(start, end)
                   for index in self.buckets.get(column, ())}
        return (self.boxes[index] for index in sorted(indices))


def intersections(box, index):
    for other in index.candidates(box[0], box[2]):
        left, bottom = max(box[0], other[0]), max(box[1], other[1])
        right, top = min(box[2], other[2]), min(box[3], other[3])
        if left < right and bottom < top:
            yield left, bottom, right, top


def covered(box, boxes):
    x1,y1,x2,y2=box
    # Rectangles with no interior overlap cannot cover any part of the query.
    # Discarding them also avoids subdividing slabs at irrelevant coordinates.
    boxes=[b for b in boxes if b[0]<x2 and b[2]>x1 and b[1]<y2 and b[3]>y1]
    xs=sorted({x1,x2}|{max(x1,min(x2,b[k])) for b in boxes for k in (0,2)})
    return all(not subtract([(y1,y2)],union((b[1],b[3]) for b in boxes
                   if b[0]<=a and c<=b[2])) for a,c in zip(xs,xs[1:]))


def space(boundary, limit):
    """Facing parallel edges, with Euclidean corner distance and deduplication."""
    if isinstance(limit, Fraction) and limit.denominator == 1:
        limit = int(limit)
    limit_squared = limit * limit
    # Index only facing edges within the strict distance threshold. Keep the
    # original pair order so corner deduplication and findings stay identical.
    groups=defaultdict(list)
    for index,edge in enumerate(boundary):
        groups[edge[0],edge[4]].append((edge[1],index))
    for group in groups.values():
        group.sort()
    result=[]; corners=set()
    for j,a in enumerate(boundary):
        group=groups[a[0],-a[4]]
        if a[4]==1:
            start=bisect_right(group,(a[1],len(boundary)))
            end=bisect_left(group,(a[1]+limit,-1))
        else:
            start=bisect_right(group,(a[1]-limit,len(boundary)))
            end=bisect_left(group,(a[1],-1))
        for k in sorted(index for _,index in group[start:end] if index>j):
            b=boundary[k]
            lo,hi=(a,b) if a[1]<b[1] else (b,a)
            gap=hi[1]-lo[1]
            if not 0<gap<limit or lo[4]!=1: continue
            run=min(lo[3],hi[3])-max(lo[2],hi[2])
            if gap*gap+max(0,-run)**2>=limit_squared: continue
            if run<=0:
                ends=(lo[3],hi[2]) if lo[3]<=hi[2] else (lo[2],hi[3])
                points=tuple(sorted(((lo[1],ends[0]),(hi[1],ends[1])) if a[0]==0
                                    else ((ends[0],lo[1]),(ends[1],hi[1]))))
                if points in corners: continue
                corners.add(points)
            result.append((lo,hi))
    return result


def check(cell):
    i=Inputs(); layers=defaultdict(list)
    names={v['gds_layer']:k for k,v in i.layers.items()}
    for r in cell.rectangles:
        if names[r.layer] not in {'metal1','contact','poly','active','vtg',
                                 'nwell','pwell','nimplant','pimplant'}:
            raise ValueError('Unsupported layer in metal1-only spacing fixture')
        if r.datatype==i.layers[names[r.layer]]['purposes']['drawing']:
            layers[names[r.layer]].append((r.x1,r.y1,r.x2,r.y2))
    layers['well']=layers['nwell']+layers['pwell']
    layers['implant']=layers['nimplant']+layers['pimplant']
    active = BoxIndex(layers['active'])
    layers['gate'] = [gate for box in layers['poly'] for gate in intersections(box, active)]
    boundaries={k:edges(v) for k,v in layers.items()}
    indices = {name: BoxIndex(layers[name]) for name in
               ('poly', 'gate', 'metal1', 'well', 'implant', 'nimplant', 'pimplant')}
    indices['active'] = active

    def covered_by(box, layer):
        return covered(box, indices[layer].candidates(box[0], box[2]))

    findings=[]; tested=[]
    def finding(rule,**kw): findings.append(dict(rule=rule,**kw))
    def spacing(rule,layer):
        tested.append(rule)
        for a,b in space(boundaries.get(layer,[]),i.rule(rule)):
            if rule=='POLY.6':
                # The separate gate spacing rule owns pairs entirely in active.
                if all(any(c[0]<=e[1]<=c[2] and c[1]<=e[2] and e[3]<=c[3]
                           for c in layers['active']) for e in (a,b) if e[0]==0) and a[0]==0:
                    continue
            finding(rule,edges_dbu=[a,b])
    for rule,layer in (('METAL1.2','metal1'),('CONTACT.2','contact'),
                       ('POLY.2','gate'),('POLY.6','poly'),('ACTIVE.2','active'),
                       ('IMPLANT.4','implant'),('WELL.2','well')):
        spacing(rule,layer)
    spacing('WELL.3','well')
    # Disjoint field branches against active. Rectangles crossing active are
    # intentional gate columns; their endcaps are checked below as POLY.3.
    tested.append('POLY.5')
    margin = abs(i.rule('POLY.5'))
    margin_squared = margin ** 2
    # A pair farther apart in x already meets the Euclidean distance limit.
    for p in layers['poly']:
        for a in active.candidates(p[0] - margin, p[2] + margin):
            if max(p[0], a[0]) < min(p[2], a[2]) and max(p[1], a[1]) < min(p[3], a[3]):
                continue
            dx=max(0,a[0]-p[2],p[0]-a[2]); dy=max(0,a[1]-p[3],p[1]-a[3])
            if dx*dx+dy*dy<margin_squared: finding('POLY.5',box_dbu=p,active_dbu=a)
    # Wide spacing: opposite interior boundaries establish local width; the
    # exterior facing edge and projected run then establish the spacing test.
    for rule in i.rules:
        if rule['kind']!='wide_space' or rule['layers']!=['metal1']: continue
        rid=rule['id']; tested.append(rid); cond=rule['conditions']
        width=Fraction(str(cond['width_gt_nm']))/i.dbu_nm
        length=Fraction(str(cond['length_gt_nm']))/i.dbu_nm
        boundary=boundaries['metal1']
        for a,b in space(boundary,i.rule(rid)):
            start=max(a[2],b[2]); end=min(a[3],b[3])
            # Every local-width fragment lies inside this projected interval;
            # their union cannot exceed it or satisfy a strict longer-run rule.
            if end-start<=length: continue
            wide=[]
            for e in (a,b):
                for inner in boundary:
                    if inner[0]!=e[0] or inner[4]==e[4]: continue
                    s=max(start,inner[2]); t=min(end,inner[3])
                    if s>=t: continue
                    if (e[1]-inner[1])*e[4]<=width: continue
                    c,d=sorted((e[1],inner[1]))
                    box=(c,s,d,t) if e[0]==0 else (s,c,t,d)
                    if covered_by(box,'metal1'): wide.append((s,t))
            for s,t in union(wide):
                if t-s>length: finding(rid,edges_dbu=[a,b],run_dbu=[s,t])
    def enclosure(rid,inner,outer,margin=0,axis=None):
        tested.append(rid)
        for b in inner:
            dx=margin if axis in (None,0) else 0
            dy=margin if axis in (None,1) else 0
            expanded=(b[0]-dx,b[1]-dy,b[2]+dx,b[3]+dy)
            if not covered_by(expanded,outer): finding(rid,box_dbu=b)
    contacts=layers['contact']
    for rid,layer in (('CONTACT.4','active'),('CONTACT.5','poly')):
        landed = [b for b in contacts if any(intersections(b, indices[layer]))]
        enclosure(rid,landed,layer,i.rule(rid))
    tested+=['CONTACT.3','METAL1.3','METAL1.4']
    margin = i.rule('METAL1.3')
    for b in contacts:
        if not any(covered_by(b,n) for n in ('active','poly','metal1')):
            finding('CONTACT.3',box_dbu=b)
        if not any(covered_by((b[0]-(margin if axis==0 else 0),b[1]-(margin if axis==1 else 0),
                               b[2]+(margin if axis==0 else 0),b[3]+(margin if axis==1 else 0)),
                              'metal1') for axis in (0,1)):
            finding('METAL1.3',box_dbu=b)
    enclosure('ACTIVE.3',layers['active'],'well',i.rule('ACTIVE.3'))
    enclosure('PRJ.IMPLANT.1',layers['active'],'implant')
    # Implant edges must clear both enclosed and exterior contacts/gates.
    for rid,inner in (('IMPLANT.2',contacts),('IMPLANT.1',layers['gate'])):
        tested.append(rid); margin=i.rule(rid)
        for b in inner:
            expanded=(b[0]-margin,b[1]-margin,b[2]+margin,b[3]+margin)
            for material in ('nimplant','pimplant'):
                if any(intersections(b, indices[material])):
                    if not covered_by(expanded,material): finding(rid,box_dbu=b)
                elif any(intersections(expanded, indices[material])): finding(rid,box_dbu=b)
    # Contact-to-gate separation includes the stronger poly-contact condition.
    for rid in ('CONTACT.6','CONTACT.7'):
        tested.append(rid)
        margin = abs(i.rule(rid))
        margin_squared = margin ** 2
        for b in contacts:
            if rid=='CONTACT.7' and not any(intersections(b, indices['poly'])): continue
            for g in indices['gate'].candidates(b[0] - margin, b[2] + margin):
                dx=max(0,g[0]-b[2],b[0]-g[2]); dy=max(0,g[1]-b[3],b[1]-g[3])
                if dx*dx+dy*dy<margin_squared: finding(rid,box_dbu=b,gate_dbu=g)
    # Endcaps and active enclosure at each rectangular gate crossing.
    for rid in ('POLY.3','POLY.4'):
        tested.append(rid); margin=i.rule(rid)
        for g in layers['gate']:
            box=(g[0],g[1]-margin,g[2],g[3]+margin) if rid=='POLY.3' else (g[0]-margin,g[1],g[2]+margin,g[3])
            if not covered_by(box,'poly' if rid=='POLY.3' else 'active'): finding(rid,box_dbu=g)
    return dict(id=cell.name,counts=dict(Counter(f['rule'] for f in findings)),
                findings=findings,rules=sorted(set(tested)),
                vacuous={'METAL1.4':'No via1 cuts; upper routing layers refused.'})
