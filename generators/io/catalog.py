# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Electrical and placement contracts for released and proposed IO cells."""
from dataclasses import dataclass
from enum import Enum, StrEnum
from types import MappingProxyType

from .frame import CORE_METAL, CORE_SUPPLIES, PAD_METAL, PITCH_NM, RAIL_METAL, SUPPLIES


class Bank(Enum):
    LEGACY = 'legacy'
    CORE = 'core'
    IO = 'io'


@dataclass(frozen=True)
class ElectricalLimits:
    """Limits awaiting approval for two-bank operation."""

    supply_v: tuple[float, float] | None = None
    return_v: tuple[float, float] | None = None
    vil_max_v: float | None = None
    vih_min_v: float | None = None
    vol_max_v: float | None = None
    voh_min_v: float | None = None
    clamp_current_a: tuple[float, float] | None = None


@dataclass(frozen=True)
class BankSpec:
    rails: tuple[str, str]  # Inner return, then outer supply, as in Frame.
    nominal_supply_v: float
    nominal_return_v: float = 0.0  # Relative to the common external reference.
    limits: ElectricalLimits = ElectricalLimits()


BANKS = MappingProxyType({
    Bank.LEGACY: BankSpec(SUPPLIES, 1.0),
    Bank.CORE: BankSpec(('VSSC', 'VDDC'), 1.0),
    Bank.IO: BankSpec(('VSSIO', 'VDDIO'), 1.8),
})


@dataclass(frozen=True)
class RingMode:
    banks: frozenset[Bank]
    boundaries: int
    powered_states: frozenset[frozenset[Bank]]  # Steady states, at nominal supplies.
    fixture_ties: frozenset[frozenset[str]] = frozenset()


_LEGACY = frozenset({Bank.LEGACY})
_DUAL = frozenset({Bank.CORE, Bank.IO})
RING_MODES = MappingProxyType({
    _LEGACY: RingMode(_LEGACY, 0, frozenset({_LEGACY})),
    _DUAL: RingMode(_DUAL, 2, frozenset({_DUAL}), frozenset({
        frozenset(BANKS[bank].rails[0] for bank in _DUAL),
    })),
})


class Direction(StrEnum):
    INPUT = 'INPUT'
    OUTPUT = 'OUTPUT'
    INOUT = 'INOUT'


class Kind(Enum):
    PAD = 'pad'
    FILLER = 'filler'
    CORNER = 'corner'
    BREAKER = 'breaker'
    RAIL_CLAMP = 'rail-clamp site'
    SHIFTER = 'shifter'


class Edge(StrEnum):
    EAST = 'E'
    NORTH = 'N'
    WEST = 'W'
    SOUTH = 'S'

    def rotate(self, turn):
        edges = tuple(Edge)
        return edges[(edges.index(self) + turn) % len(edges)]


@dataclass(frozen=True)
class Terminal:
    name: str
    bank: Bank
    direction: Direction = Direction.INOUT
    use: str = 'SIGNAL'
    rail: str | None = None  # Required net for perimeter and shifter rails.
    contacts: tuple[str, ...] = ()


@dataclass(frozen=True)
class OrientedRail:
    pin: str
    track: str
    edge: Edge
    span: tuple[int, int]
    layer: str = RAIL_METAL


@dataclass(frozen=True)
class RailEnd:
    pin: str
    track: str  # Frame rail name, regardless of the electrical bank.
    edge: Edge

    def oriented(self, frame, pitches, turn):
        """Translate the Frame edge to an oriented outline with origin (0, 0)."""
        width, height = pitches * frame.pitch, frame.pitch
        if self.edge == Edge.SOUTH:  # The incoming corner leg.
            (lo, _, hi, _), = (box for box in frame.rail_boxes(self.track, width, corner=True)
                              if box[1] == 0)
            points = ((lo, 0), (hi, 0))
        else:
            x = 0 if self.edge == Edge.WEST else width
            lo = frame.rail_y[self.track]
            points = ((x, lo), (x, lo + frame.rail_width))

        def rotate(x, y):
            return ((x, y), (height - y, x), (width - x, height - y), (y, width - x))[turn]

        edge = self.edge.rotate(turn)
        axis = int(edge in (Edge.WEST, Edge.EAST))
        a, b = (rotate(*p)[axis] for p in points)
        return OrientedRail(self.pin, self.track, edge, (min(a, b), max(a, b)))


@dataclass(frozen=True)
class DiodeClamp:
    kind: str  # Device contract name.
    anode: str
    cathode: str
    simulated: bool  # Present in the simulated netlist as a low-current placeholder.


@dataclass(frozen=True)
class RailClampSite:
    """Reserved endpoints for a future clamp circuit."""
    return_pin: str
    supply_pin: str


@dataclass(frozen=True)
class CellSpec:
    kind: Kind
    banks: tuple[Bank, ...]  # Incoming to outgoing for breakers and shifters.
    pitches: int
    terminals: tuple[Terminal, ...]  # CDL order, including rails.
    rail_ends: tuple[RailEnd, ...] = ()
    plate: str | None = None
    feeds: str | None = None
    clamps: tuple[DiodeClamp | RailClampSite, ...] = ()
    non_inverting: bool | None = None
    timing_eligible: bool = False  # Target for timing arc characterization.
    timing_measured: bool = False  # Characterized timing arcs are available.

    @property
    def pin_order(self):
        return tuple(pin.name for pin in self.terminals)

    @property
    def pitch_nm(self):
        return PITCH_NM

    def terminal(self, name):
        return next(pin for pin in self.terminals if pin.name == name)

    def oriented_rails(self, frame, turn):
        return tuple(end.oriented(frame, self.pitches, turn) for end in self.rail_ends)


def _rail_pins(bank, *, suffix='', core=False, plate=None, on_ring=True):
    return tuple(
        Terminal(net + suffix, bank, use=use, rail=net, contacts=(
            ((RAIL_METAL,) if on_ring else ()) + ((CORE_METAL,) if core else ())
            + ((PAD_METAL,) if net == plate else ())))
        for net, use in zip(BANKS[bank].rails, ('GROUND', 'POWER'), strict=True))


def _rail_ends(pins, edge):
    return tuple(RailEnd(pin.name, track, edge)
                 for pin, track in zip(pins, SUPPLIES, strict=True))


def _perimeter(bank, kind, *, pitches=1, signals=(), plate=None, feeds=None, clamps=(),
               rails_to_core=True, timing_eligible=False):
    rails = _rail_pins(bank, core=kind == Kind.PAD and rails_to_core, plate=plate)
    incoming = Edge.SOUTH if kind == Kind.CORNER else Edge.WEST
    return CellSpec(kind, (bank,), pitches, rails + signals,
                    _rail_ends(rails, incoming) + _rail_ends(rails, Edge.EAST),
                    plate, feeds, clamps, timing_eligible=timing_eligible)


def _diodes(bank, plate):
    ret, supply = BANKS[bank].rails
    simulated = bank == Bank.LEGACY
    return (DiodeClamp('dio_np', ret, plate, simulated),
            DiodeClamp('dio_pn', plate, supply, simulated))


def _analog_pad(bank):
    pin = Terminal('ANA', bank, contacts=(CORE_METAL, PAD_METAL))
    return _perimeter(bank, Kind.PAD, signals=(pin,), plate=pin.name,
                      clamps=_diodes(bank, pin.name))


def _signal_pads(bank, suffix):
    for name, plate_direction, core_pins in (
        ('IO_IN', Direction.INPUT, (('Y', Direction.OUTPUT),)),
        ('IO_OUT', Direction.OUTPUT, (('A', Direction.INPUT),)),
        ('IO_BIDIR', Direction.INOUT, (('A', Direction.INPUT), ('OE', Direction.INPUT),
                                       ('Y', Direction.OUTPUT))),
    ):
        pins = (Terminal('PAD', bank, plate_direction, contacts=(PAD_METAL,)),) + tuple(
            Terminal(pin, bank, direction, contacts=(CORE_METAL,)) for pin, direction in core_pins)
        yield name + suffix, _perimeter(bank, Kind.PAD, signals=pins, plate='PAD',
                                        clamps=_diodes(bank, 'PAD'),
                                        timing_eligible=bank != Bank.LEGACY)


def _bank_cells(bank, suffix):
    for net in reversed(BANKS[bank].rails):
        yield 'IO_' + net, _perimeter(bank, Kind.PAD, plate=net, feeds=net)
    yield 'IO_ANA' + suffix, _analog_pad(bank)
    yield 'IO_CORNER' + suffix, _perimeter(bank, Kind.CORNER)
    for pitches in (1, 5):
        yield f'IO_FILL_{pitches}' + suffix, _perimeter(bank, Kind.FILLER, pitches=pitches)
    yield from _signal_pads(bank, suffix)


def _breaker(incoming, outgoing):
    left = _rail_pins(incoming, suffix='_L')
    right = _rail_pins(outgoing, suffix='_R')
    return CellSpec(Kind.BREAKER, (incoming, outgoing), 1, left + right,
                    _rail_ends(left, Edge.WEST) + _rail_ends(right, Edge.EAST))


def _shift(source, target):
    supplies = tuple(pin for bank in (Bank.CORE, Bank.IO)
                     for pin in _rail_pins(bank, core=True, on_ring=False))
    pins = (Terminal('A', source, Direction.INPUT, contacts=(CORE_METAL,)),
            Terminal('Y', target, Direction.OUTPUT, contacts=(CORE_METAL,)))
    return CellSpec(Kind.SHIFTER, (source, target), 0, supplies + pins,
                    non_inverting=True, timing_eligible=True)


LEGACY_CELLS = MappingProxyType({
    **{f'IO_{net}': _perimeter(Bank.LEGACY, Kind.PAD, plate=net, feeds=net)
       for net in reversed(SUPPLIES)},
    **{f'IO_{net}': _perimeter(Bank.LEGACY, Kind.PAD, plate=net, rails_to_core=False, signals=(
        Terminal(net, Bank.LEGACY, use=use, contacts=(CORE_METAL, PAD_METAL)),))
       for net, use in zip(CORE_SUPPLIES, ('GROUND', 'POWER'), strict=True)},
    'IO_ANA': _analog_pad(Bank.LEGACY),
    'IO_CORNER': _perimeter(Bank.LEGACY, Kind.CORNER),
    'IO_FILL_1': _perimeter(Bank.LEGACY, Kind.FILLER),
    'IO_FILL_5': _perimeter(Bank.LEGACY, Kind.FILLER, pitches=5),
    **dict(_signal_pads(Bank.LEGACY, '')),
})

CELLS = MappingProxyType({
    **LEGACY_CELLS,
    **dict(_bank_cells(Bank.CORE, '_C')),
    **dict(_bank_cells(Bank.IO, '_IO')),
    'IO_BREAK_C_IO': _breaker(Bank.CORE, Bank.IO),
    'IO_BREAK_IO_C': _breaker(Bank.IO, Bank.CORE),
    'IO_RAIL_CLAMP_C': _perimeter(Bank.CORE, Kind.RAIL_CLAMP, clamps=(
        RailClampSite(*BANKS[Bank.CORE].rails),)),
    'IO_RAIL_CLAMP_IO': _perimeter(Bank.IO, Kind.RAIL_CLAMP, clamps=(
        RailClampSite(*BANKS[Bank.IO].rails),)),
    'IO_UP': _shift(Bank.CORE, Bank.IO),
    'IO_DOWN': _shift(Bank.IO, Bank.CORE),
})
