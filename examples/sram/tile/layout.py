# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Tapped 6T site, mirrored placement and terminations. Dimensions are DBU."""
import argparse
from dataclasses import replace
from math import ceil
from pathlib import Path

from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from examples.sram.bit.bench import ACCESS, PULL_DOWN, PULL_UP
from generators.pcells.mos import mos
from generators.pcells.tapvia import Inputs, tap


def center(box):
    return (box.x1 + box.x2) // 2, (box.y1 + box.y2) // 2


class Drawing:
    def __init__(self, tech):
        self.tech = tech
        self.rectangles = []

    def box(self, layer, x1, y1, x2, y2):
        self.rectangles.append(self.tech.rectangle(layer, (x1, y1, x2, y2)))

    def place(self, shapes, x, y):
        placed = [replace(r, x1=r.x1+x, x2=r.x2+x, y1=r.y1+y, y2=r.y2+y)
                  for r in shapes]
        self.rectangles.extend(placed)

    def wire(self, layer, a, b):
        """Square ends, including the final landing at a bend."""
        width = int(self.tech.value('width', layer))
        low = width // (2*self.tech.grid) * self.tech.grid
        x, y = a
        u, v = b
        if x != u and y != v:
            raise ValueError('A route must be Manhattan')
        self.box(layer, min(x,u)-low, min(y,v)-low,
                 max(x,u)+width-low, max(y,v)+width-low)

    def cut(self, lower, cut, upper, point):
        size = self.tech.value('cut_size', cut)
        half = size // (2*self.tech.grid) * self.tech.grid
        x, y = point
        box = (x-half, y-half, x-half+size, y-half+size)
        self.box(cut, *box)
        for layer in (lower, upper):
            self.box(layer, *self.tech.landing(layer, [(cut, box)]))

    def vias(self, point, *, bottom=1, top=3):
        for level in range(bottom, top):
            self.cut(f'metal{level}', f'via{level}', f'metal{level+1}', point)


class Site(Drawing):
    """Two side-by-side halves. Each has access, pull-down and pull-up rows."""
    def __init__(self, tech, fault=None):
        super().__init__(tech)
        if fault not in (None, 'missing_tap', 'swapped_access'):
            raise ValueError('Unknown site fault')
        size = tech.rule('VIA2.1')
        pad = tech.landing('metal2', [('via2', (0, 0, size, size))])
        # Room for one via landing and its neighbour, rounded to four grid steps.
        quantum = 4*tech.grid
        pitch = pad[2] - pad[0] + tech.rule('METAL2.2')
        t = self.track = int(ceil(pitch / quantum) * quantum)
        self.width, self.height = 14*t, 16*t
        self.box('pwell', 0, 0, self.width, 9*t)
        self.box('nwell', 0, 11*t, self.width, self.height)
        origins = (2*t, 8*t)
        self.bitlines = [x-3*t//2 for x in origins]
        self.nodes = []
        gates = []
        self.rails = {'VSS': 0, 'VDD': self.height}
        supply_rows = {}
        for side, x in enumerate(origins):
            access = self.transistor('nfet_core', ACCESS, x, 3*t)
            down = self.transistor('nfet_core', PULL_DOWN, x, 7*t)
            up = self.transistor('pfet_core', PULL_UP, x, 13*t)
            # M1 drain spine outside the isolated MOS gate contact pads.
            spine = x+5*t//2
            for device in (access, down, up):
                dx, dy = device['D']
                self.wire('metal1', (dx, dy), (spine, dy))
            self.wire('metal1', (spine, access['D'][1]), (spine, up['D'][1]))
            self.nodes.append((spine, down['D'][1]))
            for gate in (down['G'], up['G']):
                self.vias(gate, top=2)
            self.wire('metal2', down['G'], up['G'])
            gates.append(down['G'][0])

            # Move the supply via away from the M2 gate strap.
            for name, (sx, sy) in (('VSS', down['S']), ('VDD', up['S'])):
                power = (x, sy)
                self.wire('metal1', (sx, sy), power)
                self.to_rail(power, name)
                supply_rows[name] = sy

            sx, sy = access['S']
            bl = self.bitlines[1 if side == 0 and fault == 'swapped_access' else side]
            jog = (side+1)*t
            self.wire('metal1', (sx, sy), (sx, jog))
            self.wire('metal1', (sx, jog), (bl, jog))
            self.vias((bl, jog), top=2)
            self.wordline = access['G'][1]

        # Horizontal poly and supply rails butt across the column seam. Vertical
        # bitlines butt across the row seam. End pieces complete the cut ends.
        for layer, y in [('poly', self.wordline), *(('metal3', v) for v in self.rails.values())]:
            w = int(tech.value('width', layer))
            lo = w // (2*tech.grid) * tech.grid
            self.box(layer, 0, y-lo, self.width, y-lo+w)
        for bl in self.bitlines:
            w = int(tech.value('width', 'metal2'))
            self.box('metal2', bl-w//2, 0, bl+w//2, self.height)

        # The M3 feedback bridges cross the intervening M2 gate/bitline tracks.
        for side, gx in enumerate(gates):
            y = (10+side)*t + t//2
            dx = self.nodes[1-side][0]
            self.vias((dx,y))
            self.vias((gx,y), bottom=2)
            self.wire('metal3', (gx,y), (dx,y))

        size = tech.resolve({'tap_minimum': True})
        for kind, rail in (('ptap','VSS'), ('ntap','VDD')):
            if kind == 'ptap' and fault == 'missing_tap':
                continue
            shapes = tap(kind=kind, W=size, L=size)
            metal = tech.layers['metal1']['gds_layer']
            px, py = center(next(r for r in shapes if r.layer == metal))
            target = (13*t, supply_rows[rail])
            self.place(shapes, target[0]-px, target[1]-py)
            self.to_rail(target, rail)

    def transistor(self, kind, size, x, y):
        width, length = size
        device = mos(kind, W=width, L=length, NF=1, M=1)
        self.place(device.rectangles, x, y)
        terminals = {}
        for name in ('S', 'D', 'G'):
            px, py = center(device.terminals[name][0])
            terminals[name] = (x+px, y+py)
        return terminals

    def to_rail(self, point, rail):
        seam = (point[0], self.rails[rail])
        self.vias(point, top=2)
        self.wire('metal2', point, seam)
        self.vias(seam, bottom=2)


def write_gds(path, *, coupon=False, fault=None, coupon_size=2):
    """Emit one unlabelled site master per geometry, with labels only on the top."""
    import klayout.db as db

    if fault not in (None, 'wrong_flip', 'missing_tap', 'swapped_access'):
        raise ValueError('Unknown layout fault')
    if fault == 'wrong_flip' and not coupon:
        raise ValueError('A seam needs a coupon')
    if coupon_size not in (2, 3) or (not coupon and coupon_size != 2):
        raise ValueError('Expected a 2 × 2 or 3 × 3 coupon')
    tech = Inputs()
    layout = db.Layout()
    layout.dbu = float(tech.dbu_nm/1000)
    nx = ny = coupon_size if coupon else 1
    top = layout.create_cell({1: 'TILE', 2: 'COUPON', 3: 'COUPON_3X3'}[nx])
    site = Site(tech)
    w, h, t = site.width, site.height, site.track
    side_reach, end_reach = 5*t//2, t

    def draw(cell, drawing):
        for r in drawing.rectangles:
            cell.shapes(layout.layer(r.layer,r.datatype)).insert(db.Box(r.x1,r.y1,r.x2,r.y2))

    def label(layer, name, x, y):
        info = tech.layers[layer]
        shapes = top.shapes(layout.layer(info['gds_layer'], info['purposes']['label']))
        shapes.insert(db.Text(name, db.Trans(int(x), int(y))))

    def row_y(row, y):
        return (row+1)*h-y if row % 2 else row*h+y

    masters = {}
    edges = Drawing(tech)
    for row in range(ny):
        for col in range(nx):
            local = fault if (row,col) == (0,0) and fault in ('missing_tap','swapped_access') else None
            if local not in masters:
                cell = layout.create_cell('SITE' if local is None else 'SITE_CONTROL')
                draw(cell, site if local is None else Site(tech, local))
                masters[local] = cell
            mx = bool(col % 2)
            my = bool(row % 2)
            if fault == 'wrong_flip' and (row,col) == (1,1):
                mx = not mx
            # R180 followed by reflection in x gives reflection in y.
            trans = db.Trans(2 if mx else 0, mx != my, (col+mx)*w, (row+my)*h)
            top.insert(db.CellInstArray(masters[local].cell_index(), trans))
            for name, (x,y) in zip(('Q','QB'), site.nodes):
                point = trans * db.Point(x,y)
                label('metal1', f'{name}{row}{col}', point.x, point.y)

        wl = row_y(row, site.wordline)
        for x, boundary in ((-t, 0), (nx*w+t, nx*w)):
            edges.wire('poly', (x,wl), (boundary,wl))
            edges.cut('poly','contact','metal1',(x,wl))
        label('metal1', f'WL{row}', -t, wl)
        for index, (net, rail) in enumerate(site.rails.items()):
            y = row_y(row, rail)
            # M2 edge straps tie all rows. Extend both supply rails to each end.
            for boundary, sign in ((0,-1), (nx*w,1)):
                x = boundary + sign*(index+1)*t
                edges.wire('metal3', (boundary,y), (boundary+sign*side_reach,y))
                edges.vias((x,y), bottom=2)
                if row == 0:
                    far = row_y(ny-1, rail)
                    edges.wire('metal2', (x,y), (x,far))
            if row == 0:
                label('metal2', net, -(index+1)*t, y)
    for col in range(nx):
        for prefix, bx in zip(('BL','BLB'), site.bitlines):
            x = (col+1)*w-bx if col % 2 else col*w+bx
            for y, outer in ((0,-end_reach), (ny*h,ny*h+end_reach)):
                edges.wire('metal2', (x,y), (x,outer))
            label('metal2', f'{prefix}{col}', x, -end_reach)
    draw(top, edges)
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(path), options)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    for name in ('tile','coupon'):
        write_gds(args.output/(name+'.gds'), coupon=name == 'coupon')
