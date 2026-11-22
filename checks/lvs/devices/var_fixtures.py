# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Varactor layouts and independent two-terminal W/L/NF reference records."""
from copy import deepcopy
from fractions import Fraction

from generators.pcells import var_nmos, tap, via_stack
from generators.pcells.tapvia import Inputs
from checks.lvs.devices.fixtures import shifted
from checks.lvs.devices.res_fixtures import write_layout


def fixture(name, parameters):
    """Keep the PCell unchanged; provide its caller-owned ntap and NW route."""
    i=Inputs();shapes=[];labels=[];instances=[];raw=[]
    dy=0
    for index,p in enumerate(parameters):
        geometry=var_nmos(**p)
        moved=shifted(geometry.rectangles,dy=dy)
        raw.append(dict(geometry=geometry,dy=dy,start=len(shapes),count=len(moved)))
        shapes.extend(moved)
        active=max((r for r in geometry.rectangles if r.layer==i.layers['active']['gds_layer']),key=lambda r:r.x2-r.x1)
        gap=int(max(i.rule(k) for k in ('ACTIVE.2','IMPLANT.4','POLY.5','WELL.3')))
        dx=active.x2+gap
        context=shifted(tap(kind='ntap',W=200,L=200),dx,dy)
        shapes.extend(context)
        pad=next(r for r in context if r.layer==i.layers['metal1']['gds_layer'])
        bus=shifted(geometry.terminals['NW'],dy=dy)[0]
        shapes.append(i.rectangle('metal1',(bus.x1,bus.y1,pad.x2,bus.y2)))
        well=[r for r in moved+context if r.layer==i.layers['nwell']['gds_layer']]
        margin=int(i.rule('ACTIVE.3'))
        shapes.append(i.rectangle('nwell',(min(r.x1 for r in well),min(r.y1 for r in well)-margin,
            max(r.x2 for r in well)+margin,max(r.y2 for r in well)+margin)))
        prefix=f'X{index}'
        for terminal,pads in geometry.terminals.items():
            landing=shifted(pads,dy=dy)[0]
            labels.append(('metal1',prefix+terminal,landing.x1+int(i.grid),landing.y1+int(i.grid)))
        instances.append(dict(name=f'V{index}',device='var_nmos',
            terminals={t:prefix+t for t in ('G','NW')},parameters=dict(p)))
        dy+=max(r.y2 for r in geometry.rectangles)-min(r.y1 for r in geometry.rectangles)+2*gap+2*margin
    pins=[t for instance in instances for t in instance['terminals'].values()]
    return dict(name=name,shapes=shapes,labels=labels,raw=raw,
        reference=dict(schema_version=2,circuit=name,expected_nets=[[p] for p in pins],devices=instances))


def single(name='VAR_BASE',W=1000,L=1000,NF=2):
    return fixture(name,[dict(W=W,L=L,NF=NF)])


def parallel():
    """Two drawn devices share G and NW through separate metal2 routes."""
    case=fixture('VAR_PARALLEL',[dict(W=1000,L=1000,NF=2)]*2)
    i=Inputs();link=via_stack(bottom='metal1',top=2,rows=1,columns=1)
    lower=next(r for r in link if r.layer==i.layers['metal1']['gds_layer'])
    for terminal in ('G','NW'):
        landings=[]
        for raw in case['raw']:
            pad=shifted(raw['geometry'].terminals[terminal],dy=raw['dy'])[0]
            x=pad.x1 if terminal=='G' else pad.x2-(lower.x2-lower.x1)
            moved=shifted(link,x-lower.x1,pad.y1-lower.y1)
            case['shapes'].extend(moved)
            landings.extend(r for r in moved if r.layer==i.layers['metal2']['gds_layer'])
        case['shapes'].append(i.rectangle('metal2',(min(r.x1 for r in landings),min(r.y1 for r in landings),
            max(r.x2 for r in landings),max(r.y2 for r in landings))))
    case['reference']['expected_nets']=[['X0G','X1G'],['X0NW','X1NW']]
    return case


def positive_cases():
    from checks.models.varactor.samples import samples
    return [fixture('VAR_GRID',samples()),single(),single('VAR_ONE',NF=1),
            fixture('VAR_PAIR',[dict(W=1000,L=1000,NF=2)]*2),parallel()]


def fault_cases():
    base=single(); rows=[]
    def add(label,change):
        fault={**base,'reference':deepcopy(base['reference']),'name':label}
        fault['reference']['circuit']=label
        change(fault)
        rows.append(dict(id=label,baseline=base,fault=fault,expected='mismatch',cause=None))
    for name,value in [('W',1002.5),('L',1002.5),('NF',1)]:
        add('VAR_WRONG_'+name,lambda c,k=name,v=value:c['reference']['devices'][0]['parameters'].__setitem__(k,v))
    def swapped(c):
        terminals=c['reference']['devices'][0]['terminals']
        terminals['G'],terminals['NW']=terminals['NW'],terminals['G']
    add('VAR_SWAPPED',swapped)
    def missing(c):c['reference']['devices']=[]
    add('VAR_MISSING',missing)
    # Both directions, both polarities: identical apparent connections and
    # dimensions must still not identify distinct device classes as equivalent.
    for kind in ('nfet_core','pfet_core'):
        def mos_reference(c,kind=kind):
            d=c['reference']['devices'][0]
            d['device']=kind;d['parameters']['M']=1
            d['terminals']={'D':'X0NW','G':'X0G','S':'X0NW','B':'X0NW'}
        add('VAR_AS_'+kind,mos_reference)
        from checks.lvs.devices.fixtures import fixture as mos_fixture
        original=mos_fixture('MOS_AS_VAR_'+kind,[dict(device=kind,parameters=dict(W=1000,L=1000,NF=2,M=1),prefix='X0')])
        fault={**original,'reference':deepcopy(original['reference'])}
        d=fault['reference']['devices'][0];d['device']='var_nmos';d['parameters'].pop('M')
        d['terminals']={'G':'X0G','NW':'X0S'}
        rows.append(dict(id=original['name'],baseline=original,fault=fault,expected='mismatch',cause=None))
    pair=parallel()
    fault={**pair,'name':'VAR_PARALLEL_MISSING','reference':deepcopy(pair['reference'])}
    fault['reference']['circuit']=fault['name']
    fault['reference']['devices'].pop()
    rows.append(dict(id=fault['name'],baseline=pair,fault=fault,expected='mismatch',cause=None))
    return rows
