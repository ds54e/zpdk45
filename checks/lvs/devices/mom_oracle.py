# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent rectangle-set MOM oracle; integer DBU, no native/deck imports."""
from fractions import Fraction
import json
from generators.pcells.tapvia import ROOT
from generators.pcells.passive import PassiveInputs
from checks.lvs.devices.oracle import inputs, union_area
from checks.lvs.devices.res_oracle import boxes, intersection
from checks.lvs.devices.dio_oracle import components, overlap, touch


def expected_parameters(p):
    _, dbu, _ = inputs()
    value = Fraction(str(p['L'])) / dbu
    if value.denominator != 1:
        raise ValueError('NOT_DBU')
    return dict(bottom=int(p['bottom'][5:]), top=p['top'], fingers=p['fingers'], L_dbu=int(value))


def covered(probe, material):
    return union_area([c for r in material if (c := intersection(probe,r))]) == (probe[2]-probe[0])*(probe[3]-probe[1])


def extracted(rectangles, labels=()):
    names, _, grid = inputs()
    material = {name:boxes(rectangles,pair) for name,pair in names.items()
                if name.startswith(('metal','via')) or name in ('active','poly','momcap')}
    # Labels derive from the actual metal/via graph, independent of references.
    nodes = [(name,r) for name,rs in material.items() if name.startswith(('metal','via')) for r in rs]
    parent = list(range(len(nodes)))
    def root(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]; a = parent[a]
        return a
    stack=json.loads((ROOT/'tech/stack.json').read_text())['rows']
    adjacent={frozenset((stack[k+offset]['layer'],row['via_layer']))
              for k,row in enumerate(stack) if 'via_layer' in row for offset in (-1,1)}
    for a,(la,ra) in enumerate(nodes):
        for b,(lb,rb) in enumerate(nodes[:a]):
            if ((la == lb and touch(ra, rb))
                    or (frozenset((la, lb)) in adjacent and overlap(ra, rb))):
                parent[root(a)] = root(b)
    netnames = {}
    for layer,text,x,y in labels:
        for a,(name,r) in enumerate(nodes):
            if name == layer and r[0] <= x <= r[2] and r[1] <= y <= r[3]:
                netnames.setdefault(root(a),set()).add(text)
    def net(probe,layer):
        hits = {root(a) for a,(name,r) in enumerate(nodes) if name == layer and intersection(probe,r)}
        if len(hits) != 1: raise ValueError('BUS_CONNECTION')
        identity = hits.pop()
        return identity, ','.join(sorted(netnames.get(identity,set()))) or 'UNLABELLED'
    result = []
    for group in components(material['momcap']):
        m = min(r[0] for r in group),min(r[1] for r in group),max(r[2] for r in group),max(r[3] for r in group)
        if union_area(group) != (m[2]-m[0])*(m[3]-m[1]): raise ValueError('NONRECTANGULAR_MARKER')
        if any(intersection(m,r) for name in ('active','poly') for r in material[name]): raise ValueError('MARKER_ACTIVE_POLY')
        if any(v % grid for v in m): raise ValueError('OFF_GRID')
        rows = []; selected = []; extremes = []; terminals = [[],[]]
        contract=json.loads((ROOT/'devices/cap_mom.json').read_text())
        for layer in (n for n in contract['layers'] if n.startswith('metal')):
            index=int(layer[5:]); metal = material[layer]
            pieces = components({c for r in metal if (c := intersection(m,r))})
            if not pieces: continue
            selected.append(index)
            if any(covered(probe,metal) for probe in [(m[0],m[1],m[2],m[1]+1),(m[0],m[3]-1,m[2],m[3])]): raise ValueError('BUS_OVERLAP')
            layer_rows = []
            for fragment in sorted(pieces,key=lambda g:min(r[0] for r in g)):
                b = min(r[0] for r in fragment),min(r[1] for r in fragment),max(r[2] for r in fragment),max(r[3] for r in fragment)
                if union_area(fragment) != (b[2]-b[0])*(b[3]-b[1]): raise ValueError('NONRECTANGULAR_FINGER')
                if any(v % grid for v in b): raise ValueError('OFF_GRID')
                outside = []
                if b[0] == m[0]: outside.append((b[0]-1,b[1],b[0],b[3]))
                if b[2] == m[2]: outside.append((b[2],b[1],b[2]+1,b[3]))
                if any(intersection(probe,r) for probe in outside for r in metal): raise ValueError('OUTSIDE_MARKER')
                sides = ([0] if b[1] == m[1] else [])+([1] if b[3] == m[3] else [])
                if len(sides) != 1: raise ValueError('BUS_CONNECTION')
                side = sides[0]
                probe = (b[0],b[1]-1,b[2],b[1]) if side == 0 else (b[0],b[3],b[2],b[3]+1)
                if not covered(probe,metal): raise ValueError('BUS_CONNECTION')
                terminals[side].append(net(probe,layer))
                layer_rows.append((side,b[3]-b[1])); extremes.append((b[0],b[2]))
            rows.append(layer_rows)
        if not selected: raise ValueError('ORPHAN_MARKER')
        bottom,top = min(selected),max(selected)
        if selected != list(range(bottom,top+1)): raise ValueError('NONCONTIGUOUS_STACK')
        try: resolver = PassiveInputs(__import__('pathlib').Path(__file__).resolve().parents[3], 'metal'+str(bottom),top)
        except ValueError as exc: raise ValueError('UNSUPPORTED_STACK') from exc
        if len({len(row) for row in rows}) != 1: raise ValueError('UNEQUAL_COUNTS')
        lengths = {entry[1] for row in rows for entry in row}
        if len(lengths) != 1: raise ValueError('UNEQUAL_LENGTHS')
        if any(a[0] == b[0] for row in rows for a,b in zip(row,row[1:])): raise ValueError('NOT_ALTERNATING')
        length = lengths.pop(); count = len(rows[0])
        contract = json.loads((resolver.root/'devices/cap_mom.json').read_text())
        for key,value in [('fingers',count),('L',length*resolver.dbu_nm)]:
            bounds = contract['parameters'][key]
            lo,hi,step = (resolver.resolve(bounds[k]) for k in ('min','max','grid'))
            if value % step: raise ValueError('OFF_GRID')
            if not lo <= value <= hi: raise ValueError('OUT_OF_RANGE_'+key.upper())
        gap = resolver.resolve({'mom_minimum':True})/resolver.dbu_nm-max(resolver.value('width','metal'+str(n)) for n in selected)
        if min(e[0] for e in extremes) != m[0] or max(e[1] for e in extremes) != m[2] or m[3]-m[1] != length+gap: raise ValueError('MARKER_EXTENT')
        for n in selected:
            if not all(covered(probe,material['metal'+str(n)]) for probe in [(m[0],m[1]-1,m[2],m[1]),(m[0],m[3],m[2],m[3]+1)]): raise ValueError('OUTSIDE_MARKER')
        if any(len({n for n,label in items}) != 1 for items in terminals): raise ValueError('BUS_CONNECTION')
        result.append(dict(device='cap_mom',bottom=bottom,top=top,fingers=count,L_dbu=length,
                           terminals=dict(zip(('A','B'),[items[0][1] for items in terminals]))))
    return result
