# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Serialize the routed network contract to the ZPDK45 ASCII SPEF subset."""

from collections import defaultdict
from dataclasses import asdict, dataclass, field
import json
import math
import re
import struct

SCHEMA = 1
METADATA = '// ZPDK45_ROUTED '
KINDS = {'signal', 'clock', 'pg'}
DIRECTIONS = {'I', 'O', 'B'}
_MAX_NODE = 2**31 - 1  # OpenSTA parses decimal internal node labels with stoi.
_FF_IN_FARADS, = struct.unpack('>f', struct.pack('>f', 1e-15))
# The bus suffix is semantic. Literal brackets, slashes, colons and backslashes
# within one component are outside this subset.
_ATOM = re.compile(r'[A-Za-z_$][A-Za-z0-9_.$+-]*(?:\[(?:0|[1-9][0-9]*)\])?', re.ASCII)
_DESIGN = re.compile(r'[A-Za-z_][A-Za-z0-9_]*', re.ASCII)


def escape_name(name):
    """Encode one name component, preserving a final decimal bus index."""
    if not isinstance(name, str) or not _ATOM.fullmatch(name):
        raise ValueError(f'Unsupported SPEF name {name!r}')
    return re.sub(r'[.$+-]', lambda match: '\\' + match[0], name)


def unescape_name(token):
    """Decode one component, rejecting alternate spellings of the same name."""
    name = re.sub(r'\\([.$+-])', r'\1', token)
    if escape_name(name) != token:
        raise ValueError(f'Noncanonical SPEF name {token!r}')
    return name


def _path(name):
    if not isinstance(name, str):
        raise ValueError(f'Unsupported SPEF path {name!r}')
    return '/'.join(escape_name(part) for part in name.split('/'))


@dataclass(frozen=True)
class Terminal:
    # Slash-delimited instance path followed by the pin. A top port has no slash.
    name: str
    direction: str  # I, O or B, relative to the cell or to the top
    master: str | None = None


@dataclass(frozen=True)
class LogicalNet:
    kind: str
    terminals: tuple[Terminal, ...]


@dataclass(frozen=True)
class Inventory:
    """Top and terminal inventory obtained independently of the routed graph."""

    top: str
    nets: dict[str, LogicalNet]


@dataclass(frozen=True)
class Point:
    x: int
    y: int
    layer: str


@dataclass(frozen=True)
class Resistor:
    a: int
    b: int
    ohms: float


@dataclass(frozen=True)
class Ground:
    node: int
    farads: float


@dataclass(frozen=True)
class Mutual:
    # Endpoints are unordered (net name, net-local node number) pairs.
    a: tuple[str, int]
    b: tuple[str, int]
    farads: float


@dataclass(frozen=True)
class RoutedNet:
    kind: str
    nodes: dict[int, Point] = field(default_factory=dict)
    landings: dict[str, int] = field(default_factory=dict)
    joins: tuple[tuple[int, int], ...] = ()
    resistors: tuple[Resistor, ...] = ()
    ground: tuple[Ground, ...] = ()
    exclusion: str | None = None


@dataclass(frozen=True)
class Provenance:
    kind: str  # synthetic or extracted
    extractor: str
    corner: str
    route: str


@dataclass(frozen=True)
class Network:
    schema: int
    top: str
    dbu_per_micron: int
    provenance: Provenance
    nets: dict[str, RoutedNet]
    mutual: tuple[Mutual, ...] = ()


@dataclass(frozen=True)
class Identity:
    schema: int
    top: str
    dbu_per_micron: int
    provenance: Provenance
    nets: dict[str, str]
    exclusions: dict[str, str]


def _validate_identity(identity, release):
    if type(identity.schema) is not int or identity.schema != SCHEMA:
        raise ValueError('Unsupported routed network schema')
    if not isinstance(identity.top, str) or not _DESIGN.fullmatch(identity.top):
        raise ValueError('Unsupported SPEF design name')
    if type(identity.dbu_per_micron) is not int or identity.dbu_per_micron <= 0:
        raise ValueError('DBU per micron must be a positive integer')
    provenance = identity.provenance
    if provenance.kind not in ('synthetic', 'extracted'):
        raise ValueError('Unknown routed network provenance')
    if any(not isinstance(value, str) or not value.strip()
           for value in (provenance.extractor, provenance.corner, provenance.route)):
        raise ValueError('Missing extractor, corner or route identity')
    if release and provenance.kind != 'extracted':
        raise ValueError('Release mode requires extracted provenance')
    if not isinstance(identity.nets, dict) or not isinstance(identity.exclusions, dict):
        raise ValueError('Invalid routed net identity')
    if not identity.nets or identity.exclusions.keys() - identity.nets.keys():
        raise ValueError('Invalid routed net identity coverage')
    for name, kind in identity.nets.items():
        _path(name)
        reason = identity.exclusions.get(name)
        if not isinstance(kind, str) or kind not in KINDS or (
                kind == 'pg' and reason != 'power-ground') or (
                kind != 'pg' and name in identity.exclusions and reason != 'one-terminal-stub'):
            raise ValueError(f'Invalid routed net classification or exclusion on {name}')


def _metadata(identity):
    return METADATA + json.dumps(asdict(identity), sort_keys=True, separators=(',', ':'))


def read_identity(spef, *, release=False):
    """Read the identity comment, requiring extracted provenance in release mode."""
    lines = spef.splitlines()
    rows = [line for line in lines if line.startswith(METADATA)]
    designs = [line for line in lines if line.startswith('*DESIGN ')]
    if len(rows) != 1 or len(designs) != 1:
        raise ValueError('Expected exactly one routed SPEF identity and DESIGN')
    try:
        values = json.loads(rows[0][len(METADATA):])
        values['provenance'] = Provenance(**values['provenance'])
        identity = Identity(**values)
    except (TypeError, KeyError, ValueError) as error:
        raise ValueError('Malformed routed SPEF identity') from error
    if designs != [f'*DESIGN "{identity.top}"'] or rows != [_metadata(identity)]:
        raise ValueError('Inconsistent or noncanonical routed SPEF identity')
    _validate_identity(identity, release)
    return identity


def _terminal(terminal):
    instance, sep, pin = terminal.name.rpartition('/')
    if terminal.direction not in DIRECTIONS:
        raise ValueError(f'Invalid direction at {terminal.name}')
    if sep:
        if not terminal.master:
            raise ValueError(f'Missing master at {terminal.name}')
        return '*I', f'{_path(instance)}:{escape_name(pin)}', f' *D {escape_name(terminal.master)}'
    if terminal.master is not None:
        raise ValueError(f'Top port has a master at {terminal.name}')
    return '*P', escape_name(pin), ''


def _positive(value, label):
    try:
        if type(value) in (int, float) and math.isfinite(value) and value > 0:
            return float(value)
    except OverflowError:
        pass
    raise ValueError(f'{label} must be finite and positive')


def _reader_range(value, label):
    # The pinned reader stores element values in single precision. Reject
    # overflow and underflow to zero, while writing the original precision.
    try:
        represented, = struct.unpack('>f', struct.pack('>f', value))
    except OverflowError:
        represented = math.inf
    if not 0 < represented < math.inf:
        raise ValueError(f'{label} is outside the OpenSTA numeric range')
    return represented


def _capacitance_range(ff, label):
    # OpenSTA rounds the SPEF token and unit scale to float before multiplying.
    parsed = _reader_range(ff, f'{label} in FF')
    _reader_range(parsed * _FF_IN_FARADS, f'{label} in F')


def _ff(farads):
    ff = farads * 1e15
    _capacitance_range(ff, 'Capacitance')
    return ff


def _real(value):
    token = format(value, '.17g')
    # A bare integer takes the signed 32-bit token path in OpenSTA.
    return token + '.0' if token.isdecimal() else token


def _sum(values):
    try:
        result = math.fsum(sorted(values))
    except OverflowError as error:
        raise ValueError('Nonfinite capacitance total') from error
    if not math.isfinite(result):
        raise ValueError('Nonfinite capacitance total')
    return result


@dataclass
class _Wire:
    labels: dict[int, str]
    roots: dict[int, int]
    connections: list[str]
    ground: dict[str, float]
    resistors: list[tuple[str, str, float]]


def _wire(name, routed, terminals, occupied):
    if routed.landings.keys() != terminals.keys():
        missing = sorted(terminals.keys() - routed.landings.keys())
        extra = sorted(routed.landings.keys() - terminals.keys())
        raise ValueError(f'Terminal name coverage on {name}: missing {missing}, extra {extra}')
    parents = {node: node for node in routed.nodes}
    locations = {}
    for node, point in routed.nodes.items():
        if (type(node) is not int or not 0 < node <= _MAX_NODE or type(point.x) is not int
                or type(point.y) is not int or not isinstance(point.layer, str)
                or not point.layer.strip()):
            raise ValueError(f'Invalid layout node {name}:{node}')
        owner = occupied.setdefault(point, name)
        if owner != name:
            raise ValueError(f'Short between nets {owner} and {name} at {point}')
        locations.setdefault(point, []).append(node)

    def root(node):
        if type(node) is not int or node not in parents:
            raise ValueError(f'Unknown node on {name}: {node}')
        while parents[node] != node:
            parents[node] = parents[parents[node]]
            node = parents[node]
        return node

    for a, b in routed.joins:
        first, second = sorted((root(a), root(b)))
        if a == b:
            raise ValueError(f'Ideal join repeats a node on {name}: {a}')
        parents[second] = first
    roots = {node: root(node) for node in parents}
    for point, nodes in locations.items():
        if len({roots[node] for node in nodes}) != 1:
            raise ValueError(f'Coincident nodes on {name} need an ideal join at {point}')

    pins = defaultdict(list)
    connections = []
    for pin, index in sorted(routed.landings.items()):
        terminal = terminals[pin]
        kind, raw, device = _terminal(terminal)
        pins[root(index)].append((kind != '*P', raw))
        connections.append(f'{kind} {raw} {terminal.direction}{device}')

    raw_net = _path(name)
    labels = {node: f'{raw_net}:{node}' for node in set(roots.values())}
    resistors = []
    for node, aliases in pins.items():
        (_, representative), *others = sorted(aliases)
        labels[node] = representative
        resistors.extend((representative, alias, 0.) for _, alias in others)

    neighbors = {node: set() for node in labels}
    parallel = defaultdict(list)
    for resistor in routed.resistors:
        a, b = root(resistor.a), root(resistor.b)
        value = _positive(resistor.ohms, 'Wire resistance')
        _reader_range(value, 'Wire resistance')
        if a == b:
            raise ValueError(f'Resistor shorted by an ideal join on {name}: {resistor}')
        neighbors[a].add(b)
        neighbors[b].add(a)
        parallel[tuple(sorted((labels[a], labels[b])))].append(value)
    for (a, b), values in parallel.items():
        # Scale the conductance sum to the smallest resistance so that every
        # term is at most one. OpenSTA requires one edge per node pair.
        lowest = min(values)
        equivalent = lowest / math.fsum(lowest / value for value in sorted(values))
        _reader_range(equivalent, 'Equivalent wire resistance')
        resistors.append((a, b, equivalent))
    orphan = {node for node, connected in neighbors.items() if not connected and node not in pins}
    if orphan:
        raise ValueError(f'Orphan nodes on {name}: {sorted(orphan)}')
    start = next(iter(pins))
    seen, pending = {start}, [start]
    while pending:
        unseen = neighbors[pending.pop()] - seen
        seen.update(unseen)
        pending.extend(unseen)
    if seen != neighbors.keys():
        raise ValueError(f'Connectivity error on {name}: disconnected nodes {sorted(neighbors.keys() - seen)}')

    ground = defaultdict(list)
    for cap in routed.ground:
        ground[labels[root(cap.node)]].append(_positive(cap.farads, 'Ground capacitance'))
    return _Wire(labels, roots, connections,
                 {node: _ff(_sum(values)) for node, values in ground.items()}, resistors)


def _mutual_ledger(mutual, wires):
    ledger = set()
    incident = defaultdict(list)
    for cap in mutual:
        a, b = cap.a[0], cap.b[0]
        if a == b or a not in wires or b not in wires:
            raise ValueError('Mutual capacitance requires two distinct included nets')
        ends = []
        for net, node in (cap.a, cap.b):
            wire = wires[net]
            if type(node) is not int or node not in wire.roots:
                raise ValueError(f'Unknown mutual capacitance node on {net}: {node}')
            ends.append((net, wire.labels[wire.roots[node]]))
        pair = tuple(sorted(ends))
        if pair in ledger:
            raise ValueError(f'Duplicate physical mutual capacitance {pair}')
        ledger.add(pair)
        value = _ff(_positive(cap.farads, 'Mutual capacitance'))
        (_, first), (_, second) = ends
        incident[a].append((first, second, value))
        incident[b].append((second, first, value))
    return incident


def serialize(network: Network, inventory: Inventory, *, release=False) -> str:
    """Validate the versioned graph and emit deterministic SPEF using SI input values."""
    if network.top != inventory.top:
        raise ValueError('Design name differs from logical inventory')
    if network.nets.keys() != inventory.nets.keys():
        raise ValueError(f'Net coverage differs: {sorted(network.nets.keys() ^ inventory.nets.keys())}')
    identity = Identity(network.schema, network.top, network.dbu_per_micron, network.provenance,
                        {name: net.kind for name, net in network.nets.items()},
                        {name: net.exclusion for name, net in network.nets.items()
                         if net.exclusion is not None})
    _validate_identity(identity, release)
    wires, occupied, ports, owners = {}, {}, {}, {}
    for name, routed in sorted(network.nets.items()):
        logical = inventory.nets[name]
        if routed.kind != logical.kind:
            raise ValueError(f'Net classification differs on {name}')
        terminals = {}
        for terminal in logical.terminals:
            kind, raw, _ = _terminal(terminal)
            if raw in owners:
                raise ValueError(f'Terminal name collision on {owners[raw]} and {name}: {terminal.name}')
            owners[raw] = name
            terminals[terminal.name] = terminal
            if kind == '*P':
                ports[raw] = terminal.direction
        if not terminals:
            raise ValueError(f'No logical terminals on {name}')
        if routed.kind == 'pg' or len(terminals) == 1:
            expected = 'power-ground' if routed.kind == 'pg' else 'one-terminal-stub'
            if routed.exclusion != expected:
                raise ValueError(f'Expected {expected} exclusion on {name}')
            if any((routed.nodes, routed.landings, routed.joins, routed.resistors, routed.ground)):
                raise ValueError(f'Excluded net contains routed elements on {name}')
        else:
            if routed.exclusion is not None:
                raise ValueError(f'Unexpected exclusion on {name}')
            wires[name] = _wire(name, routed, terminals, occupied)

    if not wires:
        raise ValueError('Routed SPEF requires at least one included net')
    coupling = _mutual_ledger(network.mutual, wires)
    lines = [
        '*SPEF "IEEE 1481-1998"', f'*DESIGN "{network.top}"', '*DATE ""',
        '*VENDOR "ZPDK45"', '*PROGRAM "ZPDK45"', f'*VERSION "{SCHEMA}"',
        '*DESIGN_FLOW "PIN_CAP NONE"', '*DIVIDER /', '*DELIMITER :', '*BUS_DELIMITER [ ]',
        '*T_UNIT 1 PS', '*C_UNIT 1 FF', '*R_UNIT 1 OHM', '*L_UNIT 1 HENRY',
        _metadata(identity),
    ]
    if ports:
        lines.append('*PORTS')
        lines.extend(f'{port} {direction}' for port, direction in sorted(ports.items()))
    for name, wire in sorted(wires.items()):
        caps = sorted((node, value) for node, value in wire.ground.items())
        mutual = sorted(coupling[name])
        total = _sum([value for _, value in caps] + [value for _, _, value in mutual])
        if total:
            _capacitance_range(total, f'D_NET total on {name}')
        lines.extend(('', f'*D_NET {_path(name)} {_real(total)}', '*CONN', *wire.connections, '*CAP'))
        cap_rows = [f'{node} {_real(value)}' for node, value in caps]
        cap_rows.extend(f'{a} {b} {_real(value)}' for a, b, value in mutual)
        lines.extend(f'{index} {row}' for index, row in enumerate(cap_rows, 1))
        lines.append('*RES')
        lines.extend(f'{index} {a} {b} {_real(r)}'
                     for index, (a, b, r) in enumerate(sorted(wire.resistors), 1))
        lines.append('*END')
    return '\n'.join(lines) + '\n'
