# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent integer rectangle oracle; no KLayout or deck imports."""
from fractions import Fraction
from checks.lvs.devices.oracle import inputs, union_area
from checks.lvs.devices.res_oracle import boxes, intersection
from generators.pcells.passive import DiodeInputs


def components(rectangles):
    pending=set(rectangles);result=[]
    while pending:
        group={pending.pop()};changed=True
        while changed:
            changed=False
            for r in tuple(pending):
                if any(touch(r,s) for s in group):
                    pending.remove(r);group.add(r);changed=True
        result.append(group)
    return result


def touch(a, b):
    """Same-layer rectangles join across a shared edge or area."""
    x = min(a[2], b[2]) - max(a[0], b[0])
    y = min(a[3], b[3]) - max(a[1], b[1])
    return (x > 0 and y >= 0) or (x >= 0 and y > 0)


def overlap(a, b):
    return max(a[0], b[0]) < min(a[2], b[2]) and max(a[1], b[1]) < min(a[3], b[3])


def covered(group, material):
    return all(union_area([c for m in material if (c:=intersection(r,m))]) == (r[2]-r[0])*(r[3]-r[1]) for r in group)


def expected_parameters(parameters):
    _,dbu,_=inputs();sides=[]
    for key in ('W','L'):
        v=Fraction(str(parameters[key]))/dbu
        if v.denominator!=1:raise ValueError('NOT_DBU')
        sides.append(int(v))
    return dict(zip(('W_dbu','L_dbu'),sorted(sides)))


def extracted(rectangles,labels=()):
    names,_,grid=inputs();i=DiodeInputs()
    materials={k:boxes(rectangles,v) for k,v in names.items() if k in ('active','poly','nwell','pwell','nimplant','pimplant','contact','metal1')}
    variants={kind:i.tap_layers(tap) for kind,tap in [('dio_np','ptap'),('dio_pn','ntap')]}
    junctions=[]
    taps=[]
    for group in components(materials['active']):
        if any(intersection(a,p) for a in group for p in materials['poly']):continue
        implants=[name for name in ('nimplant','pimplant') if any(intersection(a,b) for a in group for b in materials[name])]
        if not implants:raise ValueError('MISSING_IMPLANT')
        if len(implants)!=1:raise ValueError('BOTH_IMPLANTS')
        if not covered(group,materials[implants[0]]):raise ValueError('PARTIAL_IMPLANT')
        wells=[name for name in ('nwell','pwell') if any(intersection(a,b) for a in group for b in materials[name])]
        if not wells:raise ValueError('OUTSIDE_WELL')
        if len(wells)!=1:raise ValueError('AMBIGUOUS_WELL')
        if not covered(group,materials[wells[0]]):raise ValueError('OUTSIDE_WELL')
        own=next(kind for kind,v in variants.items() if v['well']==wells[0])
        if variants[own]['implant']==implants[0]:taps.append((group,wells[0]));continue
        x1,y1=min(r[0] for r in group),min(r[1] for r in group)
        x2,y2=max(r[2] for r in group),max(r[3] for r in group)
        if union_area(group)!=(x2-x1)*(y2-y1):raise ValueError('NONRECTANGULAR_JUNCTION')
        if any(v%grid for v in (x1,y1,x2,y2)):raise ValueError('OFF_GRID')
        w,length=x2-x1,y2-y1
        contract=__import__('json').loads((i.root/'devices'/(own+'.json')).read_text())
        bounds={k:tuple(i.resolve(p[b])/i.dbu_nm for b in ('min','max')) for k,p in contract['parameters'].items()}
        if not any(all(bounds[k][0]<=v<=bounds[k][1] for k,v in zip(('W','L'),pair)) for pair in [(w,length),(length,w)]):raise ValueError('OUT_OF_RANGE')
        junctions.append((own,group,wells[0],sorted((w,length))))
    # Independently connect rectangle nodes. Wells contact only same-type tap
    # active. Junction implants never supply an implicit well connection.
    nodes=[(layer,r) for layer in ('active','contact','metal1','nwell','pwell') for r in materials[layer]]
    parent=list(range(len(nodes)))
    def root(a):
        while parent[a]!=a:parent[a]=parent[parent[a]];a=parent[a]
        return a
    def join(a,b):parent[root(a)]=root(b)
    for a,(la,ra) in enumerate(nodes):
        for b,(lb,rb) in enumerate(nodes[:a]):
            if la == lb:
                if touch(ra, rb):
                    join(a, b)
                continue
            if not overlap(ra, rb):
                continue
            cut={la,lb} in ({'active','contact'},{'metal1','contact'})
            body=False
            for group,well in taps:
                if {la,lb}=={'active',well} and ((ra in group if la=='active' else rb in group)):body=True
            if cut or body:join(a,b)
    netnames={}
    for layer,text,x,y in labels:
        touched={root(n) for n,(l,r) in enumerate(nodes) if l==layer and r[0]<=x<=r[2] and r[1]<=y<=r[3]}
        for n in touched:netnames.setdefault(n,set()).add(text)
    def net(group,layer):
        hits={root(n) for n,(l,r) in enumerate(nodes) if l==layer and any(intersection(r,a) for a in group)}
        nameset=set().union(*(netnames.get(n,set()) for n in hits)) if hits else set()
        return ','.join(sorted(nameset)) if nameset else 'UNLABELLED'
    result=[]
    for kind,group,well,sides in junctions:
        j=net(group,'active');body=net(group,well)
        terminals=dict(A=body,K=j) if kind=='dio_np' else dict(A=j,K=body)
        result.append(dict(device=kind,W_dbu=sides[0],L_dbu=sides[1],terminals=terminals))
    return result
