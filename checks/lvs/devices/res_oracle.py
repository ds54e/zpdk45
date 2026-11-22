# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent rectangle oracle for straight polyres bodies; no backend imports."""
from fractions import Fraction
from checks.lvs.devices.oracle import inputs, union_area


def boxes(rectangles, pair):
    result = []
    for r in rectangles:
        if (r.layer, r.datatype) != pair:
            continue
        coordinates = tuple(Fraction(v) for v in (r.x1, r.y1, r.x2, r.y2))
        if any(v.denominator != 1 for v in coordinates):
            raise ValueError('NOT_DBU')
        result.append(tuple(int(v) for v in coordinates))
    return result


def intersection(a, b):
    clip = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return clip if clip[0] < clip[2] and clip[1] < clip[3] else None


def difference(rectangle, markers):
    pieces = [rectangle]
    for marker in markers:
        remaining = []
        for r in pieces:
            clip = intersection(r, marker)
            if clip is None:
                remaining.append(r)
                continue
            x1, y1, x2, y2 = clip
            remaining.extend(p for p in ((r[0],r[1],x1,r[3]), (x2,r[1],r[2],r[3]),
                                          (x1,r[1],x2,y1), (x1,y2,x2,r[3]))
                             if p[0] < p[2] and p[1] < p[3])
        pieces = remaining
    return pieces


def drawn_parameters(rectangles, root=None):
    names, _, grid = inputs() if root is None else inputs(root)
    poly = boxes(rectangles, names['poly'])
    markers = boxes(rectangles, names['polyres'])
    active = boxes(rectangles, names['active'])
    contacts = boxes(rectangles, names['contact'])
    if any(intersection(m, a) for m in markers for a in active):
        raise ValueError('BODY_ACTIVE')
    if any(not any(intersection(m, p) for p in poly) for m in markers):
        raise ValueError('ORPHAN_MARKER')
    fragments = {clip for p in poly for m in markers if (clip := intersection(p, m))}
    conducting = [piece for p in poly for piece in difference(p, markers)]
    components = []
    while fragments:
        group = {fragments.pop()}
        changed = True
        while changed:
            changed = False
            for r in tuple(fragments):
                if any(max(r[0],s[0]) <= min(r[2],s[2]) and max(r[1],s[1]) <= min(r[3],s[3]) for s in group):
                    fragments.remove(r); group.add(r); changed = True
        components.append(group)
    result = []
    for group in components:
        x1, y1 = min(r[0] for r in group), min(r[1] for r in group)
        x2, y2 = max(r[2] for r in group), max(r[3] for r in group)
        if union_area(group) != (x2-x1)*(y2-y1):
            raise ValueError('NONRECTANGULAR_BODY')
        body = x1,y1,x2,y2
        if any(intersection(body,c) for c in contacts):
            raise ValueError('BODY_CONTACT')
        probes = [(x1-1,y1,x1,y2), (x2,y1,x2+1,y2), (x1,y1-1,x2,y1), (x1,y2,x2,y2+1)]
        full, touched = [], []
        for index, probe in enumerate(probes):
            clips = [clip for p in conducting if (clip := intersection(p, probe))]
            if clips:
                touched.append(index)
            if union_area(clips) == (probe[2]-probe[0])*(probe[3]-probe[1]):
                full.append(index)
        if len(full) == 4:
            raise ValueError('PARTIAL_WIDTH')
        if touched != full or full not in ([0,1], [2,3]):
            raise ValueError('EXIT_EDGES')
        w, length = (y2-y1,x2-x1) if full == [0,1] else (x2-x1,y2-y1)
        if any(v % grid for v in (*body,w,length)):
            raise ValueError('OFF_GRID')
        result.append(dict(W_dbu=w,L_dbu=length))
    return result


def expected_parameters(parameters, root=None):
    _, dbu, _ = inputs() if root is None else inputs(root)
    result = {}
    for key in ('W','L'):
        value = Fraction(str(parameters[key]))/dbu
        if value.denominator != 1:
            raise ValueError('NOT_DBU')
        result[key+'_dbu'] = int(value)
    return result
