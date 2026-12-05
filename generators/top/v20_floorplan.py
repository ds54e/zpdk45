# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Plan the four-subsystem die using abstract footprints and top-level routes.

Coordinates and all routed geometry are in integer layout database units.
Pad and shifter masters supply pin and bank contracts. The GDS contains
placement outlines and abstract access metal for the routed nets.
"""
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from hashlib import sha256
from itertools import chain, combinations, pairwise
import json
from pathlib import Path

from generators.io.active import SPECS as ACTIVE_CELLS
from generators.io.catalog import BANKS, Bank, Kind
from generators.io.frame import Frame
from generators.io.segmented import catalog
from generators.sram.contract import load_contract
from generators.top.description import name
from generators.top.routing import Routing

CORE = BANKS[Bank.CORE].rails[1]
IO = BANKS[Bank.IO].rails[1]
ANALOG = 'VDD_ANALOG'
LDO_INPUT = 'VDD_LDO_IN'
CORE_RETURN, IO_RETURN = (BANKS[bank].rails[0] for bank in (Bank.CORE, Bank.IO))
BASE_RAILS = {
    CORE: BANKS[Bank.CORE].nominal_supply_v, CORE_RETURN: 0.0,
    IO: BANKS[Bank.IO].nominal_supply_v, IO_RETURN: 0.0,
    ANALOG: 0.75,
}
METALS = tuple(f'metal{i}' for i in range(4, 11))
LDO_MIN_DECOUPLING_PF = 200.0
LDO_ESR_OHM = (0.25, 5.0)
TOP = 'V20_FLOORPLAN'
SIDES = ('north', 'east', 'south', 'west')
Box = tuple[int, int, int, int]
Point = tuple[int, int]


@dataclass(frozen=True)
class Access:
    pin: str
    offset_dbu: Point
    metal: str = 'metal4'


@dataclass(frozen=True)
class Placement:
    instance: str
    cell: str
    bbox_dbu: Box
    halo_dbu: int
    access: tuple[Access, ...]


@dataclass(frozen=True)
class Pad:
    instance: str
    cell: str
    port: str | None = None


@dataclass(frozen=True)
class PadRing:
    # Each clockwise side starts with its corner and ends before the next corner.
    sides: tuple[tuple[Pad, ...], ...]
    shifters: tuple[Placement, ...]


@dataclass(frozen=True)
class PowerDomains:
    rails: tuple[tuple[str, float], ...]
    bindings: tuple[tuple[str, str], ...]
    ties: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Wire:
    name: str
    source: str
    sinks: tuple[str, ...]

    @property
    def pins(self):
        return (self.source, *self.sinks)


@dataclass(frozen=True)
class Bus:
    name: str
    wires: tuple[Wire, ...]
    horizontal: str
    vertical: str


@dataclass(frozen=True)
class AnalogDecoupling:
    cout_pf: float
    esr_ohm: float


@dataclass(frozen=True)
class SingleDieFloorplan:
    die_dbu: Point
    pad_ring: PadRing
    macros: tuple[Placement, ...]
    power_domains: PowerDomains
    inter_macro_buses: tuple[Bus, ...]
    analog_decoupling_spec: AnalogDecoupling


@dataclass(frozen=True)
class Slot:
    pad: Pad
    side: str
    bbox_dbu: Box
    incoming: str
    outgoing: str
    plate: str | None
    feed: str | None
    signals: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Terminal:
    domain: str
    direction: str
    rail: str | None = None


def macro_terminals():
    """Interface of the abstract blocks, including the SRAM's scalar port names."""
    analog = {
        'ldo': {'VIN': Terminal(CORE, 'input', CORE),
                'VSS': Terminal(ANALOG, 'input', CORE_RETURN),
                'VOUT': Terminal(ANALOG, 'output', ANALOG),
                'FB': Terminal(ANALOG, 'input', ANALOG),
                **{p: Terminal('analog_pad', 'input') for p in ('VREF', 'IBIAS')}},
        'comparator': {'VDD': Terminal(ANALOG, 'input', ANALOG),
                       'VSS': Terminal(ANALOG, 'input', CORE_RETURN),
                       'CMP': Terminal(ANALOG, 'output'),
                       **{p: Terminal('analog_pad', 'input') for p in ('VIN', 'VRAMP', 'IBIAS')}},
    }
    contract = load_contract()
    sram = {pin: Terminal(CORE, port['direction'])
            for port in contract.data['ports_in_order']
            for pin in contract.port_bits[port['name']]}
    sram.update(VDD=Terminal(CORE, 'input', CORE), VSS=Terminal(CORE, 'input', CORE_RETURN))
    controller = {p: Terminal(CORE, 'input') for p in ('clk', 'rst_n', 'start', 'cmp')}
    controller['done'] = Terminal(CORE, 'output')
    controller.update(VDD=sram['VDD'], VSS=sram['VSS'])
    controller.update({f'SRAM_{p}': Terminal(CORE, 'input' if t.direction == 'output' else 'output')
                       for p, t in sram.items() if t.rail is None})
    return {**analog, 'sram': sram, 'controller': controller}


def _inside(inner, outer):
    return (outer[0] < inner[0] <= inner[2] < outer[2]
            and outer[1] < inner[1] <= inner[3] < outer[3])


def _overlap(a, b):
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def _expand(box, amount):
    x1, y1, x2, y2 = box
    return x1-amount, y1-amount, x2+amount, y2+amount


def _edge_distance_squared(a, b):
    dx = max(0, a[0]-b[2], b[0]-a[2])
    dy = max(0, a[1]-b[3], b[1]-a[3])
    return dx**2 + dy**2


def _grid(values, size, grid, label):
    if len(values) != size or any(type(value) is not int or value % grid for value in values):
        raise ValueError(f'{label}: expected {size} integer coordinates on the manufacturing grid')


def _unique(values, label):
    result = {}
    for key, value in values:
        if key in result:
            raise ValueError(f'{label}: duplicate {key}')
        result[key] = value
    return result


def _ring(plan, frame):
    passive = catalog()
    width, height = plan.die_dbu
    pitch = frame.pitch
    if (len(plan.pad_ring.sides) != 4 or any(d < 3*pitch or d % pitch for d in plan.die_dbu)):
        raise ValueError('Pad ring needs four sides and a die dimensioned in whole IO pitches')
    slots = []
    ports = set()
    for side, items, length in zip(SIDES, plan.pad_ring.sides,
                                   (width, height, width, height), strict=True):
        if not items:
            raise ValueError(f'{side}: pad ring side is empty')
        offset = 0
        for index, pad in enumerate(items):
            name(pad.instance)
            if pad.cell in passive:
                spec = passive[pad.cell]
                pitches, _, plate = spec.dimensions
                incoming, outgoing = spec.left.supply, spec.right.supply
                corner = pad.cell.startswith('IO_CORNER_')
                feed = plate if plate in (*spec.left.rails, *spec.right.rails) else None
                if pad.cell == 'IO_AUX_CORE':
                    signals = (('AUX', 'inout'),)
                elif pad.cell == 'IO_ANA_IO':
                    signals = (('ANA', 'output'),)
                else:
                    signals = ()
            else:
                spec = ACTIVE_CELLS.get(pad.cell)
                if spec is None or spec.kind != Kind.PAD or spec.banks != (Bank.IO,):
                    raise ValueError(f'{pad.instance}: unsupported pad ring cell {pad.cell}')
                pitches, plate, feed = spec.pitches, spec.plate, spec.feeds
                incoming = outgoing = IO
                corner = False
                signals = tuple((pin.name, pin.direction.value.lower()) for pin in spec.terminals
                                if pin.use == 'SIGNAL' and pin.name != plate)
            if corner != (index == 0):
                raise ValueError(f'{side}: only the first pad ring slot must be a corner')
            if plate is None:
                if pad.port is not None:
                    raise ValueError(f'{pad.instance}: {pad.cell} has no external plate')
            elif (pad.port is None or name(pad.port).upper() in ports
                  or (feed is not None and pad.port != feed)
                  or (feed is None and pad.port.upper() in BASE_RAILS)):
                raise ValueError(f'{pad.instance}: missing, duplicate or invalid pad port')
            else:
                ports.add(pad.port.upper())
            end = offset + pitches*pitch
            box = {
                'north': (offset, height-pitch, end, height),
                'east': (width-pitch, height-end, width, height-offset),
                'south': (width-end, 0, width-offset, pitch),
                'west': (0, offset, pitch, end),
            }[side]
            slots.append(Slot(pad, side, box, incoming, outgoing, plate, feed, signals))
            offset = end
        if offset != length-pitch:
            raise ValueError(f'{side}: pad ring slots must fill the side up to its next corner')
    if Counter(s.pad.cell for s in slots if s.incoming != s.outgoing) != {
            'IO_BREAK_CORE_IO': 1, 'IO_BREAK_IO_CORE': 1}:
        raise ValueError('Pad ring requires one breaker in each bank direction')
    for a, b in pairwise([*slots, slots[0]]):
        if a.outgoing != b.incoming:
            raise ValueError(f'Pad ring bank mismatch between {a.pad.instance} and {b.pad.instance}')
    if {s.feed for s in slots if s.feed} != {CORE, CORE_RETURN, IO, IO_RETURN}:
        raise ValueError('Pad ring requires a feed for each CORE and IO rail')
    return slots


def _geometry(plan, frame, slots):
    grid = int(frame.inputs.grid)
    pitch = frame.pitch
    cavity = (pitch, pitch, plan.die_dbu[0]-pitch, plan.die_dbu[1]-pitch)
    macros = _unique(((item.instance, item) for item in plan.macros), 'macro')
    contracts = macro_terminals()
    if macros.keys() != contracts.keys() or any(p.cell != p.instance for p in macros.values()):
        raise ValueError('Expected the ldo, comparator, sram and controller macros')
    for item in plan.pad_ring.shifters:
        spec = ACTIVE_CELLS.get(item.cell)
        if spec is None or spec.kind != Kind.SHIFTER:
            raise ValueError(f'{item.instance}: expected an IO_UP or IO_DOWN shifter')
        contracts[item.instance] = {
            pin.name: Terminal(BANKS[pin.bank].rails[1], pin.direction.value.lower(), pin.rail)
            for pin in spec.terminals
        }
    pads = {slot.pad.instance: slot.bbox_dbu for slot in slots}
    _unique(((item, None) for item in (*[s.pad.instance for s in slots], *macros,
                                      *(s.instance for s in plan.pad_ring.shifters))), 'placement')
    keepouts = {}
    access = {}
    for item in (*plan.macros, *plan.pad_ring.shifters):
        owner, box, halo = item.instance, item.bbox_dbu, item.halo_dbu
        name(owner)
        _grid(box, 4, grid, owner)
        _grid((halo,), 1, grid, f'{owner} halo')
        if box[0] >= box[2] or box[1] >= box[3] or halo < 0:
            raise ValueError(f'{owner}: invalid box or halo')
        keepout = _expand(box, halo)
        if not _inside(keepout, cavity):
            raise ValueError(f'{owner}: halo must fit strictly inside the pad ring cavity')
        keepouts[owner] = keepout
        pins = _unique(((pin.pin, pin) for pin in item.access), f'{owner} access')
        required = {p for p, t in contracts[owner].items() if t.rail is None or t.rail == ANALOG}
        if pins.keys() != required:
            raise ValueError(f'{owner}: access pins must match {sorted(required)}')
        for pin, entry in pins.items():
            _grid(entry.offset_dbu, 2, grid, f'{owner}.{pin}')
            x, y = box[0]+entry.offset_dbu[0], box[1]+entry.offset_dbu[1]
            if entry.metal not in METALS or not _inside((x, y, x, y), box):
                raise ValueError(f'{owner}.{pin}: invalid layer or pin position')
            access[f'{owner}.{pin}'] = entry.metal, (x, y)
    for (a, x), (b, y) in combinations(keepouts.items(), 2):
        if _overlap(x, y):
            raise ValueError(f'{a} and {b}: placement halo overlap')

    for slot in slots:
        contracts[slot.pad.instance] = {}
        x1, y1, x2, y2 = slot.bbox_dbu
        depth = frame.dbu(3_000)  # Project value for an abstract landing inside a pad slot.
        for index, (pin, direction) in enumerate(slot.signals):
            side = slot.side
            shift = index * depth
            x, y = {
                'north': ((x1+x2)//2+shift, y1+depth),
                'east': (x1+depth, (y1+y2)//2+shift),
                'south': ((x1+x2)//2+shift, y2-depth),
                'west': (x2-depth, (y1+y2)//2+shift),
            }[side]
            domain = {'ANA': 'analog_pad', 'AUX': 'auxiliary'}.get(pin, slot.incoming)
            contracts[slot.pad.instance][pin] = Terminal(domain, direction)
            access[f'{slot.pad.instance}.{pin}'] = 'metal4', (x, y)
    _unique(((geometry, pin) for pin, geometry in access.items()), 'pin landing')
    return cavity, {**keepouts, **pads}, contracts, access


def _audit_power(plan, slots, terminals, wires):
    decap = plan.analog_decoupling_spec
    if type(decap.cout_pf) not in (int, float) or not LDO_MIN_DECOUPLING_PF <= decap.cout_pf < float('inf'):
        raise ValueError('LDO VOUT decoupling requires finite Cout >= 200 pF')
    if type(decap.esr_ohm) not in (int, float) or not LDO_ESR_OHM[0] <= decap.esr_ohm <= LDO_ESR_OHM[1]:
        raise ValueError('LDO VOUT decoupling ESR must be within [0.25, 5.0] ohm')

    rails = _unique(plan.power_domains.rails, 'rail')
    expected = dict(BASE_RAILS)
    aux = {f'{s.pad.instance}.AUX': s.pad.port for s in slots if s.pad.cell == 'IO_AUX_CORE'}
    vin_pads = {pin for pin, port in aux.items() if port == LDO_INPUT}
    if vin_pads:
        expected[LDO_INPUT] = BASE_RAILS[CORE]
    if rails != expected or any(type(v) not in (int, float) for v in rails.values()):
        raise ValueError('Incorrect power domain rail names or nominal voltages')
    bindings = _unique(plan.power_domains.bindings, 'power binding')
    required = {p: t.rail for p, t in terminals.items() if t.rail is not None}
    if vin_pads:
        required['ldo.VIN'] = LDO_INPUT
        required.update(dict.fromkeys(vin_pads, LDO_INPUT))
    if bindings != required:
        raise ValueError('Power bindings must connect each supply pin to its designated rail')

    graph = {rail: set() for rail in rails}

    def connect(a, b):
        graph.setdefault(a, set()).add(b)
        graph.setdefault(b, set()).add(a)

    def edge(slot, end, role):
        return f'{slot.pad.instance}:{end}:{role}'

    # Each bank has two continuous tracks. A breaker deliberately has no
    # edge across its own slot. Only supply pad plates anchor the tracks.
    rail_tracks = {CORE: (CORE_RETURN, CORE), IO: (IO_RETURN, IO)}
    expectations = {}
    for here, following in pairwise([*slots, slots[0]]):
        for role, (left, right) in enumerate(zip(rail_tracks[here.incoming],
                                                rail_tracks[here.outgoing], strict=True)):
            a, b = edge(here, 'in', role), edge(here, 'out', role)
            expectations[a], expectations[b] = left, right
            if here.incoming == here.outgoing:
                connect(a, b)
            if here.feed == left:
                connect(left, a)
            connect(b, edge(following, 'in', role))
    decap_pins = {pin for pin, port in aux.items() if port == 'LDO_DECAP'}
    if len(decap_pins) != 1:
        raise ValueError('LDO requires an external LDO_DECAP port on IO_AUX_CORE')
    regulated = wires.get(ANALOG)
    if (regulated is None or regulated.source != 'ldo.VOUT'
            or set(regulated.sinks) != {'ldo.FB', 'comparator.VDD', *decap_pins}):
        raise ValueError('VDD_ANALOG must connect LDO VOUT, FB, comparator VDD and the decoupling pad')
    for pin, rail in bindings.items():
        connect(pin, rail)
    for pin in decap_pins:
        connect(pin, ANALOG)
    for a, b in plan.power_domains.ties:
        if a not in graph or b not in graph:
            raise ValueError(f'Unknown power tie endpoint: {a}, {b}')
        connect(a, b)
    for rail in rails:
        reached, pending = set(), [rail]
        while pending:
            node = pending.pop()
            if node not in reached:
                reached.add(node)
                pending.extend(graph[node] - reached)
        if reached & rails.keys() != {rail}:
            raise ValueError(f'Power domain short: {sorted(reached & rails.keys())}')
        if reached & expectations.keys() != {pin for pin, voltage in expectations.items() if voltage == rail}:
            raise ValueError(f'{rail}: disconnected or exchanged pad ring tracks')
    return {node: sorted(neighbors) for node, neighbors in sorted(graph.items())}


def _audit_buses(plan, slots, contracts, access):
    terminals = {f'{owner}.{pin}': t for owner, pins in contracts.items() for pin, t in pins.items()}
    _unique(((name(bus.name).upper(), bus) for bus in plan.inter_macro_buses), 'bus')
    wires = {}
    used = {}
    for bus in plan.inter_macro_buses:
        if (not bus.wires or bus.horizontal == bus.vertical
                or any(layer not in METALS for layer in (bus.horizontal, bus.vertical))):
            raise ValueError(f'{bus.name}: a bus requires wires and distinct routing metals')
        for wire in bus.wires:
            key = name(wire.name).upper()
            if key in wires or (key in BASE_RAILS and wire.name != ANALOG) or key == LDO_INPUT:
                raise ValueError(f'{wire.name}: duplicate or reserved wire name')
            wires[key] = wire
            if not wire.sinks:
                raise ValueError(f'{wire.name}: a wire needs at least one sink')
            for pin, direction in zip(wire.pins, ('output', *('input' for _ in wire.sinks)), strict=True):
                if pin not in access or pin in used:
                    raise ValueError(f'{wire.name}: unknown or reused routed pin {pin}')
                used[pin] = wire
                term = terminals[pin]
                if term.direction not in (direction, 'inout') or (term.rail and wire.name != term.rail):
                    raise ValueError(f'{wire.name}: wrong direction or supply binding for {pin}')
            for sink in wire.sinks:
                a, b = terminals[wire.source].domain, terminals[sink].domain
                if ((a == IO or b == IO) and a != b):
                    raise ValueError(f'{wire.name}: CORE and IO signals require an explicit IO_UP/IO_DOWN shifter')
                if (a != b and (wire.source, sink) != ('comparator.CMP', 'controller.cmp')
                        and not (wire.name == ANALOG and terminals[sink].domain == 'auxiliary')):
                    raise ValueError(f'{wire.name}: incompatible domains {a} and {b}')

    if {p for p in access if p not in used} != {
            f'{slot.pad.instance}.AUX' for slot in slots if slot.pad.port == LDO_INPUT}:
        raise ValueError('Every declared routing terminal needs exactly one wire')
    for slot in slots:
        pad = slot.pad
        if pad.cell == 'IO_ANA_IO':
            destination = {'CMP_VIN': 'comparator.VIN', 'CMP_VRAMP': 'comparator.VRAMP',
                           'CMP_IBIAS': 'comparator.IBIAS', 'LDO_VREF': 'ldo.VREF',
                           'LDO_IBIAS': 'ldo.IBIAS'}.get(pad.port)
            if (destination,) != used[f'{pad.instance}.ANA'].sinks:
                raise ValueError(f'{pad.instance}: incorrect analog pad port assignment')

    shifters = {shifter.instance: shifter.cell for shifter in plan.pad_ring.shifters}
    for slot in slots:
        for pin, direction in slot.signals:
            if pin in ('ANA', 'AUX'):
                continue
            pad_pin = f'{slot.pad.instance}.{pin}'
            wire = used[pad_pin]
            if direction == 'output':
                others = wire.sinks
                expected_pin, cell = 'A', 'IO_DOWN'
            else:
                others = (wire.source,)
                expected_pin, cell = 'Y', 'IO_UP'
            for other in others:
                instance, terminal = other.split('.')
                if terminal != expected_pin or shifters.get(instance) != cell:
                    raise ValueError(f'{pad_pin}: requires a direct connection to {cell}.{expected_pin}')
    active = {s.pad.instance for s in slots if s.pad.cell in ACTIVE_CELLS}
    for shift, cell in shifters.items():
        if cell == 'IO_UP':
            core, io = (used[f'{shift}.A'].source,), used[f'{shift}.Y'].sinks
        else:
            core, io = used[f'{shift}.Y'].sinks, (used[f'{shift}.A'].source,)
        if any(p.split('.')[0] != 'controller' for p in core) or any(p.split('.')[0] not in active for p in io):
            raise ValueError(f'{shift}: shifter must sit between the controller and an IO signal pad')
    for pin in (p for p in contracts['sram'] if p not in ('VDD', 'VSS')):
        pair = {f'sram.{pin}', f'controller.SRAM_{pin}'}
        if set(used[f'sram.{pin}'].pins) != pair:
            raise ValueError(f'sram.{pin}: incorrect controller pin assignment')
    if used['comparator.CMP'].sinks != ('controller.cmp',):
        raise ValueError('Comparator CMP must reach controller.cmp')
    return terminals, wires


def _prepare(plan, frame):
    _grid(plan.die_dbu, 2, int(frame.inputs.grid), 'die')
    slots = _ring(plan, frame)
    cavity, keepouts, contracts, access = _geometry(plan, frame, slots)
    terminals, wires = _audit_buses(plan, slots, contracts, access)
    adjacency = _audit_power(plan, slots, terminals, wires)
    return slots, cavity, keepouts, access, adjacency


def audit(plan):
    """Validate geometry and electrical intent before routing or writing files."""
    return _prepare(plan, Frame())[-1]


def _candidates(p, q, horizontal, vertical, cavity, step):
    """Try short Manhattan routes first, then grid lanes in the cavity."""
    paths = {}
    for axis, metals in ((0, (horizontal, vertical)), (1, (vertical, horizontal))):
        a, b = p[axis], q[axis]
        lo, hi = cavity[axis], cavity[axis+2]
        for track in chain((a, b), range(lo+step, hi, step)):
            bends = ((track, p[1]), (track, q[1])) if axis == 0 else ((p[0], track), (q[0], track))
            points = [p]
            layers = []
            for end, layer in zip((*bends, q), (*metals, metals[0]), strict=True):
                if end != points[-1]:
                    points.append(end)
                    layers.append(layer)
            if layers:
                length = sum(abs(x2-x1)+abs(y2-y1) for (x1, y1), (x2, y2) in pairwise(points))
                paths[tuple(points), tuple(layers)] = length, len(layers)
    return sorted(paths, key=lambda path: (*paths[path], path))


def _route(plan, tech, cavity, keepouts, access):
    routing = Routing(tech, plan.die_dbu)
    spacing = {metal: max(int(tech.rule_dbu(rule)) for rule in tech.rules
                          if rule['layers'] == [metal] and rule['kind'] in ('space', 'wide_space'))
               for metal in METALS}
    cut_spacing = {}
    for row in tech.stack:
        cut = row.get('via_layer', '')
        if cut in {f'via{i}' for i in range(4, 10)}:
            cut_spacing[cut] = int(tech.value('space', cut))
    spacing.update(cut_spacing)
    step = max(spacing.values()) + max(int(tech.value('width', metal)) for metal in METALS)
    # Reserve all landings before choosing any routes.
    for bus in plan.inter_macro_buses:
        for wire in bus.wires:
            for pin in wire.pins:
                metal, (x, y) = access[pin]
                width, grid = int(tech.value('width', metal)), int(tech.grid)
                low = width // (2*grid) * grid
                box = (x-low, y-low, x-low+width, y-low+width)
                owner = pin.split('.')[0]
                if not _inside(box, keepouts[owner]):
                    raise ValueError(f'{pin}: landing must fit within its placement')
                if any(other != wire.name and _overlap(_expand(box, spacing[metal]), occupied)
                       for other, occupied in routing.occupied[metal]):
                    raise ValueError(f'{pin}: pin landing spacing conflict')
                routing.add(wire.name, metal, box)

    paths = {}
    for bus in plan.inter_macro_buses:
        for wire in bus.wires:
            paths[wire.name] = []
            for sink in wire.sinks:
                ends = (wire.source, sink)
                (ma, p), (mb, q) = (access[pin] for pin in ends)
                endpoints = {pin.split('.')[0] for pin in ends}
                obstacles = [box for owner, box in keepouts.items() if owner not in endpoints]
                for points, layers in _candidates(p, q, bus.horizontal, bus.vertical, cavity, step):
                    trial = Routing(tech, plan.die_dbu)
                    # Give minimum-width via landings room at the ends of the tracks.
                    trial.path(wire.name, points, layers, (ma, mb), width_multiple=2)
                    geometry = trial.geometry[wire.name]
                    if any(_overlap(box, obstacle) for _, box in geometry for obstacle in obstacles):
                        continue
                    if any(other != wire.name and _overlap(_expand(box, spacing[layer]), occupied)
                           for layer, box in geometry for other, occupied in routing.occupied[layer]):
                        continue
                    # Via spacing applies within a net too. Identical cuts are deduplicated on emission.
                    if any(_edge_distance_squared(box, occupied) < cut_spacing[layer]**2
                           for layer, box in geometry if layer in cut_spacing
                           for other, occupied in chain(trial.occupied[layer], routing.occupied[layer])
                           if other == wire.name and box != occupied):
                        continue
                    for layer, box in geometry:
                        routing.add(wire.name, layer, box)
                    paths[wire.name].append(dict(sink=sink, points_dbu=points, layers=layers))
                    break
                else:
                    raise ValueError(f'{wire.name}: no clear route from {wire.source} to {sink}')
    return routing, paths


def _lengths(paths):
    """Count each collinear centerline interval once, including fanout trunks."""
    lengths = dict.fromkeys(METALS, 0)
    for branches in paths.values():
        tracks = defaultdict(list)
        for branch in branches:
            for (p, q), layer in zip(pairwise(branch['points_dbu']), branch['layers'], strict=True):
                axis = int(p[0] == q[0])
                tracks[layer, axis, p[1-axis]].append(tuple(sorted((p[axis], q[axis]))))
        for (layer, _, _), intervals in tracks.items():
            end = 0
            for lo, hi in sorted(intervals):
                lengths[layer] += max(0, hi-max(lo, end))
                end = max(end, hi)
    return lengths


def gds_layer(layout, tech, layer, purpose='drawing'):
    spec = tech.layers[layer]
    return layout.layer(spec['gds_layer'], spec['purposes'][purpose])


def write_gds(layout, path):
    import klayout.db as db

    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(path), options)


def emit(plan, out):
    """Validate and route the plan, then write floorplan.gds and floorplan.json."""
    import klayout.db as db

    frame = Frame()
    tech = frame.inputs
    slots, cavity, keepouts, access, adjacency = _prepare(plan, frame)
    routing, paths = _route(plan, tech, cavity, keepouts, access)
    layout = db.Layout()
    layout.dbu = float(tech.dbu_nm / 1000)
    top = layout.create_cell(TOP)
    marker = top.shapes(gds_layer(layout, tech, 'text'))
    # The kit maps its non-mask boundary annotations to the text layer.
    for label, box in [('die', (0, 0, *plan.die_dbu)),
                       *((s.pad.instance, s.bbox_dbu) for s in slots),
                       *((p.instance, p.bbox_dbu) for p in (*plan.macros, *plan.pad_ring.shifters))]:
        x1, y1, x2, y2 = box
        marker.insert(db.Path([db.Point(x1, y1), db.Point(x2, y1), db.Point(x2, y2),
                               db.Point(x1, y2), db.Point(x1, y1)], 0))
        marker.insert(db.Text(label, (x1+x2)//2, (y1+y2)//2))

    vias = Counter()
    for shapes in routing.geometry.values():
        for layer, box in dict.fromkeys(shapes):
            tech.rectangle(layer, box)
            top.shapes(gds_layer(layout, tech, layer)).insert(db.Box(*box))
            if layer.startswith('via'):
                vias[layer] += 1
    pins = {}
    for bus in plan.inter_macro_buses:
        for wire in bus.wires:
            for pin in wire.pins:
                metal, (x, y) = access[pin]
                size = int(tech.grid)
                top.shapes(gds_layer(layout, tech, metal, 'pin')).insert(db.Box(x-size, y-size, x+size, y+size))
                top.shapes(gds_layer(layout, tech, metal, 'label')).insert(db.Text(pin, x, y))
                pins[pin] = dict(layer=metal, point_dbu=(x, y))

    def area(box):
        return (box[2]-box[0])*(box[3]-box[1])

    macros, shifters = plan.macros, plan.pad_ring.shifters
    utilization = {
        label: 100*sum(area(item.bbox_dbu) for item in items)/area(cavity)
        for label, items in (('macros', macros), ('shifters', shifters), ('total', (*macros, *shifters)))
    }
    utilization['total_with_halos'] = 100*sum(area(keepouts[p.instance]) for p in (*macros, *shifters))/area(cavity)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    gds = out/'floorplan.gds'
    write_gds(layout, gds)
    record = dict(schema_version=1, top=TOP, dbu_um=layout.dbu, die_dbu=plan.die_dbu,
                  cavity_dbu=cavity, macros=[asdict(p) for p in macros],
                  shifters=[asdict(p) for p in shifters], pads=[asdict(slot) for slot in slots],
                  cavity_utilization_pct=utilization, ldo_min_decoupling_pf=LDO_MIN_DECOUPLING_PF,
                  analog_decoupling_spec=asdict(plan.analog_decoupling_spec),
                  power_domains=asdict(plan.power_domains), power_domain_adjacency=adjacency,
                  buses=[asdict(bus) for bus in plan.inter_macro_buses], pins=pins, paths=paths,
                  wire_length_dbu_by_layer=_lengths(paths), via_counts=dict(sorted(vias.items())),
                  gds_sha256=sha256(gds.read_bytes()).hexdigest())
    (out/'floorplan.json').write_text(json.dumps(record, indent=2, sort_keys=True, allow_nan=False)+'\n')
    return record


def default_floorplan():
    """Project-value abstract dimensions and access locations for the harness."""
    frame = Frame()

    def um(value):
        return frame.dbu(1000*value)

    def place(instance, bbox, halo, pins, cell=None):
        x, y, _, _ = bbox
        return Placement(instance, cell or instance, tuple(map(um, bbox)), um(halo),
                         tuple(Access(pin, (um(px-x), um(py-y))) for pin, px, py in pins))

    def wire(net, source, *sinks):
        return Wire(net, source, sinks)

    def fill(side, count, bank):
        return tuple(Pad(f'{side}_fill_{i}', f'IO_FILL_1_{bank}') for i in range(count))

    controls = (
        ('start', 'IO_DOWN', 'IO_IN_IO', 270),
        ('clk', 'IO_DOWN', 'IO_IN_IO', 210),
        ('rst_n', 'IO_DOWN', 'IO_IN_IO', 150),
        ('done', 'IO_UP', 'IO_OUT_IO', 90),
    )
    sides = (
        (Pad('nw', 'IO_CORNER_CORE'), Pad('core_supply', 'IO_VDDC', CORE),
         Pad('core_return', 'IO_VSSC', CORE_RETURN), Pad('decap', 'IO_AUX_CORE', 'LDO_DECAP'),
         *fill('north', 3, 'CORE')),
        (Pad('ne', 'IO_CORNER_CORE'), *fill('east', 1, 'CORE'), Pad('break_e', 'IO_BREAK_CORE_IO'),
         *(Pad(f'pad_{port}', cell, port.upper()) for port, _, cell, _ in controls)),
        (Pad('se', 'IO_CORNER_IO'), Pad('io_supply', 'IO_VDDIO', IO),
         Pad('io_return', 'IO_VSSIO', IO_RETURN), Pad('cmp_vin', 'IO_ANA_IO', 'CMP_VIN'),
         Pad('cmp_vramp', 'IO_ANA_IO', 'CMP_VRAMP'), Pad('cmp_ibias', 'IO_ANA_IO', 'CMP_IBIAS'),
         Pad('ldo_vref', 'IO_ANA_IO', 'LDO_VREF')),
        (Pad('sw', 'IO_CORNER_IO'), Pad('ldo_ibias', 'IO_ANA_IO', 'LDO_IBIAS'),
         Pad('break_w', 'IO_BREAK_IO_CORE'), *fill('west', 4, 'CORE')),
    )
    shifters = tuple(
        place(f'shift_{port}', (368, y-9, 401, y+9), 4,
              (('A', 397, y), ('Y', 372, y)) if cell == 'IO_DOWN'
              else (('A', 372, y), ('Y', 397, y)), cell)
        for port, cell, _, y in controls
    )
    contracts = macro_terminals()
    # Use the scalar SRAM contract in a fixed order, with read data flowing
    # from memory back to the controller. The remaining SRAM ports are rails.
    sram_signals = [p for p, t in contracts['sram'].items() if t.rail is None]
    macros = (
        place('ldo', (87, 150, 153, 219), 6,
              (('VOUT', 149, 191), ('FB', 149, 204), ('VREF', 106, 154), ('IBIAS', 91, 165))),
        place('comparator', (180, 100, 255, 163), 6,
              (('VDD', 184, 149), ('CMP', 212, 159), ('VIN', 251, 112),
               ('VRAMP', 214, 104), ('IBIAS', 184, 111))),
        place('sram', (290, 275, 348, 383), 8,
              ((pin, 294, 294+8*i) for i, pin in enumerate(sram_signals))),
        place('controller', (128, 270, 220, 380), 8,
              (*((f'SRAM_{pin}', 216, 290+8*i) for i, pin in enumerate(sram_signals)),
               ('cmp', 187, 274), ('start', 216, 278), ('clk', 210, 274),
               ('rst_n', 201, 274), ('done', 156, 274))),
    )
    sram_wires = []
    for pin in sram_signals:
        pair = f'controller.SRAM_{pin}', f'sram.{pin}'
        label = pin.replace('[', '_').removesuffix(']').lower()
        if pin.startswith('A['):
            label = 'address_' + label.removeprefix('a_')
        if contracts['sram'][pin].direction == 'output':
            pair = pair[::-1]
        sram_wires.append(wire(f'sram_{label}', *pair))

    io_wires = []
    for port, cell, _, _ in controls:
        pad, shift, controller = f'pad_{port}', f'shift_{port}', f'controller.{port}'
        if cell == 'IO_DOWN':
            io_wires.extend((wire(f'{port}_io', f'{pad}.Y', f'{shift}.A'),
                             wire(f'{port}_core', f'{shift}.Y', controller)))
        else:
            io_wires.extend((wire(f'{port}_core', controller, f'{shift}.A'),
                             wire(f'{port}_io', f'{shift}.Y', f'{pad}.A')))

    buses = (
        Bus('sram_interface', tuple(sram_wires), 'metal6', 'metal5'),
        Bus('io_controls', tuple(io_wires), 'metal6', 'metal4'),
        Bus('comparator_output', (wire('cmp', 'comparator.CMP', 'controller.cmp'),), 'metal7', 'metal8'),
        Bus('analog_inputs', (
            wire('cmp_vin', 'cmp_vin.ANA', 'comparator.VIN'),
            wire('cmp_vramp', 'cmp_vramp.ANA', 'comparator.VRAMP'),
            wire('cmp_ibias', 'cmp_ibias.ANA', 'comparator.IBIAS'),
            wire('ldo_vref', 'ldo_vref.ANA', 'ldo.VREF'),
            wire('ldo_ibias', 'ldo_ibias.ANA', 'ldo.IBIAS'),
        ), 'metal7', 'metal8'),
        Bus('regulated_supply', (wire(ANALOG, 'ldo.VOUT', 'ldo.FB', 'comparator.VDD', 'decap.AUX'),),
            'metal9', 'metal10'),
    )
    bindings = [(f'{owner}.{pin}', term.rail) for owner, pins in contracts.items()
                for pin, term in pins.items() if term.rail]
    bindings.extend((f'{shifter.instance}.{pin.name}', pin.rail) for shifter in shifters
                    for pin in ACTIVE_CELLS[shifter.cell].terminals if pin.rail)
    return SingleDieFloorplan((um(480), um(480)), PadRing(sides, shifters), macros,
                              PowerDomains(tuple(BASE_RAILS.items()), tuple(bindings)), buses,
                              AnalogDecoupling(LDO_MIN_DECOUPLING_PF, 1.0))
