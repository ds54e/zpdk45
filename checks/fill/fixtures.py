# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generated cell row, analog example and metal-empty bounded region."""
from dataclasses import replace
from pathlib import Path
from generators.digital.stdcells.generate import build, cdl
from generators.digital.stdcells.gds import write_gds
from generators.pcells.tapvia import Inputs
from examples.analog.layout import build as analog
from generators.fill import FillEngine


def row(path):
    inv = build('INV_X1'); tap = build('TAPCELL_X1')
    shapes, labels, pins = [], [], []
    x = 0
    for number, cell in enumerate((inv, inv, tap)):
        def name(n):
            return n if n in ('VDD', 'VSS') else f'N{number}_{n}'
        def move(r):
            return replace(r, x1=r.x1+x, x2=r.x2+x)
        shapes.extend(map(move, cell.rectangles)); pins.extend(map(move, cell.pins))
        labels.extend((la, dt, name(n), px+x, py) for la,dt,n,px,py in cell.labels)
        x += cell.width
    result = replace(inv, name='FILL_ROW', width=x, rectangles=tuple(shapes),
                     pins=tuple(pins), labels=tuple(labels))
    write_gds(result, path)
    # The kit's cell CDL supplies all transistor facts. Hierarchy only maps
    # instance ports to the same renamed labels used by this layout.
    text = cdl(inv)
    ports = text.split('.subckt INV_X1 ')[1].splitlines()[0].split()
    external = [f'N{n}_{p}' for n in range(2) for p in ports if p not in ('VDD','VSS')]+['VDD','VSS']
    lines = ['.subckt FILL_ROW '+' '.join(external)]
    for n in range(2):
        lines.append(f'X{n} '+' '.join(p if p in ('VDD','VSS') else f'N{n}_{p}' for p in ports)+' INV_X1')
    lines += ['.ends FILL_ROW', text]
    Path(path).with_suffix('.cdl').write_text('\n'.join(lines))


def analog_example(path):
    analog.write_gds(analog.build(analog.load('inv')), path)


def wide(path):
    """Wide wires with a base-spacing gap to the next candidate tile column."""
    i = Inputs(); engine = FillEngine(); template = build('FILL_X1')
    shapes = [i.rectangle('text', (0, 0, int(10000/i.dbu_nm), int(10000/i.dbu_nm)))]
    for layer in i.layers.values():
        if 'fill' not in layer['purposes']:
            continue
        ranges = engine.parameter_ranges(layer['name'])
        tile, gap = ranges['tile_nm'][1], ranges['gap_nm'][0]
        right = 2*(tile+gap)-gap
        width = right if tile+gap < 1000 else tile+float(i.grid*i.dbu_nm)
        # Align the right edge to a tile column minus base spacing without
        # making the upper-metal wire dense enough to suppress fill entirely.
        shapes.append(i.rectangle(layer['name'], tuple(int(v/i.dbu_nm) for v in (right-width,0,right,10000))))
    write_gds(replace(template, name='WIDE', rectangles=tuple(shapes), pins=(), labels=()), path)


def empty(path, side_nm=10_000, rectangles=0):
    i = Inputs(); template = build('FILL_X1')
    # Nonconducting text-purpose drawing bounds the otherwise metal-empty
    # region for the deck's shared drawing bounding-box density convention.
    shapes = [i.rectangle('text', (0, 0, int(side_nm/i.dbu_nm), int(side_nm/i.dbu_nm)))]
    width = i.rule('METAL1.1'); gap = i.rule('METAL1.2')
    columns = max(1, min(100, int(side_nm/i.dbu_nm)//(width+gap)))
    for index in range(rectangles):
        x = (index % columns)*(width+gap); y = (index // columns)*(width+gap)
        shapes.append(i.rectangle('metal1', (x,y,x+width,y+width)))
    write_gds(replace(template, name='EMPTY', rectangles=tuple(shapes), pins=(), labels=()), path)
