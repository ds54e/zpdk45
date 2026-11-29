# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the passive circuit in the installed low-loss tank deck."""
from collections import Counter
from decimal import Decimal
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from generators.klayout import release


NUMBER = r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:e[+-][0-9]{1,3})?'
IDENTIFIER = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]*')
DRIVE = re.compile(rf'DC {NUMBER} AC {NUMBER} PULSE\({NUMBER}(?: {NUMBER}){{6}}\)')
CONTROL = re.compile(
    rf'set (?:numdgt=[0-9]+|wr_singlescale)|ac lin [0-9]+ {NUMBER} {NUMBER}|'
    rf'let z = mag\(v\(p\)\)/{NUMBER}|wrdata impedance\.dat z|quit')
DIRECTIVE = re.compile(rf'\.temp {NUMBER}|\.options reltol={NUMBER} vntol={NUMBER} abstol={NUMBER}')
CARD_KINDS = {'R': 'resistor', 'L': 'inductor', 'C': 'capacitor', 'I': 'current source'}
SI_UNITS = {'R': 'ohm', 'L': 'H', 'C': 'F'}


def spiral_selected():
    # The general ownership lookup opens device declarations, including the coil.
    layers = release.read(release.ROOT / 'tech/layers.json')['layers']
    marker = next(layer for layer in layers if layer['name'] == 'inductor')
    return release.reached(marker['release'], release.kit_version())


def circuit_cards(path):
    """Read the flat deck through .end, retaining all active circuit cards."""
    cards = []
    in_control = False
    ended = False
    for line, text in enumerate(path.read_text().splitlines()[1:], start=2):
        words = text.split()
        if not words or words[0].startswith('*'):
            continue
        if ended:
            raise ValueError(f'{path}:{line}: {words[0]} syntax: expected .end to be final')
        if in_control:
            if words == ['.endc']:
                in_control = False
            elif not CONTROL.fullmatch(' '.join(words)):
                raise ValueError(f'{path}:{line}: {words[0]} syntax: unexpected card inside .control')
        elif words == ['.control']:
            in_control = True
        elif words == ['.end']:
            ended = True
        elif not DIRECTIVE.fullmatch(' '.join(words)):
            cards.append((line, words))
    if not ended:
        raise ValueError(f'{path}: syntax: expected a final .end outside .control')
    return cards


def kind(words):
    return words[0][0].upper()


def multiplicity_errors(path, cards):
    counts = Counter(kind(words) for _, words in cards)
    errors = []
    for letter, description in CARD_KINDS.items():
        if counts[letter] != 1:
            found = ', '.join(f'{words[0]} at line {line}' for line, words in cards
                              if kind(words) == letter)
            errors.append(f'{path}: {letter} multiplicity: expected one {description}, '
                          f'observed {counts[letter]}' + (f' ({found})' if found else ''))
    for line, words in cards:
        if kind(words) not in CARD_KINDS:
            errors.append(f'{path}:{line}: {words[0]} multiplicity: unexpected active circuit card')
    return errors


def read_elements(path):
    cards = circuit_cards(path)
    errors = multiplicity_errors(path, cards)
    if errors:
        return {}, errors
    elements = {}
    for line, words in cards:
        letter = kind(words)
        name, *fields = words
        location = f'{path}:{line}: {name}'
        nodes, operands = fields[:2], fields[2:]
        if len(nodes) != 2 or not all(IDENTIFIER.fullmatch(word) for word in (name, *nodes)):
            errors.append(f'{location} syntax: expected an instance name and two endpoints, observed {words!r}')
            continue
        if letter == 'I':
            if not DRIVE.fullmatch(' '.join(operands)):
                errors.append(f'{location} syntax: expected DC, AC and PULSE operands, observed {operands!r}')
        elif (len(operands) != 1 or not re.fullmatch(NUMBER, operands[0])
              or not 0 < float(operands[0]) < math.inf):
            errors.append(f'{location} syntax: expected one finite positive ASCII SI value, '
                          f'observed {" ".join(operands)!r}')
        elements[letter] = location, tuple(node.lower() for node in nodes), operands
    return elements, errors


def topology_errors(elements):
    drive, (ground, port), _ = elements['I']
    if (ground, port) != ('0', 'p'):
        return [f'{drive} topology: expected endpoints 0 p, observed {ground} {port}']
    r, resistor, _ = elements['R']
    l, inductor, _ = elements['L']
    c, capacitor, _ = elements['C']
    junctions = (set(resistor) | set(inductor)) - {port, ground}
    if len(junctions) == 1 and 'gnd' not in junctions:
        junction, = junctions
        series = {frozenset(resistor), frozenset(inductor)}
        expected = {frozenset((port, junction)), frozenset((junction, ground))}
        if series == expected:
            # With exactly these four elements, the capacitor is the only
            # remaining card that could give the private junction a third leg.
            if set(capacitor) == {port, ground}:
                return []
            return [f'{c} topology: expected endpoints {port} {ground}, observed {" ".join(capacitor)}']
    return [f'{r} and {l} topology: expected a series path {port} through one private junction '
            f'to {ground}, observed R endpoints {" ".join(resistor)} and L endpoints {" ".join(inductor)}']


def disagreements(path, expected):
    try:
        elements, errors = read_elements(path)
    except ValueError as exc:
        return [str(exc)]
    if errors:
        return errors
    errors = topology_errors(elements)
    if errors:
        return errors
    for letter, value in expected.items():
        location, _, (observed,) = elements[letter]
        # Compare the published decimal precision without rounding either token
        # back to binary float, where adjacent decimal spellings can coincide.
        if Decimal(observed) != Decimal(value):
            unit = SI_UNITS[letter]
            errors.append(f'{location} value: expected {value} {unit}, observed {observed} {unit}')
    return errors


@unittest.skipUnless(spiral_selected(), 'spiral inductor is outside the selected kit')
class SpiralLowLossTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.inductor.tank import bench
        from examples.inductor.tank.generate import install
        from generators.symbols.generate import generate

        build = release.ROOT / 'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(prefix='spiral-low-loss-', dir=build)))
        kit = cls.work / 'kit'
        generate(kit)
        cls.deck = install(kit) / 'sim/low-loss.cir'
        nominal = bench.components()
        cls.expected = {'R': f'{0.01 * math.sqrt(nominal.l / nominal.c):.17g}',
                        'L': f'{nominal.l:.17g}', 'C': f'{nominal.c:.17g}'}

    def card(self, letter):
        return next((line, words) for line, words in circuit_cards(self.deck) if kind(words) == letter)

    def check_copy(self, lines, messages):
        clean = self.deck.read_bytes()
        with TemporaryDirectory(dir=self.work) as directory:
            copy = Path(directory) / self.deck.name
            try:
                copy.write_text(''.join(lines))
                observed = disagreements(copy, self.expected)
            finally:
                copy.write_bytes(clean)
                restored = disagreements(copy, self.expected)
            self.assertEqual(observed, [f'{copy}{message}' for message in messages])
            self.assertEqual(restored, [])

    def test_installed_components(self):
        self.assertEqual(disagreements(self.deck, self.expected), [])

    def test_reordered_cards_and_renamed_private_junction(self):
        lines = self.deck.read_text().splitlines(keepends=True)
        r, (rn, ra, rb, rv) = self.card('R')
        l, (ln, la, lb, lv) = self.card('L')
        junction, = {ra, rb} & {la, lb}
        rename = {junction: 'coil_join'}
        lines[r - 1] = f'{ln} {rename.get(lb, lb)} {rename.get(la, la)} {lv}\n'
        lines[l - 1] = f'{rn} {rename.get(rb, rb)} {rename.get(ra, ra)} {rv}\n'
        lines.insert(1, '* Rcomment p 0 1\n')
        self.check_copy(lines, [])

    def test_individual_value_faults(self):
        for changes in ({'R': 2}, {'L': 2, 'C': 0.5}):
            with self.subTest(changes=changes):
                lines = self.deck.read_text().splitlines(keepends=True)
                messages = []
                for letter, scale in changes.items():
                    line, (name, a, b, value) = self.card(letter)
                    observed = f'{scale * float(value):.17g}'
                    lines[line - 1] = f'{name} {a} {b} {observed}\n'
                    unit = SI_UNITS[letter]
                    messages.append(f':{line}: {name} value: expected {self.expected[letter]} {unit}, '
                                    f'observed {observed} {unit}')
                self.check_copy(lines, messages)

    def test_topology_and_multiplicity_faults(self):
        clean = self.deck.read_text().splitlines(keepends=True)
        r, (resistor, a, b, _) = self.card('R')
        l, (_, x, y, _) = self.card('L')
        junction, = {a, b} & {x, y}
        c, (capacitor, _, _, value) = self.card('C')
        lines = clean.copy()
        lines[c - 1] = f'{capacitor} {junction} 0 {value}\n'
        self.check_copy(lines, [f':{c}: {capacitor} topology: expected endpoints p 0, observed {junction} 0'])

        endc = next(index for index, line in enumerate(clean, start=1) if line.strip() == '.endc')
        extra_line = max(endc, r) + 1
        for extra in (resistor, 'Rsecond'):
            with self.subTest(extra=extra):
                lines = clean.copy()
                lines.insert(extra_line - 1, f'{extra} {a} {b} 1\n')
                self.check_copy(lines, [f': R multiplicity: expected one resistor, '
                                        f'observed 2 ({resistor} at line {r}, {extra} at line {extra_line})'])

        lines = clean.copy()
        lines.insert(endc, 'Vextra p 0 0\n')
        self.check_copy(lines, [f':{endc + 1}: Vextra multiplicity: unexpected active circuit card'])

        lines = clean.copy()
        lines.insert(endc - 1, clean[c - 1])
        self.check_copy(lines, [f':{endc}: {capacitor} syntax: unexpected card inside .control'])

    def test_passive_operand_syntax_faults(self):
        clean = self.deck.read_text().splitlines(keepends=True)
        for letter in ('R', 'L', 'C'):
            line, (name, a, b, value) = self.card(letter)
            underscore = re.sub(r'(?<=[0-9])(?=[0-9])', '_', value, count=1)
            self.assertEqual(float(underscore), float(value))
            self.assertNotEqual(underscore, value)
            for operand in (underscore, '١.٠', '1e+999', '-1', '0',
                            '+1', '1k', f'{value} 1', f'{value} m=1 m=2'):
                with self.subTest(component=name, operand=operand):
                    lines = clean.copy()
                    lines[line - 1] = f'{name} {a} {b} {operand}\n'
                    self.check_copy(lines, [f':{line}: {name} syntax: expected one finite positive ASCII SI value, '
                                            f'observed {operand!r}'])
