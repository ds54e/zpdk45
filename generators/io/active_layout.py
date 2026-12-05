# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fixed local-voltage devices and metal connections for pads and shifters."""
from collections import defaultdict
from dataclasses import replace

from generators.pcells import res_poly, tap, via_stack
from generators.pcells.mos import MOSGeometry, mos
from generators.pcells.tapvia import ROOT
from generators.pcells.thkox import thkox

from .catalog import BANKS, CELLS, Bank
from .cells import Cell, Pin, Port, build, pin_labels, shift
from .frame import CORE_METAL, DIODE_METAL, RAIL_METAL, SUPPLIES, Frame
from .logic import center


def _thin_with_tap(device, frame):
    inputs = frame.inputs
    geom = mos(device.model, **device.parameters, root=inputs.root)
    kind = 'ptap' if device.model.startswith('n') else 'ntap'
    size = inputs.resolve({'tap_minimum': True})
    local = tap(kind=kind, W=size, L=size, root=inputs.root)
    well, = geom.terminals['B']
    tap_well, = (r for r in local if r.layer == well.layer)
    margin = int(inputs.rule('WELL.2'))
    dx = well.x1 - tap_well.x2 - margin
    moved = tuple(shift(r, dx, 0) for r in local)
    body, = (r for r in moved if r.layer == inputs.layers[CORE_METAL]['gds_layer'])
    envelope = replace(well, x1=tap_well.x1+dx, y1=min(well.y1, tap_well.y1),
                       y2=max(well.y2, tap_well.y2))
    rectangles = tuple(r for r in geom.rectangles if r != well)
    return MOSGeometry((*rectangles, envelope, *(r for r in moved if r.layer != well.layer)),
                       dict(geom.terminals, B=(body,)))


def _device_geometry(device, frame):
    if device.model == 'res_poly':
        return res_poly(**device.parameters, root=frame.inputs.root), 'AB'
    if device.model.endswith('_thkox'):
        if device.nets[2] != device.nets[3]:
            raise ValueError(f'{device.name}: fixed cell requires source tied to local body')
        return thkox(device.model, **device.parameters, root=frame.inputs.root), 'DGS'
    return _thin_with_tap(device, frame), 'DGSB'


class Routing:
    """Route metal2 access lanes to metal3 tracks or dedicated supply buses."""

    def __init__(self, frame, shapes, *, supply_nets=()):
        self.frame = frame
        self.shapes = shapes
        self.drops = defaultdict(list)
        self.inputs = frame.inputs
        self.u = frame.dbu
        self.grid = int(self.inputs.grid)
        self.supply_nets = supply_nets
        self.metals = {self.inputs.layers[layer]['gds_layer']: layer
                       for layer in (CORE_METAL, DIODE_METAL, RAIL_METAL, 'metal4')}
        lower, upper = (via_stack(bottom=CORE_METAL, top=top, rows=1, columns=1,
                                  root=self.inputs.root) for top in (2, 3))
        # The via-stack interface starts at metal1. Use its upper transition
        # alone where the route has no metal1 connection.
        upper_layers = {self.inputs.layers[layer]['gds_layer']
                        for layer in (DIODE_METAL, RAIL_METAL, 'via2')}
        self.vias = {CORE_METAL: lower, DIODE_METAL: [r for r in upper if r.layer in upper_layers]}
        if supply_nets:
            lower, upper = (via_stack(bottom=CORE_METAL, top=top, rows=2, columns=2,
                                      root=self.inputs.root) for top in (2, 3))
            self.supply_vias = {CORE_METAL: lower,
                                DIODE_METAL: [r for r in upper if r.layer in upper_layers]}

    def add(self, layer, bounds):
        rect = self.inputs.rectangle(layer, bounds)
        self.shapes.append(rect)
        return rect

    def center(self, rect):
        return (center(rect.x1, rect.x2, self.grid), center(rect.y1, rect.y2, self.grid))

    def place_stack(self, rectangles, anchor_layer, x, y):
        anchor = next(r for r in rectangles if self.metals.get(r.layer) == anchor_layer)
        cx, cy = self.center(anchor)
        moved = tuple(shift(r, x-cx, y-cy) for r in rectangles)
        self.shapes.extend(moved)
        return {self.metals[r.layer]: r for r in moved if r.layer in self.metals}

    def via(self, low, x, y, *, array=False):
        templates = self.supply_vias if array else self.vias
        return self.place_stack(templates[low], DIODE_METAL, x, y)

    def pad(self, net, rect, *, array=False):
        drop = self.via(CORE_METAL, *self.center(rect), array=array)[DIODE_METAL]
        self.drops[net].append(drop)

    def device(self, device, x, y, *, geometry=None, reverse_resistor=False):
        geometry, keys = geometry or _device_geometry(device, self.frame)
        offsets = {'D': self.u(180), 'S': -self.u(120)} if 'S' in keys else {}
        if device.model.endswith('_thkox'):
            # The tied source strap makes the body pad an access to S.
            keys = 'DGB'
            del offsets['S']
        if reverse_resistor:
            keys = 'BA'
        dx = x - min(r.x1 for r in geometry.rectangles)
        self.shapes.extend(shift(r, dx, y) for r in geometry.rectangles)
        for key, net in zip(keys, device.nets[:len(keys)], strict=True):
            terminal, = geometry.terminals[key]
            placed = shift(terminal, dx, y)
            offset = offsets.get(key, 0)
            access = shift(placed, offset, 0)
            supply_access = key == 'B' and net in self.supply_nets
            if supply_access:
                # Center the source via array over the tied source and body.
                source, = geometry.terminals['S']
                access = replace(access, x2=source.x2+dx)
            if offset:
                self.add(CORE_METAL, (min(placed.x1, access.x1), placed.y1,
                                      max(placed.x2, access.x2), placed.y2))
            self.pad(net, access, array=supply_access)
        return max(r.x2 for r in geometry.rectangles)+dx+max(offsets.values(), default=0)

    def core_pin(self, net, x):
        vias = self.via(CORE_METAL, x, self.u(700))
        landing = vias[CORE_METAL]
        rect = self.add(CORE_METAL, (landing.x1, 0, landing.x2, self.frame.pin_depth))
        self.drops[net].append(vias[DIODE_METAL])
        return rect

    def route(self, nets, ports, *, first):
        info = self.inputs.layers[RAIL_METAL]
        width = self.frame.rule_dbu('width', DIODE_METAL)
        half = width//(2*self.grid)*self.grid
        labels = []
        for index, net in enumerate(nets):
            if net in self.supply_nets:
                continue
            y = first + self.u(650)*index
            landings = []
            for bottom in self.drops[net]:
                x, _ = self.center(bottom)
                vias = self.via(DIODE_METAL, x, y)
                upper = vias[DIODE_METAL]
                self.add(DIODE_METAL, (x-half, min(bottom.y1, upper.y1), x-half+width,
                                       max(bottom.y2, upper.y2)))
                landings.append(vias[RAIL_METAL])
            x1, x2 = min(r.x1 for r in landings), max(r.x2 for r in landings)
            track = self.add(RAIL_METAL, (x1, landings[0].y1, x2, landings[0].y2))
            if net not in ports:
                labels.append((info['gds_layer'], info['purposes']['label'], net, *self.center(track)))
        return tuple(labels)

    def supply_bus(self, net, rail, y):
        """Join short supply drops to a wide bus and the existing pin and edge rail."""
        x = self.frame.core_x[rail]
        pin_y = self.frame.pin_depth // 2
        # The VDD core pin runs beneath the VSS edge rail. Rise to metal4
        # beyond that rail and use a separate landing at the VDD edge.
        base_y = pin_y if rail == 'VSS' else self.frame.rail_width + self.u(600)
        stack = via_stack(bottom=CORE_METAL, top=4, rows=4, columns=4, root=self.inputs.root)
        upper_layers = {self.inputs.layers[layer]['gds_layer']
                        for layer in (RAIL_METAL, 'via3', 'metal4')}
        upper = [r for r in stack if r.layer in upper_layers]
        base = self.place_stack(stack, CORE_METAL, x, base_y)
        if base_y != pin_y:
            metal1 = base[CORE_METAL]
            self.add(CORE_METAL, (metal1.x1, self.u(300), metal1.x2, metal1.y2))
        junction = self.place_stack(upper, RAIL_METAL, x, y)[RAIL_METAL]
        end_y = y
        if rail == 'VDD':
            end_y = self.frame.rail_center(rail)
            self.place_stack(upper, RAIL_METAL, x, end_y)
        metal4 = base['metal4']
        trunk_half_width = self.u(2000)
        self.add('metal4', (x-trunk_half_width, metal4.y1, x+trunk_half_width, end_y+self.u(500)))

        landings = [junction]
        # Keep the lanes clear of the adjacent gate pads on metal2.
        drop_half_width = self.u(115)
        for drop in self.drops[net]:
            drop_x, _ = self.center(drop)
            vias = self.via(DIODE_METAL, drop_x, y, array=True)
            metal2 = vias[DIODE_METAL]
            self.add(DIODE_METAL, (drop_x-drop_half_width, min(drop.y1, metal2.y1),
                                   drop_x+drop_half_width, max(drop.y2, metal2.y2)))
            landings.append(vias[RAIL_METAL])
        bus_half_width = self.u(1500)
        self.add(RAIL_METAL, (min(r.x1 for r in landings), y-bus_half_width,
                              max(r.x2 for r in landings), y+bus_half_width))
        self.clamp_supply(rail, stack)

    def clamp_supply(self, rail, stack):
        """Widen the clamp's metal1 tie and tap it under the metal4 trunk."""
        x = self.frame.core_x[rail]
        y = self.frame.stack_y
        width = self.frame.rule_dbu('width', CORE_METAL)
        layer = self.inputs.layers[CORE_METAL]['gds_layer']
        tie, = (r for r in self.shapes if r.layer == layer and r.x1 < x < r.x2
                and (r.y1, r.y2) == (y, y+width))
        # Keep a single tie between the contacted ring and the supply so
        # the opposite-rail test can disconnect and rebind the clamp.
        self.shapes[self.shapes.index(tie)] = replace(tie, y2=y+self.u(2000))
        offset = self.u(500) if rail == 'VSS' else -self.u(500)
        self.place_stack(stack, CORE_METAL, x+offset, y+self.u(900))


def pad_layout(circuit, *, root=ROOT):
    spec = CELLS[circuit.name]

    def place(frame, shapes, core_pin, landings):
        supply_nets = BANKS[Bank.IO].rails
        route = Routing(frame, shapes, supply_nets=supply_nets)
        u = frame.dbu
        route.drops['PAD'].append(landings[DIODE_METAL])
        for net, x in {'A': 55_000, 'OE': 56_000, 'Y': 57_000}.items():
            if net in spec.pin_order:
                core_pin(net, route.core_pin(net, u(x)))
        x, resistor = u(6000), 0
        for device in circuit.devices:
            if device.model == 'res_poly':
                route.device(device, u(1200+resistor*450), u(29_000+resistor*750))
                resistor += 1
                continue
            # Clear the plate's metal2 drop and the outer rail's metal1 feed.
            unit = _device_geometry(device, frame)
            rectangles = unit[0].rectangles
            width = max(r.x2 for r in rectangles) - min(r.x1 for r in rectangles) + u(180)
            for column in (30_000, 36_000):
                if x < u(column+600) and x+width > u(column-600):
                    x = u(column+600)
            x = route.device(device, x, u(24_000), geometry=unit) + u(450)
        if x > u(50_800):
            raise ValueError(f'{circuit.name}: MOS row exceeds the frame allocation')
        # Leave clearance between the two wide metal3 buses.
        for net, rail, y in zip(supply_nets, SUPPLIES, (23_500, 28_250), strict=True):
            route.supply_bus(net, rail, u(y))
        return route.route(circuit.domains, spec.pin_order, first=u(36_500))

    return build(circuit.name, root=root, place_active=place)


def shifter_layout(circuit, *, root=ROOT):
    frame = Frame(root)
    route = Routing(frame, [])
    u = frame.dbu
    spec = CELLS[circuit.name]
    order = spec.pin_order
    x = u(4000)
    for device in sorted(circuit.devices, key=lambda d: d.model == 'res_poly'):
        x = route.device(device, x, u(2000),
                         reverse_resistor=device.model == 'res_poly') + u(500)
    terminals = []
    pin_type = frame.inputs.layers[CORE_METAL]['purposes']['pin']
    via, = (r for r in route.vias[DIODE_METAL] if route.metals.get(r.layer) == RAIL_METAL)
    first = route.center(via)[0] - via.x1
    for index, net in enumerate(order):
        pin_x = first + u(600*index)
        rect = route.core_pin(net, pin_x)
        terminals.append(Pin(net, (Port(CORE_METAL, replace(rect, datatype=pin_type)),)))
    labels = route.route(('A', *(net for net in circuit.domains if net != 'A')), order,
                         first=u(3800))
    width = max(r.x2 for r in route.shapes)
    height = max(r.y2 for r in route.shapes)
    return Cell(circuit.name, width, height, tuple(route.shapes),
                (*pin_labels(terminals, frame.inputs), *labels), tuple(terminals))
