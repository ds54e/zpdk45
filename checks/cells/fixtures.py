# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""All-cell rows and local connectivity/geometry fault fixtures."""
from dataclasses import replace
from unittest.mock import patch
from generators.digital.stdcells import generate
from generators.digital.stdcells.generate import ALL_NAMES, abut, build, cdl, topology


def row(orientation):
    if orientation not in ('normal', 'mirrored'):
        raise ValueError('Unknown row orientation')
    cells = [abut(build(n)) if n != 'TAPCELL_X1' else build(n) for n in ALL_NAMES]
    shapes, pins, labels = [], [], []
    x = 0
    height = cells[0].height
    for cell in cells:
        def move(r):
            return replace(r, x1=r.x1+x, x2=r.x2+x,
                           y1=height-r.y2 if orientation == 'mirrored' else r.y1,
                           y2=height-r.y1 if orientation == 'mirrored' else r.y2)
        shapes.extend(map(move, cell.rectangles))
        pins.extend(map(move, cell.pins))
        labels.extend((la, dt, n, px+x, height-py if orientation == 'mirrored' else py)
                      for la, dt, n, px, py in cell.labels)
        x += cell.width
    return replace(cells[0], name='ROW_'+orientation, width=x,
                   rectangles=tuple(shapes), pins=tuple(pins), labels=tuple(labels),
                   devices=(), drain_contacts=())


def swapped_input():
    cell = build('AOI211_X1')
    devices = tuple((identity, model, d, {'A1':'B', 'B':'A1'}.get(g,g), s, b, w, length)
                    for identity, model, d, g, s, b, w, length in cell.devices)
    return cdl(replace(cell, devices=devices))


def three_fingers():
    ports, rows = topology('INV_X4')
    with patch.object(generate, 'topology', return_value=(ports, rows[:6])):
        cell = build('INV_X4')
    return abut(cell)


def moved_pin(text, pin='A'):
    """Move one signal-port rectangle a full row height off the cell."""
    import re
    from decimal import Decimal
    from generators.digital.stdcells.architecture import load
    start = text.index(f'  PIN {pin}\n')
    match = re.search(r'RECT ([^;]+) ;', text[start:])
    if match is None:
        raise ValueError('Missing control pin')
    coords = [Decimal(v) for v in match[1].split()]
    delta = Decimal(str(load()['row_height_nm']))/1000
    coords[1] += delta
    coords[3] += delta
    return text[:start+match.start(1)]+' '.join(map(str,coords))+text[start+match.end(1):]
