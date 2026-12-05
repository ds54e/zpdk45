# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Deterministic planning check for a one-pitch IO frame and radial supply paths.

Geometry is in integer DBU. Current bounds describe a DC budgeting case. Each
load varies independently from zero to its peak, with its feed and return
currents correlated. Each external terminal represents a plate on one owned
source. A plan assigns each pin one explicit path to a terminal of that source.
"""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal, localcontext
from itertools import product
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT
from generators.io.cells import SPECS
from generators.io.frame import Frame
from generators.klayout import netlist_ref
from generators.top.description import ROTATIONS, SIDES, block_bounds, ring

MIXED_LVS_LIMIT = 100  # Flat parallel-device capacity in tools/zpdk45_lvs.py.

POWER_TERMINAL_ROLES = {
    'VDD': 'feed', 'CVDD': 'feed', 'VSS': 'return', 'CVSS': 'return',
}
SIGNAL_DIRECTIONS = {
    'input': 'input', 'in': 'input', 'output': 'output', 'out': 'output',
    'inout': 'inout', 'bidir': 'inout', 'analog': 'analog',
}
SIGNAL_CELL_PLATES = {
    'input': {('PAD', 'INPUT'), ('PAD', 'INOUT')},
    'output': {('PAD', 'OUTPUT'), ('PAD', 'INOUT')},
    'inout': {('PAD', 'INOUT')},
    'analog': {('ANA', 'INOUT')},
}


class PreflightError(ValueError):
    def __init__(self, code, detail, *, report=None):
        super().__init__(f'{code}: {detail}')
        self.code = code
        self.report = report


@dataclass(frozen=True)
class Pad:
    name: str
    side: str
    kind: str  # signal, feed, or return
    net: str
    domain: str
    direction: str
    slot: int | None = None
    polarity: str | None = None
    cell: str | None = None


@dataclass(frozen=True)
class SignalPin:
    plate: str
    pin: str
    net: str
    polarity: str | None = None


@dataclass(frozen=True)
class Inverter:
    instance: str
    input_net: str
    output_net: str


@dataclass(frozen=True)
class Footprint:
    name: str
    bounds: tuple[int, int, int, int]
    origin: tuple[int, int]
    orientation: str = ROTATIONS[0]
    clearance: int = 0


@dataclass(frozen=True)
class Driver:
    owner: str
    terminals: tuple[str, ...]


@dataclass(frozen=True)
class Rail:
    kind: str  # external, regulated, or return
    drivers: tuple[Driver, ...]
    voltage_v: tuple[float, float]  # Regulated voltage is relative to its local return.
    return_rail: str | None = None


@dataclass(frozen=True)
class Segment:
    rail: str
    start: str  # Toward the driver, for both feeds and returns.
    end: str
    kind: str  # wire, via, or contact
    resistance_ohm: float


@dataclass(frozen=True)
class Load:
    name: str
    rail: str
    feed_pin: str
    return_pin: str
    current_a: tuple[float, float]  # average, peak
    envelope_v: tuple[float, float]


@dataclass(frozen=True)
class Regulator:
    input_load: str  # Current declared for this load is the regulator's bias.
    output_rail: str
    max_output_a: float


@dataclass(frozen=True)
class BlockCDL:
    instance: str
    cell: str
    text: str
    ports: dict[str, str]  # Each formal pin maps to its assembled top net.
    source: str


@dataclass(frozen=True)
class DiePlan:
    pitch_dbu: int
    plate_center_dbu: tuple[int, int]
    pads: tuple[Pad, ...]
    signals: tuple[SignalPin, ...]
    inverters: tuple[Inverter, ...]
    blocks: tuple[Footprint, ...]
    channels: tuple[Footprint, ...]
    ring_clearance_dbu: int
    rails: dict[str, Rail]
    segments: tuple[Segment, ...]
    loads: tuple[Load, ...]
    regulator: Regulator
    cdl: tuple[BlockCDL, ...]
    die_dbu: tuple[int, int] | None = None


def rotate(x, y, orientation):
    return ((x, y), (-y, x), (-x, -y), (y, -x))[ROTATIONS.index(orientation)]


def transformed(footprint):
    left, bottom, right, top = footprint.bounds
    x, y = footprint.origin
    margin = footprint.clearance
    if (any(type(value) is not int for value in (left, bottom, right, top, x, y, margin))
            or left >= right or bottom >= top or margin < 0
            or footprint.orientation not in ROTATIONS):
        raise PreflightError('CORE_FOOTPRINT', f'{footprint.name} has invalid bounds or transform')
    xs, ys = zip(*(rotate(a, b, footprint.orientation)
                   for a, b in product((left, right), (bottom, top))), strict=True)
    return (min(xs) + x - margin, min(ys) + y - margin,
            max(xs) + x + margin, max(ys) + y + margin)


def check_signals(plan):
    signal_pads = {pad.name: pad for pad in plan.pads if pad.kind == 'signal'}
    seen_pins = set()
    uses = defaultdict(list)
    polarities = defaultdict(set)
    legal = {None, 'active-high', 'active-low'}
    for pad in signal_pads.values():
        if pad.polarity not in legal:
            raise PreflightError('SIGNAL_POLARITY', f'{pad.name} has invalid polarity {pad.polarity}')
        polarities[pad.net.casefold()].add(pad.polarity)
    for signal in plan.signals:
        pin = signal.pin.casefold()
        if signal.plate not in signal_pads or not pin or pin in seen_pins or not signal.net:
            raise PreflightError('SIGNAL_BINDING', f'{signal.plate}: invalid or repeated pin {signal.pin}')
        if signal.polarity not in legal:
            raise PreflightError('SIGNAL_POLARITY', f'{signal.pin} has invalid polarity {signal.polarity}')
        seen_pins.add(pin)
        uses[signal.plate].append(signal)
        polarities[signal.net.casefold()].add(signal.polarity)
    for net, values in polarities.items():
        if len(values - {None}) > 1:
            raise PreflightError('SIGNAL_POLARITY', f'{net} has active-high and active-low pins on the same net')
    bridges = set()
    outputs = {pad.net.casefold() for pad in plan.pads}
    inputs = {pad.net.casefold() for pad in signal_pads.values()
              if SIGNAL_DIRECTIONS.get(pad.direction) == 'input'}
    instances = set()
    for bridge in plan.inverters:
        source, target = bridge.input_net.casefold(), bridge.output_net.casefold()
        instance = bridge.instance.casefold()
        before, after = polarities[source] - {None}, polarities[target] - {None}
        if (not instance or instance in instances or target in outputs
                or len(before) != 1 or len(after) != 1 or before == after
                or source not in inputs):
            raise PreflightError('SIGNAL_POLARITY', f'{bridge.instance} needs a distinct, singly driven inverted net')
        instances.add(instance)
        outputs.add(target)
        bridges.add((source, target))
    for plate, pad in signal_pads.items():
        if not uses[plate]:
            raise PreflightError('SIGNAL_BINDING', f'{plate} has no declared pin')
        for signal in uses[plate]:
            source, target = pad.net.casefold(), signal.net.casefold()
            if source != target and (source, target) not in bridges:
                raise PreflightError('SIGNAL_POLARITY', f'{plate} to {signal.pin} needs an explicit inverter')
    return uses


def floorplan(plan):
    """Round up both axes for fixed placements and per-side pad demands."""
    pitch = plan.pitch_dbu
    margin = plan.ring_clearance_dbu
    center_x, center_y = plan.plate_center_dbu
    if (type(pitch) is not int or pitch <= 0 or type(margin) is not int or margin < 0
            or any(type(v) is not int or not 0 < v < pitch for v in (center_x, center_y))):
        raise PreflightError('DIE_PITCH', 'invalid pitch, plate center or ring clearance')
    by_side = {side: [] for side in SIDES}
    names, signal_nets, power_nets = set(), set(), set()
    for pad in plan.pads:
        direction = SIGNAL_DIRECTIONS.get(pad.direction)
        if (not pad.name or pad.name.casefold() in names or pad.side not in by_side or not pad.net
                or not pad.domain or pad.kind not in {'signal', 'feed', 'return'}
                or (pad.kind == 'signal' and direction is None)
                or (pad.slot is not None and (type(pad.slot) is not int or pad.slot < 0))):
            raise PreflightError('PAD_PLAN', f'invalid or repeated pad {pad.name}')
        if pad.cell is not None:
            sites, use, terminal = SPECS.get(pad.cell, (0, None, None))
            if sites != 1 or terminal is None:
                raise PreflightError('PAD_PLAN', f'{pad.name}: {pad.cell!r} must name a one-pitch IO plate cell')
            if use == 'POWER':
                cell_role = POWER_TERMINAL_ROLES.get(terminal)
            else:
                cell_role = 'signal' if use in {'INPUT', 'OUTPUT', 'INOUT'} else None
            if cell_role != pad.kind:
                raise PreflightError('PAD_PLAN', f'{pad.name}: {pad.cell!r} is incompatible with pad role {pad.kind!r}')
            if cell_role == 'signal':
                # Analog plans can also describe their signal flow as input or output.
                if pad.domain == 'analog' and direction in {'input', 'output'}:
                    direction = 'analog'
                if (terminal, use) not in SIGNAL_CELL_PLATES[direction]:
                    raise PreflightError('PAD_DIRECTION',
                                         f'{pad.name}: {pad.cell!r} is incompatible with '
                                         f'direction {pad.direction!r} in domain {pad.domain!r}')
            if cell_role == 'feed':
                # The IO library README gives both SPECS feed terminals a nominal
                # 1.0 V. Both the pad domain and rail band must agree.
                # Supply-source validation checks ownership and zero-volt returns,
                # which can carry return current from either voltage domain.
                if pad.domain not in {'core', 'io10'}:
                    raise PreflightError('PAD_VOLTAGE',
                                         f'{pad.name}: {pad.cell!r} needs a 1.0 V feed domain '
                                         f'(core or io10), but the pad declares {pad.domain!r}')
                if pad.net in plan.rails:
                    low, high = interval(plan.rails[pad.net].voltage_v, pad.net)
                    if not low <= Decimal('1.0') <= high < Decimal('1.8'):
                        raise PreflightError('PAD_VOLTAGE',
                                             f'{pad.name}: {pad.cell!r} needs a 1.0 V feed, '
                                             f'but {pad.net} has a {low}–{high} V band')
        net = pad.net.casefold()
        if pad.kind == 'signal' and net in signal_nets:
            raise PreflightError('PAD_COLLISION', f'multiple signal plates for {pad.net}')
        (signal_nets if pad.kind == 'signal' else power_nets).add(net)
        names.add(pad.name.casefold())
        by_side[pad.side].append(pad)
    if signal_nets & power_nets:
        raise PreflightError('PAD_COLLISION', 'signal and supply plates share a net')
    uses = check_signals(plan)

    demand = {}
    for side, pads in by_side.items():
        fixed = [pad.slot for pad in pads if pad.slot is not None]
        if len(set(fixed)) != len(fixed):
            raise PreflightError('PAD_COLLISION', f'{side} has two plates in the same slot')
        demand[side] = max(len(pads), max(fixed, default=-1) + 1)
    regions = {}
    for footprint in (*plan.blocks, *plan.channels):
        if footprint.name in regions:
            raise PreflightError('CORE_FOOTPRINT', f'repeated footprint or channel {footprint.name}')
        regions[footprint.name] = transformed(footprint)
    inset = pitch + margin
    minimum = []
    for axis, opposite_sides in enumerate((('north', 'south'), ('west', 'east'))):
        extent = max((box[axis + 2] for box in regions.values()), default=inset)
        core_pitches = (max(extent, inset + 1) + inset + pitch - 1) // pitch
        minimum.append(pitch * max(3, core_pitches, *(demand[s] + 2 for s in opposite_sides)))
    die = tuple(minimum) if plan.die_dbu is None else plan.die_dbu
    if len(die) != 2 or any(type(v) is not int or v < 3 * pitch or v % pitch for v in die):
        raise PreflightError('DIE_PITCH', 'both die sides need at least three whole pitches')
    if any(length <= 2 * inset for length in die):
        raise PreflightError('CORE_CLEARANCE', 'ring and clearance leave no core cavity')
    capacity = dict(zip(SIDES, (die[0] // pitch - 2, die[1] // pitch - 2) * 2, strict=True))
    occupied = {}
    for side, pads in by_side.items():
        if demand[side] > capacity[side]:
            raise PreflightError('PAD_CAPACITY', f'{side} requires {demand[side]} slots, has {capacity[side]}')
        fixed = {pad.slot for pad in pads if pad.slot is not None}
        free = iter(slot for slot in range(capacity[side]) if slot not in fixed)
        for pad in pads:
            slot = next(free) if pad.slot is None else pad.slot
            occupied[side, slot] = pad

    boxes = {}
    for name, box in regions.items():
        try:
            block_bounds(boxes, name, box, die, inset)
        except ValueError as error:
            raise PreflightError(
                'CORE_CLEARANCE', str(error) + ' (including clearances and routing channels)') from error

    # Use IO_ANA to reserve one pitch when a concrete pad cell is unspecified.
    markers = {f'plate_{i}': (side, slot, pad)
               for i, ((side, slot), pad) in enumerate(occupied.items())}
    placements = [dict(instance=marker, cell=pad.cell or 'IO_ANA', side=side, slot=slot)
                  for marker, (side, slot, pad) in markers.items()]
    slots = {side: [] for side in SIDES}
    corners = {}
    for placement in ring(die, placements, pitch):
        side = SIDES[ROTATIONS.index(placement.orientation)]
        if placement.instance in markers:
            _, slot, pad = markers[placement.instance]
            x, y = rotate(center_x, center_y, placement.orientation)
            slots[side].append(dict(slot=slot, name=pad.name, kind=pad.kind, net=pad.net,
                                    domain=pad.domain, direction=pad.direction, polarity=pad.polarity,
                                    cell=pad.cell, span=1,
                                    pins=[signal.pin for signal in uses.get(pad.name, ())],
                                    plate_center_dbu=[placement.origin[0] + x, placement.origin[1] + y]))
        elif placement.instance.startswith('fill_'):
            slots[side].append(dict(slot=int(placement.instance.rsplit('_', 1)[1]), kind='filler',
                                    cell=placement.cell, span=SPECS[placement.cell][0]))
        else:
            corners[side] = dict(cell=placement.cell, orientation=placement.orientation, origin_dbu=placement.origin)
    return dict(die_dbu=die, minimum_die_dbu=minimum, pitch_dbu=pitch,
                core_cavity_dbu=[inset, inset, die[0] - inset, die[1] - inset],
                capacity=capacity, regions_dbu=regions, slots=slots, corners=corners,
                signal_inverters=[dict(instance=bridge.instance, input_net=bridge.input_net,
                                       output_net=bridge.output_net) for bridge in plan.inverters])


def decimal(value, label):
    if type(value) not in (int, float, Decimal):
        raise PreflightError('SUPPLY_BUDGET', f'{label} needs a numeric value')
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise PreflightError('SUPPLY_BUDGET', f'{label} must be finite and nonnegative')
    return number


def interval(values, label):
    low, high = (decimal(value, label) for value in values)
    if low > high:
        raise PreflightError('SUPPLY_BUDGET', f'{label} has reversed bounds')
    return low, high


def supply_sources(plan):
    """A repeated plate is a terminal of one owner, including on a return."""
    rails = plan.rails
    pads = {pad.name: pad for pad in plan.pads if pad.kind != 'signal'}
    used = set()
    roots = {}
    voltages = {}
    rail_names = {name.casefold() for name in rails}
    if '' in rail_names or len(rail_names) != len(rails):
        raise PreflightError('SUPPLY_DRIVER', 'empty or duplicate rail names')
    for pad in plan.pads:
        if pad.kind == 'signal' and pad.net.casefold() in rail_names:
            raise PreflightError('SUPPLY_DRIVER', f'{pad.name} binds a signal plate directly to supply {pad.net}')
    for signal in plan.signals:
        if signal.net.casefold() in rail_names:
            raise PreflightError('SUPPLY_DRIVER', f'{signal.pin} binds a signal directly to supply {signal.net}')
    for name, rail in rails.items():
        if len(rail.drivers) != 1:
            owners = ', '.join(driver.owner for driver in rail.drivers) or 'none'
            raise PreflightError('SUPPLY_DRIVER', f'{name} requires one driver, found {owners}')
        driver, = rail.drivers
        if (not driver.owner or not driver.terminals or '' in driver.terminals
                or len(set(driver.terminals)) != len(driver.terminals)):
            raise PreflightError('SUPPLY_DRIVER', f'{name} has invalid source terminals')
        if rail.kind == 'regulated':
            if any(pad.net.casefold() == name.casefold() for pad in pads.values()):
                raise PreflightError('SUPPLY_DRIVER', f'external plate would back-drive {name} ({driver.owner})')
            owner, _, pin = driver.terminals[0].partition('.')
            if len(driver.terminals) != 1 or owner != driver.owner or not pin:
                raise PreflightError('SUPPLY_DRIVER', f'{name} needs one output pin on {driver.owner}')
        elif rail.kind in {'external', 'return'}:
            expected = 'feed' if rail.kind == 'external' else 'return'
            for terminal in driver.terminals:
                pad = pads.get(terminal)
                if pad is None or pad.net != name or pad.kind != expected:
                    raise PreflightError('SUPPLY_DRIVER', f'{name}: {terminal} is not a {expected} plate on this rail')
                used.add(terminal)
        else:
            raise PreflightError('SUPPLY_DRIVER', f'{name} has unknown rail kind {rail.kind}')
        if rail.kind == 'return':
            if rail.return_rail is not None or rail.voltage_v != (0, 0):
                raise PreflightError('SUPPLY_RETURN', f'{name} needs a zero-volt external reference')
        elif rail.return_rail not in rails or rails[rail.return_rail].kind != 'return':
            raise PreflightError('SUPPLY_RETURN', f'{name} needs a declared return rail')
        roots[name] = set(driver.terminals)
        voltages[name] = interval(rail.voltage_v, name)
    if used != pads.keys():
        raise PreflightError('SUPPLY_DRIVER', 'unowned supply plates: ' + ', '.join(sorted(pads.keys() - used)))
    supply_pins = {terminal.casefold() for terminals in roots.values() for terminal in terminals}
    supply_pins.update(pin.casefold() for load in plan.loads for pin in (load.feed_pin, load.return_pin))
    supply_pins.update(node.casefold() for segment in plan.segments for node in (segment.start, segment.end) if node)
    for signal in plan.signals:
        if signal.pin.casefold() in supply_pins:
            raise PreflightError(
                'SUPPLY_DRIVER', f'{signal.plate} binds a signal plate to supply terminal {signal.pin}')
    return roots, voltages


def supply_budget(plan):
    roots, voltages = supply_sources(plan)
    rails = plan.rails
    parents = {}
    resistance = {}
    node_rail = {}
    spellings = {}

    def claim(node, rail):
        if spellings.setdefault(node.casefold(), node) != node:
            raise PreflightError('SUPPLY_PATH', f'{node} has conflicting spellings')
        if node_rail.setdefault(node, rail) != rail:
            raise PreflightError('SUPPLY_PATH', f'{node} belongs to two rails')

    for rail, terminals in roots.items():
        for terminal in sorted(terminals):
            claim(terminal, rail)
    for segment in plan.segments:
        rail, start, end = segment.rail, segment.start, segment.end
        if (rail not in rails or not start or not end or start == end
                or end in roots[rail] or end in parents
                or segment.kind not in {'wire', 'contact', 'via'}):
            raise PreflightError('SUPPLY_PATH', f'{rail}: invalid or ambiguous segment {start} -> {end}')
        claim(start, rail)
        claim(end, rail)
        parents[end] = segment
        resistance[end] = decimal(segment.resistance_ohm, f'{rail} {start} -> {end} resistance')

    def path(rail, pin):
        if node_rail.get(pin) != rail:
            raise PreflightError('SUPPLY_PATH', f'{rail}: missing path to {pin}')
        visited = {}
        node = pin
        while node not in roots[rail]:
            if node in visited or node not in parents:
                raise PreflightError('SUPPLY_PATH', f'{rail}: disconnected or cyclic path to {pin}')
            visited[node] = None
            node = parents[node].start
        return node, tuple(reversed(visited))

    # Check every declared branch, even if it carries zero current in this case.
    for end, segment in parents.items():
        path(segment.rail, end)
    loads = {}
    currents = {}
    envelopes = {}
    paths = {}
    feed_pins = set()
    for load in plan.loads:
        if (not load.name or load.name in loads or load.feed_pin in feed_pins
                or load.rail not in rails or rails[load.rail].kind == 'return'):
            raise PreflightError('SUPPLY_LOAD', f'{load.name}: duplicate or invalid load')
        loads[load.name] = load
        feed_pins.add(load.feed_pin)
        currents[load.name] = interval(load.current_a, load.name + ' current')
        envelopes[load.name] = interval(load.envelope_v, load.name + ' envelope')
        paths[load.name] = (path(load.rail, load.feed_pin),
                            path(rails[load.rail].return_rail, load.return_pin))

    reg = plan.regulator
    input_load = loads.get(reg.input_load)
    regulated = {name for name, rail in rails.items() if rail.kind == 'regulated'}
    if (regulated != {reg.output_rail} or input_load is None
            or rails[input_load.rail].kind != 'external'
            or not all(pin.startswith(rails[reg.output_rail].drivers[0].owner + '.')
                       and not pin.endswith('.') for pin in (input_load.feed_pin, input_load.return_pin))):
        raise PreflightError('SUPPLY_DRIVER', 'LDO needs one external input, its return pin and one regulated output')
    output_loads = [load.name for load in plan.loads if load.rail == reg.output_rail]
    average, peak = (sum((currents[name][i] for name in output_loads), Decimal(0)) for i in (0, 1))
    if peak > decimal(reg.max_output_a, 'LDO output current limit'):
        raise PreflightError('LDO_LOAD_LIMIT', f'{reg.output_rail} peak {peak} A exceeds {reg.max_output_a} A')

    # Each segment records the independent load currents that flow through it.
    # A regulator output load traverses the input feed too, but returns once
    # through its own ground path. The LDO ground pin carries bias current.
    users = defaultdict(Counter)
    source_users = defaultdict(Counter)
    for name, (feed, ret) in paths.items():
        for terminal, chain in (feed, ret):
            source_users[terminal][name] += 1
            for end in chain:
                users[end][name] += 1
    input_terminal, input_chain = paths[reg.input_load][0]
    source_users[input_terminal].update(output_loads)
    for end in input_chain:
        users[end].update(output_loads)

    def current(weights, index):
        return sum((currents[name][index] * count for name, count in weights.items()), Decimal(0))

    segment_report = {}
    for end, segment in parents.items():
        amps = current(users[end], 1)
        segment_report[end] = dict(rail=segment.rail, start=segment.start, kind=segment.kind,
                                   resistance_ohm=float(resistance[end]),
                                   average_a=float(current(users[end], 0)), peak_a=float(amps),
                                   peak_drop_v=float(resistance[end] * amps),
                                   load_currents=dict(users[end]))
    observations = {}
    reference_return = paths[reg.input_load][1][1]
    for name, load in loads.items():
        (feed_terminal, feed), (return_terminal, ret) = paths[name]
        local_resistance = defaultdict(Decimal)
        reference = reference_return if load.rail == reg.output_rail else ()
        for chain, sign in ((feed, -1), (ret, -1), (reference, 1)):
            for end in chain:
                for user, count in users[end].items():
                    local_resistance[user] += sign * resistance[end] * count
        changes = [ohms * currents[user][1] for user, ohms in local_resistance.items()]
        source_min, source_max = voltages[load.rail]
        worst_min = source_min + sum(change for change in changes if change < 0)
        worst_max = source_max + sum(change for change in changes if change > 0)
        minimum, maximum = envelopes[name]
        if worst_min < minimum or worst_max > maximum:
            raise PreflightError('SUPPLY_ENVELOPE', f'{name} on {load.rail} ({load.feed_pin} minus {load.return_pin}): '
                                 f'{worst_min}..{worst_max} V outside {minimum}..{maximum} V')

        def drop(chain):
            return float(sum(resistance[end] * current(users[end], 1) for end in chain))

        return_average, return_peak = currents[name]
        feed_average = return_average + (average if name == reg.input_load else 0)
        feed_peak = return_peak + (peak if name == reg.input_load else 0)
        observations[name] = dict(rail=load.rail, return_rail=rails[load.rail].return_rail,
                                  feed_pin=load.feed_pin, return_pin=load.return_pin,
                                  feed_path=[feed_terminal, *feed], return_path=[return_terminal, *ret],
                                  reference_return_path=[paths[reg.input_load][1][0], *reference]
                                  if load.rail == reg.output_rail else [],
                                  feed_average_a=float(feed_average), feed_peak_a=float(feed_peak),
                                  return_average_a=float(return_average), return_peak_a=float(return_peak),
                                  feed_peak_drop_v=drop(feed), return_peak_rise_v=drop(ret),
                                  regulator_reference_peak_rise_v=drop(reference),
                                  all_peak_local_min_v=float(source_min + sum(changes)),
                                  local_min_v=float(worst_min), local_max_v=float(worst_max),
                                  envelope_v=[float(minimum), float(maximum)])
    summaries = {}
    for rail, terminals in roots.items():
        supply = rails[rail]
        all_users = Counter()
        for terminal in sorted(terminals):
            all_users.update(source_users[terminal])
        summaries[rail] = dict(kind=supply.kind, owner=supply.drivers[0].owner,
                               source_voltage_v=list(map(float, voltages[rail])),
                               average_a=float(current(all_users, 0)), peak_a=float(current(all_users, 1)),
                               max_segment_peak_drop_v=max((row['peak_drop_v'] for row in segment_report.values()
                                                            if row['rail'] == rail), default=0),
                               terminals={terminal: dict(average_a=float(current(source_users[terminal], 0)),
                                                         peak_a=float(current(source_users[terminal], 1)))
                                          for terminal in sorted(terminals)})
    ldo = dict(input_rail=input_load.rail, output_rail=reg.output_rail,
               output_average_a=float(average), output_peak_a=float(peak),
               input_average_a=float(average + currents[reg.input_load][0]),
               input_peak_a=float(peak + currents[reg.input_load][1]),
               bias_average_a=float(currents[reg.input_load][0]),
               bias_peak_a=float(currents[reg.input_load][1]), max_output_a=float(reg.max_output_a))
    return dict(rails=summaries, segments=segment_report, loads=observations, regulator=ldo)


MOS_PARAMETER = re.compile(r"[A-Za-z][A-Za-z0-9_]*=(?:'[^']*'|\S+)")


def mos_parameters(text, contract, guarded, validator):
    """Use the LVS rules, deferring the upper M check for combinable MOS."""
    if MOS_PARAMETER.sub('', text).strip():
        raise ValueError('UNSUPPORTED_PARAMETER')
    values = {}
    for token in MOS_PARAMETER.findall(text):
        key, value = token.split('=', 1)
        key = key.upper()
        if key in values:
            raise ValueError(f'DUPLICATE_PARAMETER: {key}')
        values[key] = netlist_ref.number(value)
    for key in ('AS', 'AD', 'PS', 'PD'):
        if values.pop(key, 0) < 0:
            raise ValueError(f'NEGATIVE_JUNCTION_PARAMETER: {key}')
    device = validator['MOS_SPEC']['devices'][contract['name']]
    bounds = device['parameters']
    if set(values) - bounds.keys() or not {'W', 'L'} <= values.keys() or (guarded and values.keys() != bounds.keys()):
        raise ValueError('INVALID_MOS_PARAMETERS')
    count = values.pop('M', Decimal(1))
    if count != count.to_integral_value() or count < 1:
        raise ValueError('INVALID_MULTIPLICITY: M must be a positive integer')
    if 'body_tap' in device:
        validator['parameter_dbu'](count, 'M', bounds['M'])
    nf = validator['parameter_dbu'](values.get('NF', Decimal(1)), 'NF', bounds['NF'])
    with localcontext() as context:
        context.prec = 10000
        width = values['W'].scaleb(9)
        if contract.get('width_semantics') == 'per_finger':
            width /= nf
        length = values['L'].scaleb(9)
    return (validator['parameter_dbu'](width, 'W', bounds['W']),
            validator['parameter_dbu'](length, 'L', bounds['L']), nf, int(count))


def expanded_name(scoped):
    return tuple(bytes.fromhex(part).decode('utf-8') for part in scoped[1:].split('_'))


def scan_lvs(blocks, *, kit=None):
    """Group flattened MOS across all blocks after binding ports to top nets."""
    validator = netlist_ref.namespace()
    spec = validator['MOS_SPEC']['devices']
    models = {contract['spice_model'].lower(): contract for contract in netlist_ref.contracts()}
    wrappers = netlist_ref.guarded_contracts(devices=models.values())
    groups = defaultdict(Counter)
    sources = {}
    for block in blocks:
        instance = block.instance.casefold()
        if not instance or instance in sources:
            raise PreflightError('LVS_CDL', f'duplicate or empty block instance {block.instance}')
        sources[instance] = block.source
        card = block.cell
        try:
            flat, _ = netlist_ref.flatten(block.text, block.cell, kit=kit)
            header, *body, _ = flat.splitlines()
            ports = {port.casefold(): net.casefold() for port, net in block.ports.items()}
            formals = {port.casefold() for port in header.split()[2:]}
            if ports.keys() != formals or len(ports) != len(block.ports) or '' in ports.values():
                raise ValueError('top net binding must cover each formal port exactly once')

            def connected(net):
                key = net.casefold()
                if key in ports:
                    return ('', ports[key])
                return (instance, *expanded_name(net))

            for line in body:
                card, *words = line.split(maxsplit=6)
                guarded = card.lower().startswith('x')
                if guarded:
                    # Non-MOS calls are passives accepted by the hierarchy reader.
                    prefix = re.split(r'\s+(?=[A-Za-z][A-Za-z0-9_]*=)', line, maxsplit=1)[0].split()
                    if prefix[-1].lower() not in wrappers:
                        continue
                    if len(prefix) != 6:
                        raise ValueError('WRONG_NODE_COUNT: GUARDED_MOS')
                if len(words) < 5:
                    raise ValueError('MALFORMED_MOS')
                target = words[4].lower()
                contract = (wrappers if guarded else models).get(target)
                if contract is None:
                    raise ValueError(f'unknown MOS model {target}')
                device = contract['name']
                width, length, nf, count = mos_parameters(words[5] if len(words) > 5 else '',
                                                          contract, guarded, validator)
                terminals = dict(zip((term['name'] for term in contract['terminals']),
                                     map(connected, words[:4]), strict=True))
                drain, source = terminals['D'], terminals['S']
                if spec[device]['terminal_equivalence']:
                    drain, source = sorted((drain, source))
                key = device, width, length, nf, drain, terminals['G'], source, terminals['B']
                contributor = instance, expanded_name(card[1:])
                if 'body_tap' in spec[device]:
                    # LVS compares each body-tap island separately.
                    key = (*key, contributor)
                groups[key][contributor] += count
        except ValueError as error:
            raise PreflightError('LVS_CDL', f'{block.instance} ({block.source}), {card}: {error}') from error

    def group_report(key, members):
        device, width, length, nf, *nets = key[:8]
        limit = min(MIXED_LVS_LIMIT, spec[device]['parameters']['M']['max'])
        count = sum(members.values())
        return dict(device=device, width_dbu=width, length_dbu=length, nf=nf,
                    nets=dict(zip('DGSB', ('/'.join(filter(None, net)) for net in nets), strict=True)),
                    count=count, limit=limit,
                    contributors=[dict(block=block, instance='/'.join(instance), count=copies)
                                  for (block, instance), copies in sorted(members.items())])

    totals = {key: sum(members.values()) for key, members in groups.items()}
    largest = max(sorted(totals), key=totals.get, default=None)
    report = dict(sources=sources, groups=len(groups), parallel_limit=MIXED_LVS_LIMIT,
                  max_group=0 if largest is None else totals[largest],
                  largest_group=None if largest is None else group_report(largest, groups[largest]),
                  over_limit=[])
    for key, count in sorted(totals.items()):
        if count <= min(MIXED_LVS_LIMIT, spec[key[0]]['parameters']['M']['max']):
            continue
        group = group_report(key, groups[key])
        full, remainder = divmod(group['count'], group['limit'])
        group['partition_minimum'] = full + bool(remainder)
        group['partition_multiplicities'] = dict(full_partitions=full, copies_per_full=group['limit'],
                                                 remaining_copies=remainder)
        group['action'] = ('Partition the listed instances at verified physical boundaries. '
                           'Retain independent leaf comparisons and verify every top connection. '
                           'Separate CDL instance names alone still flatten into the same group.')
        report['over_limit'].append(group)
    if report['over_limit']:
        first = report['over_limit'][0]
        raise PreflightError('LVS_MULTIPLICITY',
                             f"{first['device']} on {first['nets']} has M={first['count']} "
                             f"(limit {first['limit']}); at least {first['partition_minimum']} partitions required",
                             report=report)
    return report


def preflight(plan):
    return dict(floorplan=floorplan(plan), supply=supply_budget(plan), lvs=scan_lvs(plan.cdl))


def reference_signals():
    # Converter and SRAM plate needs follow their existing examples. Their
    # reset inputs have opposite polarities, so the plan reserves both plates.
    entries = (
        ('north', 'analog', 'input', 'converter', 'VIN VRAMP IBIAS'),
        ('north', 'io18', 'input', 'converter', 'clk rst_n start'),
        ('west', 'io10', 'input', 'controller', 'clk reset'),
        ('west', 'io10', 'input', 'ldo', 'enable'),
        ('south', 'io10', 'output', 'controller', 'readback[0] readback[1]'),
        ('east', 'io18', 'output', 'converter', 'ramp_en done data0 data1 data2 data3'),
    )
    polarity = {'reset': 'active-high', 'rst_n': 'active-low'}
    pads, signals = [], []
    for side, domain, direction, block, pins in entries:
        for pin in pins.split():
            net = f'{block}_{pin.lower()}'.replace('[', '_').replace(']', '')
            sense = polarity.get(pin)
            cell = {'analog': 'IO_ANA', 'io10': 'IO_IN' if direction == 'input' else 'IO_OUT'}.get(domain)
            pads.append(Pad(net, side, 'signal', net, domain, direction, polarity=sense, cell=cell))
            signals.append(SignalPin(net, f'{block}.{pin}', net, sense))
    return tuple(pads), tuple(signals)


def reference_power():
    # Project values for a planning case with concurrent converter, SRAM and
    # pad switching. Resistances include both the plate and device landings.
    sources = (
        ('VDD_LDO_IN', 'external', 'board_ldo', (1.76, 1.84), 'VSS_CORE', 'ldo', ('west', 'ldo_feed')),
        ('VDD_IO18', 'external', 'board_io18', (1.76, 1.84), 'VSS_IO18', 'io18', ('north', 'io18_feed')),
        ('VDD_IO10', 'external', 'board_io10', (0.985, 1.015), 'VSS_CORE', 'io10',
         ('south', 'io10_feed_a'), ('south', 'io10_feed_b')),
        ('VSS_CORE', 'return', 'board_core_return', (0, 0), None, 'core',
         ('west', 'core_return_a'), ('west', 'core_return_b')),
        ('VSS_IO18', 'return', 'board_io18_return', (0, 0), None, 'io18',
         ('north', 'io18_return_a'), ('east', 'io18_return_b')),
    )
    rails = {}
    pads = []
    segments = []
    for net, kind, owner, voltage, return_net, domain, *plates in sources:
        rails[net] = Rail(kind, (Driver(owner, tuple(name for _, name in plates)),), voltage, return_net)
        for side, name in plates:
            direction = 'return' if kind == 'return' else 'feed'
            pads.append(Pad(name, side, direction, net, domain, direction))
            segments.append(Segment(net, name, name + '_landing', 'contact', 0.5))
    rails['VREG1'] = Rail('regulated', (Driver('ldo', ('ldo.VOUT',)),), (0.99, 1.02), 'VSS_CORE')
    segments.extend((Segment('VREG1', 'ldo.VOUT', 'core_trunk', 'wire', 2),
                     Segment('VDD_IO18', 'io18_feed_landing', 'io18_trunk', 'wire', 1.5),
                     Segment('VSS_CORE', 'core_return_a_landing', 'core_ground_trunk', 'wire', 1.2)))
    loads = []
    paths = (
        ('ldo_input', 'ldo.VIN', 'ldo.VSS', 'VDD_LDO_IN', 'ldo_feed_landing', 'core_ground_trunk',
         (0.0003, 0.0006), (1.70, 1.90)),
        ('sram_controller', 'controller.VDD', 'controller.VSS', 'VREG1', 'core_trunk', 'core_ground_trunk',
         (0.0006, 0.0015), (0.95, 1.06)),
        ('sram_macro', 'sram.VDD', 'sram.VSS', 'VREG1', 'core_trunk', 'core_ground_trunk',
         (0.0008, 0.002), (0.95, 1.06)),
        ('converter', 'converter.VDD', 'converter.VSS', 'VREG1', 'core_trunk', 'core_ground_trunk',
         (0.0004, 0.001), (0.95, 1.06)),
        ('io18_inputs', 'io18.VDD_IN', 'io18.VSS_IN', 'VDD_IO18', 'io18_trunk', 'io18_return_a_landing',
         (0.0005, 0.001), (1.70, 1.90)),
        ('io18_outputs', 'io18.VDD_OUT', 'io18.VSS_OUT', 'VDD_IO18', 'io18_trunk', 'io18_return_b_landing',
         (0.001, 0.004), (1.70, 1.90)),
        ('io10_inputs', 'io10.VDD_IN', 'io10.VSS_IN', 'VDD_IO10', 'io10_feed_a_landing', 'core_return_b_landing',
         (0.0004, 0.001), (0.95, 1.06)),
        ('io10_outputs', 'io10.VDD_OUT', 'io10.VSS_OUT', 'VDD_IO10', 'io10_feed_b_landing', 'core_return_b_landing',
         (0.0006, 0.002), (0.95, 1.06)),
    )
    for name, feed_pin, return_pin, rail, feed, ret, current, envelope in paths:
        loads.append(Load(name, rail, feed_pin, return_pin, current, envelope))
        for net, start, pin in ((rail, feed, feed_pin), (rails[rail].return_rail, ret, return_pin)):
            via = pin + '_via'
            segments.extend((Segment(net, start, via, 'wire', 1.5), Segment(net, via, pin, 'via', 0.5)))
    return tuple(pads), rails, tuple(segments), tuple(loads), Regulator('ldo_input', 'VREG1', 0.008)


def expected_mos(instance, cards, source, **ports):
    text = f'.subckt {instance} {" ".join(ports)}\n{cards}\n.ends {instance}\n'
    return BlockCDL(instance, instance, text, ports, source)


def reference_cdl():
    from examples.analog.sim import netlist as analog
    from generators.sram.core.schematic import render as sram_cdl

    comparator = analog.load('comparator')
    # The unshipped blocks carry explicit, provisional worst parallel groups
    # for the planning case. Each must be replaced by its delivered CDL.
    return (
        expected_mos('ldo', 'Mpass OUT ctrl IN IN pfet_core W=2u L=50n M=64',
                     'project estimate of regulator pass devices', OUT='VREG1', IN='VDD_LDO_IN', RET='VSS_CORE'),
        expected_mos('controller', 'Mdrive CLK clk_b VSS VSS nfet_core W=200n L=50n M=8',
                     'project estimate of controller clock drivers', CLK='sram_clk', VSS='VSS_CORE'),
        BlockCDL('sram', 'ZPDK45_SRAM_4X2', sram_cdl(),
                 {'CLK': 'sram_clk', 'CS': 'mem_cs', 'WE': 'mem_we', 'A[1]': 'addr_1', 'A[0]': 'addr_0',
                  'DIN[1]': 'write_1', 'DIN[0]': 'write_0', 'DOUT[1]': 'read_1', 'DOUT[0]': 'read_0',
                  'VDD': 'VREG1', 'VSS': 'VSS_CORE'}, 'generated fixed SRAM macro CDL'),
        BlockCDL('comparator', 'COMPARATOR', analog.render(comparator),
                 {'VDD': 'VREG1', 'VSS': 'VSS_CORE', 'VIN': 'converter_vin', 'VRAMP': 'converter_vramp',
                  'IBIAS': 'converter_ibias', 'CMP': 'compare_result'}, 'generated converter comparator CDL'),
        expected_mos('sequencer', 'Mdrive RAMP ramp_b VSS VSS nfet_core W=200n L=50n M=8',
                     'project estimate of converter sequencer drivers', RAMP='ramp_en', VSS='VSS_CORE'),
        expected_mos('io18', 'Mdrive OUT enable18 VSS VSS nfet_core W=400n L=50n M=24',
                     'project estimate of parallel IO drivers (core MOS proxy)', OUT='io18_output', VSS='VSS_IO18'),
        expected_mos('io10', 'Mdrive OUT enable10 VSS VSS nfet_core W=400n L=50n M=16',
                     'project estimate of parallel IO drivers', OUT='io10_output', VSS='VSS_CORE'),
    )


def reference_plan():
    frame = Frame()
    left, bottom, right, top = frame.plate_box
    center = (left + right) // 2, (bottom + top) // 2
    # Rectangles are project floorplan reservations, in micrometres here.
    def footprint(name, bounds, origin, angle=ROTATIONS[0], clearance=0):
        dbu = lambda um: frame.dbu(um * 1000)
        return Footprint(name, tuple(map(dbu, bounds)), tuple(map(dbu, origin)), angle, dbu(clearance))

    blocks = (footprint('ldo', (0, 0, 110, 100), (85, 200), clearance=8),
              footprint('converter', (0, 0, 135, 75), (350, 315), ROTATIONS[1], 8),
              footprint('sram_controller', (0, 0, 92, 54), (285, 115), clearance=6),
              footprint('sram_macro', (0, 0, 95, 90), (415, 100), clearance=5))
    channels = (footprint('sram_clock_and_bus', (0, 0, 25, 55), (385, 115)),
                footprint('ldo_feed_and_return', (0, 0, 60, 35), (205, 215)),
                footprint('analog_pin_access', (0, 0, 90, 10), (267, 459)),
                footprint('io_shifter_and_output_access', (0, 0, 24, 230), (465, 210)))
    pads, signals = reference_signals()
    power, rails, segments, loads, reg = reference_power()
    return DiePlan(frame.pitch, center, pads + power, signals, (), blocks, channels, frame.dbu(10_000),
                   rails, segments, loads, reg, reference_cdl())


def shared_reset(plan, *, bridge=False):
    high, low = 'controller_reset', 'converter_rst_n'
    pads = tuple(pad for pad in plan.pads if pad.name != low)
    signals = tuple(replace(signal, plate=high, net=low if bridge else high)
                    if signal.plate == low else signal for signal in plan.signals)
    inverters = (Inverter('reset_inverter', high, low),) if bridge else ()
    return replace(plan, pads=pads, signals=signals, inverters=inverters)


def negative_controls(plan, die):
    """Make isolated faults without changing the reference plan."""
    bad_bounds = (plan.blocks[0], replace(plan.blocks[1], origin=plan.blocks[0].origin, orientation=ROTATIONS[0]),
                  *plan.blocks[2:])
    backdrive = Pad('core_backdrive', 'south', 'feed', 'VREG1', 'core', 'feed')
    rail = plan.rails['VREG1']
    driven = replace(rail, drivers=(*rail.drivers, Driver('external', (backdrive.name,))))
    blocked_feed = tuple(replace(s, resistance_ohm=200) if s.end == 'core_trunk' else s for s in plan.segments)
    ldo = plan.cdl[0]
    cards = '\n'.join(f'Mpass{i} OUT ctrl IN IN pfet_core W=2u L=50n' for i in range(101))
    bad_cdl = expected_mos(ldo.instance, cards, 'deliberate 101-MOS CDL', **ldo.ports)
    return (
        ('pad_overflow', 'PAD_CAPACITY', replace(plan, die_dbu=(die[0] - plan.pitch_dbu, die[1]))),
        ('block_overlap', 'CORE_CLEARANCE', replace(plan, blocks=bad_bounds)),
        ('reset_polarity', 'SIGNAL_POLARITY', shared_reset(plan)),
        ('ldo_backdrive', 'SUPPLY_DRIVER', replace(plan, pads=(*plan.pads, backdrive),
                                                   rails=plan.rails | {'VREG1': driven})),
        ('excessive_drop', 'SUPPLY_ENVELOPE', replace(plan, segments=blocked_feed)),
        ('parallel_101', 'LVS_MULTIPLICITY', replace(plan, cdl=(bad_cdl, *plan.cdl[1:]))),
    )


def run():
    plan = reference_plan()
    report = preflight(plan)
    results = {}
    for name, expected, changed in negative_controls(plan, report['floorplan']['die_dbu']):
        try:
            preflight(changed)
        except PreflightError as error:
            if error.code != expected:
                raise PreflightError('NEGATIVE_CONTROL', f'{name} wanted {expected}, got {error}') from error
            results[name] = dict(code=error.code, diagnostic=str(error))
            if error.report is not None:
                results[name]['report'] = error.report
        else:
            raise PreflightError('NEGATIVE_CONTROL', f'{name} passed unexpectedly')
    frame = Frame()
    report.update(reference='Provisional one-die plan with project values for geometry and DC budgeting',
                  assumptions=['One-pitch frame and plate centers from the current IO geometry',
                               'Placed rectangles reserve area for future block layouts and routes',
                               'Assigned radial paths and a DC regulator referenced to its local return',
                               'Dynamic regulation, capacitive and switching transients require measured handoffs'],
                  workload=('Concurrent peak SRAM, converter and IO activity, '
                            'with each current also bounded down to zero'),
                  dbu_um=float(frame.inputs.dbu_nm / 1000), negative_controls=results)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / 'report.json'
    try:
        report = run()
    except PreflightError as error:
        path.write_text(json.dumps(dict(status='fail', diagnostic=str(error), report=error.report), indent=2) + '\n',
                        encoding='utf-8')
        parser.exit(1, f'{error}\n')
    path.write_text(json.dumps(dict(status='pass', **report), indent=2, sort_keys=True) + '\n', encoding='utf-8')
    width, height = (value * report['dbu_um'] for value in report['floorplan']['die_dbu'])
    print(f'v2.0 preflight passed for {width:g} x {height:g} um; '
          f'{len(report["negative_controls"])}/6 negative controls')
    print(path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
