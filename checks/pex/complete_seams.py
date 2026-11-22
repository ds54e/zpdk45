# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare physical ownership with the native mixed coupon's retained area and edges."""
from collections import defaultdict
import json

from checks.pex.complete_proof import native


def seams(work):
    wire = dict(net='line',layer='metal1',rect=[0,0,70,10000])
    crossing = dict(net='cross',layer='metal2',rect=[-1000,4000,1000,4070])
    pad = dict(net='pad',layer='metal2',rect=[-2965,0,3035,6000])
    square = dict(net='pad',layer='metal2',rect=[0,4000,70,4070])
    device = dict(net='gate',layer='poly',rect=[0,0,70,10000])
    end = dict(net='end',layer='metal1',rect=[0,10070,70,11070])
    active = [0,2000,70,8000]
    cases = [
        ('crossing',[wire,crossing],[],{'line':9930,'cross':1930}),
        ('end',[wire,end],[],{'line':10000,'end':1000}),
        ('square',[wire,square],[],{'line':9930,'pad':0}),
        ('pad',[wire,pad],[],{'line':4000,'pad':0}),
        ('active',[wire],[active],{'line':4000}),
        ('device-poly',[wire,device],[active],{'line':0,'gate':0}),
    ]
    drawn = [dict(name=n,shapes=s,device_regions=m,audit_area=True,save_request=n=='crossing')
             for n,s,m,_ in cases]
    present = [dict(c,name=c['name']+'-present',save_request=False,wire_model='present') for c in drawn]
    batch = native([*drawn,*present],work/'native')
    results,reference = batch[:len(cases)],batch[len(cases):]
    line_outer = [(1,0,4000),(1,4070,10000)]
    spans = {
        'crossing':{'line':line_outer,'cross':[(0,-1000,0),(0,70,1000)]},
        'end':{'line':[(1,0,10000)],'end':[(1,10070,11070)]},
        'square':{'line':line_outer},'pad':{'line':[(1,6000,10000)]},
        'active':{'line':[(1,0,2000),(1,8000,10000)]},'device-poly':{}}
    rows = []
    for (name,shapes,mask,expected),result,baseline in zip(cases,results,reference):
        report = result['report']
        retained_count = {'crossing':2,'end':0,'square':1,'pad':1,'active':0,'device-poly':2}[name]
        assert report['retained_parallel_count']==len(report['retained_parallel_sections'])==retained_count,name
        actual = defaultdict(float)
        for section in report['directed']:
            actual[section['net']] += section['length_nm']
        assert all(actual[n]==length for n,length in expected.items()),(name,actual,expected)
        sections = defaultdict(list)
        for r in report['directed']:
            sections[r['net']].append((r['axis'],r['lo'],r['hi']))
        assert dict(sections)==spans[name], (name,sections,spans[name])
        def edge_lengths(edges, subtract):
            lengths = defaultdict(float)
            for e in edges:
                length = e['high']-e['low']
                for axis,lo,hi in subtract.get(e['net'],[]):
                    if axis==e['axis']:
                        length -= max(0,min(e['high'],hi)-max(e['low'],lo))
                if length:
                    lengths[e['net'],e['axis'],e['coordinate'],e['normal']] += length
            return lengths
        retained = edge_lengths(report['substrate_edges'],{})
        assert retained == edge_lengths(baseline['report']['substrate_edges'],spans[name]), name
        # Independent area accounting. Outside active, every upper rectangle
        # owns one vertical projection (including projection to another metal).
        # Device poly over active receives no substrate area there.
        measured_area = defaultdict(float)
        for tile in report['area_tiles']:
            x,y,xx,yy = tile['rect']
            measured_area[tile['a']] += (xx-x)*(yy-y)
        area = {}
        for s in shapes:
            x,y,xx,yy = s['rect']
            dx,dy = xx-x,yy-y
            n = s['net']
            full = dx*dy
            masked = 0
            if name=='active' or name=='device-poly' and n=='gate':
                masked = 70*6000
            area[n] = full-masked-min(dx,dy)*expected[n]
            assert measured_area[n]==area[n],(name,n,area[n],measured_area[n])
        rows.append(dict(name=name,complete_lengths_nm=dict(actual),
                         retained_parallel_sections=report['retained_parallel_sections'],
                         retained_area_nm2=dict(measured_area),expected_retained_area_nm2=area,
                         retained_substrate_edges_nm=[[*key,v] for key,v in sorted(retained.items())]))
    (work/'seams.json').write_text(json.dumps(rows,indent=2))
