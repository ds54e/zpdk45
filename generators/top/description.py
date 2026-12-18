# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Placement, pin binding and waypoint validation in integer layout units."""
from collections import defaultdict
from dataclasses import dataclass
import re

from generators.io.cells import SPECS
from generators.io.frame import CORE_SUPPLIES, SUPPLIES

SIDES = ('north', 'west', 'south', 'east')
ROTATIONS = ('R0', 'R90', 'R180', 'R270')
_SIDE_NAMES = '|'.join(SIDES)
_GENERATED_INSTANCE = re.compile(rf'corner_(?:{_SIDE_NAMES})|fill_(?:{_SIDE_NAMES})_(?:0|[1-9][0-9]*)')


def fields(value, keys, optional=''):
    required = set(keys.split())
    if not isinstance(value, dict) or not required <= value.keys() <= required | set(optional.split()):
        raise ValueError(f'Expected fields {keys} (optional: {optional}), got {value!r}')


def name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', value):
        raise ValueError(f'Invalid name {value!r}')
    return value


def point(value, grid):
    if (not isinstance(value, list) or len(value) != 2
            or any(type(v) is not int or v % grid for v in value)):
        raise ValueError(f'Expected two integer coordinates on the grid: {value!r}')
    return tuple(value)


@dataclass(frozen=True)
class Placement:
    instance: str
    cell: str
    orientation: str
    origin: tuple


def _pad_instance(pad, seen):
    instance = name(pad['instance'])
    key = instance.lower()
    if _GENERATED_INSTANCE.fullmatch(key):
        raise ValueError(f'{instance}: reserved corner or filler instance name')
    if key in seen:
        raise ValueError(f'Duplicate pad instance {instance}')
    seen.add(key)
    return instance


def ring(die, pads, pitch):
    if any(n % pitch or n < 3 * pitch for n in die):
        raise ValueError('Die needs a whole number of IO pitches and space inside the ring')
    w, h = die
    sides = ((0, h-pitch, 1, 0), (pitch, 0, 0, 1),
             (w, pitch, -1, 0), (w-pitch, h, 0, -1))
    selected = {}
    seen = set()
    lengths = dict(zip(SIDES, (w, h, w, h), strict=True))
    for pad in pads:
        fields(pad, 'instance cell side slot', 'port')
        side, slot = pad['side'], pad['slot']
        instance, cell = _pad_instance(pad, seen), name(pad['cell'])
        if cell not in SPECS or SPECS[cell][2] is None:
            raise ValueError(f'{instance}: unknown pad cell {cell}')
        if (side not in lengths or type(slot) is not int
                or not 0 <= slot < lengths[side] // pitch - 2):
            raise ValueError(f'{instance}: invalid pad position {side} {slot}')
        if (side, slot) in selected:
            raise ValueError(f'Duplicate pad slot {side} {slot}: {selected[side, slot][0]}, {instance}')
        selected[side, slot] = instance, cell

    for side, rotation, (x, y, dx, dy) in zip(SIDES, ROTATIONS, sides, strict=True):
        yield Placement('corner_'+side, 'IO_CORNER', rotation, (x, y))
        slot = 0
        count = lengths[side] // pitch - 2
        while slot < count:
            if (side, slot) in selected:
                instance, cell = selected[side, slot]
            else:
                size = SPECS['IO_FILL_5'][0]
                wide = slot + size <= count and all(
                    (side, i) not in selected for i in range(slot, slot + size))
                cell = 'IO_FILL_5' if wide else 'IO_FILL_1'
                instance = f'fill_{side}_{slot}'
            offset = (slot + 1) * pitch
            yield Placement(instance, cell, rotation, (x + dx * offset, y + dy * offset))
            slot += SPECS[cell][0]


def pad_ports(pads):
    """Resolve the plate terminals of pads validated by ring()."""
    ports, owners = {}, {}
    seen = set()
    for pad in pads:
        instance = _pad_instance(pad, seen)
        terminal = SPECS[pad['cell']][2]
        pin = f'{instance}.{terminal}'
        if terminal not in SUPPLIES and 'port' not in pad:
            raise ValueError(f'{pin}: missing external port name (port)')
        try:
            port = name(pad.get('port', terminal))
        except ValueError as error:
            raise ValueError(f'{pin}: {error} for external port') from None
        if terminal in SUPPLIES:
            if port != terminal:
                raise ValueError(f'{pin}: port {port} must match ring rail {terminal}')
            ports[pin] = terminal
            continue
        if port.upper() in SUPPLIES:
            raise ValueError(f'{pin}: port {port} conflicts with ring rail {port.upper()}')
        key = port.lower()
        if key in owners:
            previous, previous_terminal = owners[key]
            if terminal not in CORE_SUPPLIES or terminal != previous_terminal or port != ports[previous]:
                raise ValueError(f'Duplicate pad port {port} on {previous} and {pin}')
        else:
            owners[key] = pin, terminal
        ports[pin] = port
    return ports


def block_bounds(boxes, instance, bounds, die, pitch):
    left, bottom, right, top = bounds
    if not (left < right and bottom < top):
        raise ValueError(f'Block {instance} bounds must have positive width and height')
    if left < pitch or bottom < pitch or right > die[0]-pitch or top > die[1]-pitch:
        raise ValueError(f'Block {instance} overlaps or lies outside the ring')
    for other, (x1, y1, x2, y2) in boxes.items():
        if left < x2 and right > x1 and bottom < y2 and top > y1:
            raise ValueError(f'Overlapping blocks {instance} and {other}')
    boxes[instance] = bounds


def route_paths(net, access, grid, metals):
    """A path joins two declared pins. Every pin must be in one component."""
    fields(net, 'name pins layers paths', 'width_multiple via_cuts')
    for key in ('width_multiple', 'via_cuts'):
        value = net.get(key, 1)
        if type(value) is not int or value < 1:
            raise ValueError(f"{net['name']}: {key} must be a positive integer")
    identity = name(net['name'])
    pins = net['pins']
    if not isinstance(pins, list) or len(pins) < 2 or len(set(pins)) != len(pins):
        raise ValueError(f'{identity}: expected at least two distinct pins')
    for pin in pins:
        if pin not in access:
            raise ValueError(f'{identity}: unknown pin {pin}')
    layers = net['layers']
    if (not isinstance(layers, list) or len(layers) != 2 or len(set(layers)) != 2
            or not set(layers) <= metals):
        raise ValueError(f'{identity}: invalid horizontal and vertical metals {layers}')
    neighbors = defaultdict(set)
    paths = []
    for path in net['paths']:
        fields(path, 'from to points')
        a, b = path['from'], path['to']
        if a not in pins or b not in pins or a == b:
            raise ValueError(f'{identity}: invalid path pins {a}, {b}')
        points = [point(p, grid) for p in path['points']]
        if len(points) < 2:
            raise ValueError(f'{identity}: missing segment between {a} and {b}')
        ends = []
        for pin, location in ((a, points[0]), (b, points[-1])):
            matches = [layer for layer, x, y in access[pin] if (x, y) == location]
            if len(matches) != 1:
                raise ValueError(f'{identity}: segment does not reach {pin} at {location}')
            ends.append(matches[0])
        segments = []
        for p, q in zip(points, points[1:]):
            if (p[0] == q[0]) == (p[1] == q[1]):
                raise ValueError(f'{identity}: expected straight segment between {p} and {q}')
            segments.append(layers[int(p[0] == q[0])])
        paths.append((points, segments, ends))
        neighbors[a].add(b)
        neighbors[b].add(a)
    pending = [pins[0]]
    reached = set()
    while pending:
        pin = pending.pop()
        if pin not in reached:
            reached.add(pin)
            pending.extend(neighbors[pin] - reached)
    if reached != set(pins):
        raise ValueError(f'{identity}: disconnected pins {sorted(set(pins)-reached)}')
    return paths


def bind(nets, access, rail_pins, open_pins, plate_ports=None, *, top_name=None):
    """Bind ring rails, routed pins, external pads and deliberate open circuits."""
    if not isinstance(open_pins, dict):
        raise ValueError('open_pins must map pin names to reasons')
    for pin, reason in open_pins.items():
        if pin not in access:
            raise ValueError(f'Unknown open pin {pin}')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f'Missing reason for open pin {pin}')
    bound = {pin: pin.split('.')[1] for pin in sorted(rail_pins)}
    reserved = {s.lower() for s in SUPPLIES}
    plate_ports = plate_ports or {}
    external = defaultdict(list)
    for pin, port in plate_ports.items():
        if pin not in rail_pins:
            external[port.lower()].append(pin)
    declared = set()
    for net in nets:
        identity = name(net['name'])
        key = identity.lower()
        if key in declared:
            raise ValueError(f'Duplicate net {identity}')
        declared.add(key)
        for pin in net['pins']:
            if pin not in access:
                raise ValueError(f'{identity}: unknown pin {pin}')
            port = pin.split('.')[1].lower()
            if key in reserved and port in reserved and port != key:
                raise ValueError(f'{identity}: supply pin {pin} belongs on the other rail')
            if pin in plate_ports and pin not in rail_pins and identity != plate_ports[pin]:
                raise ValueError(f'{identity}: route to {pin} must use pad port {plate_ports[pin]}')
            if pin in bound and bound[pin] != identity:
                raise ValueError(f'Two nets {bound[pin]} and {identity} on pin {pin}')
            bound[pin] = identity
        for pin in external.get(key, ()):
            if pin not in net['pins']:
                raise ValueError(f'{identity}: net name is reserved for pad port {pin}')
        if key in reserved and not any(pin in rail_pins and bound[pin] == identity
                                       for pin in net['pins']):
            raise ValueError(f'{identity}: supply net must include a matching ring pin')
    for key, pins in external.items():
        if len(pins) > 1 and key not in declared:
            raise ValueError(f'Shared pad port {plate_ports[pins[0]]} requires a route joining {", ".join(pins)}')
    for pin in open_pins:
        if pin in bound:
            raise ValueError(f'Open pin {pin} is connected to {bound[pin]}')
    used = reserved | declared | external.keys()
    for pin in access:
        if pin not in bound:
            if pin not in open_pins and not (pin in plate_ports and pin.endswith('.PAD')):
                raise ValueError(f'Unconnected pin {pin}: route it or declare it in open_pins')
            if pin in plate_ports:
                bound[pin] = plate_ports[pin]
                continue
            instance, port = pin.split('.')
            local = instance + '_' + port
            if local.lower() in used:
                raise ValueError(f'Net name collision at {pin}: {local}')
            used.add(local.lower())
            bound[pin] = local
    if top_name is not None:
        key = top_name.lower()
        for port in bound.values():
            if port.lower() == key:
                raise ValueError(f'Port {port} conflicts with top cell name {top_name}')
    return bound
