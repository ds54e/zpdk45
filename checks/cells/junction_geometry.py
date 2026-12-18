# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent rectangle integration and labelled conductor connectivity.

No junction bookkeeping from the writer is consumed here. Integer tiles form
active-minus-poly components; boundary edges distinguish gate from isolation.
Contacts connect those components to the union of metal1 and field/gate poly.
"""
from collections import defaultdict
from fractions import Fraction
import re

from generators.pcells.tapvia import Inputs


class GeometryError(ValueError):
    """A drawn terminal cannot be assigned unambiguously."""


def overlap(a, b):
    return max(a[0],b[0]) < min(a[2],b[2]) and max(a[1],b[1]) < min(a[3],b[3])


def touches(a, b):
    return max(a[0],b[0]) <= min(a[2],b[2]) and max(a[1],b[1]) <= min(a[3],b[3])


def components(tiles):
    remaining = set(tiles)
    result = []
    while remaining:
        seed = min(remaining)
        remaining.remove(seed)
        group = {seed}
        todo = [seed]
        while todo:
            x,y = todo.pop()
            for neighbor in ((x-1,y),(x+1,y),(x,y-1),(x,y+1)):
                if neighbor in remaining:
                    remaining.remove(neighbor)
                    group.add(neighbor)
                    todo.append(neighbor)
        result.append(group)
    return result


def measure(cell, *, antenna=False):
    inputs = Inputs()
    def layer(name):
        spec = inputs.layers[name]
        return [(r.x1,r.y1,r.x2,r.y2) for r in cell.rectangles
                if (r.layer,r.datatype) == (spec['gds_layer'],spec['purposes']['drawing'])]
    active,poly,metal,cuts,upper,vias = map(layer, ('active','poly','metal1','contact','metal2','via1'))
    nimplant, nwell = (layer('nimplant'), layer('nwell')) if antenna else ([], [])
    # Merge intersecting active boxes before tiling, independently of templates.
    clusters = []
    for box in active:
        linked = [group for group in clusters if any(touches(box,b) for b in group)]
        clusters = [group for group in clusters if group not in linked]
        clusters.append([box]+[b for group in linked for b in group])
    regions = []
    for cluster_index, boxes in enumerate(clusters):
        crossing = [p for p in poly if any(overlap(p,b) for b in boxes)]
        if not crossing:
            continue  # Body taps have no gate boundary.
        lo = min(b[0] for b in boxes),min(b[1] for b in boxes)
        hi = max(b[2] for b in boxes),max(b[3] for b in boxes)
        edges = boxes+crossing+nimplant+nwell
        xs = sorted({v for b in edges for v in (b[0],b[2]) if lo[0] <= v <= hi[0]})
        ys = sorted({v for b in edges for v in (b[1],b[3]) if lo[1] <= v <= hi[1]})
        def inside(rects,x,y):
            return any(2*b[0] < x < 2*b[2] and 2*b[1] < y < 2*b[3] for b in rects)
        diffusion, gate = set(), set()
        for x in range(len(xs)-1):
            for y in range(len(ys)-1):
                mid = xs[x]+xs[x+1],ys[y]+ys[y+1]
                if inside(boxes,*mid):
                    (gate if inside(crossing,*mid) else diffusion).add((x,y))
        channel = {tile:(cluster_index,index) for index,group in enumerate(components(gate)) for tile in group}
        for group in components(diffusion):
            area = isolation = 0
            gate_edges = defaultdict(int)
            tiles = []
            for x,y in sorted(group):
                dx,dy = xs[x+1]-xs[x],ys[y+1]-ys[y]
                area += dx*dy
                tiles.append((xs[x],ys[y],xs[x+1],ys[y+1]))
                for neighbor,edge in (((x-1,y),dy),((x+1,y),dy),((x,y-1),dx),((x,y+1),dx)):
                    if neighbor in group:
                        continue
                    if neighbor in channel:
                        gate_edges[channel[neighbor]] += edge
                    else:
                        isolation += edge
            if not gate_edges:
                raise GeometryError('Diffusion without a gate: '+cell.name)
            implants = {p for p in 'np' if any(overlap(tile,b) for tile in tiles for b in layer(p+'implant'))}
            if len(implants) != 1:
                raise GeometryError('Ambiguous diffusion polarity: '+cell.name)
            region = dict(area=area,isolation=isolation,gate=sum(gate_edges.values()),
                          gate_edges=dict(gate_edges),polarity=implants.pop(),tiles=tiles)
            if antenna:
                region['antenna_area'] = sum((c-a)*(d-b) for a,b,c,d in tiles
                                            if inside(nimplant,a+c,b+d) and not inside(nwell,a+c,b+d))
            regions.append(region)
    # Union metal and poly on their own layers; contacts bridge these and OD, vias the two metals.
    conductors = [('metal1',b) for b in metal]+[('poly',b) for b in poly]+[('metal2',b) for b in upper]
    base = len(conductors)
    parent = list(range(base+len(regions)))
    def find(index):
        while index != parent[index]:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index
    def join(a,b):
        parent[find(a)] = find(b)
    for index,(kind,box) in enumerate(conductors):
        for other in range(index):
            if kind == conductors[other][0] and touches(box,conductors[other][1]):
                join(index,other)
    for cut,joins in [(c,('metal1','poly')) for c in cuts]+[(c,('metal1','metal2')) for c in vias]:
        attached = [j for j,(kind,box) in enumerate(conductors) if kind in joins and overlap(cut,box)]
        attached += [base+j for j,region in enumerate(regions) if 'poly' in joins
                     if any(overlap(cut,tile) for tile in region['tiles'])]
        for j in attached[1:]:
            join(attached[0],j)
    labels = defaultdict(set)
    for la,dt,net,x,y in cell.labels:
        for j,(kind,box) in enumerate(conductors):
            spec = inputs.layers[kind]
            if (la,dt) == (spec['gds_layer'],spec['purposes'].get('label')) and (
                    box[0] <= x <= box[2] and box[1] <= y <= box[3]):
                labels[find(j)].add(net)
        # A diffusion node without a contact carries its name on the text layer.
        if (la,dt) == (inputs.layers['text']['gds_layer'], inputs.layers['text']['purposes']['drawing']):
            for j,region in enumerate(regions):
                if any(a <= x <= c and b <= y <= d for a,b,c,d in region['tiles']):
                    labels[find(base+j)].add(net)
    for j,region in enumerate(regions):
        names = labels[find(base+j)]
        if len(names) != 1:
            raise GeometryError(f'{cell.name}: diffusion has {len(names)} nets: {sorted(names)}')
        region['net'] = next(iter(names))
        del region['tiles']
    return regions


def drawn_totals(regions):
    result = defaultdict(lambda: dict(area=0,isolation=0,gate=0))
    for region in regions:
        totals = result[region['net'],region['polarity']]
        for key in totals:
            totals[key] += region[key]
    return dict(result)


def transistor_terms(words, *, folded):
    """Require explicit positive finger and instance counts on every cell MOS."""
    terms = dict(word.split('=') for word in words[6:])
    assert len(terms) == len(words[6:]), 'Duplicate transistor parameter'
    for key in ('NF', 'M'):
        count = terms.get(key, '')
        assert re.fullmatch(r'[1-9][0-9]*', count) and (folded or count == '1'), (
            'Unexpected cell multiplicity')
    return terms, int(terms['NF']), int(terms['M'])


def written_totals(text, folded=False):
    """Read exact SI decimals back to DBU, with W as each terminal's gate edge."""
    scale = Inputs().dbu_nm / 10**9
    totals = defaultdict(lambda: dict(area=Fraction(0),isolation=Fraction(0),gate=Fraction(0)))
    names = set()
    for line in text.splitlines():
        words = line.split()
        if not words or not words[0].startswith('M'):
            continue
        assert words[0] not in names, 'Duplicate transistor'
        names.add(words[0])
        terms, _, instances = transistor_terms(words, folded=folded)
        assert {'AS','AD','PS','PD'} <= terms.keys(), 'Missing junction terms'
        # Width and junctions already include NF fingers of one instance.
        assert words[5] in ('nfet_core','pfet_core'), 'Unknown cell model'
        assert terms['W'].endswith('n')
        gate = Fraction(terms['W'][:-1])/Inputs().dbu_nm
        for terminal,net in (('D',words[1]),('S',words[3])):
            area = Fraction(terms['A'+terminal])/scale**2
            perimeter = Fraction(terms['P'+terminal])/scale
            assert area > 0 and perimeter >= gate, 'Invalid junction geometry'
            value = totals[net,words[5][0]]
            value['area'] += instances * area
            value['isolation'] += instances * (perimeter-gate)
            value['gate'] += instances * gate
    return dict(totals)


def compare(cell,text,folded=False):
    regions = measure(cell)
    if sum(len(r['gate_edges']) for r in regions) != 2*len(cell.devices):
        raise GeometryError(cell.name+': missing or extra drawn transistor terminal')
    drawn = drawn_totals(regions)
    written = written_totals(text, folded)
    # Gate-only nets have exactly zero diffusion contribution.
    for _,_,net,_,_ in cell.labels:
        for polarity in 'np':
            drawn.setdefault((net,polarity),dict(area=0,isolation=0,gate=0))
            written.setdefault((net,polarity),dict(area=0,isolation=0,gate=0))
    assert drawn == written, f'{cell.name}: written junction geometry differs from drawing: {written} != {drawn}'
    return regions
