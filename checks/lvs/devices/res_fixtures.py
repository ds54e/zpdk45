# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Layout fixtures; seed, case meanings and baseline pairings are frozen."""
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
import itertools
import json
import random
from generators.pcells import res_poly
from generators.pcells.tapvia import Inputs
from checks.lvs.devices import res_oracle
from checks.lvs.devices.fixtures import shifted

SEED = 45151


def samples():
    i = Inputs()
    contract = json.loads((i.root/'devices/res_poly.json').read_text())
    axes = []
    for key in ('W','L'):
        p = contract['parameters'][key]
        lo,hi,grid = (i.resolve(p[k]) for k in ('min','max','grid'))
        middle = ((lo+hi)//(2*grid))*grid
        axes.append((lo,middle,hi,grid))
    rng = random.Random(SEED)
    points = [('corner', v) for v in itertools.product(*[(a[0],a[2]) for a in axes])]
    points += [('grid',v) for v in itertools.product(*[a[:3] for a in axes])]
    points += [('random',tuple(rng.randint(int(lo/grid),int(hi/grid))*grid for lo,mid,hi,grid in axes)) for _ in range(10)]
    result = []
    for index,(category,values) in enumerate(points):
        parameters = {key:int(v) if v.denominator == 1 else float(v) for key,v in zip(('W','L'),values)}
        result.append(dict(id=f'R{index:02d}',device='res_poly',category=category,
                           parameters=parameters,canonical=res_oracle.expected_parameters(parameters)))
    return result


def fixture(name, parameters, prefixes=None):
    i = Inputs(); shapes=[];labels=[];instances=[];raw=[]
    name = name.replace('-','_').replace('+','PLUS')
    dy = 0
    for index,p in enumerate(parameters):
        prefix = prefixes[index] if prefixes else f'X{index}'
        geometry = res_poly(**p)
        moved = shifted(geometry.rectangles,dy=dy)
        raw.append(dict(geometry=geometry,dy=dy,start=len(shapes),count=len(moved)))
        shapes.extend(moved)
        for terminal,pads in geometry.terminals.items():
            pad = shifted(pads,dy=dy)[0]
            labels.append(('metal1',prefix+terminal,int(pad.x1+i.grid),int(pad.y1+i.grid)))
        instances.append(dict(name=f'R{index}',device='res_poly',terminals={t:prefix+t for t in ('A','B')},parameters=dict(p)))
        dy += int(Fraction(str(p['W']))/i.dbu_nm+20000)
    labels=list({label[1]:label for label in labels}.values())
    pins=sorted({v for instance in instances for v in instance['terminals'].values()})
    return dict(name=name,shapes=shapes,labels=labels,raw=raw,
                reference=dict(schema_version=2,circuit=name,expected_nets=[[p] for p in pins],devices=instances))


def single(name='RES_BASE',W=1000,L=1000):
    return fixture(name,[dict(W=W,L=L)])


def positive_cases():
    selected=samples(); batch=fixture('RES_BATCH',[s['parameters'] for s in selected]);batch['samples']=selected
    result=[batch]
    for sample in selected[:4]:
        case=fixture(sample['id']+'ALONE',[sample['parameters']]);case['samples']=[sample];result.append(case)
    return result


def fault_cases():
    i=Inputs(); names={k:v['gds_layer'] for k,v in i.layers.items()};grid=int(i.grid)
    rows=[]
    def add(identity,base,mutate=None,expected='mismatch',cause=None,drc=False,changed=None):
        fault=deepcopy({k:v for k,v in base.items() if k!='raw'})
        fault['raw']=base['raw']
        if changed is not None:
            fault['shapes']=changed['shapes'];fault['labels']=changed['labels'];fault['raw']=changed['raw']
        fault['name']=identity.replace('-','_').replace('+','PLUS');fault['reference']['circuit']=fault['name']
        if mutate:mutate(fault)
        rows.append(dict(id=identity,baseline=base,fault=fault,expected=expected,cause=cause,drc=drc))
    def erase(c,layer):c['shapes']=[r for r in c['shapes'] if r.layer!=names[layer]]
    def swap(c,a,b):c['labels']=[(layer,b if text==a else a if text==b else text,x,y) for layer,text,x,y in c['labels']]
    def bridge(c,a,b):
        positions={text:(x,y) for layer,text,x,y in c['labels']}
        x1,y1=positions[a];x2,y2=positions[b];w=i.rule('METAL1.1')
        c['shapes'] += [i.rectangle('metal1',(min(x1,x2),y1,max(x1,x2)+w,y1+w)),
                        i.rectangle('metal1',(x2,min(y1,y2),x2+w,max(y1,y2)+w))]
    base=single()
    def opened(c):
        pad, = c['raw'][0]['geometry'].terminals['A']
        contact = i.layers['contact']
        c['shapes'] = [
            r for r in c['shapes'] if not (
                (r.layer, r.datatype) == (contact['gds_layer'], contact['purposes']['drawing'])
                and pad.x1 <= r.x1 <= r.x2 <= pad.x2 and pad.y1 <= r.y1 <= r.y2 <= pad.y2)
        ]
    add('N-OPEN',base,opened)
    add('N-SHORT',base,lambda c:bridge(c,'X0A','X0B'))
    pair=fixture('RES_PAIR',[dict(W=1000,L=1000),dict(W=1500,L=1000)])
    add('N-XNET',pair,lambda c:bridge(c,'X0B','X1B'))
    add('N-TERM',pair,lambda c:swap(c,'X0B','X1B'))
    def missing(c):erase(c,'poly');erase(c,'polyres')
    add('N-MISSING',base,missing)
    extra=fixture('RES_EXTRA',[dict(W=1000,L=1000)]*2)
    def parallel(c):
        bridge(c,'X0A','X1A');bridge(c,'X0B','X1B')
        c['labels']=[row for row in c['labels'] if not row[1].startswith('X1')]
    add('N-EXTRA',base,parallel,changed=extra)
    # The wrong-type pair has the same four labelled nets on both layouts.
    from checks.lvs.devices.fixtures import single as mos_single
    wrong=mos_single('RES_TYPE_MOS',NF=1)
    typed=single('RES_TYPE_BASE')
    typed['labels']=[(layer,'X0D' if text=='X0A' else 'X0S',x,y) for layer,text,x,y in typed['labels']]
    typed['reference']['devices'][0]['terminals']=dict(A='X0D',B='X0S')
    for index,text in enumerate(('X0G','X0B')):
        x=-10000-index*2000;y=-10000
        typed['shapes'].append(i.rectangle('metal1',(x,y,x+200,y+200)))
        typed['labels'].append(('metal1',text,x+grid,y+grid))
    typed['reference']['expected_nets']=[[p] for p in ('X0D','X0G','X0S','X0B')]
    add('N-TYPE',typed,changed=wrong)
    add('N-MARK',base,lambda c:erase(c,'polyres'))  # preregistered MISMATCH, A/B merge
    for identity,kwargs in [('N-W+',dict(W=1002.5)),('N-W-',dict(W=997.5)),('N-L+',dict(L=1002.5))]:
        add(identity,base,changed=single(**kwargs),drc=True)
    add('P-AB-SWAP',base,lambda c:swap(c,'X0A','X0B'),expected='match')
    def marker(c):return next(r for r in c['shapes'] if r.layer==names['polyres'])
    def poly(c):return next(r for r in c['shapes'] if r.layer==names['poly'])
    def active(c):
        r=marker(c);c['shapes'].append(i.rectangle('active',(r.x1,r.y1,r.x2,r.y2)))
    add('R-ACTIVE',base,active,expected='recognition',cause='BODY_ACTIVE')
    def narrow(c):
        m=marker(c);p=poly(c);c['shapes'].remove(m)
        c['shapes'].append(replace(m,y1=p.y1+grid,y2=p.y2-grid))
    add('R-NARROW',base,narrow,expected='recognition',cause='PARTIAL_WIDTH')
    add('R-ORPHAN',base,lambda c:erase(c,'poly'),expected='recognition',cause='ORPHAN_MARKER')
    def contact(c):
        p=poly(c);m=marker(c);size=i.rule('CONTACT.1')
        c['shapes'].append(i.rectangle('contact',(m.x1+grid,p.y1+grid,m.x1+grid+size,p.y1+grid+size)))
    add('R-CONTACT',base,contact,expected='recognition',cause='BODY_CONTACT')
    def lshape(c):
        p=poly(c);m=marker(c);c['shapes'].remove(p)
        middle=(m.x1+m.x2)//(2*grid)*grid
        c['shapes'] += [replace(p,x2=middle),replace(p,x1=middle,y2=p.y2-grid)]
    add('R-LSHAPE',base,lshape,expected='recognition',cause='NONRECTANGULAR_BODY')
    # Third exit extends past a rectangular marker edge: body stays rectangular.
    # Cut marker's upper margin only for this control, retaining a full-width
    # body and the two valid opposite exits (DRC is not credited here).
    def third_exit(c):
        p=poly(c);m=marker(c);c['shapes'].remove(m);c['shapes'].append(replace(m,y2=p.y2))
        x=(m.x1+m.x2)//(2*grid)*grid
        c['shapes'].append(i.rectangle('poly',(x,p.y2,x+2*grid,p.y2+200)))
    add('R-THIRD',base,third_exit,expected='recognition',cause='EXIT_EDGES')
    def stretch(c,axis,threshold,delta):
        adjust=lambda value:value+delta if value>=threshold else value
        c['shapes']=[replace(r,**{axis+'1':adjust(getattr(r,axis+'1')),axis+'2':adjust(getattr(r,axis+'2'))}) for r in c['shapes']]
        c['labels']=[(layer,text,adjust(x) if axis=='x' else x,adjust(y) if axis=='y' else y) for layer,text,x,y in c['labels']]
    small=single('RES_LOW_BASE',W=100)
    top=max(r.y2 for r in small['shapes'] if r.layer==names['poly'])
    add('R-WLOW',small,lambda c:stretch(c,'y',top,-grid),expected='recognition',cause='OUT_OF_RANGE_W')
    add('R-WGRID',base,lambda c:stretch(c,'y',poly(c).y2,1),expected='recognition',cause='OFF_GRID')
    long=single('RES_LONG_BASE',L=200000)
    right=marker(long).x2
    add('R-LHIGH',long,lambda c:stretch(c,'x',right,grid),expected='recognition',cause='OUT_OF_RANGE_L')
    return rows


def integer_dbu(value):
    if isinstance(value,bool) or not isinstance(value,(int,Fraction)):
        raise ValueError('NOT_DBU')
    value=Fraction(value)
    if value.denominator!=1:raise ValueError('NOT_DBU')
    return int(value)


def write_layout(case,path):
    import klayout.db as db
    i=Inputs();layout=db.Layout();layout.dbu=float(i.dbu_nm/1000)
    cell=layout.create_cell(case['name'])
    for r in case['shapes']:
        cell.shapes(layout.layer(r.layer,r.datatype)).insert(db.Box(*(integer_dbu(v) for v in (r.x1,r.y1,r.x2,r.y2))))
    for layer,text,x,y in case['labels']:
        item=i.layers[layer]
        cell.shapes(layout.layer(item['gds_layer'],item['purposes']['label'])).insert(db.Text(text,db.Trans(integer_dbu(x),integer_dbu(y))))
    layout.write(str(path))


def registration():
    """Plain exact expectations, generated without a native tool invocation."""
    cases=fault_cases()
    return dict(schema_version=1,seed=SEED,length_unit='integer DBU',
                comparison='exact; no rounding, truncation or tolerance',
                samples=samples(),positive_batches=[dict(id=c['name'],sample_ids=[s['id'] for s in c['samples']],
                    expected='MATCH',ports='COMPLETE',application_exit=0,fresh_report=True) for c in positive_cases()],
                controls=[dict(id=r['id'],expected=r['expected'],cause=r['cause'],
                    baseline=r['baseline']['reference'],reference=r['fault']['reference'],
                    baseline_expected='MATCH',baseline_gate='actual successful unique baseline invocation',
                    application_exit='nonzero' if r['expected']=='recognition' else 0,
                    fresh_report=r['expected']!='recognition',drc_zero_non_density=r['drc']) for r in cases],
                marker_missing=dict(id='N-MARK',expected='MISMATCH',cause=None,physical_effect='A/B labels merge on unmarked conducting poly'),
                cli=[dict(id='CLI_BASE',exit=0),dict(id='CLI_N_WPLUS',exit=1),dict(id='CLI_ORPHAN',exit=2)],
                mos_regression=dict(alone_corner_repeats=8,original_controls=29,original_unique_baselines=7,
                    original_cases_unchanged=True,full_range_batches=False),
                body_definition='poly AND polyres',conductor_definition='poly NOT polyres',
                terminals=['A','B'],terminal_symmetry=[['A','B']],parameters=['W','L'],
                native_execution='NOT_RUN',native_verdict='NOT_TESTED')
