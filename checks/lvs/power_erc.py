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
import math
from math import lcm
import operator
import os
import re
import stat
from struct import unpack
import tempfile
from typing import NamedTuple

from checks.lvs._power_erc_cap import Components, GateExcitation, NetworkError, pulled_up
from generators.klayout.netlist_ref import physical_lines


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
    keys = [key for key, _ in pairs]
    if duplicate := next((key for key in keys if keys.count(key) > 1), None):
        raise InputError(f'duplicate JSON key {duplicate!r}')
    return dict(pairs)

def voltage(value, where):
    if type(value) not in (int, float) or not 0 < value <= sys.float_info.max:
        raise InputError(f'{where} must be a finite positive voltage')
    return float(value)

def parse_manifest(raw):
    data = object_fields(json.loads(raw, object_pairs_hook=unique_json_object),
                         {'domains', 'device_limits', 'boundary_cells'}, 'manifest')
    domains, rail_uses = {}, defaultdict(list)
    for name, entry in named_entries(data.get('domains'), 'domains'):
        object_fields(entry, {'power', 'ground', 'nominal_v', 'max_v', 'shared_ground', 'isolated_grounds'}, name)
        nominal = voltage(entry.get('nominal_v'), f'{name}.nominal_v')
        maximum = voltage(entry.get('max_v'), f'{name}.max_v')
        if maximum < nominal:
            raise InputError(f'{name}.max_v must be at least nominal_v')
        shared, isolated = entry.get('shared_ground'), entry.get('isolated_grounds', [])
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
    elements: list = field(default_factory=list)
    aliases: list = field(default_factory=list)
    instances: set = field(default_factory=set)
    models: set[str] = field(default_factory=set)
    params: frozenset[str] = frozenset()
    declared: set[str] = field(default_factory=set)
    cards: dict[str, str] = field(default_factory=dict)
    defaults: dict[str, str] = field(default_factory=dict)
    deck: dict[str, str] = field(default_factory=dict)

@dataclass(frozen=True)
class Element:
    name: str
    nodes: tuple[str, ...]
    model: str = ''
    resistance: Decimal | tuple | None = None
    multiplier: Decimal = Decimal(1)
    values: tuple = ()
    capacitance: tuple = ()  # The value, then any multiplier, each a number or an expression.

SCALE = {name: power for name, power in zip(
    ('t', 'g', 'meg', 'k', '', 'm', 'u', 'n', 'p', 'f'), (12, 9, 6, 3, 0, -3, -6, -9, -12, -15))}
SPICE_NUMBER = r'([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)(meg|[tgkmunpf])?'
CAPACITANCE_LITERAL = SPICE_NUMBER + '[a-z]*'
DIODE_OPTION = re.compile(SPICE_NUMBER + r'[a-z]*|off|thermal', re.I)
EXPRESSION = re.compile(r"\{[^{}]*\}|'[^']*'")
INLINE_COMMENT = re.compile(r"""("[^"]*"|'[^']*')|(?://|;|(?<!\S)\$).*""")

TOKEN = re.compile(r'\s*(?:(?P<number>(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)(?P<scale>meg|[tgkmunpf])?[a-z]*'
                   r'|(?P<name>[a-z_]\w*)|(?P<op>\*\*|&&|\|\||[<>=!]=|[-+*/^<>?:(),!]))', re.I)
BINARY = (('||',), ('&&',), ('==', '!='), ('<', '>', '<=', '>='), ('+', '-'), ('*', '/'))
OPERATORS = {'+': operator.add, '-': operator.sub, '*': operator.mul, '/': operator.truediv, '**': lambda base, exponent: math.pow(abs(base), exponent),
             '==': operator.eq, '!=': operator.ne, '<': operator.lt, '>': operator.gt, '<=': operator.le,
             '>=': operator.ge}
FUNCTIONS = {'abs': abs, 'ceil': math.ceil, 'exp': math.exp, 'floor': math.floor, 'ln': math.log, 'max': max,
             'min': min, 'pow': math.pow, 'sqrt': math.sqrt}

def _scaled_number(match):
    value = Decimal(match[1])
    with localcontext() as context:
        context.prec = max(context.prec, len(value.as_tuple().digits))
        return value.scaleb(SCALE[match[2] or ''])

def parse_expression(text):
    """Parse a SPICE parameter expression into a tree; malformed text or an unsupported function is an error."""
    items, position = [], 0
    while text[position:].strip():
        match = TOKEN.match(text, position)
        if match is None:
            raise InputError(f'invalid parameter expression {text!r}')
        position = match.end()
        items.append(('number', float(Decimal(match['number']).scaleb(SCALE[(match['scale'] or '').lower()])))
                     if match['number'] is not None else ('name', match['name']) if match['name'] else ('op', match['op']))
    items.append(('end', None))
    index = 0
    def take(*symbols):
        nonlocal index
        if items[index][0] == 'op' and items[index][1] in symbols:
            index += 1
            return items[index - 1][1]
    def expect(symbol):
        if take(symbol) is None:
            raise InputError(f'invalid parameter expression {text!r}')

    def ternary():
        condition = binary(0)
        if take('?') is None:
            return condition
        chosen = ternary()
        expect(':')
        return '?', condition, chosen, ternary()

    def binary(level):
        if level == len(BINARY):
            return unary()
        left = binary(level + 1)
        while (symbol := take(*BINARY[level])) is not None:
            left = 'op', symbol, left, binary(level + 1)
        return left

    def operand():
        symbol = take('-', '+', '!')
        return ('un', symbol, operand()) if symbol else atom()

    def unary():
        if (symbol := take('-', '+', '!')) is not None:
            return 'un', symbol, unary()
        base = atom()
        while take('**', '^'):  # ngspice groups a chain of powers from the left
            base = 'op', '**', base, operand()
        return base

    def atom():
        nonlocal index
        kind, value = items[index]
        index += 1
        if kind == 'number':
            return 'num', value
        if kind == 'name':
            name = value.casefold()
            if take('(') is None:
                return 'name', name
            if name not in FUNCTIONS:
                raise InputError(f'unsupported function {value!r} in parameter expression {text!r}')
            arguments = []
            if take(')') is None:
                arguments.append(ternary())
                while take(',') is not None:
                    arguments.append(ternary())
                expect(')')
            return ('call', name, *arguments)
        if (kind, value) == ('op', '('):
            inner = ternary()
            expect(')')
            return inner
        raise InputError(f'invalid parameter expression {text!r}')
    tree = ternary()
    if items[index][0] != 'end':
        raise InputError(f'invalid parameter expression {text!r}')
    return tree

def expression_names(tree):
    return {tree[1]} if tree[0] == 'name' else set().union(*(expression_names(c) for c in tree[1:] if isinstance(c, tuple)))

class Scope(dict):
    """Parameter bindings of one cell instance; a name it lacks is looked up in the enclosing scope."""

    def __init__(self, entries=(), parent=None):
        super().__init__(entries)
        self.parent = parent
        self.values = {}

def evaluate(tree, table, active=()):
    """Evaluate an expression tree; a parameter is a number or the text of an expression, evaluated once
    in the scope that defines it, never in the scope that happens to use it."""
    tag, *rest = tree
    if tag == 'num':
        return rest[0]
    if tag == 'name':
        name, owner = rest[0], table if isinstance(table, Scope) else Scope(table)
        while owner is not None and name not in owner:
            owner = owner.parent
        slot = id(owner), name
        if owner is None or slot in active:
            raise InputError(f'undefined or circular parameter {name!r}')
        if name not in owner.values:
            entry = owner[name]
            owner.values[name] = entry if isinstance(entry, float) else evaluate(parse_expression(
                entry[1:-1] if EXPRESSION.fullmatch(entry) else entry), owner, (*active, slot))
        return owner.values[name]

    def value(node):
        return evaluate(node, table, active)
    if tag == '?':
        return value(rest[1]) if value(rest[0]) else value(rest[2])
    if tag == 'call':
        return FUNCTIONS[rest[0]](*map(value, rest[1:]))
    if tag == 'un':
        number = value(rest[1])
        return {'-': -number, '+': number, '!': float(not number)}[rest[0]]
    symbol, left, right = rest
    if symbol in ('&&', '||'):
        first = bool(value(left))
        return float(first or bool(value(right))) if symbol == '||' else float(first and bool(value(right)))
    return float(OPERATORS[symbol](value(left), value(right)))

def parameter_resistance(tree, table, where):
    """Resistance of a native expression resistor at the nominal parameter values; unresolved is an error."""
    try:
        ohms = evaluate(tree, table)
        if not math.isfinite(ohms) or ohms < 0:
            raise ValueError(f'value {ohms}')
        return Decimal(repr(float(ohms)))
    except InputError:
        raise
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise InputError(f'{where}: resistor expression cannot be resolved ({exc})') from exc

def resistance(value, multiplier=None, declared=frozenset()):
    match = re.fullmatch(SPICE_NUMBER + r'(?:ohms?)?', value.casefold())
    expression = None
    if not match:
        if not EXPRESSION.fullmatch(value):
            raise InputError(f'expected a literal resistor value, got {value!r}')
        expression = parse_expression(value[1:-1])
        if not expression_names(expression) <= declared:
            raise InputError(f'expected a literal resistor value or declared parameters, got {value!r}')
    try:
        ohms = expression or _scaled_number(match)
    except DecimalException as exc:
        raise InputError(f'resistor value {value!r} is out of range') from exc
    if expression is None and (not ohms.is_finite() or ohms < 0):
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
        if expression is None:
            ohms / count  # Preserve the range check on the effective resistance.
        return ohms, count
    except DecimalException as exc:
        raise InputError(f'resistor multiplier {multiplier!r} produces an out-of-range value') from exc

def capacitance(words, table, where):
    """Effective farads of a C card (value * m * scale, each a literal or expression); zero couples nothing, a bad value is an error."""
    try:
        value, count, scale = (_scaled_number(m) if (m := re.fullmatch(CAPACITANCE_LITERAL, word.casefold())) else Decimal(repr(float(
            evaluate(parse_expression(word[1:-1] if EXPRESSION.fullmatch(word) else word), table)))) for word in words)
        total = value * count * scale
        if not (total.is_finite() and value >= 0 and count > 0 and scale > 0) or not -40 <= total.adjusted() <= 9:
            raise ValueError('negative, nonpositive multiplier or scale, or out of range')
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise InputError(f'{where}: capacitor value {" ".join(words)!r} cannot be resolved ({exc})') from exc
    return Fraction(total) or None

def logical_lines(raw):
    try:
        cards = physical_lines(raw)
    except ValueError as exc:
        raise InputError(str(exc)) from exc
    lines = []
    for number, line in enumerate(cards, 1):
        line = INLINE_COMMENT.sub(r'\1', line).strip()
        if not line or line.startswith('*'):
            continue
        if line.startswith('+'):
            if not lines:
                raise InputError(f'line {number}: orphan continuation')
            lines[-1] = lines[-1][0], f'{lines[-1][1]} {line[1:].strip()}'
        else:
            lines.append((number, line))
    return lines

def tokens(line):
    line = re.sub(r'\s*=\s*', '=', line)
    if re.match(r'[cdmrx]|\.(?:subckt|global|connect|alias)\b', line, re.I):
        line = re.sub(r"""(\{[^}]*\}|"[^"]*"|'[^']*'|[^\s(),=]+=[^\s{}"']+)|[(),]""",
                      lambda match: match[1] or ' ', line)
    pattern = re.compile(r"""(?:\{[^}]*\}|"[^"]*"|'[^']*'|[^\s{}"'])+""")
    words, end = [], 0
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

_WRAPPER_PARAMETERS = frozenset(('w', 'l', 'nf', 'm', 'as', 'ad', 'ps', 'pd'))
KNOWN_SUBCIRCUITS = {**{f'{polarity}fet_{family}_x': _WRAPPER_PARAMETERS for polarity in 'np'
                        for family in ('core', 'hvt', 'thkox')},
                     'cap_mom': frozenset(('bottom', 'top', 'fingers', 'l')),
                     'dio_np': frozenset(('w', 'l')), 'dio_pn': frozenset(('w', 'l')),
                     'res_poly': frozenset(('w', 'l')), 'var_nmos': frozenset(('w', 'l', 'nf')),
                     'ind_spiral': frozenset(('dout', 'w', 's', 'n'))}

def validate_subcircuit_parameters(name, parameters, allowed=frozenset()):
    """Accept finite numeric instance parameters that the callee declares or ZPDK45 defines; M must be 1."""
    if parameters and parameters[0].lower() == 'params:':
        parameters = parameters[1:]
    seen, values = set(), []
    for parameter in parameters:
        key, equals, value = parameter.partition('=')
        key = key.casefold()
        if not equals or key in seen or not (key == 'm' or key in allowed):
            raise InputError(f'unsupported subcircuit instance parameter on {name!r}: {" ".join(parameters)}')
        seen.add(key)
        match = re.fullmatch(SPICE_NUMBER, value.casefold())
        try:
            number = match and _scaled_number(match)
        except DecimalException as exc:
            raise InputError(f'subcircuit instance parameter {parameter!r} is out of range') from exc
        if number is None or not number.is_finite():
            raise InputError(f'subcircuit instance parameter {parameter!r} on {name!r} must be a finite number')
        if key == 'm' and number != 1:
            raise InputError(f'subcircuit instance {name!r} requires a unit multiplier, got {value!r}')
        if not math.isfinite(value := float(number)):
            raise InputError(f'subcircuit instance parameter {parameter!r} is out of range')
        values.append((key, value))
    return tuple(values)

def parse_element(words, local_models, deck_models, cells=None, declared=frozenset()):
    name, *fields = words
    kind = name[0].lower()
    positional, parameters = split_fields(fields)
    if kind == 'm' and len(positional) == 5:
        return Element(name, tuple(positional[:4]), positional[4])
    if kind == 'x' and positional:
        *nodes, model = positional
        callee = (cells or {}).get(model.casefold())
        values = validate_subcircuit_parameters(name, parameters, KNOWN_SUBCIRCUITS.get(model.casefold(), frozenset())
                                                | (callee.params if callee else frozenset()))
        if nodes and nodes[-1] == '/':
            nodes.pop()
        return Element(name, tuple(nodes), model, values=values)
    if kind == 'd' and len(positional) >= 3:
        count = 2
        if len(positional) > 3:
            candidate = positional[3].casefold()
            # A numeric token can follow a gnd terminal; the flags off and thermal can follow a two-terminal model.
            if candidate not in ('off', 'thermal') and (
                    positional[2].casefold() == 'gnd' or candidate in local_models
                    or candidate in deck_models or not DIODE_OPTION.fullmatch(candidate)):
                count = 3
        if all(map(DIODE_OPTION.fullmatch, positional[count+1:])):
            return Element(name, tuple(positional[:count]), positional[count])
    values = [word[2:] for word in parameters if word.lower().startswith('c=')]
    if kind == 'c' and len(positional) >= 2 and (values or len(positional) >= 3):
        keys = [word.split('=')[0].lower() for word in parameters]
        if not all('=' in word for word in parameters) or not set(keys) <= {'c', 'm', 'scale', 'ic'} or max(map(keys.count, ('c', 'm', 'scale'))) > 1 or len(positional) > 3 or any(
                w.lower().startswith('ic=') and not re.fullmatch(r'[+-]?(?:0+\.?0*|\.0+)(?:e[+-]?\d+)?', w[3:].lower()) for w in parameters):
            raise InputError(f'unsupported, duplicate, stray or precharged capacitor field on {name!r}')
        words = values or positional[2:]
        return Element(name, tuple(positional[:2]), capacitance=(next((w for w in words if re.fullmatch(
            CAPACITANCE_LITERAL, w.casefold())), words[0]), *(next((w[len(k) + 1:] for w in parameters if w.lower().startswith(
                k + '=')), '1') for k in ('m', 'scale'))))
    if kind == 'r' and len(positional) in (2, 3):
        for parameter in parameters:
            if not parameter.lower().startswith(('r=', 'm=')):
                raise InputError(f'unsupported resistor parameter {parameter!r} on {name!r}')
        values = [word[2:] for word in parameters if word.lower().startswith('r=')]
        if len(values) == 1 or (not values and len(positional) == 3):
            multipliers = [word[2:] for word in parameters if word.lower().startswith('m=')]
            if len(multipliers) > 1:
                raise InputError(f'duplicate resistor multiplier on {name!r}')
            ohms, count = resistance(values[0] if values else positional[2], multipliers[0] if multipliers else None,
                                     declared)
            return Element(name, tuple(positional[:2]), resistance=ohms, multiplier=count)
    raise InputError(f'invalid or unsupported element {name!r}')

def parse_netlist(raw, top=None):
    outer = Cell('top')
    top_key = None if top is None else name_key(top, 'top')
    cells, cell, element_cards, globals_, ended = {}, outer, [], {'0'}, False
    for number, line in logical_lines(raw):
        try:
            head, *words = tokens(line)
            directive = head.lower()
            if ended:
                raise InputError('extra content after .end')
            if directive == '.subckt':
                fields, formals = split_fields(words)
                if cell is not outer or not fields or fields[0].casefold() in cells:
                    raise InputError('invalid, nested or duplicate .subckt')
                name, *pins = fields
                defaults = {word.partition('=')[0].casefold(): word.partition('=')[2] for word in formals if '=' in word}
                cell = cells[name.casefold()] = Cell(name, tuple(pins), params=frozenset(defaults), defaults=defaults)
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
            elif directive == '.model' and words:
                cell.models.add(words[0].casefold())
            elif directive == '.param':
                cell.cards.update((word.partition('=')[0].casefold(), word.partition('=')[2]) for word in words if '=' in word)
                cell.declared.update(cell.cards)
            elif directive in ('.model', '.title', '.temp', '.option', '.options', '.op', '.tran',
                               '.ac', '.dc', '.save', '.print'):
                continue
            elif directive.startswith('.'):
                raise InputError(f'invalid or unsupported directive {head!r}')
            else:
                key = head.casefold()
                if key in cell.instances:
                    raise InputError(f'duplicate instance {head!r}')
                cell.instances.add(key)
                element_cards.append((number, cell, [head, *words]))
        except ValueError as exc:
            raise InputError(f'line {number}: {exc}') from exc
    if cell is not outer:
        raise InputError(f'missing .ends for {cell.name!r}')
    for cell in cells.values():
        cell.deck = outer.cards
    # An expression may name a parameter of any enclosing cell; evaluation rejects a name that is not in scope.
    known = frozenset(outer.declared.union(*(item.params | item.declared for item in cells.values())))
    for number, cell, words in element_cards:
        try:
            cell.elements.append(parse_element(words, cell.models, outer.models, cells, known))
        except ValueError as exc:
            raise InputError(f'line {number}: {exc}') from exc
    selected = outer if top_key is None else cells.get(top_key)
    if selected is None:
        raise InputError(f'missing top subcircuit {top!r}')
    if 'gnd' not in globals_:
        pending, visited = [selected], set()
        while pending:
            subckt = pending.pop()
            if id(subckt) in visited:
                continue
            visited.add(id(subckt))
            pending.extend(cells[key] for element in subckt.elements
                           if element.name[0].lower() == 'x' and (key := element.model.casefold()) in cells)
            if subckt is outer or any(pin.casefold() == 'gnd' for pin in subckt.pins):
                continue
            if (any(net.casefold() == 'gnd' for element in subckt.elements for net in element.nodes)
                    or any(net.casefold() == 'gnd' for _, first, others in subckt.aliases
                           for net in (first, *others))):
                raise InputError(f"subcircuit {subckt.name!r} uses bare 'gnd' without listing it as a port or '.global gnd'; "
                                 "use '0', add a port, or declare '.global gnd' (ngspice treats gnd as global unless 'set no_auto_gnd')")
    return selected, cells, globals_, [] if selected is outer else outer.aliases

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
    capacitors: list[tuple[Net, Net, Fraction]] = field(default_factory=list)
    zero_names: frozenset = frozenset(('0',))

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
    circuit = Circuit(selected.name, {root[key]: rail for key, rail in rails_by_name.items()},
                      zero_names=frozenset(globals_ & {'0', 'gnd'}))

    def walk(cell, path, active, actuals=None, boundaries=(), overrides=(), scope=None):
        instance = '/'.join(path)
        table = Scope({**cell.cards, **cell.defaults, **dict(overrides)}, Scope(cell.deck) if scope is None else scope)
        key = id(cell)
        if key in active:
            raise InputError(f'{instance}: recursive subcircuit {cell.name!r}')
        local = root if actuals is None else {}
        ports, rail_ports = {}, defaultdict(set)
        bindings = pins_by_cell.get(cell.name.casefold())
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

        def add_mos(mos):
            circuit.mos.append(mos)
            for context in boundaries:
                context.mos.append(mos)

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
        for element in cell.elements:
            location = f'{instance}/{element.name}'
            terminals = tuple(resolve(net) for net in element.nodes)
            kind = element.name[0].lower()
            if kind == 'x':
                child = cells.get(element.model.casefold())
                wrapper = element.model.casefold()
                guarded = wrapper.removesuffix('_x')
                if (child is None and wrapper in KNOWN_SUBCIRCUITS and guarded != wrapper and len(terminals) == 4
                        and guarded in manifest.ratings):
                    # ZPDK45's own guarded wrapper stands for one MOS of the model it wraps.
                    add_mos(Mos(location, guarded, terminals))
                    continue
                if child is None:
                    raise InputError(f'{location}: undefined subcircuit {element.model!r}')
                if len(child.pins) != len(terminals):
                    raise InputError(f'{location}: expected {len(child.pins)} pins for {child.name!r}')
                walk(child, (*path, element.name), (*active, key), terminals, boundaries, element.values, table)
            elif kind == 'm':
                add_mos(Mos(location, element.model, terminals))
            elif kind == 'c' and (farads := capacitance(element.capacitance, table, location)):
                circuit.capacitors.append((terminals[0].net, terminals[1].net, farads))
            elif kind == 'r':
                ohms = element.resistance
                if not isinstance(ohms, Decimal):
                    ohms = parameter_resistance(ohms, table, location)
                link(location, *terminals, ohms, element.multiplier)
            elif kind == 'd':
                anode, cathode = (term.net for term in terminals[:2])
                circuit.diodes.append((anode, cathode))
                circuit.diode_instances.append(Diode(location, element.model, anode, cathode))
    walk(selected, (selected.name,), ())
    return circuit

def finding(rule, instance, model, terminal, net, domain, detail):
    return dict(rule=rule, instance=instance, model=model, terminal=terminal, net=str(net), domain=domain, detail=detail)

def diode_findings(circuit, connectivity, manifest):
    fixed = connectivity.fixed
    for diode in circuit.diode_instances:
        a, k = connectivity.wires.find(diode.anode), connectivity.wires.find(diode.cathode)
        if a == k or a not in fixed or k not in fixed:
            continue
        anode_maximum = max((manifest.domains[domain].maximum
                             for rail in fixed[a] if rail.power for domain in rail.domains), default=0.0)
        cathode_minimum = min(manifest.domains[domain].nominal if rail.power else 0.0
                              for rail in fixed[k] for domain in rail.domains)
        if cathode_minimum < anode_maximum:
            anodes, cathodes = (', '.join(sorted(rail.name for rail in rails)) for rails in (fixed[a], fixed[k]))
            domains = ','.join(sorted({domain for rail in fixed[a] + fixed[k] for domain in rail.domains}))
            yield finding('ERC_RAIL_SHORT', diode.instance, diode.model, 'A', diode.anode, domains,
                          f'diode from {anodes} to {cathodes} can be forward biased')

def rail_shorts(circuit, wires):
    """Find rail pairs with a path below one ohm after collapsing parallel links."""
    reported = {tuple(sorted((Net((), first.name), Net((), second.name)))) for _, _, first, second in circuit.port_shorts}
    for instance, net, first, second in circuit.port_shorts:
        domains = ','.join(sorted(first.domains | second.domains))
        detail = f'{first.name} and {second.name} rail pins are both wired to {net}'
        yield finding('ERC_RAIL_SHORT', instance, '', '', net, domains, detail)
    parallel = defaultdict(list)
    for link in circuit.links:
        if link.a == link.b or link.ohms >= 1_000_000_000:
            continue
        a, b = wires.find(link.a), wires.find(link.b)
        # Keep paths within each wire so shorts between its rails retain their instance names.
        pair = (link.a, link.b) if a == b else (a, b)
        parallel[tuple(sorted(pair))].append(link)
    edges = defaultdict(list)
    for (a, b), links in parallel.items():
        ohms = 1 / sum(1 / Fraction(link.ohms) for link in links) if all(link.ohms for link in links) else Fraction(0)
        if ohms < 1:
            instances = tuple(sorted(link.instance for link in links))
            edges[a].append((b, ohms, instances))
            edges[b].append((a, ohms, instances))
    rails = [(net, rail) for net, rail in sorted(circuit.rails.items()) if net in edges]
    for start, rail in rails:
        distances, previous, queue = {start: Fraction(0)}, {}, [(Fraction(0), start)]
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
            route, node = [], end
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

def boundary_node(boundary, term):
    # Two formals can bind one external wire: keep them distinct so a bypass cannot borrow another's binding.
    formal = next((pin.name for pin in term.pins if pin.instance == boundary.instance), '')
    return term.net, formal

def boundary_aliases(boundary):
    """Join formals and cell-local names tied by zero-ohm links; fixed-wire identity stays separate."""
    aliases = Components()
    for a, b, ohms in boundary.links:
        keys = boundary_node(boundary, a), boundary_node(boundary, b)
        if not ohms and all(formal or net.scope for net, formal in keys):
            aliases.join(*keys)
    return aliases

class Connectivity:
    """Track fixed rails and channel-connected signal regions separately."""

    def __init__(self, circuit, manifest=None):
        self.manifest = manifest
        self.wires = Components()
        for link in circuit.links:
            if not link.nominal:
                self.wires.join(link.a, link.b)
        self.fixed = defaultdict(list)
        for net, rail in circuit.rails.items():
            self.fixed[self.wires.find(net)].append(rail)
        self.zero = {self.wires.find(net) for net in circuit.nets if net.name.casefold() in circuit.zero_names and not net.scope}
        self.passes = self.declared_passes(circuit)
        # A PMOS clamp is released when its signal can rise above the rail it is tied to: it then conducts.
        self.untied = set()
        while True:
            self.analyze(circuit)
            if not (live := {mos.instance for mos in circuit.mos if mos.instance not in self.untied and self.outranked(mos)}):
                break
            self.untied |= live
        self.transient = GateExcitation(circuit, self)
        self.coupled = self.transient.peaks

    def analyze(self, circuit):
        self.external_power, self.boundary_inputs = defaultdict(set), defaultdict(set)
        for wire, rails in self.fixed.items():
            for rail in rails:
                if rail.power:
                    self.external_power[wire].update(rail.domains)
        self.regions = Components()
        self.ground = defaultdict(set)
        # A declared pass channel and a PMOS held off by its power tie carry no supply evidence; an NMOS ground tie only labels.
        active = [mos for mos in circuit.mos
                  if mos.instance not in self.passes and not (self.tied_off(mos) and self.polarity(mos) == 'pmos')]
        # Only a conducting path, not a tied-off clamp, makes a ground label a driver of the swing.
        paths = [(link.a, link.b, True) for link in circuit.links] + [
            (*mos.channel, not self.tied_off(mos)) for mos in active]
        paths = [(self.wires.find(a), self.wires.find(b), live) for a, b, live in paths]
        for a, b, _ in paths:
            if a not in self.fixed and b not in self.fixed:
                self.regions.join(a, b)
        self.live_ground = defaultdict(set)
        for a, b, live in paths:
            self.seed_region(a, b, live)
            self.seed_region(b, a, live)
        self.channel_driven = {self.region(net) for mos in circuit.mos for net in mos.channel}
        self.driven = self.channel_driven.copy()
        # A tied-off clamp never drives its signal terminal, so it is no ground driver for the voltage swing.
        self.live = {self.region(net) for mos in circuit.mos if not self.tied_off(mos) for net in mos.channel}
        # A MOS whose channel ends are one wire (a dummy or capacitor) drives nothing.
        self.driving = {self.wires.find(net) for mos in circuit.mos if not self.tied_off(mos) and
                        self.wires.find(mos.channel[0]) != self.wires.find(mos.channel[1]) for net in mos.channel}
        # A declared level-shifting pass device may carry its gate rail's domain across its channel.
        self.boundary_crossings = {(instance, source, target) for instance, (sources, targets) in self.passes.items()
                                   for source in sources for target in targets}
        rail_names = {rail.name.casefold() for rail in circuit.rails.values()}
        for boundary in circuit.boundaries:
            outputs, inputs, crossings = boundary_paths(boundary, self, rail_names)
            self.boundary_crossings.update(crossings)
            for pin in outputs:
                region = self.region(pin.net)
                self.external_power[region].add(pin.domain)
                self.driven.add(region)
                self.live.add(region)
                self.driving.add(self.wires.find(pin.net))
            for pin in inputs:
                self.boundary_inputs[self.region(pin.net)].add(pin.domain)
        self.propagate_diodes(circuit.diodes)
    def polarity(self, mos):
        rating = (self.manifest.ratings if self.manifest else DEFAULT_RATINGS).get(mos.model.casefold())
        return rating.polarity if rating else {'p': 'pmos'}.get(mos.model.casefold()[:1], 'nmos')
    def tied_off(self, mos):
        """A gate on the rail that its channel terminal shares leaves Vgs at zero or reverse: it only clamps."""
        gate = self.wires.find(mos.terminals[1].net)
        power = self.polarity(mos) == 'pmos'
        # An NMOS is off on a ground tie and a PMOS on a power tie. Other ties let it pull the signal terminal.
        return mos.instance not in self.untied and gate in self.fixed and all(
            rail.power == power for rail in self.fixed[gate]) and gate in (
            self.wires.find(mos.terminals[index].net) for index in (0, 2))
    def outranked(self, mos):
        """A tied-off PMOS whose other terminal can rise above its rail's domain: the signal becomes its source."""
        if self.manifest is None or self.polarity(mos) != 'pmos' or not self.tied_off(mos):
            return False
        gate = self.wires.find(mos.terminals[1].net)
        limit = max(self.manifest.domains[domain].maximum for rail in self.fixed[gate] for domain in rail.domains)
        return any(self.manifest.domains[domain].maximum > limit for net in mos.channel
                   if self.wires.find(net) != gate for domain in self.labels(net, power=True))
    def swing(self, net):
        wire = self.wires.find(net)
        if wire in self.fixed:
            return {domain for rail in self.fixed[wire] if rail.power for domain in rail.domains}
        return self.labels(net, power=True) or self.ground_drivers(net, self.live, self.live_ground)
    def declared_passes(self, circuit):
        """NMOS channels gated by the low-side rail between boundary pins of a lower and a higher domain.
        A gate at the low-side rail keeps the low side within that rail, so the pin domains are a declared
        crossing and the channel does not merge the two signal regions. Any other gate rail or polarity
        keeps the conservative channel propagation.
        """
        passes = {}
        for boundary in circuit.boundaries if self.manifest else ():
            aliases = boundary_aliases(boundary)
            classes = defaultdict(set)
            for port in boundary.ports:
                if (domain := port.pins[-1].domain) is not None:
                    classes[aliases.find(boundary_node(boundary, port))].add(domain)
            for mos in boundary.mos:
                drain, gate, source, _ = mos.terminals
                gate_wire = self.wires.find(gate.net)
                if (gate_wire not in self.fixed or self.polarity(mos) != 'nmos'
                        or any(self.wires.find(term.net) in self.fixed for term in (drain, source))):
                    continue
                sides = [classes[aliases.find(boundary_node(boundary, term))] for term in (drain, source)]
                sources = {domain for rail in self.fixed[gate_wire] if rail.power for domain in rail.domains}
                if len(sides[0]) == len(sides[1]) == 1 and sides[0] != sides[1]:
                    maximum = self.manifest.domains
                    low, high = sorted((*sides[0], *sides[1]), key=lambda domain: maximum[domain].maximum)
                    if sources == {low} and maximum[low].maximum < maximum[high].maximum and pulled_up(
                            self, circuit, boundary, mos, drain if sides[0] == {high} else source, high, passes):
                        passes[mos.instance] = sources, {low, high}
        return passes
    def propagate_diodes(self, diodes):
        forward = defaultdict(set)
        for anode, cathode in diodes:
            if self.wires.find(cathode) not in self.fixed:
                forward[self.region(anode)].add(self.region(cathode))
        for power in (self.external_power, self.boundary_inputs):
            seeds = ((target, domain) for source, targets in forward.items()
                     for domain in power.get(source, ()) for target in targets)
            for region, domains in trace_domains(forward, seeds).items():
                power[region].update(domains)
                self.driven.add(region)
                self.live.add(region)
    def seed_region(self, rail_net, signal, live):
        if signal not in self.fixed:
            region = self.regions.find(signal)
            for rail in self.fixed.get(rail_net, ()):
                if rail.power:
                    self.external_power[region].update(rail.domains)
                else:
                    self.ground[region].add(rail)
                    if live:
                        self.live_ground[region].add(rail)
    def region(self, net):
        return self.regions.find(self.wires.find(net))
    def labels(self, net, *, power, include_shared=True, ground=None):
        region = self.regions.find(wire := self.wires.find(net))
        if power:
            return self.external_power.get(region, set()) | self.boundary_inputs.get(region, set())
        rails = self.fixed[wire] if wire in self.fixed else (self.ground if ground is None else ground).get(region, ())
        return {domain for rail in rails if not rail.power and (include_shared or len(rail.domains) == 1)
                for domain in rail.domains}
    def channel_domains(self, mos, *, include_shared=True, ground=None):
        nets = [net for net in mos.channel if self.wires.find(net) in self.fixed or not self.tied_off(mos)]
        # Physical supply evidence wins; a declared pass device spans both pin domains. A tied-off clamp uses its rail tie.
        power = set().union(*(self.external_power.get(self.region(net), set()) for net in nets)) | self.passes.get(
            mos.instance, (None, set()))[1]
        grounded = set().union(*(self.labels(net, power=False, include_shared=include_shared, ground=ground)
                                 for net in nets))
        return power or grounded or set().union(*(self.labels(net, power=True) for net in nets))
    def drivers(self, net):
        return self.labels(net, power=True) or self.ground_drivers(net, self.driven)
    def external_drivers(self, net):
        return self.external_power.get(self.region(net)) or self.ground_drivers(net, self.channel_driven)
    def ground_drivers(self, net, driven, ground=None):
        region = self.region(net)
        return self.labels(net, power=False, include_shared=False, ground=ground) if region in driven and region not in self.fixed else set()

def trace_domains(graph, seeds):
    labels, pending = defaultdict(set), list(seeds)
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
        return boundary_node(boundary, term)

    def signal(term):
        return connectivity.wires.find(term.net) not in connectivity.fixed

    def _power_gate_path(term):
        name = node(term)[1] or ('' if term.net.scope else term.net.name)
        return signal(term) or (name.casefold() not in rail_names and bool(connectivity.labels(term.net, power=True)))
    ground_declared = {node(port) for port in boundary.ports if port.pins[-1].domain is not None
                       and node(port)[1].casefold() not in rail_names and not signal(port)
                       and connectivity.labels(port.net, power=False)}
    ground_aliases = Components()
    for a, b, ohms in boundary.links:
        # A zero-ohm link preserves fixed-wire identity. Follow only scoped aliases.
        if ground_declared and not ohms and all(
                key in ground_declared or (not key[1] and key[0].scope) for key in (node(a), node(b))):
            ground_aliases.join(node(a), node(b))
    ground_roots = {ground_aliases.find(key) for key in ground_declared}

    def gate_path(term):
        return _power_gate_path(term) or ground_aliases.find(node(term)) in ground_roots
    channel_terms = [(mos.terminals[0], mos.terminals[2]) for mos in boundary.mos]
    passes = [mos.instance in connectivity.passes for mos in boundary.mos]
    for a, b, _ in boundary.links:
        if gate_path(a) and gate_path(b):
            local.join(node(a), node(b))
    for (a, b), through in zip(channel_terms, passes):
        if signal(a) and signal(b) and not through:
            local.join(node(a), node(b))
    forward, reverse, gates, driven, pulled = defaultdict(set), defaultdict(set), [], set(), set()
    for mos, pair, through in zip(boundary.mos, channel_terms, passes):
        channels = {local.find(node(term)) for term in pair if signal(term)}
        if through:
            pulled.update(channels)
        elif not connectivity.tied_off(mos):
            driven.update(channels)
        gate = mos.terminals[1]
        if gate_path(gate):
            key = local.find(node(gate))
            gates.append((mos.instance, key, channels))
            forward[key].update(channels)
            for channel in channels:
                reverse[channel].add(key)
    for a, b, ohms in boundary.links:
        # Only a pull to a power rail makes the far side of a pass device an output.
        for end, other in ((a, b), (b, a)):
            if ohms and signal(end) and any(rail.power for rail in connectivity.fixed.get(
                    connectivity.wires.find(other.net), ())) and local.find(node(end)) in pulled:
                driven.add(local.find(node(end)))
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

def well_stress_domains(transient, wire, ties, coupled):
    foreign = coupled.keys() - ties
    if not foreign:
        return set()
    peak = transient.well_swing(wire, ties)
    if peak <= max((transient.nominal[d] for d in ties), default=0):
        return set()
    # A diode can block a rail in isolation but let it contribute once the
    # well is on. Drop rails that do not raise the sequenced peak, trying
    # lower voltages first so redundant sources retain a representative.
    top = transient.maximum
    for domain in sorted(foreign, key=lambda d: (top[d], d)):
        without = transient.well_swing(wire, ties, foreign - {domain})
        if without >= peak:
            foreign.remove(domain)
            peak = without
    if not foreign:
        return ties
    highest = max(top[d] for d in foreign)
    return {d for d in foreign if top[d] == highest}

def mos_findings(mos, rating, connectivity, manifest):
    # The bulk reference uses conducting ground evidence: an off clamp's ground tie does not drive its terminal.
    channels = connectivity.channel_domains(mos, ground=connectivity.live_ground)
    gate, bulk = mos.terminals[1].net, mos.terminals[3].net
    pmos = rating.polarity == 'pmos'
    fixed = connectivity.fixed.get(connectivity.wires.find(bulk), ())
    ties = {domain for rail in fixed if rail.power == pmos for domain in rail.domains}
    nmos_ground = {domain for net in mos.channel if not pmos and connectivity.wires.find(net) in connectivity.fixed
                   for domain in connectivity.labels(net, power=False)}
    # Use the peak gate voltage across the supply ramp and settling interval.
    wire, top = connectivity.wires.find(gate), connectivity.transient.maximum
    joint = connectivity.coupled[''].get(wire, 0)
    coupled = {domain: nodes[wire] for domain, nodes in connectivity.coupled.items() if domain and wire in nodes}
    referenced, floating = nmos_ground or channels, set()
    if not referenced:
        # Check a PMOS against its nominal well bias. An NMOS needs the
        # ground of each domain contributing more than half its swing.
        if pmos:
            floating = well_stress_domains(connectivity.transient, wire, ties, coupled)
        else:
            floating = {domain for domain, volts in coupled.items() if volts > top[domain] / 2}
        referenced = connectivity.swing(gate) | floating
    candidates = referenced or ties
    if pmos and candidates:
        highest = max(manifest.domains[domain].maximum for domain in candidates)
        candidates = {domain for domain in candidates if manifest.domains[domain].maximum == highest}
        if referenced and not (nmos_ground or channels):
            candidates = {domain for domain in ties if manifest.domains[domain].maximum >= highest and not floating}
    gated = not (nmos_ground or channels) and referenced
    if gated and not pmos: candidates = ties if candidates <= ties else set()
    if not candidates & ties or any(rail.power != pmos for rail in fixed):
        want = (('power rail at or above its gate domain', 'ground of its gate domain') if gated else
                ('highest-voltage channel power rail', 'channel ground or declared isolated p-well ground'))[not pmos]
        yield finding('ERC_BULK_WELL_BIAS', mos.instance, mos.model, 'B', bulk,
                      ','.join(sorted(referenced)), f'bulk must tie to its {want}')
    for name, terminal in zip('DGSB', mos.terminals):
        labels = connectivity.labels(terminal.net, power=True)
        for domain in labels:
            maximum = manifest.domains[domain].maximum
            if maximum > rating.maximum:
                yield finding('ERC_THIN_OXIDE_OVERVOLTAGE', mos.instance, mos.model, name, terminal.net, domain,
                              f'{maximum:g} V domain exceeds the {rating.maximum:g} V device limit')
        # A peak can exceed even the highest rail after precharge. Suppress
        # only findings already emitted for a direct over-limit supply.
        if name == 'G' and joint > (limit := Fraction(str(rating.maximum))):
            alone = {domain for domain, volts in coupled.items() if volts > limit}
            contributors = [d for d, v in coupled.items() if v] or list(coupled)
            reported = {d for d in labels if top[d] > limit}
            for domain in sorted((alone or {max(contributors, key=top.get)}) - reported):
                yield finding('ERC_THIN_OXIDE_OVERVOLTAGE', mos.instance, mos.model, name, terminal.net, domain,
                              f'{float(joint):.4g} V coupled by capacitors exceeds the {rating.maximum:g} V device limit')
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
    if connectivity.wires.find(d) == connectivity.wires.find(s):
        return
    d_power, s_power = ({domain for rail in connectivity.fixed.get(connectivity.wires.find(net), ()) if rail.power
                         for domain in rail.domains} for net in (d, s))
    if d_power and s_power:
        source, target = ','.join(sorted(s_power)), ','.join(sorted(d_power))
        yield finding('ERC_UNSHIFTED_CROSSING', mos.instance, mos.model, 'D', d, f'{source}->{target}',
                      f'MOS channel connects power rails at {s} and {d}')

def boundary_findings(circuit, connectivity):
    for pin in (port.pins[-1] for boundary in circuit.boundaries for port in boundary.ports):
        if pin.domain is None:
            continue
        rails = connectivity.fixed.get(connectivity.wires.find(pin.net), ())
        if rails:
            domains = {domain for rail in rails for domain in rail.domains}
            if pin.domain in domains:
                continue
        else:
            sources = connectivity.external_drivers(pin.net) | connectivity.boundary_inputs.get(connectivity.region(pin.net), set())
            domains = {source for source in sources if source != pin.domain}
        for source in domains:
            yield finding('ERC_UNSHIFTED_CROSSING', pin.instance, pin.cell, pin.name, pin.net,
                          f'{source}->{pin.domain}', f'boundary pin {pin.name} expects the {pin.domain} domain')

def report(top, devices=0, nets=0, violations=(), error=None):
    rows = sorted(violations, key=lambda row: tuple(row[key] for key in
                  ('rule', 'instance', 'model', 'terminal', 'net', 'domain', 'detail')))
    return dict(status='fail' if rows or error else 'pass', top=top, devices_checked=devices, nets_checked=nets,
                violations=rows, **({'error': error} if error is not None else {}))

def audit(netlist, top, raw_manifest):
    manifest = parse_manifest(raw_manifest)
    circuit = flatten(netlist, top, manifest)
    if unknown := [finding('ERC_UNKNOWN_DEVICE', mos.instance, mos.model, '', '', '', 'MOS model has no declared voltage limit')
                   for mos in circuit.mos if mos.model.casefold() not in manifest.ratings]:
        return 2, report(circuit.top, len(circuit.mos), len(circuit.nets), unknown)
    try:
        connectivity = Connectivity(circuit, manifest)
        violations = [*rail_shorts(circuit, connectivity.wires), *diode_findings(circuit, connectivity, manifest),
                      *boundary_findings(circuit, connectivity)]
        violations.extend(row for mos in circuit.mos
                          for row in mos_findings(mos, manifest.ratings[mos.model.casefold()], connectivity, manifest))
    except NetworkError as exc:
        raise InputError(str(exc)) from exc
    return int(bool(violations)), report(circuit.top, len(circuit.mos), len(circuit.nets), violations)

def write_report(path, target, result):
    contents = json.dumps(result, indent=2, sort_keys=True) + '\n'
    if path == Path('/dev/stdout'):
        print(contents, end='', flush=True)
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
    parser.add_argument('--top', help='subcircuit to check (default: top-level circuit)')
    parser.add_argument('--domains', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        output = args.out.resolve()
        for source in (args.netlist, args.domains):
            if output == source.resolve() or (args.out.exists() and source.exists()
                                              and os.path.samefile(args.out, source)):
                raise InputError(f'--out aliases input file {source}')
        try:
            with args.netlist.open(encoding='utf-8', newline='') as stream:
                netlist = stream.read()
            code, result = audit(netlist, args.top, args.domains.read_text(encoding='utf-8'))
        except (ValueError, OSError, RecursionError) as exc:
            code, result = 2, report(args.top, error=str(exc))
        write_report(args.out, output, result)
    except (OSError, RuntimeError, InputError) as exc:
        print(f'power_erc: {exc}', file=sys.stderr)
        return 2
    return code

if __name__ == '__main__':
    sys.exit(main())
