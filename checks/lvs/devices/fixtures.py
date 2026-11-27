# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Project-authored MOS fixtures. Geometry imports KLayout only when written."""
from dataclasses import replace
from fractions import Fraction
import itertools
import json
import random
from types import MappingProxyType
from generators.pcells import mos, tap, via_stack, MOSGeometry
from generators.klayout import release
from generators.pcells.tapvia import Inputs
from checks.lvs.devices.oracle import inputs as oracle_inputs, expected_parameters

SEED = 45150


def samples():
    """Exactly 45 points per class; duplicate corners are intentional controls."""
    i = Inputs()
    rows = []
    rng = random.Random(SEED)
    for kind in ('nfet_core','pfet_core'):
        contract = json.loads((i.root/'devices'/ (kind+'.json')).read_text())
        axes = []
        for key in ('W','L','NF'):
            p = contract['parameters'][key]
            lo,hi,grid = (i.resolve(p[k]) for k in ('min','max','grid'))
            middle = ((lo+hi)//(2*grid))*grid
            axes.append((lo,middle,hi,grid))
        points = [('corner', values) for values in itertools.product(*[(a[0],a[2]) for a in axes])]
        points += [('grid',values) for values in itertools.product(*[a[:3] for a in axes])]
        points += [('random',tuple(rng.randint(int(lo/grid),int(hi/grid))*grid for lo,mid,hi,grid in axes)) for _ in range(10)]
        for index,(category,values) in enumerate(points):
            params = {key: int(value) if value.denominator == 1 else float(value) for key,value in zip(('W','L','NF'),values)}
            params['M'] = 1
            canonical = expected_parameters(params)
            rows.append(dict(id=('N' if kind=='nfet_core' else 'P')+f'{index:02d}',device=kind,
                             category=category,parameters=params,canonical=canonical,
                             half_nm=any(Fraction(str(params[k])).denominator == 2 for k in ('W','L'))))
    return rows


def shifted(rectangles, dx=0, dy=0):
    return [replace(r,x1=r.x1+dx,x2=r.x2+dx,y1=r.y1+dy,y2=r.y2+dy) for r in rectangles]


def extended_nf65(geometry, i):
    """Explicit last-sector repetition; never weaken the public PCell validator."""
    poly = i.layers['poly']['gds_layer']
    active = i.layers['active']['gds_layer']
    gate_rects = sorted([r for r in geometry.rectangles if r.layer == poly],key=lambda r:r.x1)
    # The strap is above active and has a different lower edge.
    fingers = [r for r in gate_rects if r.y1 < 0]
    pitch = fingers[-1].x1-fingers[-2].x1
    last = fingers[-1]
    right = max(r.x2 for r in geometry.rectangles if r.layer==active)
    shapes = []
    for r in geometry.rectangles:
        if r.x1 < last.x1 and r.x2 >= right:
            shapes.append(replace(r,x2=r.x2+pitch))
        elif r.layer==poly and r.y1>=0:
            shapes.append(replace(r,x2=r.x2+pitch))
        else:
            shapes.append(r)
    shapes.append(replace(last,x1=last.x1+pitch,x2=last.x2+pitch))
    for r in geometry.rectangles:
        if r.x1 > last.x2 and r.layer in (active,i.layers['contact']['gds_layer'],i.layers['metal1']['gds_layer']):
            shapes.extend(shifted([r],pitch))
    terminals = dict(geometry.terminals)
    terminals['D'] = terminals['D']+tuple(shifted([terminals['S'][-1]],pitch))
    terminals['B'] = tuple(replace(r,x2=r.x2+pitch) for r in terminals['B'])
    return MOSGeometry(tuple(shapes),MappingProxyType(terminals))


def fixture(name, devices, reference_devices=None, mutation=None):
    """Route D/S on separate M2 buses and contact taps on both sides of active.

    devices entries carry parameters and optional shared label prefix. Same
    prefixes explicitly wire parallel islands with aligned M2 buses.
    """
    name = name.replace('-', '_').replace('+', 'PLUS')
    i = Inputs()
    _,dbu,grid = oracle_inputs()
    metal = i.layers['metal1']['gds_layer']
    space = i.rule('METAL1.2')
    wire = max(i.rule('METAL1.1'),i.rule('METAL2.1'))
    link = via_stack(bottom='metal1',top=2,rows=1,columns=1)
    link_box = (min(r.x1 for r in link),min(r.y1 for r in link),max(r.x2 for r in link),max(r.y2 for r in link))
    pitch = max(4*space,4*wire,link_box[3]-link_box[1]+2*space)
    bottom_d, bottom_s = -4*pitch,-2*pitch
    tap_y = -10*pitch
    body_y = -12*pitch
    shapes, labels, instances, raw = [], [], [], []
    shared = {}
    offset = 0
    def rect(layer,box):
        r=i.rectangle(layer,box); shapes.append(r); return r
    def join(layer,x1,y1,x2,y2,width=wire):
        rect(layer,(min(x1,x2),min(y1,y2),max(x1,x2)+width,max(y1,y2)+width))
    def via(x,y,bottom='metal1',top=2):
        shapes.extend(shifted(via_stack(bottom='metal1' if bottom=='metal2' else bottom,top=top,rows=1,columns=1),int(x),int(y)))
    for number,entry in enumerate(devices):
        p = entry['parameters']
        prefix = entry.get('prefix',f'X{number}')
        kind = entry['device']
        geometry = mos(kind,**p)
        if mutation=='nf65':
            geometry=extended_nf65(geometry,i)
        moved = shifted(geometry.rectangles,offset)
        terminals = {k:shifted(v,offset) for k,v in geometry.terminals.items()}
        start=len(shapes)
        shapes.extend(moved)
        raw.append(dict(start=start,count=len(moved),geometry=geometry,dx=offset))
        total=max(r.x2 for r in terminals['B'])
        left=min(r.x1 for r in terminals['B'])
        w=Fraction(str(p['W']))/dbu
        top_y = w+10*pitch
        top_b = w+12*pitch
        for terminal,y in [('S',bottom_s),('D',bottom_d)]:
            for pad in terminals[terminal]:
                x=pad.x1
                join('metal1',x,y,x,pad.y1,wire)
                via(x,y)
            rect('metal2',(left,y,total,y+wire))
        g=terminals['G'][0]
        labels.append(('metal1',prefix+'G',g.x1+grid,g.y1+grid))
        for y in (tap_y,top_y):
            # Two rows at <=10 um pitch cover long channels without changing
            # PRJ.WELL.TAP.1; each placed tap has its own real contacts.
            step=int(Fraction(10000)/dbu)
            xs=list(range(int(left),int(total)+1,step))
            if not xs or xs[-1] != int(total): xs.append(int(total))
            for x in xs:
                taps=shifted(tap(kind='ptap' if kind=='nfet_core' else 'ntap',W=200,L=200),x,int(y))
                shapes.extend(taps)
                pad=next(r for r in taps if r.layer==metal)
                by=body_y if y==tap_y else top_b
                join('metal1',pad.x1,by,pad.x1,pad.y1)
                via(pad.x1,by)
            rect('metal2',(left,body_y if y==tap_y else top_b,total+int(1000/dbu), (body_y if y==tap_y else top_b)+wire))
        body_layer='pwell' if kind=='nfet_core' else 'nwell'
        # An explicit same-well enclosure joins all body taps, without joining
        # the source/drain implant to the well electrically.
        margin=i.rule('ACTIVE.3')
        rect(body_layer,(left-margin,tap_y-margin,total+int(1000/dbu)+margin,top_y+int(1000/dbu)+margin))
        bx=left-4*pitch
        for by in (body_y,top_b):
            join('metal2',bx,by,left,by)
            via(bx,by,bottom='metal2',top=3)
        join('metal3',bx,body_y,bx,top_b)
        for terminal,y in [('D',bottom_d),('S',bottom_s),('B',body_y)]:
            labels.append(('metal2',prefix+terminal,int(left+grid),int(y+grid)))
        if prefix in shared:
            previous=shared[prefix]
            for y in (bottom_d,bottom_s,body_y):
                join('metal2',previous['right'],y,left,y)
            # Connect the poly contacts through M2, distinct from the B buses.
            for pad in (previous['gate'],g): via(pad.x1,pad.y1)
            join('metal2',previous['gate'].x1,previous['gate'].y1,g.x1,g.y1)
        shared[prefix]=dict(right=total,gate=g)
        instances.append(dict(name=f'M{number}',device=kind,terminals={t:prefix+t for t in ('D','G','S','B')},parameters=p))
        offset=int(total+20000/dbu)
    # One label per net is enough even when two islands are explicitly wired.
    labels=list({(layer,text):(layer,text,x,y) for layer,text,x,y in labels}.values())
    reference_devices=reference_devices if reference_devices is not None else instances
    pins=sorted({label for d in reference_devices for label in d['terminals'].values()})
    spec=dict(schema_version=2,circuit=name,expected_nets=[[p] for p in pins],devices=reference_devices)
    return dict(name=name,shapes=shapes,labels=labels,reference=spec,raw=raw,shared=shared)


def single(name='BASE',kind='nfet_core',W=1000,L=1000,NF=2):
    return fixture(name,[dict(device=kind,parameters=dict(W=W,L=L,NF=NF,M=1))])


def positive_cases(kind):
    selected=[s for s in samples() if s['device']==kind]
    result=[]
    for n in range(0,len(selected),30):
        batch=selected[n:n+30]
        case=fixture(('N' if kind=='nfet_core' else 'P')+f'BATCH{n//30}',batch)
        case['samples']=batch
        result.append(case)
    # Four of eight already-counted corners are rerun alone (indices 0,3,4,7).
    for index in (0,3,4,7):
        sample=selected[index]
        case=fixture(sample['id']+'ALONE',[sample]);case['samples']=[sample];result.append(case)
    return result


def fault_cases():
    """Every fault carries its own well-formed matching baseline."""
    i=Inputs(); grid=int(i.grid)
    names={k:v['gds_layer'] for k,v in i.layers.items()}
    results=[]
    def add(identity,base,mutate=None,kind='mismatch',cause=None,parameter=False):
        from copy import deepcopy
        fault=dict(base,shapes=list(base['shapes']),labels=list(base['labels']),reference=deepcopy(base['reference']))
        fault['name']=identity.replace('-', '_').replace('+', 'PLUS'); fault['reference']['circuit']=fault['name']
        if mutate: mutate(fault)
        results.append(dict(id=identity,baseline=base,fault=fault,expected=kind,cause=cause,drc=parameter))
    def replacement(identity,baseline,changed,parameter=True):
        changed['name']=identity.replace('-', '_').replace('+', 'PLUS')
        changed['reference']=json.loads(json.dumps(baseline['reference']))
        changed['reference']['circuit']=changed['name']
        results.append(dict(id=identity,baseline=baseline,fault=changed,expected='mismatch',cause=None,drc=parameter))
    base=single()
    def remove_contact(c):
        terminal=base['raw'][0]['geometry'].terminals['D'][0]
        c['shapes']=[r for r in c['shapes'] if not (r.layer==names['contact'] and terminal.x1<=r.x1 and r.x2<=terminal.x2 and terminal.y1<=r.y1 and r.y2<=terminal.y2)]
    add('N-OPEN',base,remove_contact)
    def short(c):
        positions={label:(x,y) for layer,label,x,y in c['labels']}
        x,y1=positions['X0D'];_,y2=positions['X0S']
        width=i.rule('METAL2.1')
        c['shapes'].append(i.rectangle('metal2',(x,min(y1,y2),x+width,max(y1,y2)+width)))
    add('N-SHORT',base,short)
    pair=fixture('PAIR',[dict(device='nfet_core',parameters=dict(W=1000,L=1000,NF=2,M=1))]*2)
    def cross(c):
        g=c['shared']['X0']['gate']
        _,_,x,y=next(label for label in c['labels'] if label[1]=='X1D')
        d=next(r for r in c['shapes'] if r.layer==names['metal2'] and r.x1<=x<r.x2 and r.y1<=y<r.y2)
        for pad,bottom in [(g,'metal1'),(d,'metal2')]:
            c['shapes']+=shifted(via_stack(bottom='metal1',top=4,rows=1,columns=1),pad.x1,pad.y1)
        width=i.rule('METAL4.1')
        c['shapes'].append(i.rectangle('metal4',(g.x1,d.y1,g.x1+width,g.y1+width)))
        c['shapes'].append(i.rectangle('metal4',(g.x1,d.y1,d.x1+width,d.y1+width)))
    add('N-XNET',pair,cross)
    def swap(c,a,b):
        c['labels']=[(layer,b if label==a else a if label==b else label,x,y) for layer,label,x,y in c['labels']]
    add('N-TERM',base,lambda c:swap(c,'X0D','X0G'))
    add('N-BULK',pair,lambda c:swap(c,'X0B','X1B'))
    def missing(c):
        erase=set(c['shapes'][c['raw'][0]['start']:c['raw'][0]['start']+c['raw'][0]['count']])
        c['shapes']=[r for r in c['shapes'] if r not in erase or r.layer==names['metal1']]
    add('N-MISSING',base,missing)
    entries=[dict(device='nfet_core',parameters=dict(W=1000,L=1000,NF=2,M=1),prefix='X0')]*2
    replacement('N-EXTRA',base,fixture('EXTRA',entries),False)
    replacement('N-TYPE',base,single(kind='pfet_core'),False)
    for identity,kwargs in [('N-W+',{'W':1002.5}),('N-W-',{'W':997.5}),('N-L+',{'L':1002.5})]:
        replacement(identity,base,single(**kwargs))
    nf4=single(NF=4)
    replacement('N-NF',nf4,single(NF=3))
    replacement('N-NF-SPLIT',nf4,fixture('SPLIT',entries))
    replacement('N-PTYPE',base,single(kind='pfet_core'))
    nf1=single(NF=1)
    add('P-SD-SWAP',nf1,lambda c:swap(c,'X0D','X0S'),kind='match')
    add('P-OUTER-S',base,kind='match')
    def remove_layer(c,layer): c['shapes']=[r for r in c['shapes'] if r.layer != names[layer]]
    for identity,layer,cause in [('R-IMPLANT','nimplant','MISSING_IMPLANT'),('R-VTG','vtg','MISSING_VTG'),('R-WELL','pwell','GATE_OUTSIDE_WELL')]:
        add(identity,base,lambda c,layer=layer:remove_layer(c,layer),kind='recognition',cause=cause)
    def clone_layer(c,source,target):
        c['shapes'] += [replace(r,layer=names[target]) for r in c['shapes'] if r.layer==names[source]]
    for identity,source,target,cause in [('R-BOTH','nimplant','pimplant','BOTH_IMPLANTS'),('R-VTH','vtg','vth','UNSUPPORTED_VTH'),('R-THKOX','vtg','thkox','UNSUPPORTED_THKOX')]:
        if target == 'thkox' and not release.includes('devices/thkox'):
            continue
        add(identity,base,lambda c,s=source,t=target:clone_layer(c,s,t),kind='recognition',cause=cause)
    def varactor(c):
        c['shapes']=[replace(r,layer=names['nwell']) if r.layer==names['pwell'] else r for r in c['shapes']]
    add('R-VARACTOR',base,varactor,kind='recognition',cause='UNSUPPORTED_GATE_CLASS')
    def lshape(c):
        r=next(r for r in c['shapes'] if r.layer==names['poly'] and r.y1<0)
        c['shapes'].remove(r)
        c['shapes'] += [replace(r,y2=1000),replace(r,x2=r.x2-grid,y1=1000)]
    add('R-LSHAPE',base,lshape,kind='recognition',cause='NONRECTANGULAR_GATE')
    def different(c):
        found=False
        changed=[]
        for r in c['shapes']:
            if not found and r.layer==names['poly'] and r.y1<0:
                r=replace(r,x2=r.x2+grid);found=True
            changed.append(r)
        c['shapes']=changed
    add('R-AMBIGUOUS',base,different,kind='recognition',cause='AMBIGUOUS_GATE_DIMENSIONS')
    def stretch(c,axis,threshold,delta):
        def val(v): return v+delta if v>=threshold else v
        c['shapes']=[replace(r,**{axis+'1':val(getattr(r,axis+'1')),axis+'2':val(getattr(r,axis+'2'))}) for r in c['shapes']]
        c['labels']=[(layer,label,val(x) if axis=='x' else x,val(y) if axis=='y' else y) for layer,label,x,y in c['labels']]
    small=single(W=90)
    add('R-WLOW',small,lambda c:stretch(c,'y',180,-grid),kind='recognition',cause='OUT_OF_RANGE_W')
    add('R-WGRID',small,lambda c:stretch(c,'y',180,2),kind='recognition',cause='OFF_GRID')
    long=single(L=20000,NF=1)
    first=next(r for r in long['shapes'] if r.layer==names['poly'] and r.y1<0)
    add('R-LHIGH',long,lambda c:stretch(c,'x',first.x2,grid),kind='recognition',cause='OUT_OF_RANGE_L')
    many=single(NF=64)
    fault=fixture('R-NF65',[dict(device='nfet_core',parameters=dict(W=1000,L=1000,NF=64,M=1))],mutation='nf65')
    fault['reference']=json.loads(json.dumps(many['reference']));fault['reference']['circuit']=fault['name']
    results.append(dict(id='R-NF65',baseline=many,fault=fault,expected='recognition',cause='OUT_OF_RANGE_NF',drc=False))
    return results


def write_layout(case,path):
    import klayout.db as db
    i=Inputs(); layout=db.Layout();layout.dbu=float(i.dbu_nm/1000)
    cell=layout.create_cell(case['name'])
    for r in case['shapes']:
        cell.shapes(layout.layer(r.layer,r.datatype)).insert(db.Box(r.x1,r.y1,r.x2,r.y2))
    for layer, points in case.get('polygons', ()):
        index = layout.layer(i.layers[layer]['gds_layer'], i.layers[layer]['purposes']['drawing'])
        cell.shapes(index).insert(db.Polygon([db.Point(x, y) for x, y in points]))
    for layer,text,x,y in case['labels']:
        item=i.layers[layer]
        cell.shapes(layout.layer(item['gds_layer'],item['purposes']['label'])).insert(db.Text(text,db.Trans(x,y)))
    layout.write(str(path))
