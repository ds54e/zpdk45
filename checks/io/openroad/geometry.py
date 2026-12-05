# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the installed IO LEF and verify the written pad ring DEF."""
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from itertools import product
import re

from generators.io.frame import RAIL_METAL, SUPPLIES
from generators.io.views import CORNER_SITE, SITE, cell_site


DEF_ROTATIONS = ('N', 'W', 'S', 'E')
DEF_DESIGN_ERROR = 'Expected one DEF DESIGN declaration for {name} before placement data'
EDGE_NEIGHBORS = ((-1, 0), (1, 0), (0, -1), (0, 1))
TOUCH_OFFSETS = tuple(product((-1, 0, 1), repeat=2))


@dataclass(frozen=True)
class Macro:
    site: str
    size: tuple
    rails: dict


@dataclass(frozen=True)
class Placement:
    master: str
    x: int
    y: int
    orient: str


def lef_field(text, field):
    values = re.findall(rf'(?m)^  {field} (.+?) ;$', text)
    assert len(values) == 1, f'Expected one LEF {field} field, found {len(values)}'
    return values[0]


def lef_geometry(text, units, pitch, *, inventory=None):
    quarter_turn = f'R{360 // len(DEF_ROTATIONS)}'

    def dbu(words):
        scaled = [Fraction(word) * units for word in words]
        assert all(value.denominator == 1 for value in scaled), 'LEF coordinate off the DEF grid'
        return tuple(map(int, scaled))

    def size(body):
        return dbu(lef_field(body, 'SIZE').split(' BY '))

    assert int(lef_field(text, 'DATABASE MICRONS')) == units, 'Unexpected IO LEF units'
    sites = re.findall(r'(?ms)^SITE (\w+)\n(.*?)^END \1[ \t]*$', text)
    assert Counter(name for name, _ in sites) == Counter((SITE, CORNER_SITE)), 'Wrong IO LEF sites'
    for name, body in sites:
        assert lef_field(body, 'CLASS') == 'PAD', f'{name}: expected a PAD site'
        assert lef_field(body, 'SYMMETRY') == quarter_turn, f'{name}: expected quarter-turn symmetry'
        assert size(body) == (pitch, pitch), f'{name}: expected a square site one pitch wide'

    macros = {}
    for name, body in re.findall(r'(?ms)^MACRO (\w+)\n(.*?)^END \1[ \t]*$', text):
        site = lef_field(body, 'SITE')
        assert site == cell_site(name), f'{name}: wrong IO site'
        assert dbu(lef_field(body, 'ORIGIN').split()) == (0, 0), f'{name}: wrong LEF origin'
        assert lef_field(body, 'SYMMETRY') == quarter_turn, f'{name}: expected quarter-turn symmetry'
        width, height = size(body)
        if inventory is None:
            sites, nets = (5 if name == 'IO_FILL_5' else 1), SUPPLIES
        else:
            assert name in inventory, f'Unexpected IO LEF macro {name}'
            sites, nets = inventory[name]
        assert height == pitch and width == sites * pitch, (
            f'{name}: LEF size does not match its site count')
        rails = {}
        for net in nets:
            pin, = re.findall(rf'(?ms)^  PIN {net}\n(.*?)^  END {net}$', body)
            ports = re.findall(rf'(?m)^      LAYER {RAIL_METAL} ;\n((?:      RECT [^\n]+\n)+)', pin)
            rails[net] = [dbu(rect.split()) for port in ports
                          for rect in re.findall(r'(?m)^      RECT (.+?) ;$', port)]
            assert rails[net] and all(0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height
                                      for x1, y1, x2, y2 in rails[net]), f'{name}: invalid {net} rail'
        assert name not in macros, f'Duplicate LEF macro {name}'
        macros[name] = Macro(site, (width, height), rails)
    if inventory is not None:
        assert macros.keys() == inventory.keys(), 'Unexpected IO LEF inventory'
    return macros


def read_def(text, design_name, units, die_size):
    """Read the rectangular floorplan and fixed components emitted by this probe."""
    nonblank_lines = [line for line in text.splitlines() if line.strip()]
    line_tokens = [line.split() for line in nonblank_lines]
    design_lines = [i for i, tokens in enumerate(line_tokens) if tokens[0] == 'DESIGN']
    first_placement = next((i for i, tokens in enumerate(line_tokens) if tokens[0] in ('ROW', 'COMPONENTS')),
                           len(line_tokens))
    assert (len(design_lines) == 1 and design_lines[0] < first_placement and
            re.fullmatch(rf'[ \t]*DESIGN[ \t]+{re.escape(design_name)}[ \t]*;[ \t]*',
                         nonblank_lines[design_lines[0]])), (
        DEF_DESIGN_ERROR.format(name=design_name))

    end_design = ['END', 'DESIGN']
    endings = [tokens for tokens in line_tokens if tokens[:2] == end_design]
    assert endings == [end_design] and line_tokens[-1] == end_design, (
        'Expected one END DESIGN as the last nonblank DEF line')

    width, height = die_size if isinstance(die_size, tuple) else (die_size, die_size)
    for expected, field in (
        (['UNITS', 'DISTANCE', 'MICRONS', str(units), ';'], 'units'),
        (['DIEAREA', '(', '0', '0', ')', '(', str(width), str(height), ')', ';'], 'die area'),
    ):
        declarations = [tokens for tokens in line_tokens if tokens[0] == expected[0]]
        assert declarations == [expected], f'Unexpected DEF {field}'
    rows = Counter()
    lines = iter(line_tokens)
    for tokens in lines:
        if tokens[0] != 'ROW':
            continue
        if not tokens[-1].endswith(';'):
            name = tokens[1] if len(tokens) > 1 else next(lines, ['<unnamed>'])[0]
            raise AssertionError(f'{name}: DEF row declaration must end on the same line')
        rows[tuple(tokens)] += 1
    section, = re.findall(r'(?ms)^COMPONENTS (\d+)\s*;\s*(.*?)^END COMPONENTS$', text)
    declared, body = section
    placements = {}
    records = body.split(';')
    assert not records.pop().strip(), 'Unterminated DEF component'
    for record in records:
        match = re.fullmatch(r'\s*-\s+(\S+)\s+(\S+)\s+\+\s+FIXED\s+\(\s*(-?\d+)\s+(-?\d+)\s*\)\s+(\w+)\s*',
                             record)
        assert match, f'Invalid fixed DEF component {record.strip()}'
        name, master, x, y, orient = match.groups()
        assert name not in placements, f'Duplicate DEF component {name}'
        placements[name] = Placement(master, int(x), int(y), orient)
    assert len(placements) == int(declared), 'Wrong DEF component count'
    return rows, placements


def rail_rectangles(place, macro, turn, mirror):
    width, height = macro.size

    def point(x, y):
        if mirror:
            y = height - y
        # DEF gives the lower left of the oriented outline.
        x, y = ((x, y), (height - y, x), (width - x, height - y), (y, width - x))[turn]
        return place.x + x, place.y + y

    for net, rectangles in macro.rails.items():
        for x1, y1, x2, y2 in rectangles:
            ax, ay = point(x1, y1)
            bx, by = point(x2, y2)
            yield net, (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))


def _remove_component(cells, seed, offsets):
    cells.remove(seed)
    pending = [seed]
    while pending:
        x, y = pending.pop()
        for dx, dy in offsets:
            neighbor = (x + dx, y + dy)
            if neighbor in cells:
                cells.remove(neighbor)
                pending.append(neighbor)


def _one_closed_loop(metal, grid):
    if not metal:
        return False
    remaining = metal.copy()
    # Seam continuity requires a shared edge. Air can pass between two
    # rail pieces that meet only at a point.
    _remove_component(remaining, next(iter(remaining)), EDGE_NEIGHBORS)
    if remaining:
        return False
    air = grid - metal
    _remove_component(air, (-1, -1), TOUCH_OFFSETS)
    if not air:
        return False
    _remove_component(air, next(iter(air)), TOUCH_OFFSETS)
    return not air


def check_rails(placements, macros):
    """Require the transformed LEF rail shapes to form two separate closed loops."""
    orientations = {name: (turn, mirrored) for mirrored, sequence in
                    ((False, DEF_ROTATIONS), (True, ('FS', 'FW', 'FN', 'FE')))
                    for turn, name in enumerate(sequence)}
    rails = {net: [] for net in SUPPLIES}
    for place in placements.values():
        for net, rect in rail_rectangles(place, macros[place.master], *orientations[place.orient]):
            rails[net].append(rect)

    # Split at every rectangle edge to retain even a one-unit gap. Add one
    # empty cell on every side so the entire outside is connected.
    rectangles = [rect for rail in rails.values() for rect in rail]
    x_edges = sorted({x for x1, _, x2, _ in rectangles for x in (x1, x2)})
    y_edges = sorted({y for _, y1, _, y2 in rectangles for y in (y1, y2)})
    xs = {value: i for i, value in enumerate(x_edges)}
    ys = {value: i for i, value in enumerate(y_edges)}
    grid = set(product(range(-1, len(xs)), range(-1, len(ys))))
    metal = {}
    for net, rail in rails.items():
        tiles = {(x, y) for x1, y1, x2, y2 in rail
                 for x in range(xs[x1], xs[x2]) for y in range(ys[y1], ys[y2])}
        assert _one_closed_loop(tiles, grid), f'{net} rail does not form one closed loop'
        metal[net] = tiles
    vss, vdd = (metal[net] for net in SUPPLIES)
    assert not any((x + dx, y + dy) in vdd for x, y in vss for dx, dy in TOUCH_OFFSETS), (
        'The two IO rails touch')
