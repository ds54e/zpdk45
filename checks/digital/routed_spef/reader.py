# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent line reader for the routed SPEF subset used by the check."""

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
import math
import re

from tools.strict_io import parse_strict_json

# Parse the emitted syntax directly, without using the writer's name codec or
# converting through its numerical representation.
_COMPONENT = r'(?:[A-Za-z_]|\\\$)(?:[A-Za-z0-9_]|\\[.$+\-])*(?:\[(?:0|[1-9][0-9]*)\])?'
_PATH = _COMPONENT + rf'(?:/{_COMPONENT})*'
_INTERNAL = r'[1-9][0-9]*'
_NUMBER = r'(?:[0-9]+(?:\.[0-9]+)?)(?:e[+-]?[0-9]+)?'
_IDENTITY = '// ZPDK45_ROUTED '


def _name(raw, syntax):
    if not re.fullmatch(syntax, raw, re.ASCII):
        raise ValueError(f'Invalid SPEF name {raw!r}')
    return re.sub(r'\\(.)', r'\1', raw)


def _node(raw):
    name = _name(raw, rf'(?:{_COMPONENT}|{_PATH}:(?:{_COMPONENT}|{_INTERNAL}))')
    base, sep, suffix = name.partition(':')
    return f'{base}/{suffix}' if sep and not suffix.isdecimal() else name


def _amount(raw, *, zero=False):
    if not re.fullmatch(_NUMBER, raw):
        raise ValueError(f'Invalid SPEF element value {raw!r}')
    amount = Decimal(raw)
    if (not math.isfinite(float(amount)) or (amount and float(amount) == 0)
            or (not amount and not zero)):
        raise ValueError(f'Invalid SPEF element value {raw!r}')
    return amount


@dataclass
class Wire:
    total: Decimal
    terminals: dict[str, tuple[str, ...]] = field(default_factory=dict)
    ground: dict[str, Decimal] = field(default_factory=dict)
    mutual: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    resistors: list[tuple[str, str, Decimal]] = field(default_factory=list)
    nodes: set[str] = field(default_factory=set)


@dataclass
class Readback:
    design: str
    ports: dict[str, str]
    wires: dict[str, Wire]
    identity: dict
    mutual: dict[tuple[str, str], Decimal]


class _Rows:
    def __init__(self, text):
        if not text.isascii():
            raise ValueError('Expected ASCII SPEF')
        self.rows = iter(line for line in text.splitlines() if line)
        self.row = next(self.rows, None)

    def take(self):
        if self.row is None:
            raise ValueError('Unexpected end of SPEF')
        previous, self.row = self.row, next(self.rows, None)
        return previous

    def require(self, expected, *, error='SPEF syntax'):
        actual = self.take()
        if actual != expected:
            raise ValueError(f'{error}: expected {expected}, found {actual}')

    def records(self, stop):
        while self.row is not None and self.row != stop:
            yield self.take().split()
        self.require(stop)


def _unique(target, key, value, error):
    if key in target:
        raise ValueError(f'{error}: {key}')
    target[key] = value


def _numbered(rows):
    for index, fields in enumerate(rows, 1):
        if fields[0] != str(index):
            raise ValueError(f'Invalid SPEF element index, expected {index}')
        yield fields[1:]


def _read_wire(rows, total):
    wire = Wire(_amount(total, zero=True).scaleb(-15))
    rows.require('*CONN')
    for kind, raw, direction, *device in rows.records('*CAP'):
        if direction not in ('I', 'O', 'B'):
            raise ValueError(f'Invalid SPEF terminal direction at {raw}')
        if kind == '*I' and len(device) == 2 and device[0] == '*D':
            _name(raw, rf'{_PATH}:{_COMPONENT}')
            attributes = (direction, _name(device[1], _COMPONENT))
        elif kind == '*P' and not device:
            _name(raw, _COMPONENT)
            attributes = (direction,)
        else:
            raise ValueError(f'Invalid SPEF connection at {raw}')
        _unique(wire.terminals, _node(raw), attributes, 'Duplicate terminal name')
    for first, *other, value in _numbered(rows.records('*RES')):
        amount = _amount(value).scaleb(-15)
        if not other:
            _unique(wire.ground, _node(first), amount, 'Duplicate ground capacitor')
        elif len(other) == 1:
            pair = _node(first), _node(other[0])
            if pair[::-1] in wire.mutual:
                raise ValueError(f'Duplicate physical mutual in one section: {pair}')
            _unique(wire.mutual, pair, amount, 'Duplicate physical mutual in one section')
        else:
            raise ValueError('Invalid SPEF capacitance row')
    for a, b, value in _numbered(rows.records('*END')):
        wire.resistors.append((*sorted((_node(a), _node(b))), _amount(value, zero=True)))
    return wire


def read_spef(text, *, inventory=None):
    """Read routed SPEF, using the inventory to verify ports on excluded nets."""
    rows = _Rows(text)
    rows.require('*SPEF "IEEE 1481-1998"')
    design = re.fullmatch(r'\*DESIGN "([A-Za-z_][A-Za-z0-9_]*)"', rows.take())
    if design is None:
        raise ValueError('Invalid SPEF DESIGN name')
    for line in (
        '*DATE ""', '*VENDOR "ZPDK45"', '*PROGRAM "ZPDK45"', '*VERSION "1"',
        '*DESIGN_FLOW "PIN_CAP NONE"', '*DIVIDER /', '*DELIMITER :', '*BUS_DELIMITER [ ]',
    ):
        rows.require(line)
    for line in ('*T_UNIT 1 PS', '*C_UNIT 1 FF', '*R_UNIT 1 OHM', '*L_UNIT 1 HENRY'):
        rows.require(line, error='SPEF unit error')
    metadata = rows.take()
    if not metadata.startswith(_IDENTITY):
        raise ValueError('Missing SPEF identity')
    identity = parse_strict_json(metadata[len(_IDENTITY):].encode('ascii'), 'Routed SPEF identity')
    if not isinstance(identity, dict):
        raise ValueError('Routed SPEF identity must be a JSON object')

    ports, wires = {}, {}
    if rows.row == '*PORTS':
        rows.take()
        while rows.row is not None and not rows.row.startswith('*D_NET '):
            raw, direction = rows.take().split()
            if direction not in ('I', 'O', 'B'):
                raise ValueError(f'Invalid SPEF port direction at {raw}')
            _unique(ports, _name(raw, _COMPONENT), direction, 'Duplicate port name')
        if not ports:
            raise ValueError('Empty SPEF PORTS section')
    while rows.row is not None:
        keyword, raw_net, total = rows.take().split()
        if keyword != '*D_NET':
            raise ValueError(f'Expected SPEF net section, found {keyword}')
        net = _name(raw_net, _PATH)
        _unique(wires, net, _read_wire(rows, total), 'Duplicate net name')
    if not wires:
        raise ValueError('Routed SPEF requires at least one included net')
    _check_ports(ports, wires, identity, inventory=inventory)
    return Readback(design[1], ports, wires, identity, _audit_wires(wires))


def _check_ports(ports, wires, identity, *, inventory=None):
    connected = set()
    for wire in wires.values():
        for pin, attributes in wire.terminals.items():
            if len(attributes) != 1:
                continue
            direction, = attributes
            if pin not in ports:
                raise ValueError(f'Missing SPEF *PORTS declaration for {pin}')
            if ports[pin] != direction:
                raise ValueError(f'Conflicting SPEF port direction for {pin}: {ports[pin]} versus {direction}')
            connected.add(pin)
    unused = ports.keys() - connected
    if inventory is not None:
        expected = {pin.name: pin.direction for net in inventory.nets.values()
                    if net.kind == 'pg' or len(net.terminals) == 1
                    for pin in net.terminals if pin.master is None}
        missing = expected.keys() - unused
        if missing:
            raise ValueError(f'Missing SPEF *PORTS declarations on excluded nets: {sorted(missing)}')
        for pin, direction in expected.items():
            if ports[pin] != direction:
                raise ValueError(f'Conflicting SPEF port direction for {pin}: {ports[pin]} versus {direction}')
        unexpected = unused - expected.keys()
    else:
        unexpected = unused & wires.keys()
        exclusions, kinds = identity.get('exclusions'), identity.get('nets')
        excluded = {}
        if isinstance(exclusions, dict) and isinstance(kinds, dict):
            for name in exclusions.keys() - wires.keys():
                kind, reason = kinds.get(name), exclusions[name]
                if ((kind == 'pg' and reason == 'power-ground')
                        or (kind in ('signal', 'clock') and reason == 'one-terminal-stub')):
                    excluded[name] = kind
        # Version 1 records excluded nets without identifying their ports. In a
        # standalone read, each excluded stub can explain at most one unused port.
        # An excluded power/ground net can have any number of ports.
        if 'pg' not in excluded.values() and len(unused) > len(excluded):
            unexpected = unused
    if unexpected:
        raise ValueError(f'Net coverage differs between SPEF *PORTS and *CONN *P; unused ports: {sorted(unexpected)}')


def _wire_nodes(net, wire):
    neighbors = {pin: set() for pin in wire.terminals}
    for a, b, value in wire.resistors:
        for node in (a, b):
            if node not in wire.terminals and node.partition(':')[:2] != (net, ':'):
                raise ValueError(f'Unknown terminal name or foreign node on {net}: {node}')
        if a == b or (value == 0 and not {a, b} <= wire.terminals.keys()):
            raise ValueError(f'Invalid resistive edge or alias on {net}: {a}, {b}')
        neighbors.setdefault(a, set()).add(b)
        neighbors.setdefault(b, set()).add(a)
    if not wire.terminals:
        raise ValueError(f'No terminals on {net}')
    if wire.ground.keys() - neighbors.keys():
        raise ValueError(f'Orphan capacitance node on {net}')
    start = next(iter(wire.terminals))
    seen, pending = {start}, [start]
    while pending:
        new = neighbors[pending.pop()] - seen
        seen.update(new)
        pending.extend(new)
    if seen != neighbors.keys():
        raise ValueError(f'Connectivity error on {net}: {sorted(neighbors.keys() - seen)}')
    return seen


def _alias_labels(wire):
    parents = {node: node for node in wire.nodes}

    def root(node):
        while parents[node] != node:
            parents[node] = parents[parents[node]]
            node = parents[node]
        return node

    for a, b, value in wire.resistors:
        if value == 0:
            first, second = sorted((root(a), root(b)))
            parents[second] = first
    return {node: root(node) for node in parents}


def _audit_wires(wires):
    owners, aliases = {}, {}
    for net, wire in wires.items():
        wire.nodes = _wire_nodes(net, wire)
        for node in wire.nodes:
            _unique(owners, node, net, 'SPEF node name collision between nets')
        aliases.update(_alias_labels(wire))

    ledger = defaultdict(list)
    for net, wire in wires.items():
        for (a, b), value in wire.mutual.items():
            if owners.get(a) != net or b not in owners or owners[b] == net:
                raise ValueError(f'Mutual endpoint ownership error on {net}: {a}, {b}')
            ledger[tuple(sorted((a, b)))].append((a, b, value))
        total = sum(wire.ground.values()) + sum(wire.mutual.values())
        if total == 0:
            matches = wire.total == 0
        else:
            matches = abs(wire.total - total) <= total * Decimal('1e-9')
        if not matches:
            raise ValueError(f'Charge total differs on {net}: declared {wire.total}, summed {total}')

    physical = {}
    physical_pairs = set()
    for pair, records in ledger.items():
        a, b, value = records[0]
        if len(records) != 2 or records[1] != (b, a, value):
            raise ValueError(f'Charge ledger lacks an identical reciprocal capacitor at {pair}')
        contracted = tuple(sorted((aliases[a], aliases[b])))
        if contracted in physical_pairs:
            raise ValueError(f'Duplicate physical mutual through terminal aliases: {pair}')
        physical_pairs.add(contracted)
        physical[pair] = value
    return physical


def equivalent_resistance(wire, driver, sink):
    """Inject one ampere with the sink at zero volts and solve by elimination."""
    labels = _alias_labels(wire)
    source, ground = labels[driver], labels[sink]
    if source == ground:
        return Fraction(0)
    nodes = sorted(set(labels.values()) - {ground})
    indexes = {node: index for index, node in enumerate(nodes)}
    n = len(nodes)
    system = [[Fraction(0) for _ in range(n + 1)] for _ in nodes]
    system[indexes[source]][-1] = Fraction(1)
    for a, b, value in wire.resistors:
        a, b = labels[a], labels[b]
        if a == b:
            continue
        conductance = 1 / Fraction(value)
        for first, second in ((a, b), (b, a)):
            if first != ground:
                i = indexes[first]
                system[i][i] += conductance
                if second != ground:
                    system[i][indexes[second]] -= conductance
    for i, pivot_row in enumerate(system):
        pivot = pivot_row[i]
        system[i] = pivot_row = [value / pivot for value in pivot_row]
        for j, row in enumerate(system):
            if j != i and row[i]:
                system[j] = [value - row[i] * p for value, p in zip(row, pivot_row)]
    return system[indexes[source]][-1]
