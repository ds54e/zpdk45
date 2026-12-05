# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Validate a cyclic IO placement and resolve the pins before writing views.

Slots run clockwise. A placement starts at its named slot and may cover
multiple pitches. The origin of slot numbering can be anywhere on the ring.
Rotations are counterclockwise quarter turns of the shared frame.
"""
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import re

from .catalog import BANKS, CELLS, RING_MODES, Bank, Direction, Kind, OrientedRail, Terminal
from .frame import CORE_METAL, Frame

_NAME = r'[A-Za-z][A-Za-z0-9_]*'
_ATTACHED_PIN = rf'{_NAME}(?:\.{_NAME}(?:\[[0-9]+\])?)?'


@dataclass(frozen=True)
class Slot:
    bank: Bank | None  # None reserves one pitch for a breaker.
    corner: bool = False


@dataclass(frozen=True)
class Placement:
    slot: int
    instance: str
    master: str
    turn: int
    pin_nets: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Shifter:
    instance: str
    master: str
    pin_nets: Mapping[str, str]


@dataclass(frozen=True)
class SignalPin:
    """One signal pin on an attached block, with direction relative to the block."""

    pin: str
    bank: Bank
    direction: Direction
    net: str


@dataclass(frozen=True)
class RingPlan:
    slots: Iterable[Slot]
    placements: Iterable[Placement]
    powered_banks: frozenset[Bank]
    shifters: Iterable[Shifter] = ()
    attached_pins: Iterable[SignalPin] = ()
    fixture_ties: Iterable[tuple[str, str]] = ()


@dataclass(frozen=True)
class PinBinding:
    terminal: Terminal
    net: str


@dataclass(frozen=True)
class ResolvedCell:
    instance: str
    master: str
    pins: tuple[PinBinding, ...]  # CDL order.
    slot: int | None = None
    turn: int | None = None
    rails: tuple[OrientedRail, ...] = ()


@dataclass(frozen=True)
class ResolvedRing:
    slots: tuple[Slot, ...]
    cells: tuple[ResolvedCell, ...]
    attached_pins: tuple[SignalPin, ...]
    fixture_ties: tuple[tuple[str, str], ...]
    powered_banks: frozenset[Bank]


def _mode_and_boundaries(slots, powered_banks):
    if not slots:
        raise ValueError('The ring requires perimeter slots')
    for i, slot in enumerate(slots):
        if (not isinstance(slot, Slot) or type(slot.corner) is not bool
                or (slot.bank is not None and not isinstance(slot.bank, Bank))):
            raise ValueError(f'Invalid bank or corner at slot {i}: {slot!r}')
        if slot.corner and slot.bank is None:
            raise ValueError(f'Slot {i}: a breaker requires a straight pitch')
    active = frozenset(slot.bank for slot in slots if slot.bank is not None)
    mode = RING_MODES.get(active)
    if mode is None:
        raise ValueError(f'Unsupported banks in the ring: {sorted(bank.value for bank in active)}')
    if not isinstance(powered_banks, frozenset) or powered_banks not in mode.powered_states:
        raise ValueError(f'Unsupported powered banks {powered_banks!r}; '
                         f'enable {", ".join(sorted(bank.value for bank in mode.banks))}')

    boundaries = {}
    for i, slot in enumerate(slots):
        j = (i + 1) % len(slots)
        following = slots[j].bank
        if slot.bank is None:
            k = (i - 1) % len(slots)
            previous = slots[k].bank
            if previous is None or following is None or previous == following:
                raise ValueError(f'Breaker at slot {i} must separate different banks at slots {k} and {j}')
            boundaries[i] = (previous, following)
        elif following is not None and slot.bank != following:
            raise ValueError(f'Missing breaker between slots {i} and {j}')
    if len(boundaries) != mode.boundaries:
        raise ValueError(f'Expected {mode.boundaries} breaker slots, found {list(boundaries)}')
    return mode, boundaries


def _check_fixture_ties(ties, allowed):
    seen = set()
    for tie in ties:
        if (not isinstance(tie, tuple) or len(tie) != 2
                or any(not isinstance(net, str) for net in tie)):
            raise ValueError(f'Invalid external fixture tie {tie!r}')
        pair = frozenset(tie)
        if pair not in allowed or pair in seen:
            raise ValueError(f'Unexpected external fixture tie {tie!r}')
        seen.add(pair)
    if seen != allowed:
        missing = [sorted(pair) for pair in allowed - seen]
        raise ValueError(f'Missing external fixture tie for {missing}')


class _Bindings:
    def __init__(self, mode):
        self.instances = set()
        self.digital = defaultdict(list)
        self.plates = {}
        self.rails = {net.lower(): net for bank in mode.banks for net in BANKS[bank].rails}
        self.spelling = dict(self.rails)

    def _net(self, pin, net):
        if not isinstance(net, str) or not re.fullmatch(_NAME, net):
            raise ValueError(f'{pin}: invalid net name {net!r}')
        previous = self.spelling.setdefault(net.lower(), net)
        if previous != net:
            raise ValueError(f'{pin}: net {net} conflicts with spelling {previous}')

    def add_cell(self, cell, spec):
        instance = cell.instance
        if not isinstance(instance, str) or not re.fullmatch(_NAME, instance):
            raise ValueError(f'Invalid instance name {instance!r}')
        key = instance.lower()
        if key in self.instances:
            raise ValueError(f'Duplicate instance {instance}')
        self.instances.add(key)
        if not isinstance(cell.pin_nets, Mapping):
            raise ValueError(f'{instance}: pin_nets must map pins to nets')
        for pin in cell.pin_nets:
            if pin not in spec.pin_order:
                raise ValueError(f'{instance}.{pin}: unknown pin on {cell.master}')

        pins = []
        for terminal in spec.terminals:
            pin = f'{instance}.{terminal.name}'
            net = cell.pin_nets.get(terminal.name, terminal.rail)
            if terminal.rail is not None and net != terminal.rail:
                raise ValueError(f'{pin}: expected {terminal.rail}, got {net!r}')
            self._net(pin, net)
            if terminal.rail is None:
                if net.lower() in self.rails:
                    raise ValueError(f'{pin}: net {net} is reserved for a ring rail')
                if terminal.name == spec.plate:
                    self._plate(pin, terminal, net)
                else:
                    self.digital[net].append(SignalPin(pin, terminal.bank, terminal.direction, net))
            pins.append(PinBinding(terminal, net))
        return tuple(pins)

    def _plate(self, pin, terminal, net):
        previous, term = self.plates.setdefault(net, (pin, terminal))
        # Legacy independent core feeds may share a net with another feed
        # of the same role, as in the released assembler.
        if previous != pin and (terminal.use == 'SIGNAL' or term != terminal):
            raise ValueError(f'{pin}: plate net {net} already used by {previous}')

    def add_attached(self, pins, mode):
        seen = set()
        for endpoint in pins:
            if not isinstance(endpoint, SignalPin):
                raise ValueError(f'Invalid attached pin {endpoint!r}')
            pin = endpoint.pin
            if not isinstance(pin, str) or not re.fullmatch(_ATTACHED_PIN, pin):
                raise ValueError(f'Invalid attached pin name {pin!r}')
            key = pin.lower()
            if key in seen or key.split('.')[0] in self.instances:
                raise ValueError(f'{pin}: attached pin conflicts with another endpoint or instance')
            seen.add(key)
            if not isinstance(endpoint.bank, Bank) or endpoint.bank not in mode.banks:
                raise ValueError(f'{pin}: invalid signal bank {endpoint.bank!r}')
            if not isinstance(endpoint.direction, Direction) or endpoint.direction == Direction.INOUT:
                raise ValueError(f'{pin}: expected an input or output direction')
            self._net(pin, endpoint.net)
            if endpoint.net.lower() in self.rails:
                raise ValueError(f'{pin}: net {endpoint.net} is reserved for a ring rail')
            if endpoint.net in self.plates:
                plate, terminal = self.plates[endpoint.net]
                # An analog plate shares its conductor with the core contact.
                if terminal.use != 'SIGNAL' or CORE_METAL not in terminal.contacts:
                    raise ValueError(f'{pin}: net {endpoint.net} already serves plate {plate}')
                if terminal.bank != endpoint.bank or endpoint.direction != Direction.INPUT:
                    raise ValueError(f'{pin} ({endpoint.bank.value}): analog plate {plate} '
                                     f'on net {endpoint.net} requires a {terminal.bank.value} bank input')
                continue
            self.digital[endpoint.net].append(endpoint)

    def check_signals(self):
        for net, pins in self.digital.items():
            if net in self.plates:
                raise ValueError(f'{pins[0].pin}: net {net} already serves plate {self.plates[net][0]}')
            drivers = [pin for pin in pins if pin.direction == Direction.OUTPUT]
            first = drivers[0] if len(drivers) == 1 else pins[0]
            other = next((pin for pin in pins if pin.bank != first.bank), None)
            if other is not None:
                shift = ('UP' if first.bank == Bank.CORE else 'DOWN') if len(drivers) == 1 else 'UP or DOWN'
                raise ValueError(f'{first.pin} ({first.bank.value}) and {other.pin} ({other.bank.value}) '
                                 f'on net {net}: digital crossing requires an explicit {shift} shifter')
            if len(drivers) != 1 or len(pins) < 2:
                names = ', '.join(pin.pin for pin in pins)
                raise ValueError(f'{net}: expected one digital driver and at least one load on {names}')


def _spec(master, location):
    if not isinstance(master, str) or master not in CELLS:
        raise ValueError(f'{location}: unknown IO master {master!r}')
    return CELLS[master]


def _place(slots, placements, boundaries, frame, bindings):
    occupied = [None] * len(slots)
    cells = {}
    feeds = defaultdict(set)
    corners, straights = Counter(), Counter()
    for placement in placements:
        if not isinstance(placement, Placement):
            raise ValueError(f'Invalid perimeter placement {placement!r}')
        i = placement.slot
        label = f'{placement.instance} at slot {i}'
        if type(i) is not int or not 0 <= i < len(slots):
            raise ValueError(f'{label}: invalid slot index')
        if type(placement.turn) is not int or not 0 <= placement.turn < 4:
            raise ValueError(f'{label}: invalid rotation {placement.turn!r}')
        spec = _spec(placement.master, label)
        if spec.kind == Kind.SHIFTER:
            raise ValueError(f'{label}: place shifters inside the ring')
        if spec.kind == Kind.BREAKER and boundaries.get(i) != spec.banks:
            raise ValueError(f'{label}: wrong breaker for banks at slots '
                             f'{(i - 1) % len(slots)} and {(i + 1) % len(slots)}')

        span = tuple((i + offset) % len(slots) for offset in range(spec.pitches))
        for j in span:
            slot = slots[j]
            if spec.kind != Kind.BREAKER and (slot.bank is None or (slot.bank,) != spec.banks):
                required = 'a breaker' if slot.bank is None else f'the {slot.bank.value} bank'
                raise ValueError(f'{label}: spans slot {j}, which requires {required}')
            if slot.corner != (spec.kind == Kind.CORNER):
                raise ValueError(f'{label}: incompatible corner placement at slot {j}')
        for j in span:
            if occupied[j] is not None:
                raise ValueError(f'{label}: overlaps {occupied[j]} at slot {j}')
            occupied[j] = placement.instance

        pins = bindings.add_cell(placement, spec)
        cells[i] = ResolvedCell(placement.instance, placement.master, pins, i, placement.turn,
                                spec.oriented_rails(frame, placement.turn))
        if spec.feeds:
            feeds[spec.banks[0]].add(spec.feeds)
        counts = corners if spec.kind == Kind.CORNER else straights
        counts[placement.turn] += spec.pitches

    for i, instance in enumerate(occupied):
        if instance is None:
            if i in boundaries:
                raise ValueError(f'Missing breaker at slot {i} between slots '
                                 f'{(i - 1) % len(slots)} and {(i + 1) % len(slots)}')
            raise ValueError(f'Unoccupied slot {i}')
    perimeter = tuple(cells[i] for i in sorted(cells))
    _check_joins(perimeter, len(slots))
    if any(corners[turn] != 1 or not straights[turn] for turn in range(4)):
        raise ValueError('Expected one corner and a straight side at each of the four rotations')
    if any(straights[turn] != straights[turn + 2] for turn in range(2)):
        raise ValueError('Opposite ring sides must cover equal numbers of straight slots')

    for bank, bank_spec in BANKS.items():
        component = [i for i, slot in enumerate(slots) if slot.bank == bank]
        if component:
            for rail in bank_spec.rails:
                if rail not in feeds[bank]:
                    raise ValueError(f'Missing {rail} feed for {bank.value} bank at slots {component}')
    return perimeter


def _check_joins(perimeter, slot_count):
    for left, right in zip(perimeter, perimeter[1:] + perimeter[:1], strict=True):
        left_nets = {p.terminal.name: p.net for p in left.pins}
        right_nets = {p.terminal.name: p.net for p in right.pins}
        for outgoing, incoming in zip(left.rails[2:], right.rails[:2], strict=True):
            if (outgoing.edge.rotate(2) != incoming.edge or outgoing.span != incoming.span
                    or outgoing.track != incoming.track or outgoing.layer != incoming.layer
                    or left_nets[outgoing.pin] != right_nets[incoming.pin]):
                i = (right.slot - 1) % slot_count
                raise ValueError(f'Rail mismatch between slots {i} and {right.slot}: '
                                 f'{left.instance}.{outgoing.pin} and {right.instance}.{incoming.pin}')


def validate_ring(plan, *, frame=None):
    """Return a fully bound ring or raise ValueError before any view is written."""
    slots = tuple(plan.slots)
    placements = tuple(plan.placements)
    shifter_placements = tuple(plan.shifters)
    attached_pins = tuple(plan.attached_pins)
    fixture_ties = tuple(plan.fixture_ties)
    powered_banks = plan.powered_banks
    mode, boundaries = _mode_and_boundaries(slots, powered_banks)
    _check_fixture_ties(fixture_ties, mode.fixture_ties)
    bindings = _Bindings(mode)
    perimeter = _place(slots, placements, boundaries, Frame() if frame is None else frame, bindings)
    shifters = []
    for shifter in shifter_placements:
        if not isinstance(shifter, Shifter):
            raise ValueError(f'Invalid shifter placement {shifter!r}')
        spec = _spec(shifter.master, shifter.instance)
        if spec.kind != Kind.SHIFTER or not set(spec.banks) <= mode.banks:
            raise ValueError(f'{shifter.instance}: {shifter.master} is unavailable for this crossing')
        pins = bindings.add_cell(shifter, spec)
        shifters.append(ResolvedCell(shifter.instance, shifter.master, pins))
    bindings.add_attached(attached_pins, mode)
    bindings.check_signals()
    return ResolvedRing(slots, perimeter + tuple(shifters), attached_pins, fixture_ties, powered_banks)


def emit_ring(plan, writer, *, frame=None):
    """Pass a validated ring to a view writer."""
    return writer(validate_ring(plan, frame=frame))
