# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reduce a flattened SRAM at its physical device taps without rewriting wire RC."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from hashlib import sha256
import math
import re

from checks.sram.core.bench import CORNERS_VT
from generators.sram.contract import MacroContract, validate_contract
from tools.shard_plan import canonical, parse_json

CELL = re.compile(r'XXsite(\d)(\d)_(M\w+)', re.I)
RC_NODE = re.compile(r'rc\d+_\d+')
MOS = {'nfet_core_x', 'pfet_core_x'}
GROUND = {'VSS', '0'}
STORAGE = ('Q', 'QB')
ACCESS = ('Mqaccess', 'Mqbaccess')
SIDES = ('BL', 'BLB')
SITE_DEVICES = {*ACCESS, 'Mqup', 'Mqdown', 'Mqbup', 'Mqbdown'}


def digest(raw):
    return sha256(raw).hexdigest()


@dataclass(frozen=True)
class Card:
    line: str

    @property
    def fields(self):
        return self.line.split()

    @property
    def kind(self):
        return self.line.lstrip()[0].upper()

    @property
    def nodes(self):
        return tuple(self.fields[1:5 if self.kind == 'X' else 3])


@dataclass(frozen=True)
class Bundle:
    contract: MacroContract
    circuit: bytes
    aliases: dict
    cards: tuple[Card, ...]
    cells: dict
    nets: dict
    identities: dict
    storage_wire: dict

    @property
    def words(self):
        return self.contract.data['words']

    @property
    def bits(self):
        return self.contract.data['bits_per_word']

    def cell_nodes(self, row, col):
        return tuple(self.aliases[f'{side}{row}{col}'] for side in STORAGE)


def _nets(cards, roots):
    """Recover logical net ownership from the resistor graph and named nodes."""
    adjacent = defaultdict(set)
    for card in cards:
        a, b, *_ = card.nodes
        adjacent[a]
        adjacent[b]
        if card.kind == 'R':
            adjacent[a].add(b)
            adjacent[b].add(a)
        for node in card.nodes[2:]:
            adjacent[node]
    unseen = set(adjacent)
    owners = {}
    while unseen:
        pending = [min(unseen)]
        component = set()
        while pending:
            node = pending.pop()
            if node in unseen:
                unseen.remove(node)
                component.add(node)
                pending.extend(adjacent[node])
        named = (component & roots) | {node for node in component if not RC_NODE.fullmatch(node)}
        if len(named) != 1:
            raise ValueError(f'Wire component has no unique logical net at {min(component)}')
        owners.update(dict.fromkeys(component, named.pop()))
    return owners


def _positive_spice(value):
    match = re.fullmatch(r'([+\-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+\-]?\d+)?)([fpnumk]?)', value, re.I)
    if not match:
        raise ValueError(f'Unsupported wire value {value!r}')
    units = {'f': -15, 'p': -12, 'n': -9, 'u': -6, 'm': -3, '': 0, 'k': 3}
    try:
        number = Decimal(match[1]).scaleb(units[match[2].lower()])
    except DecimalException as exc:
        raise ValueError(f'Unsupported wire value {value!r}') from exc
    if number <= 0 or not math.isfinite(float(number)) or not float(number):
        raise ValueError(f'Invalid wire value {value!r}')
    return str(number.normalize())


def load_bundle(circuit, port_nodes, loads, contract):
    """Validate the exact handoff bytes before interpreting the extracted cards."""
    contract = validate_contract(contract)
    raw = {'loaded.spice': circuit, 'port-nodes.json': port_nodes, 'loads.json': loads}
    identities = {name: digest(value) for name, value in raw.items()} | {'contract': contract.sha256}
    manifest = parse_json(loads)
    if (type(manifest) is not dict or manifest.get('contract_sha256') != contract.sha256
            or type(manifest.get('files')) is not dict
            or any(manifest['files'].get(name) != identities[name] for name in ('loaded.spice', 'port-nodes.json'))):
        raise ValueError('Extracted SRAM load manifest does not bind the circuit, ports and contract')
    aliases = parse_json(port_nodes)
    if (type(aliases) is not dict or not aliases
            or any(type(value) is not str or not re.fullmatch(r'[\w\[\].]+', value, re.ASCII)
                   for value in aliases.values())):
        raise ValueError('Invalid extracted SRAM port aliases')
    lines = circuit.decode('ascii').splitlines(keepends=True)
    master = contract.data['master']
    if (len(lines) < 3 or lines[0].split() != ['.subckt', master, *contract.terminals]
            or lines[-1].split() != ['.ends', master]):
        raise ValueError('Unexpected extracted SRAM subcircuit or terminal order')
    cards = tuple(Card(line) for line in lines[1:-1] if line.strip() and not line.lstrip().startswith('*'))
    names = set()
    cells = defaultdict(dict)
    for card in cards:
        name, *fields = card.fields
        if name.lower() in names:
            raise ValueError(f'Duplicate extracted card {name}')
        names.add(name.lower())
        if card.kind in 'RC' and len(fields) == 3:
            _positive_spice(fields[-1])
        elif card.kind == 'X' and len(fields) > 5 and fields[4] in MOS:
            if site := CELL.fullmatch(name):
                row, col = map(int, site.groups()[:2])
                cells[row, col][site[3]] = card
        else:
            raise ValueError(f'Unsupported extracted card {name}')
    words, bits = contract.data['words'], contract.data['bits_per_word']
    if set(cells) != {(r, b) for r in range(words) for b in range(bits)}:
        raise ValueError('Missing or unexpected extracted bitcell')
    nets = _nets(cards, set(aliases) | set(contract.terminals))
    if len({node.lower() for node in nets}) != len(nets):
        raise ValueError('Extracted circuit contains case-ambiguous node spellings')
    storage_roots = {f'{side}{r}{b}' for r, b in cells for side in STORAGE}
    storage_wire = defaultdict(list)
    for card in cards:
        if card.kind in 'RC' and not _coupled(card):
            for root in {nets[node] for node in card.nodes} & storage_roots:
                storage_wire[root].append(card)
    bundle = Bundle(contract, circuit, aliases, cards, dict(cells), nets, identities, dict(storage_wire))
    for (row, col), cell in cells.items():
        if cell.keys() != SITE_DEVICES:
            raise ValueError(f'Unexpected device set in extracted bitcell {(row, col)}')
        for side, device, storage in zip(SIDES, ACCESS, STORAGE, strict=True):
            d, g, s, body = cell[device].nodes
            if (d, g, s, body) != (aliases.get(f'{storage}{row}{col}'),
                                   aliases.get(f'Xsite{row}{col}_{device}_G'),
                                   aliases.get(f'Xsite{row}{col}_{device}_S'), 'VSS'):
                raise ValueError(f'Invalid extracted access taps at {(row, col)}')
            if nets[g] != f'WL{row}' or nets[s] != f'{side}{col}':
                raise ValueError(f'Crossed extracted access taps at {(row, col)}')
    return bundle


def targets(bundle, row, col):
    if (type(row) is not int or type(col) is not int
            or not 0 <= row < bundle.words or not 0 <= col < bundle.bits):
        raise ValueError('Invalid reduced SRAM target')
    return row ^ 1, col ^ 1, bundle.words - 1 if row < bundle.words // 2 else 0


def _coupled(card):
    return card.kind == 'C' and not GROUND.intersection(card.nodes)


def retained_cells(bundle, row, col, *, extra=(), retain_active_row=True):
    adj, lane, far = targets(bundle, row, col)
    # Keep both lanes on the observed rows. With a single lane, retain its three sites.
    selected = {(r, b) for r in (row, adj, far) for b in (col, lane) if b < bundle.bits}
    active = {(row, b) for b in range(bundle.bits)} if retain_active_row else set()
    # A coupling capacitor can terminate on a storage net. Keep its actual
    # driver and full wire network, including when that cell lies off-path.
    live_storage = {bundle.nets[node] for card in bundle.cards if _coupled(card) for node in card.nodes}
    return frozenset(selected | active | set(extra) | {site for site in bundle.cells if any(
        f'{side}{site[0]}{site[1]}' in live_storage for side in STORAGE)})


def _ranks(signatures):
    rank = {key: i for i, key in enumerate(sorted(set(signatures.values())))}
    return {node: rank[key] for node, key in signatures.items()}


def _storage_template(wires, names, terminals, side):
    """Canonicalize the weighted RC graph with fixed nodes and MOS pin labels."""
    edges = [(card.kind, card.fields[-1], card.nodes) for card in wires]
    adjacent = defaultdict(list)
    for kind, value, (a, b) in edges:
        adjacent[a].append((kind, value, b))
        adjacent[b].append((kind, value, a))

    def interchangeable(a, b):
        swap = {a: b, b: a}
        swapped = sorted((kind, value, swap.get(node, node)) for kind, value, node in adjacent[a])
        return swapped == sorted(adjacent[b])

    def label(colors):
        while True:
            refined = _ranks({node: (color, tuple(sorted(
                (kind, value, names.get(other, ''), colors.get(other, -1))
                for kind, value, other in adjacent[node]))) for node, color in colors.items()})
            if refined == colors:
                break
            colors = refined

        if len(set(colors.values())) < len(colors):
            groups = defaultdict(list)
            for node, color in colors.items():
                groups[color].append(node)
            tied = next(groups[color] for color in sorted(groups) if len(groups[color]) > 1)
            # Try each distinct choice for the next label and keep the least
            # graph. Swapping interchangeable nodes already preserves all edges.
            choices = []
            for node in tied:
                if not any(interchangeable(node, other) for other in choices):
                    choices.append(node)
            return min((label(colors | {node: len(colors)}) for node in choices), key=lambda result: result[0])

        labels = {node: f'{side.lower()}_wire{index}' for node, index in colors.items()}
        mapping = names | labels
        cards = []
        for kind, value, (a, b) in edges:
            ends = sorted((mapping[a], mapping[b]), key=lambda node: (node == '0', node))
            cards.append((kind, *ends, value))
        cards.sort(key=lambda card: (card[0] != 'R', card))
        pins = sorted((labels[node], terminals[node]) for node in labels if node in terminals)
        return (cards, pins), labels

    internal = sorted({node for card in wires for node in card.nodes if node not in names and node != '0'})
    names = names | {'0': '0'}
    (cards, _), labels = label(_ranks({node: tuple(terminals.get(node, ())) for node in internal}))
    lines = [f'{kind}{side}{index} {a} {b} {value}' for index, (kind, a, b, value) in enumerate(cards)]
    return lines, labels


def cell_template(bundle, site):
    """Exact MOS parameters and local connections of the cell used for the stamps."""
    row, col = site
    names = dict(zip(bundle.cell_nodes(row, col), ('q', 'qb'), strict=True))
    names.update(VDD='vdd', VSS='0')
    names['0'] = '0'
    devices = sorted(bundle.cells[site].items())
    terminals = defaultdict(list)
    for label, card in devices:
        if label in ACCESS:
            _, gate, source, _ = card.nodes
            names[gate], names[source] = 'wl', SIDES[ACCESS.index(label)].lower()
        for pin, node in enumerate(card.nodes):
            terminals[node].append((label, pin))
    storage_lines = []
    storage_names = {}
    for side in STORAGE:
        wires = bundle.storage_wire.get(f'{side}{row}{col}', ())
        cards, labels = _storage_template(wires, names, terminals, side)
        storage_names.update(labels)
        storage_lines.extend(cards)

    # Latch transistors may be attached to wire taps beyond the storage aliases.
    names.update(storage_names)
    lines = []
    for label, card in devices:
        try:
            nodes = [names[node] for node in card.nodes]
        except KeyError as exc:
            raise ValueError(f'Nonlocal bitcell terminal at {site}: {exc}') from exc
        lines.append(' '.join([f'X{label}', *nodes, *card.fields[5:]]))
    return '\n'.join([*lines, *storage_lines])


@dataclass(frozen=True)
class OffState:
    """Measured values at the named corner, temperature, and opposing state."""
    corner: str
    voltage: float
    temperature_c: int
    q: int
    cell_sha256: str
    model_sha256: str
    # Signed current into each bitline terminal, return via the equivalent rails.
    cap_f: tuple[float, float]
    current_a: tuple[float, float]
    supply_a: float
    gate_f: tuple[float, float]

    def __post_init__(self):
        if (self.corner not in CORNERS_VT or type(self.q) is not int or self.q not in (0, 1)
                or type(self.voltage) not in (int, float)
                or self.voltage != CORNERS_VT[self.corner][0]
                or type(self.temperature_c) is not int
                or not all(re.fullmatch(r'[0-9a-f]{64}', value)
                           for value in (self.cell_sha256, self.model_sha256))
                or any(len(pair) != 2 for pair in (self.cap_f, self.current_a, self.gate_f))
                or any(type(v) not in (int, float) or not math.isfinite(v)
                       for v in (*self.cap_f, *self.current_a, self.supply_a, *self.gate_f))
                or min(*self.cap_f, *self.gate_f) <= 0
                or self.current_a[self.q] < 0 or self.current_a[1-self.q] > 0):
            raise ValueError('Invalid off-state cell measurement')


def reduce_path(bundle, row, col, corner, stamps, *, opposing_q, temperature_c=None, extra=(),
                control=None, retain_active_row=True):
    """Return a subcircuit with complete retained RC and per-tap equivalent loads.

    The caller supplies one opposing storage state per column. Stamps are
    keyed by cell template digest and storage state.
    Additional full cells can be requested for explicitly exercised histories.
    """
    if (corner not in CORNERS_VT or type(opposing_q) is not tuple or len(opposing_q) != bundle.bits
            or any(type(q) is not int or q not in (0, 1) for q in opposing_q)):
        raise ValueError('Invalid reduction corner or opposing state')
    temperature = CORNERS_VT[corner][1] if temperature_c is None else temperature_c
    if type(temperature) is not int or control not in (None, 'half_load', 'zero_leakage', 'unretained_active_row'):
        raise ValueError('Invalid reduction temperature or load control')
    keep = retained_cells(bundle, row, col, extra=extra,
                          retain_active_row=retain_active_row and control != 'unretained_active_row')
    if not keep <= bundle.cells.keys():
        raise ValueError('Unexpected additional live bitcell')
    inactive = bundle.cells.keys() - keep
    removed = {card for site in inactive for card in bundle.cells[site].values()}
    storage = {f'{side}{r}{b}' for r, b in inactive for side in STORAGE}
    lines = bundle.circuit.decode('ascii').splitlines(keepends=True)
    retained = [
        card.line for card in bundle.cards
        if card not in removed and (
            card.kind == 'X' or _coupled(card) or not any(bundle.nets[node] in storage for node in card.nodes))
    ]
    new = []
    for r, b in sorted(inactive):
        key = digest(cell_template(bundle, (r, b)).encode('ascii'))
        q = opposing_q[b]
        stamp = stamps.get((key, q))
        if stamp is None or (stamp.cell_sha256, stamp.corner, stamp.q, stamp.temperature_c) != (
                key, corner, q, temperature):
            raise ValueError(f'Missing exact off-state stamp at {(r, b)}')
        for i, access in enumerate(ACCESS):
            _, gate, tap, _ = bundle.cells[r, b][access].nodes
            scale = .5 if control == 'half_load' else 1.
            current = 0. if control == 'zero_leakage' else stamp.current_a[i]
            name = f'{r}_{b}_{i}'
            rail = 'VDD' if stamp.current_a[i] < 0 else 'VSS'
            new.extend([f'Coff_bl_{name} {tap} VSS {scale * stamp.cap_f[i]:.17g}\n',
                        f'Ioff_bl_{name} {tap} {rail} {current:.17g}\n',
                        f'Coff_wl_{name} {gate} VSS {scale * stamp.gate_f[i]:.17g}\n'])
        new.append(f'Ioff_supply_{r}_{b} VDD VSS {stamp.supply_a:.17g}\n')
    provenance = canonical(dict(inputs=bundle.identities, row=row, col=col, corner=corner,
                                temperature_c=temperature, opposing_q=opposing_q)).decode('ascii')
    return ''.join([lines[0], f'* Reduction inputs {provenance}\n', *retained, *new, lines[-1]]).encode('ascii')


def _slice_label(name, col):
    """Normalize only column-local names in the extracted naming grammar."""
    name = re.sub(rf'(^X(?:X)?site\d){col}(?=_)', r'\g<1>@', name)
    name = re.sub(rf'(^Q[B]?\d){col}$', r'\g<1>@', name)
    name = re.sub(rf'^(X(?:X)?(?:column|write_zero|write_one|set|reset|output)){col}(?=_)', r'\1@', name)
    name = re.sub(rf'^(X(?:X)?(?:sample|invert)_D){col}(?=_)', r'\1@', name)
    name = re.sub(rf'^(BLB?|DOUT_B|HELD|SOB?|ZERO|ONE|D){col}(?=_|$)', r'\1@', name)
    return re.sub(rf'^(DOUT|DIN)\[{col}\]$', r'\1[@]', name)


def slice_digests(bundle):
    """Canonicalize devices and weighted wire edges with labeled tap anchors.

    Unique refinement colors fix a node order. Ties use extracted names only
    for ordering. The digest includes the entire serialized graph, so a tie
    can cause a conservative refusal but cannot prove a false isomorphism.
    """
    result = []
    for col in range(bundle.bits):
        local = {net for net in bundle.nets.values() if '@' in _slice_label(net, col)}
        slice_devices = [(card, _slice_label(card.fields[0], col)) for card in bundle.cards
                         if card.kind == 'X' and '@' in _slice_label(card.fields[0], col)]
        shared = {bundle.nets[node] for card, _ in slice_devices for node in card.nodes} - {'VDD', *GROUND}
        scoped = local | shared
        anchors = defaultdict(list)
        for label, node in bundle.aliases.items():
            owner = bundle.nets.get(node)
            if owner in local or (owner in scoped and label == owner):
                anchors[node].append(_slice_label(label, col))
        fixed = {node: f'external:{node}' for node, owner in bundle.nets.items() if owner not in scoped}
        devices = []
        edges = []
        for card, name in slice_devices:
            devices.append(([name, *card.fields[5:]], card.nodes))
            for i, node in enumerate(card.nodes):
                if node not in fixed:
                    anchors[node].append(f'{name}:{i}')
        for card in bundle.cards:
            if card.kind in 'RC' and any(bundle.nets[node] in scoped for node in card.nodes):
                edges.append((card.kind, _positive_spice(card.fields[3]), card.nodes))
        nodes = sorted(node for node, net in bundle.nets.items() if net in scoped)
        adjacent = defaultdict(list)
        for kind, value, (a, b) in edges:
            adjacent[a].append((kind, value, b))
            adjacent[b].append((kind, value, a))

        colors = _ranks({node: tuple(sorted(anchors[node])) for node in nodes})
        while True:
            keys = {node: (colors[node], tuple(sorted(
                (kind, value, fixed.get(other, str(colors.get(other)))) for kind, value, other in adjacent[node])))
                    for node in nodes}
            refined = _ranks(keys)
            if refined == colors:
                break
            colors = refined
        labels = fixed | {node: f'local:{i}' for i, node in enumerate(sorted(nodes, key=lambda n: (colors[n], n)))}
        graph = {
            'anchors': sorted((labels[node], sorted(names)) for node, names in anchors.items()),
            'wire': sorted((kind, value, sorted(labels[n] for n in ends)) for kind, value, ends in edges),
            'mos': sorted((component, [labels[n] for n in ends]) for component, ends in devices),
        }
        result.append(digest(canonical(graph)))
    return tuple(result)


def verify_slice_isomorphism(bundle, *, expected=None):
    digests = slice_digests(bundle)
    if expected is not None and digests != tuple(expected):
        raise ValueError('Extracted bit-slice digest differs from its reference')
    if len(set(digests[1:-1])) > 1:
        raise ValueError('Interior bit slices have different topology or exact wire values')
    return digests
