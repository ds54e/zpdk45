# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Flat split-CDAC coupon with MOS plate drivers, sampler and StrongARM latch."""

from itertools import groupby

from generators.pcells.mos import mos
from generators.pcells.passive import cap_mom, res_poly
from generators.pcells.tapvia import Inputs, guard_ring, tap, via_stack

CELL = 'sar_cdac'
FAULTS = ('guard_ring_removed', 'cdac_top_aggressor', 'kelvin_return_shorted',
          'msb_plate_inverted', 'sampling_window_collision')
FINGERS, LENGTH, BRIDGE_LENGTH = 8, 1640, 1690


def units():
    """Give the two plates and finger length of each of the 64 drawn devices."""
    for bank in ('fine', 'dac'):
        for bit in range(5):
            for _ in range(1 << bit):
                yield bank, f'p{bit + (5 if bank == "dac" else 0)}', LENGTH
        if bank == 'fine':
            yield 'fine', 'vss', LENGTH
            # The shipped model scales with (fingers-1)*(L-gap). With a
            # 90 nm gap, the lengths above give the ratio 1600/1550.
            yield 'dac', 'fine', BRIDGE_LENGTH


def build(gds, cdl, *, fault=None, root=None):
    """Emit GDS and CDL at the same connectivity, including any routed fault."""
    from klayout import db

    if fault is not None and fault not in FAULTS:
        raise ValueError(f'unknown layout fault {fault}')
    inp = Inputs() if root is None else Inputs(root)
    root = inp.root
    layout = db.Layout()
    layout.dbu = float(inp.dbu_nm / 1000)
    top = layout.create_cell(CELL)
    risers, devices = [], []
    m1 = inp.layers['metal1']['gds_layer']

    def layer_box(layer, box, purpose='drawing'):
        spec = inp.layers[layer]
        top.shapes(layout.layer(spec['gds_layer'], spec['purposes'][purpose])).insert(box)

    def put(part, x, y):
        for r in part:
            top.shapes(layout.layer(r.layer, r.datatype)).insert(
                db.Box(*(int(v) for v in (r.x1+x, r.y1+y, r.x2+x, r.y2+y))))

    def rect(layer, x1, y1, x2, y2):
        layer_box(layer, db.Box(*(int(v) for v in (x1, y1, x2, y2))))

    def via(low, high):
        if low == 1:
            return via_stack(bottom='metal1', top=high, rows=1, columns=1, root=root)
        name = f'via{low}'
        size = inp.value('cut_size', name)
        cut = (0, 0, size, size)
        metals = (f'metal{low}', f'metal{high}')
        return [inp.rectangle(name, cut), *(inp.rectangle(m, inp.landing(m, [(name, cut)])) for m in metals)]

    # The MOM bus already encloses via2 along its length and has its own via1.
    # Add only the via2 cut and its metal3 landing.
    m2 = inp.layers['metal2']['gds_layer']
    m23 = [r for r in via(2, 3) if r.layer != m2]
    m14, m34, m45, m56 = (via(*pair) for pair in ((1, 4), (3, 4), (4, 5), (5, 6)))

    def access(x, y, net):
        put(m14, x, y)
        risers.append((x, y, net))

    # Routing dimensions are project layout values in DBU. Eight rows fit
    # inside the standard p-tap ring.
    rows = list(units())
    buses = []
    caps = {length: cap_mom(bottom='metal1', top=2, fingers=FINGERS, L=length, root=root)
            for length in (LENGTH, BRIDGE_LENGTH)}
    for row in range(8):
        contacts = [[], []]
        for col, (a, b, length) in enumerate(rows[row*8:row*8+8]):
            x = 1700 + 4200*col
            y = 1100 + 4750*row
            part = caps[length]
            put(part.rectangles, x, y)
            devices.append(f'XC{row*8+col} {a} {b} cap_mom bottom=1 top=2 fingers={FINGERS} L={length}')
            for ends, net, terminal in zip(contacts, (a, b), ('A', 'B'), strict=True):
                pad, = part.terminals[terminal]
                px, py = x+int(pad.x1)+95, y+int(pad.y1)+(60 if terminal == 'A' else 70)
                put(m23, px, py)
                ends.append((net, px, py))
        for ends in contacts:
            for net, group in groupby(ends, key=lambda end: end[0]):
                sites = list(group)
                buses.append((sites[0][1], sites[-1][1], sites[0][2], net))

    # Keep upper routing off the MOM recognition masks. Three risers fit
    # in each column gap at a 680 DBU pitch, and adjacent local buses stop on
    # opposite sides.
    gaps = [1700 + 4200*col + dx for col in range(9) for dx in (-1950, -1270, -590)]
    used = set()
    for left, right, y, net in sorted(buses, key=lambda bus: bus[1]-bus[0]):
        sites = [x for x in gaps if max(500, left-1050) <= x <= min(38900, right+3150) and x not in used]
        if not sites:
            raise ValueError(f'no vertical track for {net} at {left}, {y}')
        x = min(sites, key=lambda site: abs(site - (left+right)//2))
        used.add(x)
        put(m34, x, y)
        rect('metal3', min(left, x), y-70, max(right, x)+240, y+200)
        risers.append((x, y, net))

    if fault != 'guard_ring_removed':
        ring = guard_ring(kind='ptap', inner_W=19900, inner_L=19800, ring_width=500, root=root)
        put(ring, 0, 0)
        west = min((r for r in ring if r.layer == m1 and r.y1 < 0 < 20000 < r.y2), key=lambda r: r.x1)
        rect('metal1', -2200, 19800, west.x2, 20070)
        access(-2100, 19855, 'vss')

    def transistor(name, nodes, width=600, kind='n'):
        d, g, s, body = nodes
        x = 53000 + 14000*len(devices[64:])
        y = 0
        device = f'{kind}fet_core'
        part = mos(device, W=width, L=50, NF=1, M=1, root=root)
        put(part.rectangles, x, y)
        for end, net, offset in (('S', s, -2400), ('D', d, 3600), ('G', g, None)):
            r, = part.terminals[end]
            px, py = x+int(r.x1)+45, y+int(r.y1)+45
            if offset is not None:
                rect('metal1', min(x+offset, px)-45, r.y1, max(x+offset, px)+225, r.y2)
                px = x+offset
            else:
                py += 1350
                rect('metal1', r.x1+x, r.y1, r.x2+x, py+230)
            access(px, py, net)
        bulk = tap(kind='ptap' if kind == 'n' else 'ntap', W=300, L=300, root=root)
        put(bulk, x+5400, y)
        tap_pad = next(r for r in bulk if r.layer == m1)
        well, = part.terminals['B']
        tap_well = next(r for r in bulk if r.layer == well.layer)
        name_well = 'pwell' if kind == 'n' else 'nwell'
        rect(name_well, x+well.x1, 0, x+5400+tap_well.x2, 400)
        access(x+5400+int(tap_pad.x1)+45, int(tap_pad.y1)+45, body)
        devices.append(f'X{name} {d} {g} {s} {body} {device}_x w={width}n l=50n nf=1 m=1')

    kelvin = 'wrret' if fault == 'kelvin_return_shorted' else 'kelvin'
    for bit in range(10):
        hi, lo = f'hi{bit}', f'lo{bit}'
        if bit == 9 and fault == 'msb_plate_inverted':
            hi, lo = lo, hi
        transistor(f'high{bit}', (f'p{bit}', hi, 'ref', 'vss'))
        transistor(f'low{bit}', (f'p{bit}', lo, kelvin, 'vss'))
    for node in ('fine', 'dac'):
        transistor(f'reset{node}', (node, 'reset', 'cm', 'vss'))
    gate = 'gate_late' if fault == 'sampling_window_collision' else 'gate'
    transistor('sample', ('held', gate, 'vin', 'vss'), 2000)
    clock = 'eval'
    transistor('tail', ('tail', clock, 'vss', 'vss'), 2000)
    for node, source, out, opposite in (('a', 'held', 'q', 'qb'), ('b', 'dac', 'qb', 'q')):
        transistor('in'+node, (node, source, 'tail', 'vss'), 1000)
        transistor('reg'+node, (out, opposite, node, 'vss'), 500)
        transistor('pull'+node, (out, opposite, 'avdd', 'avdd'), 750, 'p')
        for pre in (node, out):
            transistor('pre'+pre, (pre, clock, 'avdd', 'avdd'), 500, 'p')

    first_resistor = len(devices)

    def resistor(name, a, b, length):
        x = 53000 + 14000*(first_resistor-64) + 25000*(len(devices)-first_resistor)
        # Use the release 6.0 contact layout in both checkout and installed captures.
        part = res_poly(W=300, L=length, root=root, kit_version=(6, 0))
        put(part.rectangles, x, 0)
        for end, net in zip(('A', 'B'), (a, b), strict=True):
            pad, = part.terminals[end]
            access(x+int(pad.x1)+45, int(pad.y1)+45, net)
        devices.append(f'X{name} {a} {b} res_poly W=300 L={length}')

    # Explicit first-order fixture for coupling through the local substrate
    # and return. The contacted ring adds a physical parallel shunt.
    resistor('substrate', 'sub', 'vss', 9000)
    if fault != 'guard_ring_removed':
        resistor('guard', 'sub', 'vss', 500)
    resistor('return', 'wrret', 'vss', 1000)
    resistor('wire', 'wr', 'vss', 5000)

    actual = sorted({net for _, _, net in risers})
    # The 600 DBU rail width leaves 600 DBU of wide-metal spacing.
    tracks = {net: -2000-1200*i for i, net in enumerate(actual)}
    extents = {net: [] for net in actual}
    for x, y, net in risers:
        rail = tracks[net]
        put(m45, x, rail)
        # Cover both via landings and leave 295 DBU between adjacent risers.
        rect('metal4', x-105, rail-105, x+280, y+280)
        extents[net].append(x)
    for net, xs in extents.items():
        y = tracks[net]
        rect('metal5', min(xs)-3100, y-150, max(xs)+350, y+450)
        layer_box('metal5', db.Text(net, min(xs)-300, y), 'label')
    x = min(extents['wr'])-2000
    y = tracks['wr']
    put(m56, x, y)
    left = 500 if fault == 'cdac_top_aggressor' else 42500
    rect('metal6', left, 14700, x+400, 16300)
    rect('metal6', x-200, y-200, x+400, 16300)
    rect('metal6', 361600, -1650, x+400, -650)

    internal = {'a', 'b', 'tail', 'fine', 'dac', *(f'p{i}' for i in range(10))}
    pins = ' '.join(net for net in actual if net not in internal)
    cdl.write_text('\n'.join((f'.subckt {CELL} {pins}', *devices, f'.ends {CELL}', '')))
    layout.write(str(gds))
