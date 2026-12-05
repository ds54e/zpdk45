# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fixed IO cells built from the shared frame and the kit's device generators."""
from dataclasses import dataclass, replace

from generators.digital.stdcells.lef import box, intersection
from generators.pcells import dio_np, dio_pn, via_stack
from generators.pcells.tapvia import Rectangle, ROOT

from .catalog import CELLS, LEGACY_CELLS
from .frame import CORE_METAL, CORE_SUPPLIES, DIODE_METAL, PAD_METAL, RAIL_METAL, SUPPLIES, Frame
from .logic import LOGIC_PORTS, Mos, place_logic
from .supply import place_supply

def _pad_class(spec):
    if spec.plate is None:
        return 'SPACER'
    pin = spec.terminal(spec.plate)
    return pin.direction.value if pin.use == 'SIGNAL' else 'POWER'


# The existing assembler consumes these triples.
SPECS = {name: (spec.pitches, _pad_class(spec), spec.plate)
         for name, spec in LEGACY_CELLS.items()}
DIODE_W_NM = 1_000
DIODE_L_NM = 2_000


@dataclass(frozen=True)
class Port:
    layer: str
    shape: Rectangle


@dataclass(frozen=True)
class Pin:
    name: str
    ports: tuple[Port, ...]


@dataclass(frozen=True)
class Diode:
    name: str
    kind: str
    anode: str
    cathode: str
    width_nm: int
    length_nm: int


@dataclass(frozen=True)
class Cell:
    name: str
    width: int
    height: int
    rectangles: tuple[Rectangle, ...]
    labels: tuple
    terminals: tuple[Pin, ...]
    devices: tuple[Diode | Mos, ...] = ()

    @property
    def pins(self):
        return tuple(port.shape for pin in self.terminals for port in pin.ports)


def shift(rect, x, y):
    return replace(rect, x1=rect.x1 + x, x2=rect.x2 + x, y1=rect.y1 + y, y2=rect.y2 + y)


def build(name, *, root=ROOT, _logic_fault=None, place_active=None):
    frame = Frame(root)
    inputs = frame.inputs
    spec = LEGACY_CELLS[name] if place_active is None else CELLS[name]
    rail_names = dict(zip(SUPPLIES, spec.pin_order[:2], strict=True))
    sites, pad = spec.pitches, spec.plate
    if _logic_fault is not None and name != 'IO_BIDIR':
        raise ValueError('Logic layout faults are defined for IO_BIDIR')
    width, height = sites * frame.pitch, frame.pitch
    shapes, devices = [], []
    metals = {layer['gds_layer']: name for name, layer in inputs.layers.items()
              if name.startswith('metal')}
    ports = {net: [] for net in spec.pin_order}

    def add(layer, bounds):
        rect = inputs.rectangle(layer, bounds)
        shapes.append(rect)
        return rect

    def port(net, layer, rect):
        annotation = replace(rect, datatype=inputs.layers[layer]['purposes']['pin'])
        ports[net].append(Port(layer, annotation))

    def stack(top, x, y):
        rects = [shift(r, x, y) for r in via_stack(bottom=CORE_METAL,
                                                   top=int(top.removeprefix('metal')),
                                                   rows=1, columns=1, root=root)]
        shapes.extend(rects)
        return {metals[r.layer]: r for r in rects if r.layer in metals}

    def horizontal(layer, first, second):
        return add(layer, (min(first.x1, second.x1), max(first.y1, second.y1),
                           max(first.x2, second.x2), min(first.y2, second.y2)))

    def core_pin(net, landing):
        bounds = (landing.x1, 0, landing.x2, frame.pin_depth)
        port(net, CORE_METAL, inputs.rectangle(CORE_METAL, bounds))

    for net in SUPPLIES:
        for bounds in frame.rail_boxes(net, width, corner=name == 'IO_CORNER'):
            port(rail_names[net], RAIL_METAL, add(RAIL_METAL, bounds))

    if pad in (*SUPPLIES, *CORE_SUPPLIES):
        if pad in SUPPLIES:
            other, = (net for net in SUPPLIES if net != pad)
            landing = stack(RAIL_METAL, frame.core_x[other], frame.rail_center(other))[CORE_METAL]
            core_pin(other, landing)
            add(CORE_METAL, (landing.x1, 0, landing.x2, landing.y2))
        core_pin(pad, place_supply(frame, pad, add))
        port(pad, PAD_METAL, add(PAD_METAL, frame.plate_box))
        add('pad', frame.opening_box)
    elif pad is not None:
        supply = {}
        supply_end = {}
        for net in SUPPLIES:
            landing = stack(RAIL_METAL, frame.core_x[net], frame.rail_center(net))[CORE_METAL]
            supply[net] = landing
            supply_end[net] = landing.y2
            # Label the core access, leaving just one electrical label per net.
            core_pin(rail_names[net], landing)
        # The PCell's upper landing sits wholly inside the solid plate.
        # Keep one box for the plate, including the area above the top via.
        landings = stack(PAD_METAL, frame.core_x['ANA'], frame.stack_y)
        top = landings[PAD_METAL]
        plate = add(PAD_METAL, frame.plate_box)
        if intersection(box(plate), box(top)) != box(top):
            raise ValueError('Pad plate does not contain its via landing')
        shapes.remove(top)
        port(pad, PAD_METAL, plate)
        add('pad', frame.opening_box)

        landing = landings[CORE_METAL]
        if pad == 'ANA':
            core_pin(pad, landing)
            add(CORE_METAL, (landing.x1, 0, landing.x2, landing.y2))
        for clamp in spec.clamps:
            low = clamp.kind == 'dio_np'
            pcell = dio_np if low else dio_pn
            net = 'VSS' if low else 'VDD'
            signal_pin, body_pin = ('K', 'A') if low else ('A', 'K')
            diode = pcell(W=DIODE_W_NM, L=DIODE_L_NM, root=root)
            x = frame.diode_x[net] - int(inputs.tap_border())
            y = frame.stack_y - int(inputs.tap_border())
            shapes.extend(shift(r, x, y) for r in diode.rectangles)
            body = diode.terminals[body_pin]
            side = min(body, key=lambda r: (r.x1, r.y1 - r.y2)) if net == 'VSS' else max(
                body, key=lambda r: (r.x2, r.y2 - r.y1))
            side = shift(side, x, y)
            # Approach the side of the contacted ring from outside on
            # metal1. The junction crosses the ring on metal2 instead.
            wire = supply[net]
            y1 = frame.stack_y
            y2 = y1 + frame.rule_dbu('width', CORE_METAL)
            if not side.y1 <= y1 < y2 <= side.y2:
                raise ValueError('Diode side access does not fit')
            supply_end[net] = max(supply_end[net], y2)
            add(CORE_METAL, (min(wire.x1, side.x1), y1, max(wire.x2, side.x2), y2))
            signal, = diode.terminals[signal_pin]
            access = stack(DIODE_METAL, frame.diode_x[net], frame.stack_y)
            if not intersection(box(shift(signal, x, y)), box(access[CORE_METAL])):
                raise ValueError('Via does not reach diode junction')
            horizontal(DIODE_METAL, access[DIODE_METAL], landings[DIODE_METAL])
            devices.append(Diode(net, clamp.kind, clamp.anode, clamp.cathode,
                                 DIODE_W_NM, DIODE_L_NM))
        for net, landing in supply.items():
            add(CORE_METAL, (landing.x1, 0, landing.x2, supply_end[net]))

    internal_labels = ()
    if place_active is not None:
        internal_labels = place_active(frame, shapes, core_pin, landings)
    elif name in LOGIC_PORTS:
        transistors, internal_labels = place_logic(name, frame, add, stack, core_pin, landings,
                                                    fault=_logic_fault)
        devices.extend(transistors)
    terminals = tuple(Pin(net, tuple(access)) for net, access in ports.items())
    labels = pin_labels(terminals, inputs)
    return Cell(name, width, height, tuple(shapes), (*labels, *internal_labels),
                terminals, tuple(devices))


def pin_labels(terminals, inputs):
    labels = []
    for pin in terminals:
        anchor = next((p for p in pin.ports if p.layer == CORE_METAL), pin.ports[0])
        spec = inputs.layers[anchor.layer]
        x1, y1, x2, y2 = box(anchor.shape)
        grid = int(inputs.grid)
        x, y = (x1 + x2) // (2 * grid) * grid, (y1 + y2) // (2 * grid) * grid
        labels.append((spec['gds_layer'], spec['purposes']['label'], pin.name, x, y))
    return tuple(labels)
