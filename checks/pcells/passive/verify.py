# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Strict native marker attribution and separate isolated-cell density warnings."""
from collections import Counter, defaultdict
from fractions import Fraction
import re

from checks.drc.verify import marker_center, verify
from .cases import DENSITY


def classify(markers, locations):
    """Every marker, including a warning, must have exactly one tile centre."""
    seen={c['case_id']:set() for c in locations}
    per_sample={c['case_id']:Counter() for c in locations}
    counts=Counter(); density=[]; violations=[]
    outside=[]
    for marker in markers:
        x,y=marker_center(marker)
        matches=[c for c in locations if c['bbox_um'][0]<=x<c['bbox_um'][2]
                 and c['bbox_um'][1]<=y<c['bbox_um'][3]]
        if len(matches)!=1:
            outside.append(marker)
            continue
        identity=matches[0]['case_id']; rule=marker['rule']
        per_sample[identity][rule]+=1; counts[rule]+=1
        if rule in DENSITY: density.append(marker)
        else:
            violations.append(marker); seen[identity].add(rule)
    result=dict(per_id_counts=dict(sorted(counts.items())),
                per_sample=[dict(case_id=c['case_id'],device=c['device'],kind=c['kind'],
                    parameters=c['parameters'],expected=c['expected'],observed=sorted(seen[c['case_id']]),
                    marker_counts=dict(per_sample[c['case_id']]),
                    status=('MATCH' if seen[c['case_id']]==set(c['expected']) else 'MISMATCH'))
                    for c in locations],
                observed={key:sorted(value) for key,value in seen.items()},
                outside_marker_count=len(outside))
    if outside:
        raise AssertionError('Markers outside unique tiles: '+str(outside[:3]))
    return result,density,violations


def exact_sets(markers, locations):
    """Use the existing native report oracle, with only named warnings split."""
    return verify([m for m in markers if m['rule'] not in DENSITY],locations)


def union_area(boxes, window):
    """Exact integer/Fraction rectangle-union area, clipped to one window."""
    x1,y1,x2,y2=window
    clipped=[(max(a,x1),max(b,y1),min(c,x2),min(d,y2)) for a,b,c,d in boxes
             if a<x2 and c>x1 and b<y2 and d>y1]
    if not clipped:return 0
    xs=sorted({v for a,_,c,_ in clipped for v in (a,c)})
    area=0
    for left,right in zip(xs,xs[1:]):
        spans=sorted((b,d) for a,b,c,d in clipped if a<=left and right<=c)
        total=0; end=None
        for low,high in spans:
            start=low if end is None else max(low,end)
            total+=max(0,high-start)
            end=high if end is None else max(end,high)
        area+=(right-left)*total
    return area


def density_by_layer(markers, cases, locations, inputs):
    """Recover per-layer counts despite the deck's shared density category.

    The native report emits the same rule ID for every metal. Coincident
    window polygons therefore have no individual layer identity. Match their
    multiplicity to the exact drawn-metal union areas in that window. Each
    violating layer contributes one marker; no warning is dropped or treated
    as a clean geometry result. This does not assert die-context density.
    """
    groups=Counter()
    for marker in markers:
        points=[]
        for value in marker['values']:
            points += [(Fraction(x)*1000/inputs.dbu_nm,Fraction(y)*1000/inputs.dbu_nm)
                       for x,y in re.findall(r'(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?),\s*(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)',value)]
        if not points:raise AssertionError('Density warning has no window polygon')
        window=(min(x for x,_ in points),min(y for _,y in points),max(x for x,_ in points),max(y for _,y in points))
        if window[0]>=window[2] or window[1]>=window[3]:raise AssertionError('Empty density window')
        groups[marker['rule'],window]+=1
    metal_names={n for r in inputs.rules if r['id'] in DENSITY for n in r['layers']}
    layers={inputs.layers[n]['gds_layer']:n for n in metal_names}
    drawings=[]
    for case,location in zip(cases,locations):
        dx,dy=location['offset_dbu']; metal=defaultdict(list)
        for r in case['geometry'].rectangles:
            if r.layer in layers:
                metal[layers[r.layer]].append((r.x1+dx,r.y1+dy,r.x2+dx,r.y2+dy))
        drawings.append((tuple(v*1000/inputs.dbu_nm for v in location['bbox_um']),metal))
    counts={r['id']:{n:0 for n in r['layers']} for r in inputs.rules if r['id'] in DENSITY}
    rules={r['id']:r for r in inputs.rules}
    for (rule,window),count in groups.items():
        area=(window[2]-window[0])*(window[3]-window[1]); violated=[]
        nearby=[metal for tile,metal in drawings if tile[0]<window[2] and tile[2]>window[0]
                and tile[1]<window[3] and tile[3]>window[1]]
        for layer in counts[rule]:
            covered=union_area([box for metal in nearby for box in metal.get(layer,[])],window)
            limit=rules[rule]['value']*area
            if ((covered*100<limit) if rule=='PRJ.DENSITY.1' else (covered*100>limit)):
                violated.append(layer)
        if count!=len(violated):
            raise AssertionError(f'Density window multiplicity mismatch: {rule}, {window}, native={count}, layers={violated}')
        for layer in violated:counts[rule][layer]+=1
    return dict(marker_count=len(markers),per_rule_layer_counts=counts,
                layer_identity='Coincident markers matched as a multiset to exact clipped metal-union areas; native categories do not carry layer names.',
                limitation='Isolated sparse-cell warnings only; neither clean nor non-density violations.')
