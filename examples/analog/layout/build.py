# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Integer-grid circuit routing. KLayout is imported only by the GDS writer."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
import json

from generators.pcells import mos, tap, via_stack
from generators.pcells.tapvia import Inputs, ROOT

DESIGNS = Path(__file__).resolve().parents[1] / 'design'


@dataclass(frozen=True)
class Layout:
    name: str
    rectangles: tuple
    labels: tuple
    pins: tuple
    taps: tuple
    control_routes: tuple

    def canonical_bytes(self):
        return (json.dumps(asdict(self), sort_keys=True, separators=(',', ':'))+'\n').encode()


def load(name):
    return json.loads((DESIGNS / (name + '.json')).read_text())


def validate(design, inputs):
    """Validate the entire source before calling any geometry constructor."""
    if design['units'] != 'nm' or len(set(design['nets'])) != len(design['nets']):
        raise ValueError('Invalid units or duplicate nets')
    if not set(design['pins']) <= set(design['nets']):
        raise ValueError('Unknown pin net')
    names = set()
    for d in design['devices']:
        if d['name'] in names or d['device'] not in ('nfet_core', 'pfet_core'):
            raise ValueError('Duplicate instance or unsupported device')
        names.add(d['name'])
        contract, _ = inputs.parameters(d['device'], d['parameters'])
        if d['parameters']['M'] != 1:
            raise ValueError('Layout supports M=1 only')
        if set(d['terminals']) != {t['name'] for t in contract['terminals']}:
            raise ValueError('Terminal mismatch')
        if not set(d['terminals'].values()) <= set(design['nets']):
            raise ValueError('Unknown device net')
    if {n for d in design['devices'] for n in d['terminals'].values()} != set(design['nets']):
        raise ValueError('Unused design net')


def build(design, root=ROOT):
    i = Inputs(root)
    validate(design, i)
    shapes, tap_indices, controls = [], [], []
    def nm(n):
        return Fraction(n) / i.dbu_nm
    def move(r, x, y):
        return replace(r, x1=int(r.x1+x), x2=int(r.x2+x), y1=int(r.y1+y), y2=int(r.y2+y))
    def add(layer, box):
        shapes.append(i.rectangle(layer, box))
    # Narrow wires avoid conditional wide-metal tiers. Bus pitch also leaves
    # ample room for every rule-derived via landing.
    width = max(i.rule('METAL1.1'), i.rule('METAL2.1'))
    pitch = nm(1000)
    bus_y = {net: -nm(4000) - index*pitch for index, net in enumerate(design['nets'])}
    via = via_stack(bottom='metal1', top=2, rows=1, columns=1, root=root)
    m1 = i.layers['metal1']['gds_layer']
    vm1 = next(r for r in via if r.layer == m1)
    # Anchor all access wires at landing left edges, preserving odd-grid widths.
    def drop(access, net, x=None):
        x = access.x1 if x is None else x
        y = bus_y[net]
        add('metal1', (x, y, x+width, access.y2))
        shapes.extend(move(r, x-vm1.x1, y-vm1.y1) for r in via)
    x = nm(2000)
    for d in design['devices']:
        geometry = mos(d['device'], root=root, **d['parameters'])
        placed = tuple(move(r, x, 0) for r in geometry.rectangles)
        shapes.extend(placed)
        term = {name: tuple(move(r,x,0) for r in rs) for name,rs in geometry.terminals.items()}
        for name in ('S','D'):
            for access in term[name]:
                drop(access, d['terminals'][name])
        gate = term['G'][0]
        edge = max(r.x2 for r in placed) + nm(1000)
        add('metal1', (gate.x1, gate.y1, edge+width, gate.y2))
        drop(gate, d['terminals']['G'], edge)
        kind = 'ptap' if d['device']=='nfet_core' else 'ntap'
        local_tap = tuple(move(r, x-nm(1000), 0) for r in tap(kind=kind,W=300,L=300,root=root))
        start=len(shapes)
        shapes.extend(local_tap)
        tap_indices.append(tuple(range(start,len(shapes))))
        access=next(r for r in local_tap if r.layer==m1)
        drop(access,d['terminals']['B'])
        well=i.tap_layers(kind)['well']
        body=term['B'][0]
        well_tap=next(r for r in local_tap if r.layer==i.layers[well]['gds_layer'])
        add(well,(well_tap.x1,min(body.y1,well_tap.y1),body.x2,max(body.y2,well_tap.y2)))
        x=edge+nm(25000)
    # All buses are actual circuit nets, including internal nodes.
    for net,y in bus_y.items():
        add('metal2',(0,y,x,y+width))
    # Two connected horizontal M1 fingers overlap in x for 1 um at exact
    # minimum spacing. Their drops lie outside that overlap, far from vias.
    cx=x+nm(2000); cy=nm(1000)
    space=i.rule('METAL1.2')
    for index,net in enumerate(design['nets'][:2]):
        yy=cy+index*(width+space)
        left=cx+index*nm(1000)
        right=left+nm(2000)
        add('metal1',(left,yy,right,yy+width))
        controls.append(len(shapes)-1)
        xx=left if index==0 else right-width
        access=i.rectangle('metal1',(xx,yy,xx+width,yy+width))
        drop(access,net)
        y=bus_y[net]
        add('metal2',(x-width,y,xx+width,y+width))
    # Attach names to the actual bus conductor's declared purposes. A point
    # one manufacturing grid inside each bus avoids boundary-only attachment.
    bus=i.layers['metal2']
    point=int(i.grid)
    labels=tuple((bus['gds_layer'],bus['purposes']['label'],net,point,int(y)+point)
                 for net,y in bus_y.items())
    pins=tuple((bus['gds_layer'],bus['purposes']['pin'],net,point,int(bus_y[net])+point)
               for net in design['pins'])
    return Layout(design['name'],tuple(shapes),labels,pins,tuple(tap_indices),tuple(controls))


def negative(layout, control, root=ROOT):
    """Deliberate mutations; expected native rule sets are never inferred here."""
    shapes=list(layout.rectangles)
    if control=='tap_removed':
        deleted=set(layout.taps[0])
        shapes=[r for j,r in enumerate(shapes) if j not in deleted]
    elif control=='m1_spacing':
        # Move the second horizontal route one grid toward its neighbour.
        # It stays connected to its drop; no contact/via is moved.
        j=layout.control_routes[1]
        r=shapes[j]; grid=int(Inputs(root).grid)
        shapes[j]=replace(r,y1=r.y1-grid,y2=r.y2-grid)
    else:
        raise ValueError('Unknown negative control')
    return replace(layout,name=layout.name+'_'+control,rectangles=tuple(shapes))


def write_gds(layout, path, root=ROOT):
    import klayout.db as db
    i=Inputs(root)
    target=db.Layout(); target.dbu=float(i.dbu_nm)/1000
    cell=target.create_cell(layout.name.upper())
    for r in layout.rectangles:
        cell.shapes(target.layer(r.layer,r.datatype)).insert(db.Box(r.x1,r.y1,r.x2,r.y2))
    for layer,datatype,text,x,y in layout.labels+layout.pins:
        cell.shapes(target.layer(layer,datatype)).insert(db.Text(text,db.Trans(x,y)))
    options=db.SaveLayoutOptions()
    options.gds2_write_timestamps=False
    Path(path).parent.mkdir(parents=True,exist_ok=True)
    target.write(str(path),options)


if __name__=='__main__':
    from examples.analog.sim.netlist import DESIGN_NAMES

    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('design',choices=DESIGN_NAMES)
    parser.add_argument('output')
    args=parser.parse_args()
    write_gds(build(load(args.design)),args.output)
