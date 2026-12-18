# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Apply the kit's nominal R and isolated-wire C rules to OpenDB centerlines."""

from collections import defaultdict
from dataclasses import dataclass, field
from functools import cache

from generators.pex.coefficients import Environment, coefficients, inventory
from generators.pex.extract import load_inputs, technology
from generators.pex.rules import via_chain_resistance, wire_resistance
from generators.pex.spice_writer import merge_network

from .physical import Wire


@dataclass
class Pin:
    direction: str
    master: str
    boxes: list = field(default_factory=list)


@dataclass
class Via:
    lower: str
    upper: str
    x: int
    y: int
    boxes: list = field(default_factory=list)


@dataclass
class Route:
    kind: str
    wired: bool
    pins: dict = field(default_factory=dict)
    segments: list = field(default_factory=list)
    vias: list = field(default_factory=list)
    segment_bounds: list[tuple[int, int, int, int] | None] = field(default_factory=list)


def read_geometry(text):
    first, *rows = text.splitlines()
    key, units = first.split('\t')
    if key != 'DBU' or int(units) <= 0:
        raise ValueError('Invalid OpenDB distance unit')
    routes = {}
    pin = via = None
    for row in rows:
        tag, *fields = row.split('\t')
        if tag not in ('BOX', 'VBOX'):
            pin = via = None
        if tag == 'NET':
            name, kind, wired = fields
            if name in routes:
                raise ValueError(f'Duplicate OpenDB net {name}')
            route = routes[name] = Route(kind, wired == '1')
        elif tag == 'PIN':
            name, direction, master = fields
            if name in route.pins:
                raise ValueError(f'Duplicate OpenDB terminal {name}')
            pin = route.pins[name] = Pin({'INPUT': 'I', 'OUTPUT': 'O',
                                          'INOUT': 'B'}[direction], master)
        elif tag == 'BOX':
            if pin is None:
                raise ValueError('Orphan OpenDB BOX row')
            layer, *box = fields
            pin.boxes.append((layer, *map(int, box)))
        elif tag == 'SEG':
            layer, *segment = fields
            width, x0, y0, x1, y1, *bounds = map(int, segment)
            route.segments.append((layer, width, x0, y0, x1, y1))
            route.segment_bounds.append(tuple(bounds) if bounds else None)
        elif tag == 'VIA':
            lower, upper, x, y = fields
            via = Via(lower, upper, int(x), int(y))
            route.vias.append(via)
        elif tag == 'VBOX':
            if via is None:
                raise ValueError('Orphan OpenDB VBOX row')
            layer, kind, *box = fields
            via.boxes.append((layer, kind, *map(int, box)))
        else:
            raise ValueError(f'Unexpected OpenDB geometry row {row}')
    return int(units), routes


def segment_box(a, b, width, metal_box=None):
    if metal_box is not None:
        return metal_box
    # Older geometry records carry only the width and centerline endpoints.
    _, x, y = a
    _, right, top = b
    half = width / 2
    return (x - half, y, right + half, top) if x == right else (x, y - half, right, top + half)


def on_segment(point, a, b, width, metal_box=None):
    layer, x, y = point
    left, bottom, right, top = segment_box(a, b, width, metal_box)
    return layer == a[0] and left <= x <= right and bottom <= y <= top


def overlap(a, b):
    return max(a[0], b[0]) < min(a[2], b[2]) and max(a[1], b[1]) < min(a[3], b[3])


def pin_accesses(pin, points, enclosures, segments):
    matches = set()
    for layer, left, bottom, right, top in pin.boxes:
        box = (left, bottom, right, top)
        landings = {(metal, x, y) for metal, x, y in points if metal == layer and
                    (left <= x <= right and bottom <= y <= top or
                     any(overlap(box, landing) for landing in enclosures.get((metal, x, y), ())))}
        matches.update(landings)
        # A route may overlap the pin shape without a vertex inside it.
        for a, b, width, *bounds in segments:
            if a[0] != layer or any(on_segment(p, a, b, width, *bounds) for p in landings):
                continue
            x0, x1 = max(a[1], left), min(b[1], right)
            y0, y1 = max(a[2], bottom), min(b[2], top)
            if (x0 <= x1 and y0 <= y1) or overlap(box, segment_box(a, b, width, *bounds)):
                # Use the middle of the centerline overlap or the nearest pin edge.
                x = min(max((x0 + x1)//2, left), right)
                y = min(max((y0 + y1)//2, bottom), top)
                matches.add((layer, x, y))
    return sorted(matches)


class Model:
    def __init__(self, units, *, over_substrate=False):
        self.nm = 1000 / units
        self.rules, stack = load_inputs()
        self.tech = technology(self.rules)['layers']
        layers = [row['name'] for row in stack['rows'] if row['type'] == 'conductor']
        self.below = dict(zip(layers, ['substrate', *layers[:-1]], strict=True))
        self.over_substrate = over_substrate
        self.mapping, self.environments = inventory()

    @cache
    def cap_per_nm(self, layer, width):
        """Return isolated-wire fF/nm over the selected ground plane."""
        lower = 'substrate' if self.over_substrate else self.below[layer]
        key = self.mapping[f'{layer}/{lower}/open']['key']
        env = Environment(**self.environments[key]['environment'])
        result = coefficients(env, (width,))
        return result['total'][0] * 1e6

    def via_resistance(self, via):
        cut_layers = {layer for layer, kind, *_ in via.boxes if kind == 'CUT'}
        layer, = cut_layers
        info = self.tech[layer]
        if (via.lower, via.upper) != (info['bottom'], info['top']):
            raise ValueError(f'Routed via connects unexpected layers on {layer}')
        area = sum((right-left)*(top-bottom)*self.nm**2
                   for metal, _, left, bottom, right, top in via.boxes if metal == layer)
        return via_chain_resistance(self.rules, layer, 1) * info['cut_size_nm']**2 / area

    def extract(self, name, route):
        if not route.wired or not route.pins:
            raise ValueError(f'No wired route and pins on {name}')
        wire, points, segments = Wire(), set(), []
        enclosures = defaultdict(list)
        for index, (layer, width, x1, y1, x2, y2) in enumerate(route.segments):
            a, b = sorted(((layer, x1, y1), (layer, x2, y2)))
            points.update((a, b))
            bounds = route.segment_bounds[index] if index < len(route.segment_bounds) else None
            segments.append((a, b, width, bounds))
        for via in route.vias:
            points.update(((via.lower, via.x, via.y), (via.upper, via.x, via.y)))
            for layer, kind, left, bottom, right, top in via.boxes:
                if kind == 'ROUTING':
                    enclosures[layer, via.x, via.y].append(
                        (left+via.x, bottom+via.y, right+via.x, top+via.y))
        # Route ends and via centres split any segment that continues through them.
        pin_locations, edges = {}, []
        for terminal, pin in sorted(route.pins.items()):
            accesses = pin_accesses(pin, points, enclosures, segments)
            if not accesses:
                raise ValueError(f'No routed pin access on {name} at {terminal}')
            points.update(accesses)
            pin_locations[terminal] = accesses[0]
            # Separate routes can join through the same cell pin's metal.
            edges.extend((accesses[0], other, 0.) for other in accesses[1:])
            wire.terminals[terminal] = pin.direction
            if pin.master:
                wire.masters[terminal] = pin.master
        interval_widths = {}
        for a, b, width, metal_box in segments:
            on_wire = set()
            for point in points:
                if on_segment(point, a, b, width, metal_box):
                    layer, x, y = point
                    center = (layer, min(max(x, a[1]), b[1]), min(max(y, a[2]), b[2]))
                    on_wire.add(center)
                    # Attach within the metal without adding length to the centerline RC.
                    if point != center:
                        edges.append((point, center, 0.))
            ordered = sorted(on_wire)
            for ends in zip(ordered, ordered[1:]):
                interval_widths[ends] = max(width, interval_widths.get(ends, 0))
        points.update(point for ends in interval_widths for point in ends)
        lengths = defaultdict(float)
        caps = defaultdict(float)
        for (a, b), width in sorted(interval_widths.items()):
            layer = a[0]
            length = ((b[1]-a[1]) + (b[2]-a[2])) * self.nm
            width *= self.nm
            lengths[layer] += length
            resistance = wire_resistance(self.rules, layer, length, width)
            half_cap = self.cap_per_nm(layer, width) * length / 2
            edges.append((a, b, resistance))
            caps[a] += half_cap
            caps[b] += half_cap
        for via in route.vias:
            a, b = ((layer, via.x, via.y) for layer in (via.lower, via.upper))
            edges.append((a, b, self.via_resistance(via)))
        edges, roots = merge_network(points, edges, {point: point for point in points})
        aliases = defaultdict(list)
        for terminal, point in pin_locations.items():
            aliases[roots[point]].append(terminal)
        names = {point: (aliases[point][0] if point in aliases else f'{name}/{i}')
                 for i, point in enumerate(sorted(set(roots.values())), 1)}
        wire.resistors.extend((names[a], names[b], value) for a, b, value in edges)
        for point, terminals in aliases.items():
            for terminal in terminals[1:]:
                # SPEF needs distinct terminal nodes even at one physical location.
                wire.resistors.append((names[point], terminal, 0.001))
        for point, ff in caps.items():
            node = names[roots[point]]
            wire.capacitors[node] = wire.capacitors.get(node, 0.) + ff
        return wire, dict(length_um={layer: length/1000 for layer, length in lengths.items()},
                          vias=len(route.vias), **wire_totals(wire))


def wire_totals(wire):
    if wire is None:
        return dict(cap_ff=0., res_ohm=0.)
    return dict(cap_ff=sum(wire.capacitors.values()),
                res_ohm=sum(value for a, b, value in wire.resistors if a != b))
