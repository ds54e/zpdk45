# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Static power-domain checks for self-contained, transistor-level SPICE/CDL.

Names are case insensitive. Boundary bindings map formal pins to domain names.
A bound signal pin with a channel path inside the cell is an output. A gate
crossing inside a boundary must lie on a path from a declared input (which
may be tied to its domain's power rail) to a declared output. A domain can
declare additional isolated p-well ties in its isolated_grounds list. For
custom models without an nfet or pfet name prefix, device_limits must supply
the polarity (nmos or pmos) for the bulk tie check.

Under exact domain identity, power-gating header and footer switches between
distinct domains (such as VDD_AON and VDD_GATED) report ERC_UNSHIFTED_CROSSING
until explicit power-switch declarations are supported.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, DecimalException
from fractions import Fraction
from heapq import heappop, heappush
from itertools import combinations
import json
import os
import re
import stat
import tempfile


class InputError(ValueError):
    """Invalid or unsupported input to the checker."""


@dataclass(frozen=True)
class Domain:
    nominal: float
    maximum: float


@dataclass(frozen=True)
class Rating:
    maximum: float
    polarity: str


# Project values for core/HVT and the thick-oxide bound in devices/thkox/ac_range.json.
DEFAULT_RATINGS = {
    f'{prefix}fet_{family}': Rating(limit, f'{prefix}mos')
    for prefix in ('n', 'p')
    for family, limit in (('core', 1.10), ('hvt', 1.10), ('thkox', 1.80))
}


@dataclass(frozen=True)
class Rail:
    name: str
    power: bool
    domains: frozenset[str]


@dataclass(frozen=True)
class Manifest:
    domains: dict[str, Domain]
    rails: tuple[Rail, ...]
    ratings: dict[str, Rating]
    boundaries: dict[str, dict[str, str]]


def object_fields(value, allowed, where):
    if not isinstance(value, dict) or value.keys() - allowed:
        raise InputError(f'{where} must be an object with fields from {", ".join(sorted(allowed))}')
    return value


def name_key(value, where):
    if not isinstance(value, str) or not re.fullmatch(r'[^\s=]+', value):
        raise InputError(f'{where} must be a nonempty name without whitespace or "="')
    return value.casefold()


def named_entries(value, where):
    if not isinstance(value, dict):
        raise InputError(f'{where} must be an object')
    seen = set()
    for name, entry in value.items():
        key = name_key(name, where)
        if key in seen:
            raise InputError(f'duplicate name {name!r} in {where}')
        seen.add(key)
        yield key, entry


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InputError(f'duplicate JSON key {key!r}')
        result[key] = value
    return result


def voltage(value, where):
    if type(value) not in (int, float) or not 0 < value <= sys.float_info.max:
        raise InputError(f'{where} must be a finite positive voltage')
    return float(value)


def parse_manifest(raw):
    data = object_fields(json.loads(raw, object_pairs_hook=unique_json_object),
                         {'domains', 'device_limits', 'boundary_cells'}, 'manifest')
    domains = {}
    rail_uses = defaultdict(list)
    for name, entry in named_entries(data.get('domains'), 'domains'):
        object_fields(entry, {'power', 'ground', 'nominal_v', 'max_v', 'shared_ground', 'isolated_grounds'}, name)
        nominal = voltage(entry.get('nominal_v'), f'{name}.nominal_v')
        maximum = voltage(entry.get('max_v'), f'{name}.max_v')
        if maximum < nominal:
            raise InputError(f'{name}.max_v must be at least nominal_v')
        shared = entry.get('shared_ground')
        isolated = entry.get('isolated_grounds', [])
        if ('shared_ground' in entry and type(shared) is not bool) or not isinstance(isolated, list):
            raise InputError(f'{name} requires a boolean shared_ground and a list of isolated_grounds')
        domains[name] = Domain(nominal, maximum)
        for net, power, shareable in [(entry.get('power'), True, False), (entry.get('ground'), False, shared),
                                      *((net, False, False) for net in isolated)]:
            key = name_key(net, f'{name} rail')
            rail_uses[key].append((net, name, power, shareable))
    if not domains:
        raise InputError('at least one power domain is required')

    rails = []
    for key, uses in sorted(rail_uses.items()):
        members = frozenset(domain for _, domain, _, _ in uses)
        declarations = {shared for _, _, _, shared in uses}
        shared = True in declarations and False not in declarations
        if len(uses) != len(members) or (len(uses) > 1 and not shared):
            raise InputError(f'duplicate rail {key!r} requires an explicit shared ground')
        spelling, _, power, _ = min(uses)
        rails.append(Rail(spelling, power, members))

    ratings = DEFAULT_RATINGS.copy()
    for model, entry in named_entries(data.get('device_limits', {}), 'device_limits'):
        if isinstance(entry, dict):
            object_fields(entry, {'max_v', 'polarity'}, f'device_limits.{model}')
        else:
            entry = {'max_v': entry}
        inferred = {'nfet': 'nmos', 'pfet': 'pmos'}.get(model.partition('_')[0])
        if inferred is None and 'polarity' not in entry:
            raise InputError(f'{model} requires an explicit MOS polarity')
        polarity = entry.get('polarity', inferred)
        if polarity not in ('nmos', 'pmos') or (inferred and polarity != inferred):
            raise InputError(f'{model} has an invalid MOS polarity')
        ratings[model] = Rating(voltage(entry.get('max_v'), f'{model}.max_v'), polarity)

    boundaries = {}
    for cell, entry in named_entries(data.get('boundary_cells', {}), 'boundary_cells'):
        bindings = {}
        for pin, domain in named_entries(entry, f'{cell} pins'):
            domain = name_key(domain, f'{cell}.{pin} domain')
            if domain not in domains:
                raise InputError(f'{cell}.{pin} refers to unknown domain {domain!r}')
            bindings[pin] = domain
        if not bindings:
            raise InputError(f'{cell} requires at least one boundary pin binding')
        boundaries[cell] = bindings
    return Manifest(domains, tuple(rails), ratings, boundaries)


@dataclass
class Cell:
    name: str
    pins: tuple[str, ...] = ()
    elements: list = field(default_factory=list)
    aliases: list = field(default_factory=list)
    instances: set = field(default_factory=set)


@dataclass(frozen=True)
class Element:
    name: str
    nodes: tuple[str, ...]
    model: str = ''
    resistance: Decimal | None = None


SCALE = {name: power for name, power in zip(
    ('t', 'g', 'meg', 'k', '', 'm', 'u', 'n', 'p', 'f'), (12, 9, 6, 3, 0, -3, -6, -9, -12, -15))}
SPICE_NUMBER = r'([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)(meg|[tgkmunpf])?'


def resistance(value, multiplier=None):
    match = re.fullmatch(SPICE_NUMBER + r'(?:ohms?)?', value.casefold())
    if not match:
        raise InputError(f'expected a literal resistor value, got {value!r}')
    try:
        ohms = Decimal(match[1]).scaleb(SCALE[match[2] or ''])
    except DecimalException as exc:
        raise InputError(f'resistor value {value!r} is out of range') from exc
    if not ohms.is_finite() or ohms < 0:
        raise InputError(f'invalid resistor value {value!r}')
    if multiplier is None:
        return ohms
    match = re.fullmatch(SPICE_NUMBER, multiplier.casefold())
    if not match:
        raise InputError(f'expected a literal resistor multiplier, got {multiplier!r}')
    try:
        count = Decimal(match[1]).scaleb(SCALE[match[2] or ''])
        if not count.is_finite() or count <= 0:
            raise InputError(f'resistor multiplier {multiplier!r} must be finite and positive')
        return ohms / count
    except DecimalException as exc:
        raise InputError(f'resistor multiplier {multiplier!r} produces an out-of-range value') from exc


def logical_lines(raw):
    lines = []
    for number, line in enumerate(raw.splitlines(), 1):
        line = re.split(r';|\s+\$|\s+//', line.strip(), maxsplit=1)[0].strip()
        if not line or line.startswith(('*', '$', '//')):
            continue
        if line.startswith('+'):
            if not lines:
                raise InputError(f'line {number}: orphan continuation')
            start, previous = lines[-1]
            lines[-1] = start, f'{previous} {line[1:].strip()}'
        else:
            lines.append((number, line))
    return lines


def tokens(line):
    line = re.sub(r'\s*=\s*', '=', line)
    pattern = re.compile(r"""(?:\{[^}]*\}|"[^"]*"|'[^']*'|[^\s{}"'])+""")
    words = []
    end = 0
    for match in pattern.finditer(line):
        if line[end:match.start()].strip():
            raise InputError('unmatched brace or quote')
        words.append(match[0])
        end = match.end()
    if line[end:].strip():
        raise InputError('unmatched brace or quote')
    return words


def split_fields(words):
    end = next((index for index, word in enumerate(words) if '=' in word or word.lower() == 'params:'), len(words))
    return words[:end], words[end:]


def validate_subcircuit_parameters(name, parameters):
    if parameters and parameters[0].lower() == 'params:':
        parameters = parameters[1:]
    if not parameters:
        return
    if len(parameters) != 1 or not parameters[0].lower().startswith('m='):
        raise InputError(f'unsupported subcircuit instance parameter on {name!r}: {" ".join(parameters)}')
    value = parameters[0][2:]
    match = re.fullmatch(SPICE_NUMBER, value.casefold())
    if match:
        try:
            if Decimal(match[1]) == Decimal(1).scaleb(-SCALE[match[2] or '']):
                return
        except DecimalException as exc:
            raise InputError(f'subcircuit instance multiplier {value!r} is out of range') from exc
    raise InputError(f'subcircuit instance {name!r} requires a unit multiplier, got {value!r}')


def parse_element(words):
    name, *fields = words
    kind = name[0].lower()
    positional, parameters = split_fields(fields)
    if kind == 'm' and len(positional) == 5:
        return Element(name, tuple(positional[:4]), positional[4])
    if kind == 'x' and positional:
        validate_subcircuit_parameters(name, parameters)
        *nodes, model = positional
        if nodes and nodes[-1] == '/':
            nodes.pop()
        return Element(name, tuple(nodes), model)
    if kind == 'd' and len(positional) >= 3:
        return Element(name, tuple(positional[:2]), positional[2])
    if kind == 'c' and len(positional) >= 3:
        return Element(name, tuple(positional[:2]))
    if kind == 'c' and len(positional) == 2 and any(word.lower().startswith('c=') for word in parameters):
        return Element(name, tuple(positional))
    if kind == 'r' and len(positional) in (2, 3):
        for parameter in parameters:
            if not parameter.lower().startswith(('r=', 'm=')):
                raise InputError(f'unsupported resistor parameter {parameter!r} on {name!r}')
        values = [word[2:] for word in parameters if word.lower().startswith('r=')]
        if len(values) == 1 or (not values and len(positional) == 3):
            multipliers = [word[2:] for word in parameters if word.lower().startswith('m=')]
            if len(multipliers) > 1:
                raise InputError(f'duplicate resistor multiplier on {name!r}')
            ohms = resistance(values[0] if values else positional[2], multipliers[0] if multipliers else None)
            return Element(name, tuple(positional[:2]), resistance=ohms)
    raise InputError(f'invalid or unsupported element {name!r}')


def parse_netlist(raw, top):
    name_key(top, 'top')
    outer = Cell(top)
    cells = {}
    cell = outer
    globals_ = {'0'}
    ended = False
    for number, line in logical_lines(raw):
        try:
            head, *words = tokens(line)
            directive = head.lower()
            if ended:
                raise InputError('extra content after .end')
            if directive == '.subckt':
                fields, _ = split_fields(words)
                if cell is not outer or not fields or fields[0].casefold() in cells:
                    raise InputError('invalid, nested or duplicate .subckt')
                name, *pins = fields
                cell = cells[name.casefold()] = Cell(name, tuple(pins))
            elif directive == '.ends':
                if cell is outer or (words and [word.casefold() for word in words] != [cell.name.casefold()]):
                    raise InputError('unmatched .ends')
                cell = outer
            elif directive == '.end' and cell is outer and not words:
                ended = True
            elif directive == '.global' and words:
                globals_.update(word.casefold() for word in words)
            elif directive in ('.connect', '.alias') and len(words) >= 2:
                cell.aliases.append((number, words[0], words[1:]))
            elif directive in ('.model', '.param', '.title', '.temp', '.option', '.options', '.op', '.tran',
                               '.ac', '.dc', '.save', '.print'):
                continue
            elif directive.startswith('.'):
                raise InputError(f'invalid or unsupported directive {head!r}')
            else:
                element = parse_element([head, *words])
                key = element.name.casefold()
                if key in cell.instances:
                    raise InputError(f'duplicate instance {element.name!r}')
                cell.instances.add(key)
                cell.elements.append(element)
        except ValueError as exc:
            raise InputError(f'line {number}: {exc}') from exc
    if cell is not outer:
        raise InputError(f'missing .ends for {cell.name!r}')
    selected = cells.get(top.casefold())
    if selected is not None:
        return selected, cells, globals_, outer.aliases
    if not cells and (outer.elements or outer.aliases):
        return outer, cells, globals_, []
    raise InputError(f'missing top subcircuit {top!r}')


@dataclass(frozen=True, order=True)
class Net:
    scope: tuple[str, ...]
    name: str

    def __str__(self):
        return '/'.join((*self.scope, self.name))


@dataclass(frozen=True)
class Pin:
    instance: str
    cell: str
    name: str
    net: Net
    domain: str | None


@dataclass(frozen=True)
class Terminal:
    net: Net
    pins: tuple[Pin, ...] = ()


@dataclass(frozen=True)
class Mos:
    instance: str
    model: str
    terminals: tuple[Terminal, ...]

    @property
    def channel(self):
        return self.terminals[0].net, self.terminals[2].net


@dataclass(frozen=True)
class Link:
    instance: str
    a: Net
    b: Net
    ohms: Decimal


@dataclass(frozen=True)
class Diode:
    instance: str
    model: str
    anode: Net
    cathode: Net


@dataclass
class Boundary:
    instance: str
    ports: list[Terminal] = field(default_factory=list)
    mos: list[Mos] = field(default_factory=list)
    links: list[tuple[Terminal, Terminal]] = field(default_factory=list)


@dataclass
class Circuit:
    top: str
    rails: dict[Net, Rail]
    nets: set[Net] = field(default_factory=set)
    mos: list[Mos] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    diodes: list[Diode] = field(default_factory=list)
    boundaries: list[Boundary] = field(default_factory=list)
    port_shorts: list[tuple[str, Net, Rail, Rail]] = field(default_factory=list)


def flatten(raw, top, manifest):
    selected, cells, globals_, deck_aliases = parse_netlist(raw, top)
    pins_by_cell = manifest.boundaries
    for name, bindings in pins_by_cell.items():
        cell = cells.get(name)
        if cell is not None:
            missing = bindings.keys() - {pin.casefold() for pin in cell.pins}
            if missing:
                raise InputError(f'{cell.name} has no declared boundary pin(s) {", ".join(sorted(missing))}')

    rails_by_name = {rail.name.casefold(): rail for rail in manifest.rails}
    root = {key: Net((), rail.name) for key, rail in rails_by_name.items()}
    circuit = Circuit(selected.name, {root[key]: rail for key, rail in rails_by_name.items()})

    def walk(cell, path, active, actuals=None, boundaries=()):
        instance = '/'.join(path)
        key = cell.name.casefold()
        if key in active:
            raise InputError(f'{instance}: recursive subcircuit {cell.name!r}')
        local = root if actuals is None else {}
        ports = {}
        rail_ports = defaultdict(set)
        bindings = pins_by_cell.get(key)
        boundary = Boundary(instance) if bindings is not None else None
        if boundary is not None:
            boundaries = (*boundaries, boundary)
            circuit.boundaries.append(boundary)

        def link(location, a, b, ohms=Decimal(0)):
            circuit.links.append(Link(location, a.net, b.net, ohms))
            for context in boundaries:
                context.links.append((a, b))

        if actuals is None:
            actuals = tuple(Terminal(root.setdefault(pin.casefold(), Net((), pin))) for pin in cell.pins)
            circuit.nets.update(actual.net for actual in actuals)
        for pin, actual in zip(cell.pins, actuals):
            canonical = pin.casefold()
            if canonical in rails_by_name:
                rail_ports[actual.net].add(canonical)
            previous = ports.get(canonical)
            if canonical in globals_:
                fixed = root.setdefault(canonical, Net((), pin))
                circuit.nets.add(fixed)
                if actual.net != fixed:
                    link(f'{instance}/{pin}', actual, Terminal(fixed))
            if previous is not None:
                link(f'{instance}/{pin}', previous, actual)
                continue
            inherited = actual.pins
            if boundary is not None:
                binding = Pin(instance, cell.name, pin, actual.net, bindings.get(canonical))
                inherited = (*inherited, binding)
            port = ports[canonical] = Terminal(actual.net, inherited)
            if boundary is not None:
                boundary.ports.append(port)

        for net, names in rail_ports.items():
            for first, second in combinations(sorted(names), 2):
                circuit.port_shorts.append((instance, net, rails_by_name[first], rails_by_name[second]))

        def resolve(name):
            canonical = name.casefold()
            if canonical in ports:
                return ports[canonical]
            scope = root if canonical in globals_ else local
            net = scope.setdefault(canonical, Net(() if scope is root else path, name))
            circuit.nets.add(net)
            return Terminal(net)

        aliases = cell.aliases if active else deck_aliases + cell.aliases
        for line, first, others in aliases:
            a = resolve(first)
            for other in others:
                link(f'{instance}/line {line}', a, resolve(other))
        for element in cell.elements:
            location = f'{instance}/{element.name}'
            terminals = tuple(resolve(net) for net in element.nodes)
            kind = element.name[0].lower()
            if kind == 'x':
                child = cells.get(element.model.casefold())
                if child is None:
                    raise InputError(f'{location}: undefined subcircuit {element.model!r}')
                if len(child.pins) != len(terminals):
                    raise InputError(f'{location}: expected {len(child.pins)} pins for {child.name!r}')
                walk(child, (*path, element.name), (*active, key), terminals, boundaries)
            elif kind == 'm':
                mos = Mos(location, element.model, terminals)
                circuit.mos.append(mos)
                for context in boundaries:
                    context.mos.append(mos)
            elif kind == 'r':
                a, b = terminals
                link(location, a, b, element.resistance)
            elif kind == 'd':
                anode, cathode = terminals
                circuit.diodes.append(Diode(location, element.model, anode.net, cathode.net))

    walk(selected, (selected.name,), ())
    return circuit


class Components:
    """Net equivalence with iterative path compression."""

    def __init__(self):
        self.parents = {}

    def find(self, net):
        while net in self.parents:
            parent = self.parents[net]
            self.parents[net] = self.parents.get(parent, parent)
            net = self.parents[net]
        return net

    def join(self, a, b):
        a, b = sorted((self.find(a), self.find(b)))
        if a != b:
            self.parents[b] = a


def finding(rule, instance, model, terminal, net, domain, detail):
    return dict(rule=rule, instance=instance, model=model, terminal=terminal, net=str(net), domain=domain,
                detail=detail)


def rail_shorts(circuit, wires):
    """Find rail pairs with a path below one ohm after collapsing parallel links."""
    for instance, net, first, second in circuit.port_shorts:
        domains = ','.join(sorted(first.domains | second.domains))
        detail = f'{first.name} and {second.name} rail pins are both wired to {net}'
        yield finding('ERC_RAIL_SHORT', instance, '', '', net, domains, detail)
    parallel = defaultdict(list)
    for link in circuit.links:
        # A large positive exponent can make the exact fraction too large to format.
        if link.a == link.b or link.ohms >= 1_000_000_000:
            continue
        a, b = wires.find(link.a), wires.find(link.b)
        # Keep paths within each wire so shorts between its rails retain their instance names.
        pair = (link.a, link.b) if a == b else (a, b)
        parallel[tuple(sorted(pair))].append(link)
    edges = defaultdict(list)
    for (a, b), links in parallel.items():
        ohms = Fraction(0)
        if all(link.ohms for link in links):
            ohms = 1 / sum(1 / Fraction(link.ohms) for link in links)
        if ohms < 1:
            instances = tuple(sorted(link.instance for link in links))
            edges[a].append((b, ohms, instances))
            edges[b].append((a, ohms, instances))
    rails = [(net, rail) for net, rail in sorted(circuit.rails.items()) if net in edges]
    for start, rail in rails:
        distances = {start: Fraction(0)}
        previous = {}
        queue = [(distances[start], start)]
        while queue:
            distance, net = heappop(queue)
            if distance != distances[net]:
                continue
            for neighbor, ohms, instances in edges[net]:
                total = distance + ohms
                if total < 1 and total < distances.get(neighbor, 1):
                    distances[neighbor] = total
                    previous[neighbor] = net, instances
                    heappush(queue, (total, neighbor))
        for end, other in rails:
            if end <= start or end not in distances:
                continue
            route = []
            node = end
            while node != start:
                node, instances = previous[node]
                route.append(instances)
            domains = ','.join(sorted(rail.domains | other.domains))
            location = route[-1][0]
            instances = ', '.join(instance for group in reversed(route) for instance in group)
            detail = f'{start} and {end} are joined by {distances[end]:.28g} ohm via {instances}'
            yield finding('ERC_RAIL_SHORT', location, '', '', start, domains, detail)


class Connectivity:
    """Track fixed rails and channel-connected signal regions separately."""

    def __init__(self, circuit):
        self.wires = Components()
        for link in circuit.links:
            if not link.ohms:
                self.wires.join(link.a, link.b)
        self.fixed = defaultdict(list)
        self.external_power = defaultdict(set)
        self.boundary_inputs = defaultdict(set)
        for net, rail in circuit.rails.items():
            wire = self.wires.find(net)
            self.fixed[wire].append(rail)
            if rail.power:
                self.external_power[wire].update(rail.domains)
        self.regions = Components()
        self.ground = defaultdict(set)
        channels = [mos.channel for mos in circuit.mos]
        paths = [(link.a, link.b) for link in circuit.links] + channels
        paths = [(self.wires.find(a), self.wires.find(b)) for a, b in paths]
        for a, b in paths:
            if a not in self.fixed and b not in self.fixed:
                self.regions.join(a, b)
        for a, b in paths:
            self.seed_region(a, b)
            self.seed_region(b, a)
        self.channel_driven = {self.region(net) for channel in channels for net in channel}
        self.driven = self.channel_driven.copy()
        self.boundary_crossings = set()
        rail_names = {rail.name.casefold() for rail in circuit.rails.values()}
        for boundary in circuit.boundaries:
            outputs, inputs, crossings = boundary_paths(boundary, self, rail_names)
            self.boundary_crossings.update(crossings)
            for pin in outputs:
                region = self.region(pin.net)
                self.external_power[region].add(pin.domain)
                self.driven.add(region)
            for pin in inputs:
                self.boundary_inputs[self.region(pin.net)].add(pin.domain)
        self.propagate_diodes(circuit.diodes)

    def propagate_diodes(self, diodes):
        forward = defaultdict(set)
        for diode in diodes:
            if self.wires.find(diode.cathode) not in self.fixed:
                forward[self.region(diode.anode)].add(self.region(diode.cathode))
        # A diode carries the full upper bound. Preserve its origin for
        # boundary-pin checks.
        for power in (self.external_power, self.boundary_inputs):
            seeds = ((target, domain) for source, targets in forward.items()
                     for domain in power.get(source, ()) for target in targets)
            for region, domains in trace_domains(forward, seeds).items():
                power[region].update(domains)
                self.driven.add(region)

    def seed_region(self, rail_net, signal):
        if signal in self.fixed:
            return
        region = self.regions.find(signal)
        for rail in self.fixed.get(rail_net, ()):
            if rail.power:
                self.external_power[region].update(rail.domains)
            else:
                self.ground[region].add(rail)

    def region(self, net):
        return self.regions.find(self.wires.find(net))

    def labels(self, net, *, power, include_shared=True):
        wire = self.wires.find(net)
        region = self.regions.find(wire)
        if power:
            return self.external_power.get(region, set()) | self.boundary_inputs.get(region, set())
        if wire in self.fixed:
            rails = self.fixed[wire]
        else:
            rails = self.ground.get(region, ())
        return {domain for rail in rails if not rail.power and (include_shared or len(rail.domains) == 1)
                for domain in rail.domains}

    def channel_domains(self, mos, *, include_shared=True):
        a, b = mos.channel
        a_region, b_region = self.region(a), self.region(b)
        # Physical supply evidence takes precedence when classifying a driver's channel.
        power = self.external_power.get(a_region, set()) | self.external_power.get(b_region, set())
        ground = (self.labels(a, power=False, include_shared=include_shared)
                  | self.labels(b, power=False, include_shared=include_shared))
        return power or ground or (self.labels(a, power=True) | self.labels(b, power=True))

    def drivers(self, net):
        return self.labels(net, power=True) or self.ground_drivers(net, self.driven)

    def external_drivers(self, net):
        # Supplies can reach a region through resistors. Ground-domain drivers
        # require a MOS channel.
        return self.external_power.get(self.region(net)) or self.ground_drivers(net, self.channel_driven)

    def ground_drivers(self, net, driven):
        region = self.region(net)
        if region in driven and region not in self.fixed:
            return self.labels(net, power=False, include_shared=False)
        return set()


def trace_domains(graph, seeds):
    labels = defaultdict(set)
    pending = list(seeds)
    while pending:
        node, domain = pending.pop()
        if domain in labels[node]:
            continue
        labels[node].add(domain)
        pending.extend((neighbor, domain) for neighbor in graph.get(node, ()))
    return labels


def boundary_paths(boundary, connectivity, rail_names):
    """Follow input-to-output signal paths entirely within one boundary instance."""
    local = Components()

    def node(term):
        # Two formals can bind the same external wire. Keep them distinct inside
        # the cell so an undeclared bypass cannot borrow a declared input's binding.
        formal = next((pin.name for pin in term.pins if pin.instance == boundary.instance), '')
        return term.net, formal

    def signal(term):
        return connectivity.wires.find(term.net) not in connectivity.fixed

    def gate_path(term):
        # A power-tied input keeps its formal identity even when it shares an
        # actual wire with a supply port. Only the input can seed its gate path.
        name = node(term)[1] or term.net.name
        return signal(term) or (name.casefold() not in rail_names and bool(connectivity.labels(term.net, power=True)))

    channel_terms = [(mos.terminals[0], mos.terminals[2]) for mos in boundary.mos]
    for a, b in boundary.links:
        if gate_path(a) and gate_path(b):
            local.join(node(a), node(b))
    for a, b in channel_terms:
        if signal(a) and signal(b):
            local.join(node(a), node(b))

    forward = defaultdict(set)
    reverse = defaultdict(set)
    gates = []
    driven = set()
    for mos, pair in zip(boundary.mos, channel_terms):
        channels = {local.find(node(term)) for term in pair if signal(term)}
        driven.update(channels)
        gate = mos.terminals[1]
        if gate_path(gate):
            key = local.find(node(gate))
            gates.append((mos.instance, key, channels))
            forward[key].update(channels)
            for channel in channels:
                reverse[channel].add(key)

    outputs = []
    inputs = []
    input_seeds = []
    output_seeds = []
    for port in boundary.ports:
        if not gate_path(port):
            continue
        binding = port.pins[-1]
        key = local.find(node(port))
        if key in driven:
            if signal(port) and binding.domain is not None:
                outputs.append(binding)
                output_seeds.append((key, binding.domain))
        else:
            input_seeds.append((key, binding.domain))
            if signal(port) and binding.domain is not None:
                inputs.append(binding)

    input_domains = trace_domains(forward, input_seeds)
    output_domains = trace_domains(reverse, output_seeds)
    crossings = {
        (instance, source, target)
        for instance, gate, channels in gates if None not in input_domains.get(gate, ())
        for source in input_domains.get(gate, ())
        for channel in channels for target in output_domains.get(channel, ())
    }
    return outputs, inputs, crossings


def mos_findings(mos, rating, connectivity, manifest):
    channels = connectivity.channel_domains(mos)
    bulk = mos.terminals[3].net
    pmos = rating.polarity == 'pmos'
    fixed = connectivity.fixed.get(connectivity.wires.find(bulk), ())
    ties = {domain for rail in fixed if rail.power == pmos for domain in rail.domains}
    candidates = channels or ties
    if pmos and candidates:
        highest = max(manifest.domains[domain].maximum for domain in candidates)
        candidates = {domain for domain in candidates if manifest.domains[domain].maximum == highest}
    if not candidates & ties or any(rail.power != pmos for rail in fixed):
        want = ('highest-voltage channel power rail' if pmos
                else 'channel ground or declared isolated p-well ground')
        yield finding('ERC_BULK_WELL_BIAS', mos.instance, mos.model, 'B', bulk, ','.join(sorted(channels)),
                      f'bulk must tie to its {want}')
    for name, terminal in zip('DGSB', mos.terminals):
        for domain in connectivity.labels(terminal.net, power=True):
            maximum = manifest.domains[domain].maximum
            if maximum > rating.maximum:
                yield finding('ERC_THIN_OXIDE_OVERVOLTAGE', mos.instance, mos.model, name, terminal.net, domain,
                              f'{maximum:g} V domain exceeds the {rating.maximum:g} V device limit')

    gate = mos.terminals[1]
    # A shared ground is a valid bulk tie and carries no voltage-domain evidence.
    targets = connectivity.channel_domains(mos, include_shared=False)
    if not channels and fixed:
        targets = connectivity.labels(bulk, power=pmos, include_shared=False)
    for source in connectivity.drivers(gate.net):
        for target in targets:
            if source == target:
                continue
            if (mos.instance, source, target) in connectivity.boundary_crossings:
                continue
            yield finding('ERC_UNSHIFTED_CROSSING', mos.instance, mos.model, 'G', gate.net, f'{source}->{target}',
                          f'{source} drives a {target} gate without a declared boundary pin')


def boundary_findings(circuit, connectivity):
    pins = (port.pins[-1] for boundary in circuit.boundaries for port in boundary.ports)
    for pin in pins:
        if pin.domain is None:
            continue
        rails = connectivity.fixed.get(connectivity.wires.find(pin.net), ())
        if rails:
            domains = {domain for rail in rails for domain in rail.domains}
            if pin.domain in domains:
                continue
        else:
            sources = connectivity.external_drivers(pin.net) | connectivity.boundary_inputs.get(
                connectivity.region(pin.net), set())
            domains = {source for source in sources if source != pin.domain}
        for source in domains:
            yield finding('ERC_UNSHIFTED_CROSSING', pin.instance, pin.cell, pin.name, pin.net,
                          f'{source}->{pin.domain}', f'boundary pin {pin.name} expects the {pin.domain} domain')


def report(top, devices=0, nets=0, violations=(), error=None):
    rows = sorted(violations, key=lambda row: tuple(row[key] for key in
                  ('rule', 'instance', 'model', 'terminal', 'net', 'domain', 'detail')))
    result = dict(status='fail' if rows or error else 'pass', top=top, devices_checked=devices,
                  nets_checked=nets, violations=rows)
    if error is not None:
        result['error'] = error
    return result


def audit(netlist, top, raw_manifest):
    manifest = parse_manifest(raw_manifest)
    circuit = flatten(netlist, top, manifest)
    unknown = [
        finding('ERC_UNKNOWN_DEVICE', mos.instance, mos.model, '', '', '', 'MOS model has no declared voltage limit')
        for mos in circuit.mos if mos.model.casefold() not in manifest.ratings
    ]
    if unknown:
        return 2, report(circuit.top, len(circuit.mos), len(circuit.nets), unknown)
    connectivity = Connectivity(circuit)
    violations = list(rail_shorts(circuit, connectivity.wires))
    for mos in circuit.mos:
        violations.extend(mos_findings(mos, manifest.ratings[mos.model.casefold()], connectivity, manifest))
    violations.extend(boundary_findings(circuit, connectivity))
    return int(bool(violations)), report(circuit.top, len(circuit.mos), len(circuit.nets), violations)


def write_report(path, target, result):
    contents = json.dumps(result, indent=2, sort_keys=True) + '\n'
    if path == Path('/dev/stdout'):
        sys.stdout.write(contents)
        sys.stdout.flush()
        return
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        umask = os.umask(0o777)
        os.umask(umask)
        mode = 0o666 & ~umask
    else:
        if not stat.S_ISREG(mode):
            path.write_text(contents, encoding='utf-8')
            return
        mode = stat.S_IMODE(mode)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=target.parent,
                                         prefix='.power_erc.', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(contents)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--netlist', required=True, type=Path)
    parser.add_argument('--top', required=True)
    parser.add_argument('--domains', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        output = args.out.resolve()
        for source in (args.netlist, args.domains):
            if output == source.resolve() or (
                args.out.exists() and source.exists() and os.path.samefile(args.out, source)
            ):
                raise InputError(f'--out aliases input file {source}')
    except (OSError, RuntimeError, InputError) as exc:
        print(f'power_erc: {exc}', file=sys.stderr)
        return 2
    try:
        code, result = audit(args.netlist.read_text(encoding='utf-8'), args.top,
                             args.domains.read_text(encoding='utf-8'))
    except (ValueError, OSError, RecursionError) as exc:
        code, result = 2, report(args.top, error=str(exc))
    try:
        write_report(args.out, output, result)
    except OSError as exc:
        print(f'power_erc: {exc}', file=sys.stderr)
        return 2
    return code


if __name__ == '__main__':
    sys.exit(main())
