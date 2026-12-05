# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent placement and wiring expectations for the passive ring."""
from dataclasses import dataclass, replace
from itertools import pairwise

from checks.io.fixtures import diode_fault, drawn, oriented, short_core_to_ground, transform
from generators.io.cells import Cell
from generators.io.frame import CORE_METAL, PAD_METAL, RAIL_METAL, SUPPLIES
from generators.io.segmented import breaker_gap

TOP = 'PASSIVE_RING'
CORE = ('VSSC', 'VDDC')
IO = ('VSSIO', 'VDDIO')
NETS = (*CORE, *IO, 'ANA', 'AUX')
REFERENCE = """.subckt PASSIVE_RING VSSC VDDC VSSIO VDDIO ANA AUX
XLOW VSSIO ANA dio_np W=1000 L=2000
XHIGH ANA VDDIO dio_pn W=1000 L=2000
.ends PASSIVE_RING
"""

# Clockwise from the northwest. The bank assignments and plate nets are
# fixture expectations. No geometry or circuit writer supplies them.
SIDES = (
    ('NORTH', 0, (
        ('nw', 'IO_CORNER_CORE', CORE, CORE, None),
        ('core_supply', 'IO_VDDC', CORE, CORE, 'VDDC'),
        ('core_return', 'IO_VSSC', CORE, CORE, 'VSSC'),
        ('aux', 'IO_AUX_CORE', CORE, CORE, 'AUX'),
        ('n1', 'IO_FILL_1_CORE', CORE, CORE, None),
        ('n2', 'IO_FILL_1_CORE', CORE, CORE, None),
    )),
    ('EAST', 3, (
        ('ne', 'IO_CORNER_CORE', CORE, CORE, None),
        ('e1', 'IO_FILL_1_CORE', CORE, CORE, None),
        ('break_e', 'IO_BREAK_CORE_IO', CORE, IO, None),
        ('e2', 'IO_FILL_1_IO', IO, IO, None),
        ('e3', 'IO_FILL_1_IO', IO, IO, None),
        ('e4', 'IO_FILL_1_IO', IO, IO, None),
        ('e5', 'IO_FILL_1_IO', IO, IO, None),
    )),
    ('SOUTH', 2, (
        ('se', 'IO_CORNER_IO', IO, IO, None),
        ('io_supply', 'IO_VDDIO', IO, IO, 'VDDIO'),
        ('io_return', 'IO_VSSIO', IO, IO, 'VSSIO'),
        ('ana', 'IO_ANA_IO', IO, IO, 'ANA'),
        ('s1', 'IO_FILL_1_IO', IO, IO, None),
        ('s2', 'IO_FILL_1_IO', IO, IO, None),
    )),
    ('WEST', 1, (
        ('sw', 'IO_CORNER_IO', IO, IO, None),
        ('break_w', 'IO_BREAK_IO_CORE', IO, CORE, None),
        ('w1', 'IO_FILL_5_CORE', CORE, CORE, None),
    )),
)


@dataclass(frozen=True)
class Slot:
    name: str
    master: str
    incoming: tuple
    outgoing: tuple
    plate: str | None
    side: str
    turn: int
    width: int
    x: int
    y: int

    @property
    def corner(self):
        return self.master.startswith('IO_CORNER_')

    def point(self, x, y, pitch):
        x, y = ((x, y), (pitch-y, x), (self.width-x, pitch-y), (y, self.width-x))[self.turn]
        return self.x+x, self.y+y

    def box(self, bounds, pitch):
        x1, y1, x2, y2 = bounds
        ax, ay = self.point(x1, y1, pitch)
        bx, by = self.point(x2, y2, pitch)
        return min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)


def plan(pitch):
    width, height = 7*pitch, 8*pitch
    slots = []
    for side, turn, inventory in SIDES:
        at = 0
        for name, master, incoming, outgoing, plate in inventory:
            length = (5 if master.startswith('IO_FILL_5_') else 1)*pitch
            x, y = ((at, height-pitch), (0, at), (width-at-length, 0), (width-pitch, height-at-length))[turn]
            slots.append(Slot(name, master, incoming, outgoing, plate, side, turn, length, x, y))
            at += length
        expected = width if turn % 2 == 0 else height
        assert at == expected-pitch, f'{side}: inventory cannot fill the side'
    return (width, height), slots


def end_strip(slot, frame, track, incoming):
    """A grid-wide piece of metal immediately inside an intended seam."""
    bottom = frame.rail_y[track]
    top = bottom + frame.rail_width
    grid = int(frame.inputs.grid)
    if incoming and slot.corner:
        bounds = (frame.pitch-top, 0, frame.pitch-bottom, grid)
    elif incoming:
        bounds = (0, bottom, grid, top)
    else:
        bounds = (slot.width-grid, bottom, slot.width, top)
    return slot.box(bounds, frame.pitch)


def terminal_probes(slot, frame):
    grid = int(frame.inputs.grid)
    for incoming, names in ((True, slot.incoming), (False, slot.outgoing)):
        for track, net in zip(SUPPLIES, names, strict=True):
            center = frame.rail_center(track)
            if incoming and slot.corner:
                x, y = frame.pitch-center, grid
            else:
                x, y = (grid if incoming else slot.width-grid), center
            yield ('in' if incoming else 'out') + '_' + track, net, slot.point(x, y, frame.pitch)


def placed(cell, slot):
    return transform(oriented(cell, slot.turn), 0, slot.x, slot.y)


def vertex_break(bounds, frame):
    """Leave both rail ends intact and make the middle meet at one point."""
    x1, y1, x2, y2 = bounds
    x, y = (x1+x2)//2, (y1+y2)//2
    grid = int(frame.inputs.grid)
    return ((x1, y1, x-grid, y2), (x1, y1, x, y),
            (x, y, x2, y2), (x+grid, y1, x2, y2))


def layout(cells, frame, *, fault=None):
    (width, height), slots = plan(frame.pitch)
    shapes, labels = [], []
    published = set()

    def observe(layer, net, point, label):
        info = frame.inputs.layers[layer]
        if net not in published:
            labels.append((info['gds_layer'], info['purposes']['label'], net, *point))
            published.add(net)
        labels.append((info['gds_layer'], info['purposes']['label'], label, *point))

    for slot in slots:
        cell = cells[slot.master]
        if (slot.name, fault) == ('aux', 'plate-short'):
            cell = short_core_to_ground(cell, frame)
        if (slot.name, fault) == ('ana', 'diode-reversed'):
            # Change only the upper diode's well and implants. Its unchanged
            # contacts now present VDDIO as A and ANA as K of a dio_np.
            cell = diode_fault(cell, exchange=('VDD',))
        if slot.name == 'break_e' and fault in ('positive-bridge', 'return-bridge'):
            track = 'VDD' if fault == 'positive-bridge' else 'VSS'
            y = frame.rail_y[track]
            left, right = sorted((r for r in drawn(cell, RAIL_METAL, frame) if r.y1 == y),
                                 key=lambda r: r.x1)
            bridge = frame.inputs.rectangle(RAIL_METAL, (left.x2, y, right.x1, y+frame.rail_width))
            cell = replace(cell, rectangles=(*cell.rectangles, bridge))
        if slot.name == 'w1' and fault in ('filler-open', 'filler-vertex'):
            rail, = (r for r in drawn(cell, RAIL_METAL, frame) if r.y1 == frame.rail_y['VDD'])
            cut = slot.width//2
            if fault == 'filler-vertex':
                pieces = tuple(frame.inputs.rectangle(RAIL_METAL, bounds)
                               for bounds in vertex_break((rail.x1, rail.y1, rail.x2, rail.y2), frame))
            else:
                pieces = replace(rail, x2=cut), replace(rail, x1=cut+breaker_gap(frame))
            cell = replace(cell, rectangles=tuple(r for r in cell.rectangles if r != rail) + pieces)
        position = replace(slot, turn=(slot.turn+1)%4) if (slot.name, fault) == ('nw', 'corner-rotated') else slot
        shapes.extend(placed(cell, position).rectangles)

        for suffix, net, point in terminal_probes(slot, frame):
            observe(RAIL_METAL, net, point, f'{slot.name}_{suffix}')
        if slot.plate:
            pin, = (pin for pin in cell.terminals if pin.name == slot.plate)
            for port in pin.ports:
                if port.layer in (CORE_METAL, PAD_METAL):
                    r = port.shape
                    observe(port.layer, slot.plate,
                            slot.point((r.x1+r.x2)//2, (r.y1+r.y2)//2, frame.pitch),
                            f'{slot.name}_{port.layer}')
    assert published == set(NETS)
    return Cell(TOP, width, height, tuple(shapes), tuple(labels), ())


def seams(slots):
    return pairwise([*slots, slots[0]])
