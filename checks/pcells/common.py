# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""PCell fixtures, geometry substitutions and connectivity controls."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
D = ROOT
OUT = ROOT/'build/checks/pcells'
from generators.pcells import zpdk45_pcells as api
from generators.pcells.tapvia import Inputs


def plan():
    from checks.pcells.sampling import registration
    return registration()


def drawing(ly, cell, rectangles):
    import klayout.db as db
    for r in rectangles:
        cell.shapes(ly.layer(r.layer,r.datatype)).insert(db.Box(int(r.x1),int(r.y1),int(r.x2),int(r.y2)))


def drc_controls():
    import klayout.db as db
    i = Inputs(D)
    result = []
    for record in plan()['drc_controls']:
        ly = db.Layout(); ly.dbu = float(i.dbu_nm/1000)
        top = ly.create_cell(record['id'])
        if record['id']=='broken_mos':
            cell = api.create(ly, 'nfet_core', dict(W=1000,L=1000,NF=2,M=1))
            top.insert(db.CellInstArray(cell.cell_index(), db.Trans()))
        else:
            device, params = ('res_poly', dict(W=100,L=500)) if record['id']=='broken_passive' else ('via_stack', dict(bottom='poly',top=1,rows=1,columns=1))
            cell = api.create(ly,device,params)
            top.insert(db.CellInstArray(cell.cell_index(), db.Trans()))
            top.flatten(True)
            layer = i.layers['polyres' if record['id']=='broken_passive' else 'poly']
            shapes = top.shapes(ly.layer(layer['gds_layer'],layer['purposes']['drawing']))
            original = list(shapes.each())
            if len(original)!=1: raise ValueError('Control expects one selected rectangle')
            b = original[0].box
            mutated = db.Box(b.left,b.bottom+int(i.grid),b.right,b.top) if record['id']=='broken_passive' else db.Box(b.left+int(i.grid),b.bottom,b.right,b.top)
            shapes.clear(); shapes.insert(mutated)
        path = OUT/(record['id']+'.gds'); ly.write(str(path))
        result.append((record,path))
    return result


def lvs_case(row):
    """Use unchanged builders and remove exactly their raw device rectangles."""
    from checks.lvs.devices import fixtures as mos, res_fixtures as res, mom_fixtures as mom, dio_fixtures as dio
    name, p, identity = row['device'], row['parameters'], row['id']
    if name in ('nfet_core','pfet_core'):
        case = mos.fixture(identity, [row])
    elif name=='var_nmos':
        from checks.lvs.devices import var_fixtures
        case = var_fixtures.fixture(identity, [p])
    elif name=='res_poly':
        case = res.fixture(identity, [p])
    elif name=='cap_mom':
        case = mom.fixture(identity, [p])
    elif name in ('dio_np','dio_pn'):
        case = dio.fixture(identity, [(name,p)])
    else:
        # Schema 1: independent declared expected connectivity, labelled at
        # generator terminal landing centres (Layout reference semantics).
        i = Inputs(D); rectangles = api.geometry(D,name,p)
        def label(layer,text):
            r = next(r for r in rectangles if r.layer==i.layers[layer]['gds_layer'])
            return layer,text,(r.x1+r.x2)//2,(r.y1+r.y2)//2
        context=[]
        if name in ('tap', 'guard_ring'):
            active=next(r for r in rectangles if r.layer==i.layers['active']['gds_layer'])
            metal=[r for r in rectangles if r.layer==i.layers['metal1']['gds_layer']]
            # Generic text must touch active without also touching an unconnected
            # metal when contacts are removed. Expose a small active lead where
            # the tap's metal landing otherwise covers the complete active.
            point=(active.x1+1,active.y1+1)
            if any(r.x1<=point[0]<=r.x2 and r.y1<=point[1]<=r.y2 for r in metal):
                x=min(r.x1 for r in metal)-int(i.rule('ACTIVE.1'))
                lead=(x,active.y1,active.x1+int(i.grid),active.y2)
                context.append(i.rectangle('active',lead))
                variant=i.tap_layers(p['kind'])
                for role,margin in (('well',i.rule('ACTIVE.3')),('implant',i.rule('PRJ.IMPLANT.1'))):
                    context.append(i.rectangle(variant[role],(lead[0]-margin,lead[1]-margin,
                                                              lead[2]+margin,lead[3]+margin)))
                point=(x+int(i.grid),(active.y1+active.y2)//2)
            labels = [label('metal1','BODY'), ('active','ACTIVE',*point)]
            groups = [['BODY','ACTIVE']]
        else:
            labels = [label(p['bottom'],'LOWER'),label('metal'+str(p['top']),'UPPER')]; groups = [['LOWER','UPPER']]
        return dict(name=identity, shapes=context, labels=labels,
                    reference=dict(schema_version=1,circuit=identity,expected_nets=groups)), (0,0)
    raw = case['raw'][0]
    dx,dy = raw.get('dx',0),raw.get('dy',0)
    removal = Counter(replace(r,x1=r.x1+dx,x2=r.x2+dx,y1=r.y1+dy,y2=r.y2+dy) for r in raw['geometry'].rectangles)
    keep = []
    for r in case['shapes']:
        if removal[r]: removal[r]-=1
        else: keep.append(r)
    if any(removal.values()): raise ValueError('Builder substitution did not find every device rectangle')
    case['shapes'] = keep
    return case, (dx,dy)


def write_lvs(row, identity=None):
    import klayout.db as db
    i = Inputs(D)
    case, (dx,dy) = lvs_case(row)
    ly = db.Layout(); ly.dbu = float(i.dbu_nm/1000)
    top = ly.create_cell(identity or row['id'])
    drawing(ly,top,case['shapes'])
    cell = api.create(ly,row['device'],row['parameters'])
    top.insert(db.CellInstArray(cell.cell_index(),db.Trans(dx,dy)))
    if row['device']=='via_stack' and row['parameters']['bottom']=='active':
        # The landing primitive requires caller context; use the contract's
        # first tap polarity so this is a body contact, not a diode.
        variant = i.tap_layers(api.contracts(D)['tap']['parameters']['kind']['values'][0])
        active = next(r for r in api.geometry(D, row['device'], row['parameters']) if r.layer==i.layers['active']['gds_layer'])
        for role, margin in (('well', i.rule('ACTIVE.3')),
                             ('implant', max(i.rule('PRJ.IMPLANT.1'), i.rule('IMPLANT.2')))):
            layer = variant[role]
            width = i.value('width', layer)
            context = i.rectangle(layer, (active.x1-margin, active.y1-margin,
                max(active.x2+margin, active.x1-margin+width),
                max(active.y2+margin, active.y1-margin+width)))
            top.shapes(ly.layer(context.layer, context.datatype)).insert(db.Box(context.x1, context.y1, context.x2, context.y2))
    for layer,text,x,y in case['labels']:
        entry = i.layers[layer]
        # Active/poly schema-1 ports use the admitted generic text purpose;
        # these primitives have no dedicated label purpose in the technology.
        if 'label' not in entry['purposes']:
            entry = i.layers['text']; purpose = 'drawing'
        else: purpose = 'label'
        top.shapes(ly.layer(entry['gds_layer'],entry['purposes'][purpose])).insert(db.Text(text,db.Trans(int(x),int(y))))
    # The existing flow consumes flat layouts. The substituted geometry was
    # instantiated through ZPDK45 and is flattened only at this writer boundary.
    top.flatten(True)
    path = OUT/((identity or row['id'])+'_lvs.gds'); ly.write(str(path))
    reference = deepcopy(case['reference']); reference['circuit'] = top.name
    return path, reference


def lvs_controls():
    """Wrong W and non-equivalent terminal-net assignment, MOS and resistor."""
    rows = []
    for device in ('nfet_core','res_poly'):
        parameters = dict(W=1000,L=1000)
        if device=='nfet_core': parameters.update(NF=2,M=1)
        row = dict(id=device+'_control_base', device=device, parameters=parameters)
        path, reference = write_lvs(row)
        rows.append((dict(id=row['id'],device=device,exit=0),path,reference))
        for control in [r for r in plan()['lvs_controls'] if r['device']==device]:
            changed = deepcopy(reference)
            if control['fault']=='wrong_W':
                changed['devices'][0]['parameters']['W'] += float(Inputs(D).grid*Inputs(D).dbu_nm)
            else:
                # Short G to D (MOS), A to B (resistor) in the reference. All
                # required labelled nets remain declared, so this is exit 1.
                terminals = changed['devices'][0]['terminals']
                a,b = ('G','D') if device=='nfet_core' else ('A','B')
                terminals[a] = terminals[b]
            rows.append((control,path,changed))
    import klayout.db as db
    for device in ('tap', 'guard_ring'):
        from checks.pcells.sampling import samples
        row = next(r for r in samples() if r['device'] == device)
        path, reference = write_lvs(row, device+'_contact_control')
        ly = db.Layout(); ly.read(str(path))
        layer = Inputs(D).layers['contact']
        shapes = ly.top_cell().shapes(ly.layer(layer['gds_layer'], layer['purposes']['drawing']))
        assert not shapes.is_empty(), 'Contact removal control has no contacts'
        shapes.clear(); ly.write(str(path))
        rows.append((dict(id=device+'_no_contacts', device=device, exit=1), path, reference))
    return rows
