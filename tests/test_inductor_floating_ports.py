# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the two-pin series path in each shipped spiral library section."""
from dataclasses import dataclass, field
import json
from math import isfinite
from pathlib import Path
import re
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
SECTIONS = ('typ', 'high', 'low')
PRIVATE = 'spiral_body'
NAME = r'[A-Za-z_][A-Za-z0-9_]*'
NODE = rf'(?:{NAME}|0)'
SPACE = r'[ \t]+'
# The emitters use decimal and lowercase scientific notation. Braces delimit
# a single coefficient value, whose arithmetic belongs to the simulator.
DECIMAL = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:e[+-][0-9]{2,3})?')
EXPRESSION = r'\{[A-Za-z0-9_., ()+*/^<>=&|?:-]+\}'
ASSIGNMENT = re.compile(rf'({NAME})=({EXPRESSION}|[^ \t{{}}]+)(?:{SPACE}|$)')
HEADER = re.compile(rf'({NODE}){SPACE}({NODE}){SPACE}params:{SPACE}(.+)')
FUNCTION = re.compile(rf'{NAME}\({NAME}(?:,{NAME})*\){SPACE}({EXPRESSION})')
INSTANCE = re.compile(rf'(X{NAME}){SPACE}({NODE}){SPACE}({NODE}){SPACE}({NAME}){SPACE}(.+)')
PASSIVE = re.compile(rf'([RL]{NAME}){SPACE}({NODE}){SPACE}({NODE}){SPACE}(.+)')


@dataclass
class Scope:
    name: str
    location: str
    header: str = ''
    definitions: list = field(default_factory=list)
    cards: list = field(default_factory=list)


def library_scopes(text):
    """Keep definitions and their cards in order across nested .ends."""
    sections = []
    scopes = []
    for number, raw in enumerate(text.split('\n'), 1):
        line = raw.strip(' \t')
        if not line or line.startswith('*'):
            continue
        command, *tail = re.split(SPACE, line, maxsplit=1)
        location = f'{scopes[-1].location}, line {number}' if scopes else f'line {number}'
        if command == '.lib' and not scopes and tail and tail[0] in SECTIONS:
            scopes.append(Scope(tail[0], tail[0]))
        elif len(scopes) == 1 and command == '.endl' and tail == [scopes[-1].name]:
            sections.append(scopes.pop())
        elif len(scopes) > 1 and command == '.ends' and tail == [scopes[-1].name]:
            scopes.pop()
        elif scopes and command == '.subckt' and tail:
            definition = re.fullmatch(rf'({NAME}){SPACE}(.+)', tail[0])
            if not definition:
                raise ValueError(f'{location}: malformed definition {line}')
            name, header = definition.groups()
            child = Scope(name, f'{scopes[-1].location} / {name}', header)
            scopes[-1].definitions.append(child)
            scopes.append(child)
        elif scopes and command not in ('.lib', '.endl', '.subckt', '.ends'):
            scopes[-1].cards.append(line)
        else:
            raise ValueError(f'{location}: unexpected card {line}')
    if scopes:
        raise ValueError(f'{scopes[-1].location}: missing scope end')
    names = [section.name for section in sections]
    if sorted(names) != sorted(SECTIONS):
        raise ValueError(f'expected one definition for each of {SECTIONS}, found {names}')
    return sections


def check_value(value, location):
    if re.fullmatch(EXPRESSION, value):
        return
    if not DECIMAL.fullmatch(value) or not isfinite(float(value)):
        raise ValueError(f'{location}: invalid value {value!r}')


def parameter_names(text, location):
    names = set()
    position = 0
    while position < len(text):
        assignment = ASSIGNMENT.match(text, position)
        if not assignment:
            raise ValueError(f'{location}: malformed assignment {text[position:]!r}')
        name, value = assignment.groups()
        name = name.lower()
        if name in names:
            raise ValueError(f'{location}: duplicate parameter {name}')
        check_value(value, f'{location} parameter {name}')
        names.add(name)
        position = assignment.end()
    return names


def element_cards(scope):
    elements = []
    for line in scope.cards:
        command, *tail = re.split(SPACE, line, maxsplit=1)
        if command == '.param':
            if not tail:
                raise ValueError(f'{scope.location}: empty .param')
            parameter_names(tail[0], f'{scope.location} .param')
        elif command == '.func':
            if not tail or not FUNCTION.fullmatch(tail[0]):
                raise ValueError(f'{scope.location}: malformed function {line}')
        else:
            elements.append(line)
    return elements


def only_definition(scope, expected):
    names = [definition.name for definition in scope.definitions]
    if names != [expected]:
        raise ValueError(f'{scope.location}: expected one {expected} definition, found {names}')
    return scope.definitions[0]


def interface(scope):
    match = HEADER.fullmatch(scope.header)
    if not match:
        raise ValueError(f'{scope.location}: malformed two-pin header {scope.header}')
    first, second, parameters = match.groups()
    pins = first.lower(), second.lower()
    if len(set(pins)) != 2 or {'0', 'gnd'}.intersection(pins):
        raise ValueError(f'{scope.location}: expected two distinct local pins, found {first} {second}')
    return pins, parameter_names(parameters, f'{scope.location} header')


def check_section(section, contract):
    if section.cards:
        raise ValueError(f'{section.location}: unexpected section cards {section.cards}')
    public_name = contract['name']
    definitions = [definition for definition in section.definitions if definition.name == public_name]
    if len(definitions) != 1:
        raise ValueError(f'{section.location}: expected one {public_name} definition, found {len(definitions)}')
    public, = definitions
    private = only_definition(public, PRIVATE)
    if private.definitions:
        names = [definition.name for definition in private.definitions]
        raise ValueError(f'{private.location}: unexpected nested definitions {names}')

    public_pins, public_parameters = interface(public)
    private_pins, private_parameters = interface(private)
    terminals = [terminal['name'] for terminal in contract['terminals']]
    if (public_pins != tuple(pin.lower() for pin in terminals)
            or public_parameters != {name.lower() for name in contract['parameters']}):
        raise ValueError(f'{public.location}: interface differs from the device contract')

    calls = element_cards(public)
    if len(calls) != 1:
        raise ValueError(f'{public.location}: expected one private call, found {calls}')
    call = INSTANCE.fullmatch(calls[0])
    if not call or call[4] != private.name:
        raise ValueError(f'{public.location}: expected a two-pin {private.name} call, found {calls[0]}')
    name, first, second, _, parameters = call.groups()
    if parameter_names(parameters, f'{public.location} {name}') != private_parameters:
        raise ValueError(f'{public.location} {name}: assignments differ from the private header')
    if {first.lower(), second.lower()} != set(public_pins):
        raise ValueError(f'{public.location}: {name} connects {first} to {second}, '
                         f'expected both public pins {" and ".join(terminals)}')

    cards = element_cards(private)
    connections = []
    for card in cards:
        passive = PASSIVE.fullmatch(card)
        if not passive:
            raise ValueError(f'{private.location}: unexpected active card {card}')
        name, first, second, value = passive.groups()
        check_value(value, f'{private.location} {name}')
        connections.append((name[0], first.lower(), second.lower()))
    if sorted(kind for kind, _, _ in connections) != ['L', 'R']:
        raise ValueError(f'{private.location}: expected one resistor and one inductor, '
                         f'found {", ".join(cards) or "no active cards"}')

    nodes = [node for _, first, second in connections for node in (first, second)]
    junctions = set(nodes) - set(private_pins)
    if (len(junctions) != 1 or {'0', 'gnd'}.intersection(junctions)
            or any(nodes.count(pin) != 1 for pin in private_pins)
            or any(first == second for _, first, second in connections)):
        raise ValueError(f'{private.location}: expected a series path between {" and ".join(private_pins)} '
                         f'through one local junction, found {", ".join(cards)}')


def connection_errors(text, contract):
    try:
        sections = library_scopes(text)
    except ValueError as error:
        return [str(error)]
    errors = []
    for section in sections:
        try:
            check_section(section, contract)
        except ValueError as error:
            errors.append(str(error))
    return errors


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class FloatingPortsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = json.loads((ROOT / 'devices/ind_spiral.json').read_text(encoding='utf-8'))
        cls.library = (ROOT / 'models/lib/zpdk45_inductor.lib').read_text(encoding='utf-8')

    def errors(self, text):
        return connection_errors(text, self.contract)

    def edit(self, text, pattern, replacement, count=1):
        edited, matches = re.subn(pattern, replacement, text, flags=re.MULTILINE)
        self.assertEqual(matches, count, pattern)
        return edited

    def edit_section(self, section, pattern, replacement):
        def edit_inside(match):
            return self.edit(match[0], pattern, replacement)

        return self.edit(self.library, rf'^\.lib {section}\n[\s\S]*?^\.endl {section}$', edit_inside)

    def test_shipped_series_path(self):
        self.assertEqual(self.errors(self.library), [])

    def test_uncalled_sibling_definition(self):
        passive = (ROOT / 'models/lib/zpdk45_passive.lib').read_text(encoding='utf-8')
        sibling = re.search(r'^\.subckt res_poly [\s\S]*?^\.ends res_poly$', passive, re.MULTILINE)
        self.assertIsNotNone(sibling, 'missing emitted res_poly definition')
        changed = self.edit_section('typ', r'^\.endl typ$', lambda match: f'{sibling[0]}\n{match[0]}')
        self.assertEqual(self.errors(changed), [])

    def test_duplicate_public_definition(self):
        changed = self.edit_section('typ', r'^\.subckt ind_spiral [\s\S]*?^\.ends ind_spiral$', r'\g<0>\n\g<0>')
        self.assertEqual(self.errors(changed), ['typ: expected one ind_spiral definition, found 2'])

    def test_grounded_wrapper_in_all_sections(self):
        changed = self.edit(self.library, r'^(X_body A )B(?= spiral_body )', r'\g<1>0', len(SECTIONS))
        self.assertCountEqual(self.errors(changed), [
            f'{section} / ind_spiral: X_body connects A to 0, expected both public pins A and B'
            for section in SECTIONS
        ])
        self.assertEqual(self.errors(self.library), [])

    def test_ground_shunt_in_each_private_body(self):
        for section in SECTIONS:
            with self.subTest(section=section):
                changed = self.edit_section(section, r'^\.ends spiral_body$', r'R_shunt b 0 100000\n\g<0>')
                errors = self.errors(changed)
                self.assertEqual(len(errors), 1, errors)
                self.assertRegex(errors[0], rf'^{section} / ind_spiral / spiral_body: '
                                 r'expected one resistor and one inductor, found .*R_shunt b 0 100000$')
                self.assertEqual(self.errors(self.library), [])

    def test_duplicate_private_call_parameter(self):
        changed = self.edit_section('typ', r'^X_body .*$', r'\g<0> raw_d={DOUT}')
        self.assertEqual(self.errors(changed), ['typ / ind_spiral X_body: duplicate parameter raw_d'])
        self.assertEqual(self.errors(self.library), [])

    def test_malformed_numeric_literal(self):
        for literal in ('1_000', '100k', '1000/1', 'nan', '١٠٠٠', '1e+999', '+1000', '.5', '1.'):
            with self.subTest(literal=literal):
                changed = self.edit_section('typ', r'^(R_body \w+ \w+ ).*$', rf'\g<1>{literal}')
                location = 'typ / ind_spiral / spiral_body R_body'
                self.assertEqual(self.errors(changed), [f'{location}: invalid value {literal!r}'])
                self.assertEqual(self.errors(self.library), [])

    def test_renamed_junction_reversed_terminals_and_reordered_cards(self):
        def rearrange(match):
            first, second = map(PASSIVE.fullmatch, (match[1], match[3]))
            junction, = {node.lower() for node in first.groups()[1:3]}.intersection(
                node.lower() for node in second.groups()[1:3])
            cards = []
            for card in (second, first):
                name, left, right, value = card.groups()
                left, right = ('local_join' if node.lower() == junction else node for node in (left, right))
                cards.append(f'{name} {right} {left} {value}')
            return match[2].join(cards)

        changed = self.edit_section('typ', r'^([RL]_body .*)$([\s\S]*?)^([RL]_body .*)$', rearrange)
        self.assertNotEqual(changed, self.library)
        self.assertEqual(self.errors(changed), [])
