# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Cell LEF geometry and pin antenna areas."""
from decimal import Decimal
from fractions import Fraction

from generators.pcells.tapvia import Inputs, ROOT
from .architecture import load
from .generate import ALL_NAMES, SRAM_CLOCK_PROTOTYPE, build, topology
from .junction import decimal

SITE = 'zpdk45_core'


def cdl_antenna_areas(text, master, pins, *, root=ROOT):
    """Sum the MOS areas specified by CDL, in square micrometres."""
    if not pins:
        return {}
    from generators.klayout.netlist_ref import flatten, number

    flat, _ = flatten(text, master, root)
    cards = (line.split()[1:] for line in flat.splitlines() if line.upper().startswith('M'))
    return mos_antenna_areas(cards, pins, number)


def mos_antenna_areas(cards, pins, number):
    """Sum the areas of MOS cards whose terminals have been bound to top ports."""
    areas = {pin.upper(): [Fraction(0), Fraction(0)] for pin in pins}
    for drain, gate, source, _, _, *tokens in (map(str.upper, card) for card in cards):
        if all(net not in areas for net in (drain, gate, source)):
            continue
        parameters = dict(token.split('=', 1) for token in tokens)
        scale = Fraction(number(parameters.get('M', '1'))) * 10**12
        if gate in areas:
            # The CDL writers fold NF into W. AS and AD also cover all fingers.
            areas[gate][0] += Fraction(number(parameters['W'])) * Fraction(number(parameters['L'])) * scale
        for net, terminal in ((drain, 'AD'), (source, 'AS')):
            if net in areas and terminal in parameters:
                areas[net][1] += Fraction(number(parameters[terminal])) * scale
    return {pin: areas[pin.upper()] for pin in pins}


def antenna_lines(areas, layer):
    return [f'    ANTENNA{kind}AREA {decimal(area)} LAYER {layer} ;'
            for kind, area in zip(('GATE', 'DIFF'), areas) if area > 0]


def box(rect):
    return rect.x1, rect.y1, rect.x2, rect.y2


def touches(a, b):
    return (max(a.x1, b.x1) <= min(a.x2, b.x2)
            and max(a.y1, b.y1) <= min(a.y2, b.y2))


def intersection(a, b):
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return (x1, y1, x2, y2) if x1 < x2 and y1 < y2 else None


def subtract(rect, mask):
    common = intersection(rect, mask)
    if common is None:
        return [rect]
    x1, y1, x2, y2 = rect
    a, b, c, d = common
    return [(l, s, r, t) for l, s, r, t in
            ((x1, y1, a, y2), (c, y1, x2, y2), (a, y1, c, b), (a, d, c, y2))
            if l < r and s < t]


def difference(rectangles, masks):
    for mask in masks:
        rectangles = [piece for rect in rectangles for piece in subtract(rect, mask)]
    return rectangles


def union_area(rectangles):
    covered = []
    for rect in rectangles:
        covered.extend(difference([rect], covered))
    return sum((x2-x1)*(y2-y1) for x1, y1, x2, y2 in covered)


def antenna_areas(cell, pins, inputs):
    """Return gate and eligible diffusion areas in square database units."""
    def drawing(name):
        layer = inputs.layers[name]
        return [r for r in cell.rectangles
                if (r.layer, r.datatype) == (layer['gds_layer'], layer['purposes']['drawing'])]

    active = list(map(box, drawing('active')))
    poly, metal, cuts = map(drawing, ('poly', 'metal1', 'contact'))
    metal2, vias = map(drawing, ('metal2', 'via1'))          # Euler v2 signal pins land on metal2
    implant = list(map(box, drawing('nimplant')))
    # Channel poly separates the source and drain parts of active.
    diffusion = difference(
        [part for rect in active for mask in implant if (part := intersection(rect, mask))],
        [*map(box, drawing('nwell')), *map(box, poly)])
    boxes = [list(map(box, metal)), list(map(box, poly)), diffusion, list(map(box, metal2))]
    offsets = (0, len(metal), len(metal)+len(poly), len(metal)+len(poly)+len(diffusion))
    parents = list(range(sum(map(len, boxes))))

    def component(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def join(first, second):
        parents[component(second)] = component(first)

    # Contacts and via1 bridge the drawing layers. A pin lands on metal1 or metal2.
    for offset, shapes in zip(offsets, boxes):
        for j, (x1, y1, x2, y2) in enumerate(shapes):
            for k, (a, b, c, d) in enumerate(shapes[:j]):
                if max(x1, a) <= min(x2, c) and max(y1, b) <= min(y2, d):
                    join(offset+j, offset+k)
    for cut in map(box, cuts):
        attached = [offset+j for offset, shapes in zip(offsets[:3], boxes)
                    for j, shape in enumerate(shapes) if intersection(cut, shape)]
        for node in attached[1:]:
            join(attached[0], node)
    for cut in map(box, vias):
        attached = [offsets[level]+j for level in (0, 3)
                    for j, shape in enumerate(boxes[level]) if intersection(cut, shape)]
        for node in attached[1:]:
            join(attached[0], node)

    metal_roots = {r: component(j) for j, r in enumerate(metal)}
    metal_roots.update((r, component(offsets[3]+j)) for j, r in enumerate(metal2))
    result = {}
    for name, rectangles in pins.items():
        if name in ('VDD', 'VSS'):
            continue
        root = metal_roots[rectangles[0]]
        gate = [part for j, shape in enumerate(boxes[1]) if component(offsets[1]+j) == root
                for rect in active if (part := intersection(rect, shape))]
        junctions = [rect for j, rect in enumerate(diffusion) if component(offsets[2]+j) == root]
        result[name] = union_area(gate), union_area(junctions)
    return result


def abstract(cell, *, root=ROOT, architecture=None):
    """Partition drawing M1 into pin-connected components and obstructions.

    Pin names come from pin-purpose rectangles and their M1 labels. Poly
    connectivity is intentionally not exported as routable pin metal.
    """
    i = Inputs(root)
    arch = load(root) if architecture is None else architecture
    name = cell.name
    if name not in (*ALL_NAMES, SRAM_CLOCK_PROTOTYPE):
        # Installed kits use this module but keep the HVT generator in the source tree.
        try:
            from .hvt_library import NAMES, base_name
        except ModuleNotFoundError as exc:
            if exc.name != f'{__package__}.hvt_library':
                raise
            raise ValueError('Unknown standard cell') from None
        if name not in NAMES:
            raise ValueError('Unknown standard cell')
        name = base_name(name)
    site = Fraction(str(arch['site_pitch_nm'])) / i.dbu_nm
    height = Fraction(str(arch['row_height_nm'])) / i.dbu_nm
    if site <= 0 or site % i.grid or height % i.grid:
        raise ValueError('Off-grid SITE')
    if cell.width <= 0 or cell.width % site or cell.height != height:
        raise ValueError('Cell size is not an integer number of sites in one row')
    for r in cell.rectangles + cell.pins:
        coords = box(r)
        if any(type(v) is not int or v % i.grid for v in coords):
            raise ValueError('Off-grid rectangle')
        if not (0 <= r.x1 < r.x2 <= cell.width and 0 <= r.y1 < r.y2 <= cell.height):
            raise ValueError('Rectangle outside cell')
    for _, _, _, x, y in cell.labels:
        if any(type(v) is not int or v % i.grid for v in (x, y)):
            raise ValueError('Off-grid label')
    m1 = i.layers['metal1']
    metal = [r for r in cell.rectangles
             if (r.layer, r.datatype) == (m1['gds_layer'], m1['purposes']['drawing'])]
    remaining = set(range(len(metal)))
    components = []
    while remaining:
        todo = [min(remaining)]; component = set(todo); remaining -= component
        while todo:
            current = metal[todo.pop()]
            neighbors = {j for j in remaining if touches(current, metal[j])}
            remaining -= neighbors; component |= neighbors; todo.extend(sorted(neighbors))
        components.append(component)
    ports = topology(name)[0]
    pins = {}; used = set()
    for pin in cell.pins:
        if (pin.layer, pin.datatype) != (m1['gds_layer'], m1['purposes']['pin']):
            raise ValueError('Unsupported pin purpose/layer')
        names = {name for layer, datatype, name, x, y in cell.labels
                 if (layer, datatype) == (m1['gds_layer'], m1['purposes']['label'])
                 and pin.x1 <= x <= pin.x2 and pin.y1 <= y <= pin.y2}
        if len(names) != 1 or not names <= set(ports):
            raise ValueError('Pin has no unique external label')
        name = names.pop()
        # Require full containment, not just a touching pin annotation.
        members = [c for c in components if any(
            metal[j].x1 <= pin.x1 < pin.x2 <= metal[j].x2
            and metal[j].y1 <= pin.y1 < pin.y2 <= metal[j].y2 for j in c)]
        if len(members) != 1 or name in pins or used & members[0]:
            raise ValueError('Missing, duplicate or shorted pin metal')
        pins[name] = tuple(metal[j] for j in sorted(members[0]))
        used |= members[0]
    if set(pins) != set(ports):
        raise ValueError('Missing external pin')
    return {name: pins[name] for name in ports}, tuple(metal[j] for j in sorted(set(range(len(metal))) - used))


def generate(cells=None, *, root=ROOT, architecture=None):
    i = Inputs(root)
    arch = load(root) if architecture is None else architecture
    cells = tuple(build(name, root=root) for name in ALL_NAMES) if cells is None else tuple(cells)
    if not cells or len({c.name for c in cells}) != len(cells):
        raise ValueError('Empty or duplicate cell set')
    abstracts = [abstract(c, root=root, architecture=arch) for c in cells]
    def um(dbu):
        value = Fraction(dbu) * i.dbu_nm / 1000
        return format(Decimal(value.numerator) / Decimal(value.denominator), 'f')
    def rect(r):
        return '      RECT ' + ' '.join(um(v) for v in box(r)) + ' ;'
    out = ['# Project-generated predictive cell abstracts.', 'VERSION 5.8 ;',
           'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;',
           'UNITS', f'  DATABASE MICRONS {int(1000 / i.dbu_nm)} ;',
           'END UNITS', f'SITE {SITE}', '  CLASS CORE ;', '  SYMMETRY Y ;',
           f'  SIZE {um(Fraction(str(arch["site_pitch_nm"])) / i.dbu_nm)} BY '
           f'{um(Fraction(str(arch["row_height_nm"])) / i.dbu_nm)} ;', f'END {SITE}']
    for cell, (pins, obs) in zip(cells, abstracts):
        areas = antenna_areas(cell, pins, i)
        out += [f'MACRO {cell.name}', '  CLASS CORE ;', '  ORIGIN 0 0 ;',
                f'  SIZE {um(cell.width)} BY {um(cell.height)} ;', f'  SITE {SITE} ;']
        for name, rectangles in pins.items():
            use = 'POWER' if name == 'VDD' else 'GROUND' if name == 'VSS' else 'SIGNAL'
            direction = 'INOUT' if use != 'SIGNAL' else ('OUTPUT' if name in ('Y', 'Q') else 'INPUT')
            out += [f'  PIN {name}', f'    DIRECTION {direction} ;', f'    USE {use} ;']
            if name in areas:
                for kind, area in zip(('GATE', 'DIFF'), areas[name]):
                    if area:
                        # The pin reaches these areas at its first routing layer.
                        out.append(f'    ANTENNA{kind}AREA {decimal(area*(i.dbu_nm/1000)**2)} ;')
            out += ['    PORT', '      LAYER metal1 ;']
            out += [rect(r) for r in rectangles]
            out += ['    END', f'  END {name}']
        if obs:
            out += ['  OBS', '    LAYER metal1 ;'] + [rect(r) for r in obs] + ['  END']
        out += [f'END {cell.name}']
    return '\n'.join(out + ['END LIBRARY', ''])
