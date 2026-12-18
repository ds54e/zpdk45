# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Expected layouts, abstract rules and fault fixtures for the compact cells of release 5.0.

Signal pins are metal2 landings and rails are metal1. The abstract is compared
with the drawn shapes layer by layer, without the abstract writer's own rules.
"""
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from itertools import product
import re

from generators.digital.library import EULER_NAMES
from generators.digital.liberty.config import switch_value, truth_table
from generators.digital.platform.choices import TAP_MASTER
from generators.digital.stdcells import euler_v2
from generators.digital.stdcells.generate import ALL_NAMES
from generators.klayout import release
from generators.klayout.netlist_ref import subcircuits, parse
from generators.pcells.tapvia import Inputs
from .junction_geometry import measure, transistor_terms
from .oracle import parse_lef, check_site
from .views import read_gds

PLANES = ('metal1', 'via1', 'metal2')
RAILS = ('VDD', 'VSS')


def ports(name):
    return euler_v2.source_cell(name).ports if name in euler_v2.NAMES else RAILS


def signal_pins(name):
    """Inputs and outputs of one cell, supplies excluded."""
    outputs = euler_v2.source_cell(name).outputs
    return tuple(p for p in ports(name) if p not in (*outputs, *RAILS)), tuple(outputs)


def expected_cells():
    """The layouts the generator writes now, each with its source transistors."""
    artifacts, _ = euler_v2.compile_library()
    return {name: replace(euler_v2.decode_gds(name, artifacts[name+'.gds']),
                          devices=tuple(f.device() for f in euler_v2.source_cell(name).fets))
            if name in euler_v2.NAMES else euler_v2.utility_cell(name) for name in EULER_NAMES}


def connected_metal2(drawing, landing):
    """Follow whole metal islands through via1 cuts until no new metal2 is reached."""
    lower, cuts, upper = (drawing[layer] for layer in PLANES)
    reached = upper.overlapping(landing)
    while True:
        metal1 = lower.overlapping(cuts.overlapping(reached))
        added = upper.overlapping(cuts.overlapping(metal1)) - reached
        if added.is_empty():
            return reached
        reached |= added


def check_lef(text, cells):
    import klayout.db as db
    got = parse_lef(text, PLANES)
    selected = release.kit_version()
    i = Inputs()
    site = check_site(got)
    assert set(got['macros']) == {c.name for c in cells}

    def dbu(rect):
        return tuple(int(Fraction(v)*1000/i.dbu_nm) for v in rect)

    def region(boxes):
        result = db.Region()
        for item in boxes:
            result.insert(db.Box(*item))
        return result.merged()

    def drawn(rects, layer, purpose):
        entry = i.layers[layer]
        return [(r.x1, r.y1, r.x2, r.y2) for r in rects
                if (r.layer, r.datatype) == (entry['gds_layer'], entry['purposes'][purpose])]

    for cell in cells:
        macro = got['macros'][cell.name]
        assert macro['CLASS'] == ['CORE'] and macro['SITE'] == [site['name']]
        assert macro['ORIGIN'] == ['0', '0'] and macro['SYMMETRY'] == ['X', 'Y']
        assert dbu((macro['SIZE'][0], macro['SIZE'][2])) == (cell.width, cell.height)
        assert tuple(macro['pins']) == ports(cell.name), f'{cell.name}: pin inventory differs'
        gates, diffusion = Counter(), Counter()
        for _, _, _, gate, _, _, width, length in cell.devices:
            gates[gate] += Decimal(str(float(width)))*Decimal(str(float(length)))/10**6
        for item in measure(cell, antenna=True):
            diffusion[item['net']] += item['antenna_area']*(i.dbu_nm/1000)**2
        outputs = signal_pins(cell.name)[1] if cell.name in euler_v2.NAMES else ()
        drawing = {plane: region(drawn(cell.rectangles, plane, 'drawing')) for plane in PLANES}
        shapes = {plane: ([], []) for plane in PLANES}              # port boxes, obstruction boxes
        for name, pin in macro['pins'].items():
            plane = 'metal1' if name in RAILS else 'metal2'
            landing, = [box for box in drawn(cell.pins, plane, 'pin') if any(
                net == name and layer == i.layers[plane]['gds_layer']
                and box[0] <= x <= box[2] and box[1] <= y <= box[3] for layer, _, net, x, y in cell.labels)]
            port = [dbu(r) for r in pin['PORT']['rects']]
            pad, exposed = region([landing]), region(port)
            if selected >= (6, 0) and name not in RAILS:
                matches = (connected_metal2(drawing, pad) ^ exposed).is_empty()
            else:
                # Legacy signal ports may expose just the landing or its entire metal2 island.
                matches = ((exposed.interacting(pad) ^ exposed).is_empty()
                           and (name in RAILS or port == [landing]
                                or (drawing[plane].interacting(pad) ^ exposed).is_empty()))
            assert set(pin['PORT']['planes']) == {plane} and (pad - exposed).is_empty() and matches, (
                f'{cell.name}.{name} geometry mismatch')
            shapes[plane][0].extend(port)
            use = {'VDD': 'POWER', 'VSS': 'GROUND'}.get(name, 'SIGNAL')
            assert pin['USE'] == [use]
            assert pin['DIRECTION'] == ['INOUT' if name in RAILS else 'OUTPUT' if name in outputs else 'INPUT']
            for statement, area in (('ANTENNAGATEAREA', gates[name]), ('ANTENNADIFFAREA', diffusion[name])):
                values = pin.get(statement)
                correct = (values is not None and len(values) == 1 and Decimal(values[0]) == area
                           if use == 'SIGNAL' and area else values is None)
                assert correct, f'{cell.name}.{name} {statement} mismatch'
        obstruction = macro.get('OBS', {})
        for plane, item in zip(obstruction.get('planes', ()), obstruction.get('rects', ()), strict=True):
            shapes[plane][1].append(dbu(item))
        for plane, (port, blocked) in shapes.items():
            assert ((region(port+blocked) ^ drawing[plane]).is_empty()
                    and (region(port) & region(blocked)).is_empty()), f'{cell.name} {plane} obstruction mismatch'
    return got


def check_logic(name, text):
    """Switch-level truth of the written transistors of one combinational cell."""
    inputs, outputs = signal_pins(name)
    rows = [(w[0], w[5][0], w[1], w[2], w[3]) for w in map(str.split, text.splitlines()) if w and w[0][0] == 'M']
    for values in product((0, 1), repeat=len(inputs)):
        bits = dict(zip(inputs, values, strict=True))
        if name == 'FA_X1':
            expected = dict(S=sum(values) & 1, CO=sum(values) >> 1)
        elif name == 'CLKBUF_X4':
            expected = dict(Y=values[0])
        else:
            expected = dict(Y=dict(truth_table(name))[values])
        for output in outputs:
            assert switch_value(rows, bits, output) == expected[output], f'{name}: CDL logic differs at {output}'


def check_views(gds, lef, cdl, expected):
    cell = read_gds(gds, expected)
    check_lef(lef, (cell,))
    definitions, ignored = subcircuits(cdl)
    assert not ignored and set(definitions) == {cell.name.lower()}
    _, terminals, devices = definitions[cell.name.lower()]
    written = tuple(terminals)
    assert written == ports(cell.name), (
        f'{cell.name} CDL terminal order mismatch (expected {" ".join(ports(cell.name))}, '
        f'observed {" ".join(written)})')
    assert not parse(cdl, cell.name)[1]
    fingers = 0
    for words in devices:
        _, nf, instances = transistor_terms(words, folded=True)
        fingers += nf * instances
    assert fingers == len(cell.devices), f'{cell.name}: CDL finger count differs'
    if cell.name in euler_v2.NAMES and (cell.name in ('CLKBUF_X4', 'FA_X1')
                                        or cell.name in ALL_NAMES and 'Y' in ports(cell.name)):
        check_logic(cell.name, cdl)
    return cell


def flipped(cell, *, x=False, y=False):
    """Mirror a cell inside its own boundary."""
    def point(px, py):
        return cell.width-px if x else px, cell.height-py if y else py

    def move(r):
        (x1, y1), (x2, y2) = point(r.x1, r.y1), point(r.x2, r.y2)
        return replace(r, x1=min(x1, x2), y1=min(y1, y2), x2=max(x1, x2), y2=max(y1, y2))
    return replace(cell, rectangles=tuple(map(move, cell.rectangles)), pins=tuple(map(move, cell.pins)),
                   labels=tuple((la, dt, n, *point(px, py)) for la, dt, n, px, py in cell.labels))


def join(cells, name):
    """Abut layouts from left to right."""
    shapes, pins, labels, x = [], [], [], 0
    for cell in cells:
        def move(r):
            return replace(r, x1=r.x1+x, x2=r.x2+x)
        shapes.extend(map(move, cell.rectangles))
        pins.extend(map(move, cell.pins))
        labels.extend((la, dt, n, px+x, py) for la, dt, n, px, py in cell.labels)
        x += cell.width
    return replace(cells[0], name=name, width=x, rectangles=tuple(shapes), pins=tuple(pins),
                   labels=tuple(labels), devices=cells[0].devices if name == cells[0].name else ())


def rows(cells):
    """All cells with taps: upright, mirrored rows, and each cell beside its own reflection."""
    tap = cells[TAP_MASTER]
    for orientation in ('normal', 'mirrored', 'reflected'):
        parts = []
        for name, cell in cells.items():
            if name != TAP_MASTER:
                parts.extend((cell, flipped(cell, x=True)) if orientation == 'reflected' else (cell,))
            parts.append(tap)
        row = join(parts, 'ROW_'+orientation)
        yield flipped(row, y=True) if orientation == 'mirrored' else row


def netlist_faults(installed):
    """Written netlists that must not match the drawing: a narrower buffer and two exchanged inputs."""
    text = (installed/'INV_X4.cdl').read_text()
    narrow, changed = re.subn(r' W=800n ', ' W=600n ', text, count=1)
    assert changed == 1, 'Finger control did not change the netlist'
    swapped, changed = re.subn(r'(?m)^(M\S+ \S+ )(A1|B)(?= )', lambda m: m[1]+{'A1': 'B', 'B': 'A1'}[m[2]],
                               (installed/'AOI211_X1.cdl').read_text())
    assert changed, 'Input control did not change the netlist'
    return (('finger-count', 'INV_X4', narrow), ('swapped-input', 'AOI211_X1', swapped))


def missing_via(cell):
    layer = Inputs().layers['via1']['gds_layer']
    cut = next(r for r in cell.rectangles if r.layer == layer)
    return replace(cell, rectangles=tuple(r for r in cell.rectangles if r != cut))


def abstract_faults(inv):
    """Release 5.0 abstract controls: wrong pin layer, detached pin metal, lost obstruction."""
    detached, changed = re.subn(r'(  PIN A\n(?:    .*\n)*?      RECT [^\n]*\n)', r'\1      RECT 0 0.6 0.07 0.67 ;\n', inv)
    assert changed == 1, 'Pin control did not change the abstract'
    return (('detached-pin-metal', 'INV_X1', inv, detached, 'geometry mismatch'),
            ('wrong-pin-layer', 'INV_X1', inv, inv.replace('LAYER metal2 ;', 'LAYER metal1 ;', 1), 'geometry mismatch'),
            ('lost-obstruction', 'INV_X1', inv, re.sub(r'(LAYER via1 ;\n)      RECT [^\n]*\n', r'\1', inv),
             'obstruction mismatch'))
