# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Frozen Layout sample plan and genuine layout-side MOM controls."""
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
import hashlib
import itertools
import json
import random
from generators.pcells import cap_mom, res_poly, via_stack
from generators.pcells.passive import PassiveInputs, _mom_geometry
from generators.pcells.tapvia import ROOT, tap
from checks.lvs.devices.fixtures import shifted
from checks.lvs.devices.res_fixtures import write_layout
from checks.lvs.devices import mom_oracle as oracle

SEED = 45153


def samples():
    contract = json.loads((ROOT/'devices/cap_mom.json').read_text()); rng = random.Random(SEED); rows = []
    for bottom,tops in contract['connections'].items():
        for top in tops:
            i = PassiveInputs(ROOT,bottom,top)
            axes = [tuple(i.resolve(contract['parameters'][key][b]) for b in ('min','max','grid')) for key in ('fingers','L')]
            points = [('corner',p) for p in itertools.product(*[(lo,hi) for lo,hi,g in axes])]
            points += [('middle',tuple(((lo+hi)//(2*g))*g for lo,hi,g in axes))]
            points += [('random',tuple(rng.randint(int(lo/g),int(hi/g))*g for lo,hi,g in axes)) for _ in range(3)]
            for index,(category,values) in enumerate(points):
                fingers,length = values
                p = dict(bottom=bottom,top=top,fingers=int(fingers),L=int(length) if length.denominator == 1 else float(length))
                rows.append(dict(id=f'M{bottom[5:]}{top}_{index:02d}',category=category,parameters=p,canonical=oracle.expected_parameters(p)))
    return rows


def fixture(name,parameters,unchecked=False):
    shapes=[]; labels=[]; instances=[]; raw=[]; dy=0
    name=name.replace('-','_').replace('+','PLUS')
    for index,p in enumerate(parameters):
        i=PassiveInputs(ROOT,p['bottom'],p['top'])
        geometry = (_mom_geometry(i,i.metals,p['fingers'],Fraction(str(p['L']))/i.dbu_nm) if unchecked else cap_mom(**p))
        moved=shifted(geometry.rectangles,dy=dy);shapes.extend(moved)
        raw.append(dict(geometry=geometry,dy=dy))
        for terminal,pads in geometry.terminals.items():
            pad=shifted(pads,dy=dy)[0]
            labels.append((p['bottom'],f'X{index}{terminal}',int(pad.x1+i.grid),int(pad.y1+i.grid)))
        instances.append(dict(name=f'C{index}',device='cap_mom',parameters=dict(p),terminals={t:f'X{index}{t}' for t in ('A','B')}))
        dy=int(max(r.y2 for r in moved)+20000)
    return dict(name=name,shapes=shapes,labels=labels,raw=raw,
                reference=dict(schema_version=2,circuit=name,expected_nets=[[r[1]] for r in labels],devices=instances))


def single(name='MOM_BASE',bottom='metal1',top=3,fingers=8,L=1000,unchecked=False):
    return fixture(name,[dict(bottom=bottom,top=top,fingers=fingers,L=L)],unchecked)


def positive_cases():
    rows=[]; selected=samples()
    for bottom,top in dict.fromkeys((s['parameters']['bottom'],s['parameters']['top']) for s in selected):
        subset=[s for s in selected if (s['parameters']['bottom'],s['parameters']['top']) == (bottom,top)]
        case=fixture(f'MOM_{bottom}_{top}_BATCH',[s['parameters'] for s in subset]);case['samples']=subset;rows.append(case)
        if bottom=='metal1' and top in (2,5):
            for sample in subset[:4]:
                case=fixture(sample['id']+'_ALONE',[sample['parameters']]);case['samples']=[sample];rows.append(case)
    return rows


def fault_cases():
    i=PassiveInputs(ROOT,'metal1',3);names={n:v['gds_layer'] for n,v in i.layers.items()};grid=int(i.grid); rows=[]
    def add(identity,base,mutate=None,expected='mismatch',cause=None,drc=False,changed=None):
        fault=deepcopy({k:v for k,v in base.items() if k!='raw'});fault['raw']=base['raw']
        if changed is not None:
            for k in ('shapes','labels','raw'):fault[k]=changed[k]
        fault['name']=identity.replace('-','_').replace('+','PLUS');fault['reference']['circuit']=fault['name']
        if mutate:mutate(fault)
        rows.append(dict(id=identity,baseline=base,fault=fault,expected=expected,cause=cause,drc=drc))
    def marker(c):return next(r for r in c['shapes'] if r.layer==names['momcap'])
    def fingers(c,layer='metal1'):
        m=marker(c)
        return sorted([r for r in c['shapes'] if r.layer==names[layer] and r.y1>=m.y1 and r.y2<=m.y2 and r.x1>=m.x1],key=lambda r:r.x1)
    def bridge(c,a,b):
        # Route outside every marker, using one explicit metal layer.
        positions={text:(layer,x,y) for layer,text,x,y in c['labels']}
        la,x1,y1=positions[a];lb,x2,y2=positions[b]
        if la!=lb:raise ValueError('Bridge layer mismatch')
        w=int(i.value('width',la));x=-10000
        c['shapes'] += [i.rectangle(la,(x,y1,x1+w,y1+w)),i.rectangle(la,(x,min(y1,y2),x+w,max(y1,y2)+w)),i.rectangle(la,(x,y2,x2+w,y2+w))]
    def swap(c,a,b):c['labels']=[(l,b if t==a else a if t==b else t,x,y) for l,t,x,y in c['labels']]
    base=single()
    # External labelled pad on metal2; its only connection to A is this via.
    opened=single('OPEN_BASE');m=marker(opened);bus=min([r for r in opened['shapes'] if r.layer==names['metal1']],key=lambda r:r.y1)
    cut=i.rectangle('via1',(-20000,bus.y1,-20000+i.value('cut_size','via1'),bus.y1+i.value('cut_size','via1')))
    pad=i.landing('metal2',[('via1',(cut.x1,cut.y1,cut.x2,cut.y2))])
    low=i.landing('metal1',[('via1',(cut.x1,cut.y1,cut.x2,cut.y2))])
    opened['shapes'] += [cut,i.rectangle('metal2',pad),i.rectangle('metal1',(low[0],min(low[1],bus.y1),bus.x2,max(low[3],bus.y2)))]
    opened['labels']=[('metal2',t,int(pad[0]+grid),int(pad[1]+grid)) if t=='X0A' else (l,t,x,y) for l,t,x,y in opened['labels']]
    add('N-OPEN',opened,lambda c:c['shapes'].remove(cut))
    add('N-SHORT',base,lambda c:bridge(c,'X0A','X0B'))
    pair=fixture('MOM_PAIR',[dict(bottom='metal1',top=3,fingers=8,L=1000),dict(bottom='metal1',top=3,fingers=10,L=1500)])
    # Cross connection is B0 to A1, nearest facing buses; it does not cross A0/B1.
    add('N-XNET',pair,lambda c:bridge(c,'X0B','X1A'))
    add('N-TERM',pair,lambda c:swap(c,'X0B','X1B'))
    def missing(c):
        m=marker(c);c['shapes']=[r for r in c['shapes'] if not (r.layer==names['momcap'] or (r.layer in [names[n] for n in json.loads((ROOT/'devices/cap_mom.json').read_text())['layers'] if n.startswith('metal')] and r.y1>=m.y1 and r.y2<=m.y2))]
    add('N-MISSING',base,missing)
    extra=fixture('MOM_EXTRA',[dict(bottom='metal1',top=3,fingers=8,L=1000)]*2)
    def parallel(c):
        # Separate high layers avoid crossing the two routed terminal nets.
        positions={text:(x,y) for l,text,x,y in c['labels']}
        for terminal,top,xroute in [('A',6,-20000),('B',8,-40000)]:
            layer='metal'+str(top);w=int(i.value('width',layer));points=[]
            for index in (0,1):
                x,y=positions[f'X{index}{terminal}'];access=via_stack(bottom='metal1',top=top,rows=1,columns=1)
                moved=shifted(access,dx=-6000,dy=y);c['shapes'].extend(moved)
                landings=[r for r in moved if r.layer==names['metal1']];landing=landings[0]
                c['shapes'].append(i.rectangle('metal1',(-6000,y,x+int(i.value('width','metal1')),y+int(i.value('width','metal1')))))
                yy=y;c['shapes'].append(i.rectangle(layer,(xroute,yy,-5000,yy+w)));points.append(yy)
            c['shapes'].append(i.rectangle(layer,(xroute,min(points),xroute+w,max(points)+w)))
        c['labels']=[r for r in c['labels'] if not r[1].startswith('X1')]
    add('N-EXTRA',base,parallel,changed=extra)
    wrong=single('WRONG_TYPE');g=res_poly(W=1000,L=1000)
    wrong['shapes']=list(g.rectangles);wrong['labels']=[]
    for t,pads in g.terminals.items():
        r=pads[0];wrong['labels'].append(('metal1','X0'+t,int(r.x1+grid),int(r.y1+grid)))
    add('N-TYPE',base,changed=wrong)
    for identity,kw in [('N-FINGERS+',dict(fingers=9)),('N-FINGERS-',dict(fingers=7)),('N-L+',dict(L=1002.5))]:add(identity,base,changed=single(**kw),drc=True)
    stack14=single('STACK14',top=4);add('N-STACK-TOP',stack14,changed=single(top=3),drc=True)
    add('N-STACK-BOTTOM',base,changed=single(bottom='metal2',top=3),drc=True)
    add('P-AB-SWAP',base,lambda c:swap(c,'X0A','X0B'),expected='match')
    add('R-COUNT',base,lambda c:c['shapes'].remove(fingers(c)[2]),'recognition','UNEQUAL_COUNTS')
    def shorten(c):
        r=fingers(c)[2];c['shapes'].remove(r);c['shapes'].append(replace(r,y2=r.y2-grid))
    add('R-LENGTH',base,shorten,'recognition','UNEQUAL_LENGTHS')
    def floating(c):
        r=fingers(c)[2];c['shapes'].remove(r);c['shapes'].append(replace(r,y1=r.y1+grid))
    add('R-FLOAT',base,floating,'recognition','BUS_CONNECTION')
    def gap(c):c['shapes']=[r for r in c['shapes'] if r.layer!=names['metal2']]
    add('R-STACK',base,gap,'recognition','NONCONTIGUOUS_STACK')
    def outside(c):
        r=fingers(c)[-1];c['shapes'].remove(r);c['shapes'].append(replace(r,x2=marker(c).x2+grid))
    add('R-OUTSIDE',base,outside,'recognition','OUTSIDE_MARKER')
    def overlap(c):
        m=marker(c);c['shapes'].remove(m);c['shapes'].append(replace(m,y1=m.y1-grid))
    add('R-BUS',base,overlap,'recognition','BUS_OVERLAP')
    def orphan(c):
        m=marker(c);c['shapes']=[r for r in c['shapes'] if r.layer==names['momcap'] or not (r.y1>=m.y1 and r.y2<=m.y2)]
    add('R-ORPHAN',base,orphan,'recognition','ORPHAN_MARKER')
    high=single('FMAX',fingers=128)
    add('R-FHIGH',high,changed=single(fingers=129,unchecked=True),expected='recognition',cause='OUT_OF_RANGE_FINGERS')
    long=single('LMAX',L=50000)
    add('R-LHIGH',long,changed=single(L=50002.5,unchecked=True),expected='recognition',cause='OUT_OF_RANGE_L')
    minimum=i.resolve({'mom_minimum':True});low=single('LMIN',L=float(minimum))
    add('R-LLOW',low,changed=single(L=float(minimum-i.grid*i.dbu_nm),unchecked=True),expected='recognition',cause='OUT_OF_RANGE_L')
    # Faults only MOM can detect: active/poly underneath a displaced ID marker.
    for name in ('active','poly'):
        def material(c,name=name):
            m=marker(c)
            if name == 'active':c['shapes'].extend(shifted(tap(kind='ptap',W=200,L=200),dx=m.x1,dy=m.y1))
            else:c['shapes'].append(i.rectangle(name,(m.x1,m.y1,m.x1+grid,m.y1+grid)))
        add('R-'+name.upper(),base,material,'recognition','MARKER_ACTIVE_POLY')
    def oversized(c):
        m=marker(c);c['shapes'].remove(m);c['shapes'].append(replace(m,x2=m.x2+grid))
    add('R-EXTENT',base,oversized,'recognition','MARKER_EXTENT')
    def nonalternate(c):
        m=marker(c)
        for layer in ('metal1','metal2','metal3'):
            r=fingers(c,layer)[1];c['shapes'].remove(r);c['shapes'].append(replace(r,y1=m.y1,y2=m.y1+(r.y2-r.y1)))
    add('R-ALTERNATE',base,nonalternate,'recognition','NOT_ALTERNATING')
    return rows


def geometry_hash(case):
    payload=dict(rectangles=[(r.layer,r.datatype,r.x1,r.y1,r.x2,r.y2) for r in case['shapes']],labels=case['labels'])
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()


