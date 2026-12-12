# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""High-threshold twins of the standard cells: vth marker, hvt devices, guarded CDL."""
from dataclasses import replace
from math import hypot
import json
from pathlib import Path
import re

from generators.pcells.tapvia import Inputs, ROOT
from .generate import build, cdl

SUFFIX = '_HVT'
# The twelve-cell tier; CELLS_3 is the three-cell subset of it.
CELLS_12 = ('INV_X1', 'INV_X2', 'BUF_X1', 'NAND2_X1', 'NOR2_X1', 'AND2_X1',
            'OR2_X1', 'XOR2_X1', 'MUX2_X1', 'AOI21_X1', 'OAI21_X1', 'DFF_X1')
CELLS_3 = ('INV_X1', 'NAND2_X1', 'DFF_X1')
NAMES = tuple(name + SUFFIX for name in CELLS_12)
LIBRARY = 'zpdk45_hvt_std'


def base_name(name):
    if not name.endswith(SUFFIX) or name[:-len(SUFFIX)] not in CELLS_12:
        raise ValueError(f'{name}: not a cell of the high-threshold tier')
    return name[:-len(SUFFIX)]


def rules_nm(root=ROOT):
    """The three marker rules of the project in nm, read from tech/hvt.json."""
    by_id = {r['id']: r for r in json.loads((Path(root)/'tech/hvt.json').read_text())['rules']}
    if any(by_id[key]['unit'] != 'nm' for key in ('PRJ.VTH.1', 'PRJ.VTH.2', 'PRJ.VTH.3')):
        raise ValueError('The marker rules must be given in nm')
    return {key: int(by_id[key]['value']) for key in ('PRJ.VTH.1', 'PRJ.VTH.2', 'PRJ.VTH.3')}


def build_hvt(name, *, root=ROOT):
    """Return the standard cell with its svt markers replaced by vth markers.

    Each marker follows its diffusion box, grown on every edge by PRJ.VTH.3 so that
    the whole gate is enclosed with margin. Geometry, wiring and pins are unchanged.
    """
    cell = build(base_name(name), root=root)
    i = Inputs(root)
    grow = int(rules_nm(root)['PRJ.VTH.3']/i.dbu_nm)
    svt = i.layers['vtg']
    moved = []
    for r in cell.rectangles:
        if r.layer == svt['gds_layer'] and r.datatype == svt['purposes']['drawing']:
            r = i.rectangle('vth', (r.x1-grow, r.y1-grow, r.x2+grow, r.y2+grow))
        moved.append(r)
    if moved == list(cell.rectangles):
        raise ValueError(f'{name}: no svt marker to replace')
    devices = tuple((ident, model.replace('_core', '_hvt'), *rest) for ident, model, *rest in cell.devices)
    return replace(cell, name=name, rectangles=tuple(moved), devices=devices)


def cdl_hvt(cell):
    """Guarded CDL: every transistor is an X instance of nfet_hvt_x or pfet_hvt_x."""
    base = base_name(cell.name)
    text = cdl(replace(cell, name=base, devices=tuple(
        (ident, model.replace('_hvt', '_core'), *rest) for ident, model, *rest in cell.devices)))
    text, count = re.subn(r'(?m)^M(\S+)( .*?\s)([np]fet)_core(\s)', r'X\1\2\3_hvt_x\4', text)
    if count != len(cell.devices):
        raise ValueError(f'{cell.name}: unbound transistor in the guarded netlist')
    return text.replace(f' {base} ', f' {cell.name} ').replace(f'.ends {base}', f'.ends {cell.name}')


def place(cells, fault=None):
    """One flat row cell: each high-threshold cell directly abuts an svt inverter on both
    sides, and a tap cell follows each group, so no tap separates unlike markers.

    `fault` adds one stray svt marker whose edge lies `fault` dbu from the right-most
    vth edge of the first high-threshold cell. It is the PRJ.VTH.2 negative control.
    """
    i = Inputs()
    svt, tap = build('INV_X1'), build('TAPCELL_X1')
    sequence, shapes, pins, labels, x = [tap], [], [], [], 0
    for cell in cells:
        sequence += [svt, cell, svt, tap]
    for cell in sequence:
        shapes.extend(replace(r, x1=r.x1+x, x2=r.x2+x) for r in cell.rectangles)
        pins.extend(replace(r, x1=r.x1+x, x2=r.x2+x) for r in cell.pins)
        labels.extend((la, dt, n, px+x, py) for la, dt, n, px, py in cell.labels)
        x += cell.width
    if fault is not None:
        first = shapes[len(tap.rectangles)+len(svt.rectangles):][:len(cells[0].rectangles)]
        right = max((r for r in first if r.layer == i.layers['vth']['gds_layer']), key=lambda r: r.x2)
        wide = int(rules_nm()['PRJ.VTH.1']/i.dbu_nm)
        shapes.append(i.rectangle('vtg', (right.x2+fault, right.y1, right.x2+fault+wide, right.y2)))
    return replace(svt, name='ROW', width=x, rectangles=tuple(shapes), pins=tuple(pins),
                   labels=tuple(labels), devices=(), drain_contacts=(), junctions=())


def marker_gap_nm(row):
    """Smallest edge-to-edge distance between a vth box and a vtg box, in nm."""
    i = Inputs()
    hvt = [r for r in row.rectangles if r.layer == i.layers['vth']['gds_layer']]
    svt = [r for r in row.rectangles if r.layer == i.layers['vtg']['gds_layer']]
    return float(min(hypot(max(a.x1-b.x2, b.x1-a.x2, 0), max(a.y1-b.y2, b.y1-a.y2, 0))
                     for a in hvt for b in svt)*i.dbu_nm)


def min_marker_width_nm(cell):
    """Smallest side of any vth box of the cell, in nm."""
    i = Inputs()
    sides = [min(r.x2-r.x1, r.y2-r.y1) for r in cell.rectangles if r.layer == i.layers['vth']['gds_layer']]
    return float(min(sides)*i.dbu_nm)
