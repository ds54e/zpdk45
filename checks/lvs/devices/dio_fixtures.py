# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Layout immutable sample/case plan; geometry faults are layout-side."""
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
import itertools
import json
import random
from generators.pcells import dio_np,dio_pn
from generators.pcells.passive import DiodeInputs
from checks.lvs.devices.fixtures import shifted
from checks.lvs.devices.res_fixtures import integer_dbu,write_layout
from checks.lvs.devices import dio_oracle as oracle

SEED=45152


def samples():
    i=DiodeInputs();rng=random.Random(SEED);rows=[]
    for kind in ('dio_np','dio_pn'):
        contract=json.loads((i.root/'devices'/(kind+'.json')).read_text());axes=[]
        for key in ('W','L'):
            lo,hi,g=(i.resolve(contract['parameters'][key][b]) for b in ('min','max','grid'))
            axes.append((lo,((lo+hi)//(2*g))*g,hi,g))
        points=[('corner',v) for v in itertools.product(*[(a[0],a[2]) for a in axes])]
        points += [('grid',v) for v in itertools.product(*[a[:3] for a in axes])]
        points += [('random',tuple(rng.randint(int(lo/g),int(hi/g))*g for lo,mid,hi,g in axes)) for _ in range(10)]
        for index,(category,values) in enumerate(points):
            p={key:int(v) if v.denominator==1 else float(v) for key,v in zip(('W','L'),values)}
            rows.append(dict(id=f'{kind}_{index:02d}',device=kind,category=category,parameters=p,canonical=oracle.expected_parameters(p)))
    return rows


def fixture(name,devices):
    i=DiodeInputs();shapes=[];labels=[];instances=[];raw=[];dy=0
    name=name.replace('-','_').replace('+','PLUS')
    for index,(kind,p) in enumerate(devices):
        geometry={'dio_np':dio_np,'dio_pn':dio_pn}[kind](**p)
        moved=shifted(geometry.rectangles,dy=dy);shapes.extend(moved)
        raw.append(dict(geometry=geometry,dy=dy))
        for terminal,pads in geometry.terminals.items():
            pad=shifted(pads,dy=dy)[0]
            labels.append(('metal1',f'X{index}{terminal}',int(pad.x1+i.grid),int(pad.y1+i.grid)))
        instances.append(dict(name=f'D{index}',device=kind,parameters=dict(p),terminals={t:f'X{index}{t}' for t in ('A','K')}))
        dy+=int(max(r.y2 for r in moved)-dy+20000)
    return dict(name=name,shapes=shapes,labels=labels,raw=raw,reference=dict(schema_version=2,circuit=name,
                expected_nets=[[label[1]] for label in labels],devices=instances))


def single(name='DIO_BASE',kind='dio_np',W=1000,L=2000):return fixture(name,[(kind,dict(W=W,L=L))])


def positive_cases():
    selected=samples();rows=[]
    for kind in ('dio_np','dio_pn'):
        subset=[s for s in selected if s['device']==kind]
        batch=fixture(kind+'_BATCH',[(kind,s['parameters']) for s in subset]);batch['samples']=subset;rows.append(batch)
        for s in subset[:4]:
            case=fixture(s['id']+'_ALONE',[(kind,s['parameters'])]);case['samples']=[s];rows.append(case)
    return rows


def rotate(c):
    c['shapes']=[replace(r,x1=-r.y2+200000,x2=-r.y1+200000,y1=r.x1,y2=r.x2) for r in c['shapes']]
    c['labels']=[(layer,text,-y+200000,x) for layer,text,x,y in c['labels']]


def fault_cases():
    i=DiodeInputs();names={k:v['gds_layer'] for k,v in i.layers.items()};grid=int(i.grid);rows=[]
    def add(identity,base,mutate=None,expected='mismatch',cause=None,drc=False,changed=None):
        fault=deepcopy({k:v for k,v in base.items() if k!='raw'});fault['raw']=base['raw']
        if changed is not None:
            fault['shapes']=changed['shapes'];fault['labels']=changed['labels'];fault['raw']=changed['raw']
        fault['name']=identity.replace('-','_').replace('+','PLUS');fault['reference']['circuit']=fault['name']
        if mutate:mutate(fault)
        rows.append(dict(id=identity,baseline=base,fault=fault,expected=expected,cause=cause,drc=drc))
    def junction(c):return next(r for r in c['shapes'] if r.layer==names['active'] and r.x1==0 and r.y1==0)
    def bridge(c,a,b):
        positions={text:(x,y) for layer,text,x,y in c['labels']};x1,y1=positions[a];x2,y2=positions[b];w=i.rule('METAL1.1')
        c['shapes'] += [i.rectangle('metal1',(min(x1,x2),y1,max(x1,x2)+w,y1+w)),i.rectangle('metal1',(x2,min(y1,y2),x2+w,max(y1,y2)+w))]
    def swap(c):c['labels']=[(l,'X0K' if t=='X0A' else 'X0A' if t=='X0K' else t,x,y) for l,t,x,y in c['labels']]
    base=single()
    def opened(c):
        j=junction(c);c['shapes']=[r for r in c['shapes'] if not(r.layer==names['contact'] and j.x1<=r.x1 and r.x2<=j.x2 and j.y1<=r.y1 and r.y2<=j.y2)]
    add('N-OPEN',base,opened);add('N-SHORT',base,lambda c:bridge(c,'X0A','X0K'))
    pair=fixture('DIO_PAIR',[('dio_np',dict(W=1000,L=2000)),('dio_np',dict(W=1500,L=2500))])
    add('N-XNET',pair,lambda c:bridge(c,'X0K','X1K'))
    add('N-AK',base,swap)
    def missing(c):
        j=junction(c);c['shapes']=[r for r in c['shapes'] if not(r.layer in (names['active'],names['nimplant']) and (r.x1,r.y1,r.x2,r.y2)==(j.x1,j.y1,j.x2,j.y2))]
    add('N-MISSING',base,missing)
    extra=fixture('DIO_EXTRA',[('dio_np',dict(W=1000,L=2000))]*2)
    def parallel(c):
        bridge(c,'X0A','X1A');bridge(c,'X0K','X1K');c['labels']=[r for r in c['labels'] if not r[1].startswith('X1')]
    add('N-EXTRA',base,parallel,changed=extra)
    typed=single('DIO_TYPE_BASE',kind='dio_pn');wrong=single(kind='dio_np')
    add('N-TYPE',typed,changed=wrong)
    for identity,kw in [('N-W+',dict(W=1002.5)),('N-L-',dict(L=1997.5)),('N-PAIR',dict(W=1500,L=2000))]:add(identity,base,changed=single(**kw),drc=True)
    add('P-ROTATE',base,rotate,expected='match')
    for kind in ('dio_np','dio_pn'):
        b=single('REC_'+kind,kind=kind);implant='nimplant' if kind=='dio_np' else 'pimplant';other='pimplant' if kind=='dio_np' else 'nimplant'
        def no_implant(c,implant=implant):
            j=junction(c);c['shapes']=[r for r in c['shapes'] if not(r.layer==names[implant] and (r.x1,r.y1,r.x2,r.y2)==(j.x1,j.y1,j.x2,j.y2))]
        def both(c,other=other):c['shapes'].append(replace(junction(c),layer=names[other]))
        def partial(c,implant=implant):
            j=junction(c);c['shapes']=[replace(r,x2=r.x2-grid) if r.layer==names[implant] and r.x1==j.x1 and r.y1==j.y1 else r for r in c['shapes']]
        def outside(c):c['shapes']=[r for r in c['shapes'] if r.layer not in (names['pwell'],names['nwell'])]
        def ambiguous(c):
            w=next(r for r in c['shapes'] if r.layer in (names['pwell'],names['nwell']));c['shapes'].append(replace(w,layer=names['nwell'] if w.layer==names['pwell'] else names['pwell']))
        def bent(c):
            j=junction(c);c['shapes'].remove(j);c['shapes'] += [replace(j,x2=j.x2//2//grid*grid),replace(j,x1=j.x2//2//grid*grid,y2=j.y2-grid)]
        for suffix,fn,cause in [('IMPLANT',no_implant,'MISSING_IMPLANT'),('BOTH',both,'BOTH_IMPLANTS'),('PARTIAL',partial,'PARTIAL_IMPLANT'),('WELL',outside,'OUTSIDE_WELL'),('2WELL',ambiguous,'AMBIGUOUS_WELL'),('LSHAPE',bent,'NONRECTANGULAR_JUNCTION')]:add('R-'+kind+'-'+suffix,b,fn,'recognition',cause)
    def stretch(c,axis,threshold,delta):
        adjust=lambda v:v+delta if v>=threshold else v
        c['shapes']=[replace(r,**{axis+'1':adjust(getattr(r,axis+'1')),axis+'2':adjust(getattr(r,axis+'2'))}) for r in c['shapes']]
        c['labels']=[(l,t,adjust(x) if axis=='x' else x,adjust(y) if axis=='y' else y) for l,t,x,y in c['labels']]
    contract=json.loads((i.root/'devices/dio_np.json').read_text())
    lo=i.resolve(contract['parameters']['W']['min']);hi=i.resolve(contract['parameters']['W']['max'])
    reach=single('DIO_REACH_BASE',W=float(hi),L=50000)
    add('R-WHIGH',reach,lambda c:stretch(c,'x',junction(c).x2,grid),'recognition','OUT_OF_RANGE')
    def highrot(c):stretch(c,'x',junction(c).x2,grid);rotate(c)
    add('R-WHIGH-ROTATE',reach,highrot,'recognition','OUT_OF_RANGE')
    long=single('DIO_LONG_BASE',W=1000,L=100000)
    add('R-LHIGH',long,lambda c:stretch(c,'y',junction(c).y2,grid),'recognition','OUT_OF_RANGE')
    low=single('DIO_LOW_BASE',W=float(lo))
    add('R-WLOW',low,lambda c:stretch(c,'x',junction(c).x2,-grid),'recognition','OUT_OF_RANGE')
    add('R-GRID',base,lambda c:stretch(c,'x',junction(c).x2,1),'recognition','OFF_GRID')
    return rows


def no_false_cases():
    from checks.lvs.devices.fixtures import single as mos
    from checks.lvs.fixtures import cases,reference_spec
    rows=[mos('NO_DIO_'+kind,kind=kind,NF=1) for kind in ('nfet_core','pfet_core')]
    p2=next(c for c in cases() if c['name']=='P2');p2['reference']=reference_spec(p2);rows.append(p2)
    return rows




