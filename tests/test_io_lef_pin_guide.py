# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the IO routing guide against the layers of named LEF pin ports."""
from pathlib import Path
import re
import unittest

from generators.io.cells import build
from generators.io.views import lef


GUIDE = Path(__file__).resolve().parents[1] / 'generators/io/README.md'
SIGNAL_PADS = ('IO_IN', 'IO_OUT', 'IO_BIDIR')
RING_PADS = ('IO_VDD', 'IO_VSS')
SHARED_PINS = {'IO_CVDD': 'CVDD', 'IO_CVSS': 'CVSS', 'IO_ANA': 'ANA'}
SIGNAL_TABLE_HEADER = '| Pad | Plate pin on metal10 | Core signal pins on metal1 |'
RING_TABLE_HEADER = '| Pad | Plate pin and its layers | Other supply pin and its layers |'
CODE_LIST = r'(`\w+`(?:, `\w+`)*)'
SIGNAL_TABLE_ROW = re.compile(rf'\| `(\w+)` \| `(\w+)` \| {CODE_LIST} \|')
RING_TABLE_ROW = re.compile(
    rf'\| `(\w+)` \| `(\w+)` \({CODE_LIST}\) \| `(\w+)` \({CODE_LIST}\) \|')

# Match the nested blocks and indentation emitted by the IO LEF writer.
MACRO = re.compile(r'(?m)^MACRO (\w+)\n((?: [^\n]*\n)*)^END \1$')
PIN = re.compile(r'(?m)^  PIN (\w+)\n((?: {4}[^\n]*\n)*)^  END \1$')
PORT = re.compile(r'(?m)^    PORT\n((?: {6}[^\n]*\n)*)^    END\n')
USE = re.compile(r'(?m)^    USE (\w+) ;$')
LAYER = re.compile(r'(?m)^      LAYER (\w+) ;$')


class IOLEFPinGuide(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = GUIDE.read_text(encoding='utf-8')
        cls.abstracts = {name: lef([build(name)]) for name in (*SIGNAL_PADS, *RING_PADS, *SHARED_PINS)}

    def read_pins(self, name, abstract):
        macros = MACRO.findall(abstract)
        self.assertEqual([macro for macro, _ in macros], [name], f'{name}: LEF macro')
        (_, body), = macros
        pins = {}
        for pin, pin_body in PIN.findall(body):
            self.assertNotIn(pin, pins, f'{name}: duplicate LEF pin {pin}')
            uses = USE.findall(pin_body)
            self.assertEqual(len(uses), 1, f'{name}: expected one USE for LEF pin {pin}')
            layers = {layer for port in PORT.findall(pin_body) for layer in LAYER.findall(port)}
            self.assertTrue(layers, f'{name}: no PORT layers for LEF pin {pin}')
            pins[pin] = uses[0], layers
        return pins

    def table_rows(self, lines, header, label):
        self.assertEqual(lines.count(header), 1, f'Expected one {label} pin table')
        start = lines.index(header) + 1
        self.assertEqual(lines[start:start + 1], ['| --- | --- | --- |'],
                         f'Expected a three-column {label} table')
        for index, line in enumerate(lines[start + 1:], start + 1):
            if not line.startswith('|'):
                break
            yield index, line

    def read_signal_table(self, page):
        rows = []
        for _, line in self.table_rows(page.splitlines(), SIGNAL_TABLE_HEADER, 'signal pad'):
            match = SIGNAL_TABLE_ROW.fullmatch(line)
            self.assertIsNotNone(match, f'Invalid signal pad pin table row {line!r}')
            name, plate, core = match.groups()
            rows.append((name, plate, re.findall(r'`(\w+)`', core)))
        self.assertCountEqual([name for name, _, _ in rows], SIGNAL_PADS,
                              'Expected one table row per signal pad')
        return rows

    def ring_supply_table_rows(self, lines):
        headings = [index for index, line in enumerate(lines) if line.startswith('## ')]
        starts = [index for index in headings if lines[index] == '## LEF pins for routing']
        self.assertEqual(len(starts), 1, 'Expected one LEF pins for routing section')
        start, = starts
        end = next((index for index in headings if index > start), len(lines))
        for index, line in self.table_rows(lines[start:end], RING_TABLE_HEADER, 'ring supply pad'):
            yield start + index, line

    def read_ring_supply_table(self, page):
        rows = []
        for _, line in self.ring_supply_table_rows(page.splitlines()):
            match = RING_TABLE_ROW.fullmatch(line)
            self.assertIsNotNone(match, f'Invalid ring supply pad pin table row {line!r}')
            name, plate, plate_layers, other, other_layers = match.groups()
            rows.append((name, plate, set(re.findall(r'`(\w+)`', plate_layers)),
                         other, set(re.findall(r'`(\w+)`', other_layers))))
        self.assertCountEqual([name for name, *_ in rows], RING_PADS,
                              'Expected one table row per ring supply pad')
        return rows

    def assert_ring_supply_table(self, page, abstracts):
        for name, plate, plate_layers, other, other_layers in self.read_ring_supply_table(page):
            self.assertCountEqual([plate, other], ('VDD', 'VSS'), f'{name}: supply pins')
            pins = self.read_pins(name, abstracts[name])
            for pin, layers in ((plate, plate_layers), (other, other_layers)):
                self.assertIn(pin, pins, f'{name}: missing LEF pin {pin}')
                self.assertEqual(sorted(layers), sorted(pins[pin][1]), f'{name}: {pin} PORT layers')
            self.assertGreaterEqual(plate_layers, {'metal10', 'metal1'},
                                    f'{name}: {plate} plate pin needs metal10 and metal1')
            self.assertNotIn('metal10', other_layers, f'{name}: {other} is the other supply pin')

    def assert_signal_table(self, page):
        for name, plate, core in self.read_signal_table(page):
            pins = self.read_pins(name, self.abstracts[name])
            signals = {pin: layers for pin, (use, layers) in pins.items()
                       if use not in {'POWER', 'GROUND'}}
            lef_core = sorted(pin for pin, layers in signals.items() if 'metal1' in layers)
            self.assertCountEqual(core, lef_core,
                                  f'{name}: metal1 core pins in LEF are {", ".join(lef_core)}')
            expected = {pin: {'metal1'} for pin in core}
            expected[plate] = {'metal10'}
            self.assertEqual(signals, expected, f'{name}: signal pin layers')

    def assert_shared_pin(self, name, plate, abstract):
        pins = self.read_pins(name, abstract)
        owners = [pin for pin, (_, layers) in pins.items() if 'metal10' in layers]
        self.assertEqual(owners, [plate], f'{name}: metal10 plate pin')
        self.assertIn('metal1', pins[plate][1], f'{name}: plate pin {plate} needs a metal1 port')

    def without_metal1_port(self, abstract, pin_name):
        pin, = (match for match in PIN.finditer(abstract) if match[1] == pin_name)
        port, = (match for match in PORT.finditer(pin[2]) if LAYER.findall(match[1]) == ['metal1'])
        start = pin.start(2)
        return abstract[:start + port.start()] + abstract[start + port.end():]

    def test_signal_table_matches_lef(self):
        self.assert_signal_table(self.page)

    def test_ring_supply_table_matches_lef(self):
        self.assert_ring_supply_table(self.page, self.abstracts)

    def test_core_supply_and_analog_pads_share_plate_and_core_pin(self):
        for name, plate in SHARED_PINS.items():
            with self.subTest(pad=name):
                self.assert_shared_pin(name, plate, self.abstracts[name])

    def test_input_plate_cannot_be_listed_as_core_pin(self):
        row = '| `IO_IN` | `PAD` | `Y` |'
        self.assertEqual(self.page.count(row), 1)
        changed = self.page.replace(row, '| `IO_IN` | `PAD` | `PAD` |', 1)
        with self.assertRaisesRegex(AssertionError, r'IO_IN: metal1 core pins in LEF are Y\b'):
            self.assert_signal_table(changed)

    def test_ring_supply_rail_port_cannot_replace_other_metal1_contact(self):
        for name, other in (('IO_VDD', 'VSS'), ('IO_VSS', 'VDD')):
            with self.subTest(pad=name, pin=other):
                good = self.abstracts[name]
                changed = self.without_metal1_port(good, other)
                expected = self.read_pins(name, good)
                use, layers = expected[other]
                self.assertEqual(layers, {'metal1', 'metal3'}, f'{name}: {other} control ports')
                expected[other] = use, {'metal3'}
                self.assertEqual(self.read_pins(name, changed), expected)
                with self.assertRaisesRegex(AssertionError, rf'{name}: {other} PORT layers'):
                    self.assert_ring_supply_table(self.page, {**self.abstracts, name: changed})

    def assert_ring_supply_pin_swap_rejected(self, page):
        index, = (index for index, line in self.ring_supply_table_rows(page.splitlines())
                  if line.startswith('| `IO_VDD` |') and RING_TABLE_ROW.fullmatch(line))
        other_name = {'VDD': 'VSS', 'VSS': 'VDD'}
        lines = page.splitlines(keepends=True)
        lines[index] = re.sub(r'`(VDD|VSS)`', lambda match: f'`{other_name[match[1]]}`',
                              lines[index])
        with self.assertRaisesRegex(AssertionError, r'IO_VDD: VSS PORT layers'):
            self.assert_ring_supply_table(''.join(lines), self.abstracts)

    def test_ring_supply_pin_names_cannot_be_swapped(self):
        self.assert_ring_supply_pin_swap_rejected(self.page)

    def test_ring_supply_pin_swap_ignores_earlier_example_row(self):
        row, = (line for _, line in self.ring_supply_table_rows(self.page.splitlines())
                if line.startswith('| `IO_VDD` |'))
        page = f'## Example\n\n```markdown\n{row}\n```\n\n{self.page}'
        self.assert_ring_supply_table(page, self.abstracts)
        self.assert_ring_supply_pin_swap_rejected(page)

    def test_analog_rail_ports_cannot_replace_plate_core_port(self):
        good = self.abstracts['IO_ANA']
        changed = self.without_metal1_port(good, 'ANA')

        expected = self.read_pins('IO_ANA', good)
        for rail in ('VDD', 'VSS'):
            self.assertGreaterEqual(expected[rail][1], {'metal1', 'metal3'},
                                    f'IO_ANA: expected {rail} rail ports in the control')
        use, layers = expected['ANA']
        expected['ANA'] = use, layers - {'metal1'}
        self.assertEqual(self.read_pins('IO_ANA', changed), expected)
        with self.assertRaisesRegex(AssertionError, r'IO_ANA: plate pin ANA needs a metal1 port'):
            self.assert_shared_pin('IO_ANA', 'ANA', changed)
