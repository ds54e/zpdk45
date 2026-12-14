# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Static power-domain checks for self-contained, transistor-level SPICE/CDL.

Boundary bindings use case-insensitive names. Crossings must follow a declared
input-to-output path. Custom MOS models require explicit polarity.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import argparse
from bisect import bisect_left
from collections import defaultdict, namedtuple
from dataclasses import dataclass, field
from decimal import Decimal, DecimalException, localcontext
from fractions import Fraction
from heapq import heappop, heappush
from itertools import combinations
import json
from math import lcm
import os
import re
import stat
from struct import unpack
import tempfile
from typing import NamedTuple


class InputError(ValueError):
    """Invalid or unsupported input to the checker."""


Domain = NamedTuple('Domain', [('nominal', float), ('maximum', float)])
Rating = NamedTuple('Rating', [('maximum', float), ('polarity', str)])
Rail = NamedTuple('Rail', [('name', str), ('power', bool), ('domains', frozenset[str])])
Manifest = NamedTuple('Manifest', [('domains', dict[str, Domain]), ('rails', tuple[Rail, ...]),
                                   ('ratings', dict[str, Rating]), ('boundaries', dict[str, dict[str, str]])])

# Project values for core/HVT and the thick-oxide bound in devices/thkox/ac_range.json.
DEFAULT_RATINGS = {f'{prefix}fet_{family}': Rating(limit, f'{prefix}mos') for prefix in ('n', 'p')
                   for family, limit in (('core', 1.10), ('hvt', 1.10), ('thkox', 1.80))}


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
        shared = {True} <= declarations <= {True, None}
        if len(uses) != len(members) or (len(uses) > 1 and not shared):
            raise InputError(f'duplicate rail {key!r} requires an explicit shared ground')
        spelling, _, power, _ = min(uses)
        rails.append(Rail(spelling, power, members))

    ratings = DEFAULT_RATINGS.copy()
    for model, entry in named_entries(data.get('device_limits', {}), 'device_limits'):
        entry = (object_fields(entry, {'max_v', 'polarity'}, f'device_limits.{model}')
                 if isinstance(entry, dict) else {'max_v': entry})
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
    elements: dict = field(default_factory=dict)
    aliases: list = field(default_factory=list)


@dataclass(frozen=True)
class Element:
    name: str
    nodes: tuple[str, ...]
    model: str = ''
    resistance: Decimal | None = None
    multiplier: Decimal = Decimal(1)


SCALE = {name: power for name, power in zip(
    ('t', 'g', 'meg', 'k', '', 'm', 'u', 'n', 'p', 'f'), (12, 9, 6, 3, 0, -3, -6, -9, -12, -15))}
SPICE_NUMBER = r'([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)(meg|[tgkmunpf])?'


def _scaled_number(match):
    value = Decimal(match[1])
    with localcontext() as context:
        context.prec = max(context.prec, len(value.as_tuple().digits))
        return value.scaleb(SCALE[match[2] or ''])


def resistance(value, multiplier=None):
    match = re.fullmatch(SPICE_NUMBER + r'(?:ohms?)?', value.casefold())
    if not match:
        raise InputError(f'expected a literal resistor value, got {value!r}')
    try:
        ohms = _scaled_number(match)
    except DecimalException as exc:
        raise InputError(f'resistor value {value!r} is out of range') from exc
    if not ohms.is_finite() or ohms < 0:
        raise InputError(f'invalid resistor value {value!r}')
    if multiplier is None:
        return ohms, Decimal(1)
    match = re.fullmatch(SPICE_NUMBER, multiplier.casefold())
    if not match:
        raise InputError(f'expected a literal resistor multiplier, got {multiplier!r}')
    try:
        count = _scaled_number(match)
        if not count.is_finite() or count <= 0:
            raise InputError(f'resistor multiplier {multiplier!r} must be finite and positive')
        ohms / count  # Preserve the range check on the effective resistance.
        return ohms, count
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
            ohms, count = resistance(values[0] if values else positional[2], multipliers[0] if multipliers else None)
            return Element(name, tuple(positional[:2]), resistance=ohms, multiplier=count)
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
                if key in cell.elements:
                    raise InputError(f'duplicate instance {element.name!r}')
                cell.elements[key] = element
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


Pin = NamedTuple('Pin', [('instance', str), ('cell', str), ('name', str), ('net', Net), ('domain', str | None)])
Terminal = namedtuple('Terminal', 'net pins', defaults=((),))

@dataclass(frozen=True)
class Mos:
    instance: str
    model: str
    terminals: tuple[Terminal, ...]

    @property
    def channel(self):
        return self.terminals[0].net, self.terminals[2].net


@dataclass(frozen=True)
class Diode:
    instance: str
    model: str
    anode: Net
    cathode: Net


@dataclass(frozen=True)
class Link:
    instance: str
    a: Net
    b: Net
    nominal: Decimal
    multiplier: Decimal = Decimal(1)

    @property
    def exponent(self):
        return self.nominal.adjusted() - self.multiplier.adjusted()

    @property
    def ohms(self):
        if not self.nominal:
            return 0
        if not -40 <= self.exponent <= 9:
            return 1_000_000_000  # Leave extreme links to the network solve.
        return 1 / self.conductance()

    def conductance(self):
        exponent = self.exponent
        if abs(exponent) > 40:
            raise ValueError('extreme rail conductance requires a separate exponent')
        return self.mantissa() * Fraction(10)**-exponent

    def mantissa(self):
        nominal, count = (Fraction(Decimal((0, digits, 1 - len(digits))))
                          for _, digits, _ in (self.nominal.as_tuple(), self.multiplier.as_tuple()))
        return count / nominal


@dataclass
class Boundary:
    instance: str
    ports: list[Terminal] = field(default_factory=list)
    mos: list[Mos] = field(default_factory=list)
    links: list[tuple[Terminal, Terminal, Decimal]] = field(default_factory=list)


@dataclass
class Circuit:
    top: str
    rails: dict[Net, Rail]
    nets: set[Net] = field(default_factory=set)
    mos: list[Mos] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    diodes: list[tuple[Net, Net]] = field(default_factory=list)
    boundaries: list[Boundary] = field(default_factory=list)
    port_shorts: list[tuple[str, Net, Rail, Rail]] = field(default_factory=list)
    diode_instances: list[Diode] = field(default_factory=list)


def flatten(raw, top, manifest):
    selected, cells, globals_, deck_aliases = parse_netlist(raw, top)
    pins_by_cell = manifest.boundaries
    for name, bindings in pins_by_cell.items():
        if (cell := cells.get(name)) is not None:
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

        def link(location, a, b, ohms=Decimal(0), multiplier=Decimal(1)):
            circuit.links.append(Link(location, a.net, b.net, ohms, multiplier))
            for context in boundaries:
                context.links.append((a, b, ohms))

        if actuals is None:
            actuals = tuple(Terminal(root.setdefault(pin.casefold(), Net((), pin))) for pin in cell.pins)
            circuit.nets.update(term.net for term in actuals)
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
                inherited = (*inherited, Pin(instance, cell.name, pin, actual.net, bindings.get(canonical)))
            port = ports[canonical] = Terminal(actual.net, inherited)
            if boundary is not None:
                boundary.ports.append(port)

        circuit.port_shorts.extend((instance, net, rails_by_name[first], rails_by_name[second])
                                   for net, names in rail_ports.items() for first, second in combinations(sorted(names), 2))

        def resolve(name):
            canonical = name.casefold()
            if canonical in ports:
                return ports[canonical]
            scope = root if canonical in globals_ else local
            net = scope.setdefault(canonical, Net(() if scope is root else path, name))
            circuit.nets.add(net)
            return Terminal(net)

        for line, first, others in (cell.aliases if active else deck_aliases + cell.aliases):
            a = resolve(first)
            for other in others:
                link(f'{instance}/line {line}', a, resolve(other))
        for element in cell.elements.values():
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
                link(location, *terminals, element.resistance, element.multiplier)
            elif kind == 'd':
                anode, cathode = (term.net for term in terminals)
                circuit.diodes.append((anode, cathode))
                circuit.diode_instances.append(Diode(location, element.model, anode, cathode))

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


def diode_findings(circuit, connectivity, manifest):
    fixed = connectivity.fixed
    for diode in circuit.diode_instances:
        a = connectivity.wires.find(diode.anode)
        k = connectivity.wires.find(diode.cathode)
        if a == k or a not in fixed or k not in fixed:
            continue
        anode_rails, cathode_rails = fixed[a], fixed[k]
        anode_maximum = max((manifest.domains[domain].maximum
                             for rail in anode_rails if rail.power for domain in rail.domains), default=0.0)
        cathode_minimum = min(manifest.domains[domain].nominal if rail.power else 0.0
                              for rail in cathode_rails for domain in rail.domains)
        if cathode_minimum < anode_maximum:
            anodes = ', '.join(sorted(rail.name for rail in anode_rails))
            cathodes = ', '.join(sorted(rail.name for rail in cathode_rails))
            domains = ','.join(sorted({domain for rail in anode_rails + cathode_rails for domain in rail.domains}))
            detail = f'diode from {anodes} to {cathodes} can be forward biased'
            yield finding('ERC_RAIL_SHORT', diode.instance, diode.model, 'A', diode.anode, domains, detail)


def rail_shorts(circuit, wires):
    """Find rail pairs with a path below one ohm after collapsing parallel links."""
    reported = {tuple(sorted((Net((), first.name), Net((), second.name))))
                for _, _, first, second in circuit.port_shorts}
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
            reported.add((start, end))
            yield finding('ERC_RAIL_SHORT', location, '', '', start, domains, detail)
    yield from _effective_rail_shorts(circuit, wires, reported)


class _Powers(dict):
    """Sparse integer coefficients indexed by powers of ten."""

    def __sub__(self, other):
        return _Powers((power, coeff) for power in self.keys() | other.keys()
                       if (coeff := self.get(power, 0) - other.get(power, 0)))

    def __mul__(self, other):
        terms = defaultdict(int)
        for a, x in self.items():
            for b, y in other.items():
                terms[a + b] += x * y
        return _Powers((power, coeff) for power, coeff in terms.items() if coeff)

    def __floordiv__(self, other):
        quotient, leading = _Powers(), max(other)
        if len(other) == 1:
            return _Powers((power - leading, coeff // other[leading]) for power, coeff in self.items())
        while self:
            power = max(self)
            coeff, remainder = divmod(self[power], other[leading])
            assert remainder == 0
            term = _Powers({power - leading: coeff})
            quotient.update(term)
            self = self - term * other
        return quotient

    def sign(self):
        carry = leftover = 0
        previous = min(self, default=0)
        for power, coeff in sorted(self.items()):
            gap = power - previous
            # A gap wider than the carry cannot reach the next coefficient.
            carry, remainder = (divmod(carry, 10**gap) if gap < abs(carry).bit_length()
                                else (-int(carry < 0), carry))
            leftover |= bool(remainder)
            carry, previous = carry + coeff, power
        return (carry > 0) - (carry < 0) or leftover


def _rounded_resistance(numerator, denominator):
    if numerator.keys() == denominator.keys() == {0}:
        return float(Fraction(numerator[0], denominator[0]))

    def at_or_below_midpoint(bits):
        lower, upper = (unpack('>d', n.to_bytes(8, 'big'))[0] for n in (bits, bits + 1))
        midpoint = (Fraction(lower) + Fraction(upper)) / 2
        side = (numerator * {0: midpoint.denominator} - denominator * {0: midpoint.numerator}).sign()
        return side < 0 or (side == 0 and bits % 2 == 0)

    bits = bisect_left(range(0x3ff0000000000000), True, key=at_or_below_midpoint)
    return unpack('>d', bits.to_bytes(8, 'big'))[0]


def _rail_resistance(links, start, end):
    # Ground end, inject unit current at start, and clear the mantissa denominators.
    weights = [(a, b, link.mantissa(), -link.exponent) if abs(link.exponent) > 40
               else (a, b, link.conductance(), 0) for a, b, link in links]
    scale = lcm(*(value.denominator for _, _, value, _ in weights))
    nodes = sorted({node for a, b, _, _ in weights for node in (a, b)} - {start, end}) + [start]
    indices, size = {node: i for i, node in enumerate(nodes)}, len(nodes)
    zero, divisor = _Powers(), _Powers({0: 1})
    matrix = [defaultdict(_Powers) for _ in nodes]
    matrix[-1][size] = divisor
    for a, b, value, power in weights:
        coeff = scale // value.denominator * value.numerator
        for u, v in ((a, b), (b, a)):
            if u != end:
                i = indices[u]
                matrix[i][i] -= {power: -coeff}
                if v != end:
                    matrix[i][indices[v]] -= {power: coeff}
    # Fraction-free Gauss–Jordan puts all voltages over the same determinant.
    for i, pivot in enumerate(matrix):
        diagonal = pivot.pop(i)
        for j, row in enumerate(matrix):
            if j != i:
                factor = row.pop(i, zero)
                columns = row.keys() | pivot.keys() if factor else row
                matrix[j] = {k: value for k in columns if
                             (value := (diagonal * row.get(k, zero) - factor * pivot.get(k, zero)) // divisor)}
        divisor = diagonal
    numerator = matrix[-1].get(size, zero) * {0: scale}
    if (numerator - divisor).sign() >= 0:
        return None, []
    potentials = {end: zero, **{node: row.get(size, zero) for node, row in zip(nodes, matrix)}}
    return _rounded_resistance(numerator, divisor), [
        link.instance for a, b, link in links if (potentials[a] - potentials[b]).sign()]


def _effective_rail_shorts(circuit, wires, reported):
    components, branches, rails = Components(), defaultdict(list), defaultdict(list)
    links = [(a, b, link) for link in circuit.links if link.nominal
             if (a := wires.find(link.a)) != (b := wires.find(link.b))]
    for a, b, _ in links:
        components.join(a, b)
    for a, b, link in links:
        branches[components.find(a)].append((a, b, link))
    for net in sorted(circuit.rails):
        wire = wires.find(net)
        rails[components.find(wire)].append((net, wire))
    for component, terminals in rails.items():
        for (start, a), (end, b) in combinations(terminals, 2):
            if a == b or (start, end) in reported:
                continue
            ohms, active = _rail_resistance(branches[component], a, b)
            if ohms is not None:
                instances = sorted(active)
                domains = ','.join(sorted(circuit.rails[start].domains | circuit.rails[end].domains))
                detail = f'{start} and {end} have effective resistance {ohms:.28g} ohm via {", ".join(instances)}'
                yield finding('ERC_RAIL_SHORT', instances[0], '', '', start, domains, detail)


class Connectivity:
    """Track fixed rails and channel-connected signal regions separately."""

    def __init__(self, circuit):
        self.wires = Components()
        for link in circuit.links:
            if not link.nominal:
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
        for anode, cathode in diodes:
            if self.wires.find(cathode) not in self.fixed:
                forward[self.region(anode)].add(self.region(cathode))
        # A diode carries the full upper voltage bound and its origin.
        for power in (self.external_power, self.boundary_inputs):
            seeds = ((target, domain) for source, targets in forward.items()
                     for domain in power.get(source, ()) for target in targets)
            for region, domains in trace_domains(forward, seeds).items():
                power[region].update(domains)
                self.driven.add(region)

    def seed_region(self, rail_net, signal):
        if signal not in self.fixed:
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
        rails = self.fixed[wire] if wire in self.fixed else self.ground.get(region, ())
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
        # Ground-domain drivers require a MOS channel.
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

    def _power_gate_path(term):
        name = node(term)[1] or ('' if term.net.scope else term.net.name)
        return signal(term) or (name.casefold() not in rail_names and bool(connectivity.labels(term.net, power=True)))

    ground_declared = {node(port) for port in boundary.ports
                       if port.pins[-1].domain is not None and node(port)[1].casefold() not in rail_names
                       and not signal(port) and connectivity.labels(port.net, power=False)}
    ground_aliases = Components()
    for a, b, ohms in boundary.links:
        # A zero-ohm link preserves fixed-wire identity. Follow only scoped aliases.
        if ground_declared and not ohms and all(key in ground_declared or (not key[1] and key[0].scope)
                                                for key in (node(a), node(b))):
            ground_aliases.join(node(a), node(b))
    ground_roots = {ground_aliases.find(key) for key in ground_declared}

    def gate_path(term):
        return _power_gate_path(term) or ground_aliases.find(node(term)) in ground_roots

    channel_terms = [(mos.terminals[0], mos.terminals[2]) for mos in boundary.mos]
    for a, b, _ in boundary.links:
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

    outputs, inputs, input_seeds, output_seeds = [], [], [], []
    for port in boundary.ports:
        if not gate_path(port):
            continue
        binding = port.pins[-1]
        domain = None if node(port)[1].casefold() in rail_names else binding.domain
        key = local.find(node(port))
        declared_signal = domain is not None and signal(port)
        if key in driven:
            if declared_signal:
                outputs.append(binding)
                output_seeds.append((key, domain))
        else:
            input_seeds.append((key, domain))
            if declared_signal:
                inputs.append(binding)

    input_domains, output_domains = trace_domains(forward, input_seeds), trace_domains(reverse, output_seeds)
    crossings = {(instance, source, target) for instance, gate, channels in gates
                 if None not in input_domains.get(gate, ()) for source in input_domains.get(gate, ())
                 for channel in channels for target in output_domains.get(channel, ())}
    return outputs, inputs, crossings


def mos_findings(mos, rating, connectivity, manifest):
    channels = connectivity.channel_domains(mos)
    gate, bulk = mos.terminals[1].net, mos.terminals[3].net
    pmos = rating.polarity == 'pmos'
    fixed = connectivity.fixed.get(connectivity.wires.find(bulk), ())
    ties = {domain for rail in fixed if rail.power == pmos for domain in rail.domains}
    nmos_ground = {domain for net in mos.channel if not pmos and connectivity.wires.find(net) in connectivity.fixed
                   for domain in connectivity.labels(net, power=False)}
    candidates = nmos_ground or channels or ties
    if pmos and candidates:
        highest = max(manifest.domains[domain].maximum for domain in candidates)
        candidates = {domain for domain in candidates if manifest.domains[domain].maximum == highest}
    if not candidates & ties or any(rail.power != pmos for rail in fixed):
        want = ('highest-voltage channel power rail' if pmos
                else 'channel ground or declared isolated p-well ground')
        yield finding('ERC_BULK_WELL_BIAS', mos.instance, mos.model, 'B', bulk,
                      ','.join(sorted(nmos_ground or channels)), f'bulk must tie to its {want}')
    for name, terminal in zip('DGSB', mos.terminals):
        for domain in connectivity.labels(terminal.net, power=True):
            maximum = manifest.domains[domain].maximum
            if maximum > rating.maximum:
                yield finding('ERC_THIN_OXIDE_OVERVOLTAGE', mos.instance, mos.model, name, terminal.net, domain,
                              f'{maximum:g} V domain exceeds the {rating.maximum:g} V device limit')

    # A shared ground is a valid bulk tie and carries no voltage-domain evidence.
    targets = connectivity.channel_domains(mos, include_shared=False)
    if not targets and fixed:
        targets = connectivity.labels(bulk, power=pmos, include_shared=False)
    crossing_reported = False
    for source in connectivity.drivers(gate):
        for target in targets:
            if source == target or (mos.instance, source, target) in connectivity.boundary_crossings:
                continue
            crossing_reported = True
            yield finding('ERC_UNSHIFTED_CROSSING', mos.instance, mos.model, 'G', gate, f'{source}->{target}',
                          f'{source} drives a {target} gate without a declared boundary pin')
    if crossing_reported:
        return

    d, s = mos.channel
    d_root, s_root = connectivity.wires.find(d), connectivity.wires.find(s)
    if d_root == s_root:
        return
    d_power = {domain for rail in connectivity.fixed.get(d_root, ()) if rail.power for domain in rail.domains}
    s_power = {domain for rail in connectivity.fixed.get(s_root, ()) if rail.power for domain in rail.domains}
    if d_power and s_power:
        source, target = ','.join(sorted(s_power)), ','.join(sorted(d_power))
        yield finding('ERC_UNSHIFTED_CROSSING', mos.instance, mos.model, 'D', d, f'{source}->{target}',
                      f'MOS channel connects power rails at {s} and {d}')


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
    status = 'fail' if rows or error else 'pass'
    return dict(status=status, top=top, devices_checked=devices, nets_checked=nets,
                violations=rows, **({'error': error} if error is not None else {}))


def audit(netlist, top, raw_manifest):
    manifest = parse_manifest(raw_manifest)
    circuit = flatten(netlist, top, manifest)
    unknown = [finding('ERC_UNKNOWN_DEVICE', mos.instance, mos.model, '', '', '', 'MOS model has no declared voltage limit')
               for mos in circuit.mos if mos.model.casefold() not in manifest.ratings]
    if unknown:
        return 2, report(circuit.top, len(circuit.mos), len(circuit.nets), unknown)
    connectivity = Connectivity(circuit)
    violations = [*rail_shorts(circuit, connectivity.wires), *diode_findings(circuit, connectivity, manifest),
                  *boundary_findings(circuit, connectivity)]
    violations.extend(row for mos in circuit.mos
                      for row in mos_findings(mos, manifest.ratings[mos.model.casefold()], connectivity, manifest))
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
        try:
            code, result = audit(args.netlist.read_text(encoding='utf-8'), args.top,
                                 args.domains.read_text(encoding='utf-8'))
        except (ValueError, OSError, RecursionError) as exc:
            code, result = 2, report(args.top, error=str(exc))
        write_report(args.out, output, result)
    except (OSError, RuntimeError, InputError) as exc:
        print(f'power_erc: {exc}', file=sys.stderr)
        return 2
    return code


if __name__ == '__main__':
    sys.exit(main())
