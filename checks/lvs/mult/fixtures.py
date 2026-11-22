# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Draw explicit parallel islands with D/G/S straps and one shared body tap."""
from copy import deepcopy
from fractions import Fraction
import itertools
import json
from pathlib import Path
import random

from generators.pcells import mos, tap, via_stack
from generators.pcells.tapvia import Inputs
from checks.lvs.devices.fixtures import shifted, write_layout

SEED = 700045


def samples():
    i = Inputs()
    rng = random.Random(SEED)
    rows = []
    for kind in ('nfet_core', 'pfet_core'):
        contract = json.loads((i.root/'devices'/(kind+'.json')).read_text())
        axes = {k: [i.resolve(contract['parameters'][k][b]) for b in ('min','max','grid')] for k in ('W','L','NF','M')}
        points = [dict(zip(('M','W','L','NF'), values)) for values in itertools.product((2,100), *(axes[k][:2] for k in ('W','L','NF')))]
        points.append(dict(M=2, **{k: ((lo+hi)//(2*step))*step for k,(lo,hi,step) in axes.items() if k!='M'}))
        points += [dict(M=rng.randint(2,99), **{k:rng.randint(int(lo/step),int(hi/step))*step for k,(lo,hi,step) in axes.items() if k!='M'}) for _ in range(6)]
        for n, point in enumerate(points):
            p = {k:int(v) if Fraction(v).denominator==1 else float(v) for k,v in point.items()}
            rows.append(dict(id=('N' if kind=='nfet_core' else 'P')+f'{n:02}', device=kind, parameters=p))
    return rows


def fixture(row, copies=None, wrong_d=False, pcell_m=1):
    i = Inputs()
    p = row['parameters']
    count = p['M'] if copies is None else copies
    geometry = mos(row['device'], **dict(p, M=pcell_m))
    wire = max(i.rule('METAL1.1'), i.rule('METAL2.1'))
    pitch = 2000/i.dbu_nm
    width = max(r.x2 for r in geometry.rectangles)-min(r.x1 for r in geometry.rectangles)
    spacing = width + 4*pitch
    shapes = []
    labels = []
    def rect(layer, box):
        shapes.append(i.rectangle(layer, tuple(map(int,box))))
    def join(layer,x1,y1,x2,y2):
        rect(layer,(min(x1,x2),min(y1,y2),max(x1,x2)+wire,max(y1,y2)+wire))
    via_template = via_stack(bottom='metal1',top=2,rows=1,columns=1)
    def via(x,y):
        shapes.extend(shifted(via_template,int(x),int(y)))
    buses = dict(D=-4*pitch,S=-2*pitch)
    gate_y = geometry.terminals['G'][0].y1
    last = (count-1)*spacing + width
    for n in range(count):
        dx = int(n*spacing)
        shapes.extend(shifted(geometry.rectangles,dx))
        for t,y in buses.items():
            for pad in shifted(geometry.terminals[t],dx):
                join('metal1',pad.x1,y,pad.x1,pad.y1)
                via(pad.x1,y)
            pads = shifted(geometry.terminals[t],dx)
            if wrong_d and t=='D' and n==count-1:
                join('metal2',pads[0].x1,y,pads[-1].x1,y)
                labels.append(('metal2','OTHER',pads[0].x1+int(i.grid),int(y+i.grid)))
        g = shifted(geometry.terminals['G'],dx)[0]
        via(g.x1,g.y1)
    for t,y in buses.items():
        end = last if not (wrong_d and t=='D') else (count-2)*spacing+width
        join('metal2',0,y,end,y)
        labels.append(('metal2',t,int(i.grid),int(y+i.grid)))
    g = geometry.terminals['G'][0]
    join('metal2',g.x1,gate_y,g.x1+(count-1)*spacing,gate_y)
    labels.append(('metal2','G',int(g.x1+i.grid),int(gate_y+i.grid)))
    # One contacted shared body, explicitly enclosed by the same continuous well.
    body = shifted(tap(kind='ptap' if row['device']=='nfet_core' else 'ntap',W=200,L=200),int(-2*pitch),int(-6*pitch))
    shapes.extend(body)
    well = 'pwell' if row['device']=='nfet_core' else 'nwell'
    rect(well,(-3*pitch,-7*pitch,last+pitch,max(r.y2 for r in geometry.rectangles)+pitch))
    metal = i.layers['metal1']['gds_layer']
    pad = next(r for r in body if r.layer==metal)
    labels.append(('metal1','B',pad.x1+int(i.grid),pad.y1+int(i.grid)))
    name = row['id']
    reference = dict(schema_version=2,circuit=name,expected_nets=[[t] for t in ('D','G','S','B')],
                     devices=[dict(name='M0',device=row['device'],parameters=deepcopy(p),terminals={t:t for t in ('D','G','S','B')})])
    if wrong_d:
        reference['expected_nets'].append(['OTHER'])
    return dict(name=name,shapes=shapes,labels=labels,reference=reference)


