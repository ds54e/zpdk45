# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the IO geometry a bare call and a newly placed device inherit."""
from collections import Counter
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
import re
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
FIELDS = ('W', 'L', 'NF', 'M')
METRES_PER_NM = Decimal('1e-9')
NUMBER = re.compile(r'-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')
IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z_0-9]*')


def assignments(tokens, names):
    pairs = []
    for token in tokens:
        key, separator, value = token.partition('=')
        key = key.upper()
        if not separator or key not in names or not value:
            raise ValueError(f'malformed parameter {token!r}')
        pairs.append((key, value))
    counts = Counter(key for key, _ in pairs)
    for key in names:
        if counts[key] > 1:
            raise ValueError(f'duplicate {key} default')
        if not counts[key]:
            raise ValueError(f'missing {key} default')
    return dict(pairs)


def numeric_defaults(values):
    defaults = {}
    for key in FIELDS:
        value = values[key]
        if not NUMBER.fullmatch(value):
            raise ValueError(f'invalid {key} numeric default {value!r}')
        try:
            defaults[key] = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError(f'invalid {key} numeric default {value!r}') from exc
    return defaults


def public_header(text, wrapper):
    """Find a section-level wrapper header and any immediate continuations."""
    section, depth = None, 0
    headers = []
    header = None
    for index, line in enumerate(text.split('\n')):
        line = re.split(r'[ \t]+(?:;|\$|//)', line, maxsplit=1)[0].strip(' \t')
        if not line or line.startswith('*'):
            continue
        if line.startswith('+'):
            if header is not None:
                header.extend(re.split(r'[ \t]+', line[1:].strip(' \t')))
            continue
        header = None
        words = re.split(r'[ \t]+', line)
        tag = words[0].lower()
        if tag == '.lib' and len(words) == 2:
            section = words[1].lower()
        elif tag == '.endl':
            if depth:
                raise ValueError('unterminated subcircuit in tt')
            section = None
        elif section == 'tt' and tag == '.subckt':
            if depth == 0 and len(words) > 1 and words[1].lower() == wrapper.lower():
                header = words[2:]
                headers.append((index, header))
            depth += 1
        elif section == 'tt' and tag == '.ends':
            if not depth:
                raise ValueError('unmatched .ends in tt')
            depth -= 1
    if section == 'tt':
        raise ValueError('unterminated tt section')
    if len(headers) != 1:
        raise ValueError(f'expected one public tt header, found {len(headers)}')
    return headers[0]


def wrapper_defaults(text, contract):
    _, header = public_header(text, contract['spice_wrapper'])
    pin_count = len(contract['terminals'])
    pins, operands = header[:pin_count], header[pin_count:]
    if len(pins) != pin_count or not all(IDENTIFIER.fullmatch(pin) for pin in pins):
        raise ValueError('malformed wrapper terminal list')
    values = numeric_defaults(assignments(operands, FIELDS))
    return {key: Fraction(value) * 10**9 if key in ('W', 'L') else value
            for key, value in values.items()}


def symbol_defaults(text):
    templates = re.findall(r'^template="([^"\n]*)"\}$', text, re.MULTILINE)
    if len(templates) != 1:
        raise ValueError(f'expected one symbol template, found {len(templates)}')
    values = assignments(re.split(r'[ \t]+', templates[0].strip(' \t')), ('NAME', *FIELDS))
    if not IDENTIFIER.fullmatch(values['NAME']):
        raise ValueError(f"malformed instance name {values['NAME']!r}")
    return numeric_defaults(values)


def gate_dimensions(rectangles, tech):
    def drawing(layer):
        entry = tech.layers[layer]
        return [rect[2:] for rect in rectangles
                if rect[:2] == (entry['gds_layer'], entry['purposes']['drawing'])]

    gates = []
    for ax1, ay1, ax2, ay2 in drawing('active'):
        for px1, py1, px2, py2 in drawing('poly'):
            length = min(ax2, px2) - max(ax1, px1)
            width = min(ay2, py2) - max(ay1, py1)
            if length > 0 and width > 0:
                gates.append((width, length))
    if len(gates) != 1:
        raise ValueError(f'expected one active/poly gate, found {len(gates)}')
    width, length = gates[0]
    return {'W': width * tech.dbu_nm, 'L': length * tech.dbu_nm}


@unittest.skipUnless(kit_version() >= (1, 2), 'IO devices require kit 1.2')
class ThickOxideDefaultDimensions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from unittest.mock import patch

        from generators.pcells import zpdk45_pcells as pcells
        from generators.pcells.tapvia import Inputs
        from generators.symbols import generate as symbols
        from models.fit.thkox import inputs, library
        from tests.test_pcell_library import DB, Layout, StubLibrary

        cls.contracts = {polarity: inputs.contract(polarity) for polarity in 'np'}
        cls.tech = Inputs(ROOT)
        cls.shipped = ROOT / 'models/lib' / library.LIBRARY
        cls.library = library
        cls.symbols = symbols
        cls.enterClassContext(patch.object(StubLibrary, 'current', None))
        cls.enterClassContext(patch.object(pcells, '_registration', None))
        cls.registered = pcells.register(DB, ROOT)
        cls.layout = Layout()

    def draw(self, contract, parameters):
        return self.layout.create_cell(contract['name'], self.registered.name, parameters).rectangles

    def read_views(self):
        return {
            'shipped wrapper': self.shipped.read_text(encoding='utf-8'),
            'rendered wrapper': self.library.render(ROOT),
            'symbol': {doc['spice_wrapper']: self.symbols.symbol(doc, ROOT) for doc in self.contracts.values()},
            'mask': {doc['spice_wrapper']: self.draw(doc, {}) for doc in self.contracts.values()},
        }

    def problems(self, views):
        problems = []
        for contract in self.contracts.values():
            wrapper = contract['spice_wrapper']
            specs = contract['parameters']
            declared = {key: Decimal(str(specs[key]['min'])) for key in ('W', 'NF', 'M')}
            declared['L'] = min(Decimal(str(value)) for value in specs['L']['values'])
            for view, source in views.items():
                label = f'{view} {wrapper}'
                try:
                    if view == 'mask':
                        actual = gate_dimensions(source[wrapper], self.tech)
                    elif view == 'symbol':
                        actual = symbol_defaults(source[wrapper])
                    else:
                        actual = wrapper_defaults(source, contract)
                except ValueError as exc:
                    problems.append(f'{label}: {exc}')
                    continue
                for key, value in actual.items():
                    if value != declared[key]:
                        problems.append(f'{label}: {key} expected {declared[key]}, got {value}')
        return problems

    def change_header(self, text, wrapper, field, substitute):
        index, _ = public_header(text, wrapper)
        lines = text.split('\n')
        lines[index], count = re.subn(rf'(?<=[ \t]){field}=[^ \t\r]+', substitute, lines[index], flags=re.IGNORECASE)
        self.assertEqual(count, 1)
        return '\n'.join(lines)

    def assert_restored(self, original):
        restored = self.read_views()
        self.assertEqual(restored, original)
        self.assertEqual(self.problems(restored), [])

    def test_default_dimensions(self):
        self.assertEqual(self.problems(self.read_views()), [])

    def test_wrapper_geometry_controls(self):
        original = self.read_views()
        for polarity, field in [('p', 'L'), ('n', 'W')]:
            contract = self.contracts[polarity]
            wrapper = contract['spice_wrapper']
            spec = contract['parameters'][field]
            minimum = min(spec['values']) if field == 'L' else spec['min']
            alternate = max(spec['values']) if field == 'L' else spec['max']
            with self.subTest(wrapper=wrapper, field=field):
                self.assertGreater(alternate, minimum)
                changed = self.change_header(original['shipped wrapper'], wrapper, field,
                                             f'{field.lower()}={Decimal(str(alternate)) * METRES_PER_NM}')
                self.assertEqual(self.problems({**original, 'shipped wrapper': changed}),
                                 [f'shipped wrapper {wrapper}: {field} expected {minimum}, got {alternate}'])
        self.assert_restored(original)

    def test_wrapper_syntax_controls(self):
        original = self.read_views()
        wrapper = self.contracts['p']['spice_wrapper']
        for substitute, diagnostic in [
            (r'\g<0> \g<0>', 'duplicate L default'),
            (r'\g<0>\n+ \g<0>', 'duplicate L default'),
            ('l=1.8_0E-7', "invalid L numeric default '1.8_0E-7'"),
        ]:
            with self.subTest(substitute=substitute):
                changed = self.change_header(original['shipped wrapper'], wrapper, 'L', substitute)
                self.assertEqual(self.problems({**original, 'shipped wrapper': changed}),
                                 [f'shipped wrapper {wrapper}: {diagnostic}'])
        self.assert_restored(original)

    def test_symbol_and_mask_geometry_controls(self):
        original = self.read_views()
        contract = self.contracts['p']
        wrapper = contract['spice_wrapper']
        lengths = contract['parameters']['L']['values']
        short, long = min(lengths), max(lengths)
        symbol = original['symbol'][wrapper]
        changed, count = re.subn(r'(^template="[^"\n]* )L=[^ "\n]+', rf'\g<1>L={long}',
                                 symbol, flags=re.MULTILINE)
        self.assertEqual(count, 1)
        self.assertEqual(self.problems(dict(original, symbol={**original['symbol'], wrapper: changed})),
                         [f'symbol {wrapper}: L expected {short}, got {long}'])
        mask = self.draw(contract, {'L': long})
        self.assertEqual(self.problems(dict(original, mask={**original['mask'], wrapper: mask})),
                         [f'mask {wrapper}: L expected {short}, got {long}'])
        self.assert_restored(original)

    def test_selects_one_public_tt_header(self):
        contract = self.contracts['p']
        wrapper = contract['spice_wrapper']
        shipped = self.shipped.read_text(encoding='utf-8')
        index, _ = public_header(shipped, wrapper)
        original = shipped.split('\n')[index]
        decoy = f'.subckt {wrapper} d g s b w={{private_value}} l=bogus'
        body = f'{decoy}\n.ends {wrapper}\n'
        text = (f'.lib ss\n{body}.endl ss\n.lib tt\n* {decoy}\n'
                f'.subckt enclosing d g s b\n{body}.ends enclosing\n'
                f'{original} ; {decoy}\n.ends {wrapper}\n.endl tt\n')
        self.assertEqual(wrapper_defaults(text, contract), wrapper_defaults(shipped, contract))
        with self.assertRaisesRegex(ValueError, 'expected one public tt header, found 0'):
            wrapper_defaults(text.replace(original, '.subckt unrelated d g s b'), contract)
        with self.assertRaisesRegex(ValueError, 'expected one public tt header, found 2'):
            wrapper_defaults(text.replace('.endl tt', f'{body}.endl tt'), contract)

    def test_template_parameter_syntax(self):
        template = 'template="name=X1 W=1000.00 L=1.8e+2 NF=1E-0 M=1"}'
        self.assertEqual(symbol_defaults(template), {'W': 1000, 'L': 180, 'NF': 1, 'M': 1})
        with self.assertRaisesRegex(ValueError, 'duplicate L default'):
            symbol_defaults(template.replace('L=1.8e+2', 'L=1.8e+2 l=180'))
        with self.assertRaisesRegex(ValueError, "malformed parameter 'L'"):
            symbol_defaults(template.replace('L=1.8e+2', 'L = 180'))
        for spelling in ('1_80', '١٨٠', '180n', '{180}', 'NaN', '.180', '180.'):
            with self.subTest(spelling=spelling), self.assertRaisesRegex(ValueError, 'invalid L numeric default'):
                symbol_defaults(template.replace('1.8e+2', spelling))
