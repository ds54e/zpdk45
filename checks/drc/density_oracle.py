# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent exact rectangular density oracle and ruled boundary fixtures.

No production generator, fill implementation or native library is imported.
Coordinates passed to the area/window routines are integer DBU counts.
"""
from collections import Counter
from decimal import Decimal
import math
import re


def axis_windows(a, b, width, step):
    if width <= 0 or step <= 0:
        raise ValueError('Positive window and step required')
    if b <= a:
        return []
    if b-a < width:
        return [(a, b)]
    count = (b-a-width)//step
    intervals = [(a+k*step, a+k*step+width) for k in range(count+1)]
    if intervals[-1][1] != b:
        intervals.append((b-width, b))
    return intervals


def windows(domain, width, step):
    if domain is None:
        return []
    x1,y1,x2,y2 = domain
    return [(a,c,b,d) for a,b in axis_windows(x1,x2,width,step)
            for c,d in axis_windows(y1,y2,width,step)]


def union_area(rectangles, window):
    wx1,wy1,wx2,wy2 = window
    clipped = []
    for x1,y1,x2,y2 in rectangles:
        a,b,c,d = max(x1,wx1),max(y1,wy1),min(x2,wx2),min(y2,wy2)
        if a<c and b<d:
            clipped.append((a,b,c,d))
    xs = sorted({coordinate for rectangle in clipped for coordinate in (rectangle[0],rectangle[2])})
    total = 0
    for left,right in zip(xs,xs[1:]):
        intervals = sorted((y1,y2) for x1,y1,x2,y2 in clipped if x1<=left and x2>=right)
        if not intervals:
            continue
        start,end = intervals[0]
        height = 0
        for a,b in intervals[1:]:
            if a > end:
                height += end-start
                start,end = a,b
            else:
                end = max(end,b)
        total += (right-left)*(height+end-start)
    return total


def to_dbu(value_nm, dbu_nm):
    number = Decimal(str(value_nm))/Decimal(str(dbu_nm))
    if number != number.to_integral_value():
        raise ValueError('Geometry is not representable in the declared DBU')
    return int(number)


def geometry(shapes, doc):
    dbu_nm = doc['layers.json']['database_unit_nm']['value']
    drawn = {layer['name'] for layer in doc['layers.json']['layers']}
    groups = {}
    all_rectangles = []
    for layer,*rectangle in shapes:
        if layer not in drawn:
            raise ValueError('Unknown drawing layer in density geometry')
        box = tuple(to_dbu(value,dbu_nm) for value in rectangle)
        groups.setdefault(layer,[]).append(box)
        all_rectangles.append(box)
    if not all_rectangles:
        return None,groups
    return (min(r[0] for r in all_rectangles), min(r[1] for r in all_rectangles),
            max(r[2] for r in all_rectangles), max(r[3] for r in all_rectangles)),groups


def expected_density(shapes, doc, legacy=False):
    domain,groups = geometry(shapes,doc)
    expected = []
    if domain is None:
        return expected
    dbu_nm = doc['layers.json']['database_unit_nm']['value']
    for rule in doc['rules.json']['rules']:
        if rule['kind'] not in ('density_min','density_max'):
            continue
        width = to_dbu(rule['conditions']['window_nm'],dbu_nm)
        step = to_dbu(rule['conditions']['step_nm'],dbu_nm)
        if legacy:
            # The observed old centered-step convention, for the deliberate
            # C1 regression only. These overhanging windows are never used by
            # the current production deck or its expected results.
            x1,y1,x2,y2 = domain
            offset = (width-step)//2
            selected = [(x1+i*step-offset,y1+j*step-offset,
                         x1+i*step-offset+width,y1+j*step-offset+width)
                        for i in range((x2-x1)//step+1) for j in range((y2-y1)//step+1)]
        else:
            selected = windows(domain,width,step)
        for metal in rule['layers']:
            for window in selected:
                covered = union_area(groups.get(metal,[]),window)
                x1,y1,x2,y2 = window
                area = (x2-x1)*(y2-y1)
                failed = covered*100 < rule['value']*area if rule['kind']=='density_min' else covered*100 > rule['value']*area
                if failed:
                    expected.append({'rule':rule['id'],'layer':metal,'rect_dbu':window})
    return expected


def rectangle_from_marker(item, dbu_um):
    if len(item['values']) != 1 or not item['values'][0].startswith('polygon:'):
        raise AssertionError('Density marker must be a single window polygon: '+str(item))
    pairs = re.findall(r'(-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)',item['values'][0])
    points = []
    quantum = Decimal(str(dbu_um))
    for x,y in pairs:
        a,b = Decimal(x)/quantum,Decimal(y)/quantum
        if a!=a.to_integral_value() or b!=b.to_integral_value():
            raise AssertionError('Density marker is not on the DBU grid')
        points.append((int(a),int(b)))
    if len(points)!=4:
        raise AssertionError('Density windows must remain separate rectangles')
    xs,ys = sorted({p[0] for p in points}),sorted({p[1] for p in points})
    if len(xs)!=2 or len(ys)!=2 or set(points)!={(x,y) for x in xs for y in ys}:
        raise AssertionError('Merged/nonrectangular density marker')
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
        if x1 != x2 and y1 != y2:
            raise AssertionError('Merged/nonrectangular density marker')
    return xs[0],ys[0],xs[1],ys[1]


def compare_density(items, expected, doc, full_report=False):
    identifiers = {r['id'] for r in doc['rules.json']['rules'] if r['kind'] in ('density_min','density_max')}
    dbu_um = doc['layers.json']['database_unit_nm']['value']/1000
    observed = Counter()
    non_density = Counter()
    malformed = []
    for item in items:
        if item['rule'] in identifiers:
            try:
                observed[(item['rule'],rectangle_from_marker(item,dbu_um))] += 1
            except AssertionError as error:
                malformed.append(str(error))
        elif full_report:
            non_density[item['rule']] += 1
        # Main arrays also undergo the unfiltered all-category case oracle.
    wanted = Counter((item['rule'],tuple(item['rect_dbu'])) for item in expected)
    if observed != wanted or non_density or malformed:
        raise AssertionError('Exact density window mismatch: '+str({'missing':list((wanted-observed).elements()),
                                 'unexpected':list((observed-wanted).elements()),
                                 'unexpected_non_density':dict(non_density),'malformed':malformed}))
    return len(list(observed.elements()))


def array_shapes(cases, tile_nm=None, columns=10, doc=None):
    """Declarative rectangular input for the independent area oracle."""
    from checks.drc.fixtures import tile_size, metals, load_tech
    doc = doc or load_tech()
    tile_nm = tile_nm or tile_size(doc)
    result = []
    for index,spec in enumerate(cases):
        dx,dy = index%columns*tile_nm,index//columns*tile_nm
        result += [(layer,x1+dx,y1+dy,x2+dx,y2+dy) for layer,x1,y1,x2,y2 in spec['shapes']]
    for index in range(len(cases),math.ceil(len(cases)/columns)*columns):
        dx,dy = index%columns*tile_nm,index//columns*tile_nm
        for metal in metals(doc):
            for y1,y2 in ((0,tile_nm/4),(3*tile_nm/4,tile_nm)):
                result.append((metal,dx,dy+y1,dx+tile_nm,dy+y2))
    return result


def subtract_rectangle(rectangle, cut):
    x1,y1,x2,y2 = rectangle
    a,b,c,d = max(x1,cut[0]),max(y1,cut[1]),min(x2,cut[2]),min(y2,cut[3])
    if a>=c or b>=d:
        return [rectangle]
    pieces = [(x1,y1,a,y2),(c,y1,x2,y2),(a,y1,c,b),(a,d,c,y2)]
    return [p for p in pieces if p[0]<p[2] and p[1]<p[3]]


def stripes(domain, period=2000, width=1000, phase=0, horizontal=False):
    x1,y1,x2,y2 = domain
    low,high = (y1,y2) if horizontal else (x1,x2)
    result = []
    for index in range((low-phase)//period-1,(high-phase)//period+2):
        a,b = max(low,phase+index*period),min(high,phase+index*period+width)
        if a<b:
            result.append((x1,a,x2,b) if horizontal else (a,y1,b,y2))
    return result


def boundary_controls(doc=None):
    """C1–C8 inputs with hand-authored expected category/window sets in nm."""
    from checks.drc.fixtures import load_tech, metals, tile_size
    doc = doc or load_tech()
    definitions = [
        ('C1',(0,0,300000,200000),None,None,[]),
        ('C2',(1012500,-487500,1312500,-287500),'metal1','low', [('PRJ.DENSITY.1',(0,0,100000,100000))]),
        ('C3',(0,0,275000,225000),'metal2','far_low',[('PRJ.DENSITY.1',(175000,125000,275000,225000))]),
        ('C4',(0,0,275000,225000),'metal3','far_high',[('PRJ.DENSITY.2',(175000,0,275000,100000))]),
        ('C5a',(0,0,60000,80000),'metal4','all_low',[('PRJ.DENSITY.1',(0,0,60000,80000))]),
        ('C5b',(0,0,60000,80000),None,None,[]),
        ('C6',(0,0,60000,225000),'metal5','short_low',[('PRJ.DENSITY.1',(0,125000,60000,225000))]),
        ('C7',(0,0,300000,200000),'metal6','sparse',
         [('PRJ.DENSITY.1',(x,y,x+100000,y+100000)) for x in (100000,150000,200000) for y in (0,50000,100000)]),
        ('C8a',(0,0,60000,80000),'metal7','eighty',[]),
        ('C8b',(0,0,60000,80000),'metal7','over_eighty',[('PRJ.DENSITY.2',(0,0,60000,80000))]),
    ]
    result = []
    for identity,absolute,target,mode,hand in definitions:
        dx,dy,right,top = absolute
        domain = (0,0,right-dx,top-dy)
        shapes = []
        for number,metal in enumerate(metals(doc),1):
            rectangles = stripes(domain,phase=0 if number%2 else 1000)
            if metal==target:
                if mode in ('far_low','short_low'):
                    rectangles = stripes(domain,10000,6000,2000)
                    cut = (175000,125000,275000,225000) if mode=='far_low' else (0,125000,60000,225000)
                    rectangles = [piece for box in rectangles for piece in subtract_rectangle(box,cut)]
                    rectangles += stripes(cut,10000,1000,9500)
                elif mode=='far_high':
                    rectangles = stripes(domain,10000,4000,2000,horizontal=True)
                    cut = (175000,0,275000,100000)
                    rectangles = [piece for box in rectangles for piece in subtract_rectangle(box,cut)]
                    rectangles.append((175000,5000,275000,95000))
                elif mode=='low':
                    cut = (0,0,100000,100000)
                    rectangles = [piece for box in rectangles for piece in subtract_rectangle(box,cut)]
                    rectangles += stripes(cut,10000,1000,0)
                elif mode=='all_low':
                    rectangles = stripes(domain,10000,1000,0)
                elif mode=='sparse':
                    rectangles = stripes((0,0,100000,200000),phase=1000)
                elif mode in ('eighty','over_eighty'):
                    rectangles = [(0,0,60000,64000+(2.5 if mode=='over_eighty' else 0))]
            shapes += [(metal,x1+dx,y1+dy,x2+dx,y2+dy) for x1,y1,x2,y2 in rectangles]
        result.append({'case_id':identity,'domain_nm':absolute,'shapes':shapes,
                       'hand_expected_nm':[(rule,(x1+dx,y1+dy,x2+dx,y2+dy)) for rule,(x1,y1,x2,y2) in hand]})
    scale = tile_size(doc)/100000
    for control in result:
        control['domain_nm'] = tuple(x*scale for x in control['domain_nm'])
        control['shapes'] = [(layer, *(x*scale for x in box)) for layer,*box in control['shapes']]
        control['hand_expected_nm'] = [(rule, tuple(x*scale for x in box)) for rule,box in control['hand_expected_nm']]
    return result


def hand_counter(control, doc):
    dbu = doc['layers.json']['database_unit_nm']['value']
    return Counter((rule,tuple(to_dbu(value,dbu) for value in rectangle)) for rule,rectangle in control['hand_expected_nm'])


def validate_boundary_hand_expectations(control, doc):
    expected = expected_density(control['shapes'],doc)
    actual = Counter((item['rule'],tuple(item['rect_dbu'])) for item in expected)
    if actual != hand_counter(control,doc):
        raise AssertionError(control['case_id']+' independent oracle disagrees with hand expected set: '+str(actual))
    return expected
