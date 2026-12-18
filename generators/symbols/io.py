# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Xschem symbols for the two-bank IO cells."""
from generators.io.catalog import CELLS, Direction, Kind
from generators.symbols.schematic import HEADER


# Wire end, body end and label position. Pin records follow the catalog order.
PINS = {
    'VSSC': (-30, 45, -30, 25, -46, 12),
    'VDDC': (-30, -45, -30, -25, -46, -22),
    'VSSIO': (30, 45, 30, 25, 13, 12),
    'VDDIO': (30, -45, 30, -25, 13, -22),
    'A': (-80, 0, -60, 0, -55, -6),
    'Y': (80, 0, 60, 0, 48, -6),
}


def cell_symbols():
    """Yield the catalog symbols for all pads and level shifters."""
    render = {Kind.PAD: pad, Kind.SHIFTER: shifter}
    for name, cell in CELLS.items():
        if cell.kind in render:
            yield f'{name}.sym', render[cell.kind](name)


def shifter(name):
    cell = CELLS[name]
    if cell.kind is not Kind.SHIFTER:
        raise ValueError(f'{name} is not a shifter')
    return _symbol(cell, name, PINS)


def pad(name):
    cell = CELLS[name]
    if cell.kind is not Kind.PAD:
        raise ValueError(f'{name} is not a pad')
    rail_return, supply, *signals = cell.pin_order
    positions = {rail_return: (0, 45, 0, 25, -12, 12),
                 supply: (0, -45, 0, -25, -12, -22)}
    for pin, (x, y) in zip(signals, ((-80, -10), (80, -10), (80, 10), (-80, 10))):
        positions[pin] = (x, y, x*3//4, y, -55 if x < 0 else 39, y-6)
    return _symbol(cell, name, positions)


def _symbol(cell, name, positions):
    header = HEADER.replace('K {}', 'K {type=primitive\n'
                            f'format="@name @pinlist {name}"\n'
                            'template="name=X1"}')
    lines = [header.rstrip(), 'B 4 -60 -25 60 25 {}',
             f'T {{{name}}} -20 -6 0 0 0.23 0.23 {{}}',
             'T {@name} -60 -42 0 0 0.18 0.18 {}']
    directions = {Direction.INPUT: 'in', Direction.OUTPUT: 'out', Direction.INOUT: 'inout'}
    for pin in cell.terminals:
        x, y, body_x, body_y, text_x, text_y = positions[pin.name]
        lines.extend((
            f'L 4 {x} {y} {body_x} {body_y} {{}}',
            f'B 5 {x-2.5} {y-2.5} {x+2.5} {y+2.5} '
            f'{{name={pin.name} dir={directions[pin.direction]}}}',
            f'T {{{pin.name}}} {text_x} {text_y} 0 0 0.17 0.17 {{}}',
        ))
    return '\n'.join((*lines, ''))
