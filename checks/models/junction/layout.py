# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent union, subtraction, connectivity and edge integration of PCell rectangles."""
from pathlib import Path
from generators.pcells.tapvia import Inputs
from generators.pcells.mos import mos
ROOT = Path(__file__).resolve().parents[3]

def measure(device, w, nf, *, length=50, root=ROOT, lengthen=False):
    inputs=Inputs(root)
    drawn=mos(device,W=w,L=length,NF=nf,M=1,root=root)
    def layer(name):
        spec=inputs.layers[name]
        return [r for r in drawn.rectangles if (r.layer,r.datatype)==(spec['gds_layer'],spec['purposes']['drawing'])]
    active,poly=layer('active'),layer('poly')
    if lengthen:
        # Extend only the left outer diffusion by 10% of its drawn length.
        from dataclasses import replace
        end = min(r.x1 for r in poly if r.y1 <= 0 < r.y2)-active[0].x1
        active[0] = replace(active[0], x1=active[0].x1-end/10)
    xs=sorted({x for r in active+poly for x in (r.x1,r.x2)})
    ys=sorted({y for r in active+poly for y in (r.y1,r.y2)})
    def inside(rects,x,y):
        return any(r.x1<x<r.x2 and r.y1<y<r.y2 for r in rects)
    diffusion=set(); gate=set()
    for i,(x1,x2) in enumerate(zip(xs,xs[1:])):
        for j,(y1,y2) in enumerate(zip(ys,ys[1:])):
            x,y=(x1+x2)/2,(y1+y2)/2
            if inside(poly,x,y):gate.add((i,j))
            if inside(active,x,y) and not inside(poly,x,y):diffusion.add((i,j))
    groups=[]
    while diffusion:
        seed=min(diffusion); diffusion.remove(seed)
        group={seed}; todo=[seed]
        while todo:
            i,j=todo.pop()
            for n in ((i-1,j),(i+1,j),(i,j-1),(i,j+1)):
                if n in diffusion:
                    diffusion.remove(n); group.add(n); todo.append(n)
        area=0; gate_edge=0; isolation=0
        for i,j in group:
            dx,dy=xs[i+1]-xs[i],ys[j+1]-ys[j]
            area+=dx*dy
            for n,length in (((i-1,j),dy),((i+1,j),dy),((i,j-1),dx),((i,j+1),dx)):
                if n not in group:
                    if n in gate:gate_edge+=length
                    else:isolation+=length
        terminals=set()
        for contact in layer('contact'):
            x,y=(contact.x1+contact.x2)/2,(contact.y1+contact.y2)/2
            if any(xs[i]<x<xs[i+1] and ys[j]<y<ys[j+1] for i,j in group):
                for name in ('S','D'):
                    if inside(drawn.terminals[name],x,y):terminals.add(name)
        assert len(terminals)==1,terminals
        scale=float(inputs.dbu_nm)/1000
        groups.append(dict(terminal=terminals.pop(),area_um2=area*scale**2,gate_um=gate_edge*scale,isolation_um=isolation*scale))
    assert len(groups)==nf+1
    totals={t:{k:sum(g[k] for g in groups if g['terminal']==t) for k in ('area_um2','gate_um','isolation_um')} for t in ('S','D')}
    return dict(device=device,w_nm=w,nf=nf,diffusions=groups,totals=totals)
