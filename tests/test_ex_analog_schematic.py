# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Recover schematic devices, connections and selectors from rendered text."""
from collections import Counter
from decimal import Decimal
import re
import unittest
from unittest.mock import patch

from examples.analog import schematic
from examples.analog.sim import netlist
from generators.symbols import generate as symbols
from test_symbols import dec, parse, expand


# Selector names documented in docs/guide/reference/models.md.
TRANSISTOR_SELECTORS = {
    'tt': 'model_selector_zpdk45_mc_tt.sym',
    'ss': 'model_selector_zpdk45_corner_ss.sym',
    'ff': 'model_selector_zpdk45_corner_ff.sym',
    'fs': 'model_selector_zpdk45_corner_fs.sym',
    'sf': 'model_selector_zpdk45_corner_sf.sym',
}
PASSIVE_SELECTOR = 'model_selector_zpdk45_passive_typ.sym'


def read_schematic(text):
    components = []
    for line in text.splitlines():
        if not line.startswith('C '):
            continue
        match = re.fullmatch(r'C \{([^}]+)\} (\S+) (\S+) 0 0 \{([^}]+)\}', line)
        if not match:
            raise ValueError('unsupported schematic component')
        symbol, x, y, attributes = match.groups()
        attrs = dict(token.split('=', 1) for token in attributes.split())
        components.append((symbol, Decimal(x), Decimal(y), attrs))
    labels = {}
    for symbol, x, y, attrs in components:
        if symbol == 'net_label.sym':
            labels.setdefault((x, y), set()).add(attrs['lab'])
    ports = [attrs['lab'] for symbol, _, _, attrs in components if symbol == 'analog_port.sym']
    selectors = Counter(symbol for symbol, _, _, _ in components
                        if symbol.startswith('model_selector_'))
    contracts = symbols.all_contracts()
    devices = []
    for symbol, x, y, attrs in components:
        kind = symbol.removesuffix('.sym')
        if kind not in contracts:
            continue
        contract = contracts[kind]
        symbol_text = symbols.symbol(contract)
        # Reuse the symbol suite's parse-back/format expansion helpers. Nets
        # come from actual pin coordinates, never from label instance names.
        _, _, pins = parse(symbol_text)
        boxes = {}
        for line in symbol_text.splitlines():
            if line.startswith('B 5 '):
                match = re.fullmatch(r'B 5 (\S+) (\S+) (\S+) (\S+) \{name=(\w+) dir=inout\}', line)
                a, b, c, d = map(Decimal, match.groups()[:4])
                boxes[match[5]] = (x+(a+c)/2, y+(b+d)/2)
        nets = {}
        for pin, _ in pins:
            pin_x, pin_y = boxes[pin]
            names = labels[pin_x, pin_y]
            if len(names) > 1:
                raise AssertionError(
                    f'conflicting net labels at ({dec(pin_x)}, {dec(pin_y)}): '
                    f'{", ".join(sorted(names))}'
                )
            nets[pin] = next(iter(names))
        values = {key: Decimal(attrs[key]) for key in ('W', 'L', 'NF', 'M')}
        expanded = expand(symbol_text, contract, values, nets)
        if expanded.split()[5] != contract['spice_model']+'_x':
            raise ValueError('expected guarded transistor symbol')
        devices.append(dict(name=attrs['name'].removeprefix('X'), device=kind,
                            parameters=values, terminals=nets))
    return devices, ports, selectors


def check_schematic(text, design, corner):
    devices, ports, selectors = read_schematic(text)
    expected = [{key: device[key] for key in ('name', 'device', 'parameters', 'terminals')}
                for device in design['devices']]
    if devices != expected:
        raise AssertionError('schematic devices or terminal nets differ from design')
    if ports != design['pins']:
        raise AssertionError('schematic port order differs from design')
    expected_selectors = Counter((TRANSISTOR_SELECTORS[corner], PASSIVE_SELECTOR))
    if selectors != expected_selectors:
        raise AssertionError(
            f'schematic selectors differ for {corner} '
            f'(expected {dict(expected_selectors)}, found {dict(selectors)})'
        )


class AnalogSchematicTests(unittest.TestCase):
    def test_generated_schematics_match_designs(self):
        for name in netlist.DESIGN_NAMES:
            design = netlist.load(name)
            for corner in schematic.CORNERS:
                with self.subTest(name=name, corner=corner):
                    check_schematic(schematic.render(design, corner), design, corner)

    def test_renderer_corner_without_selector_expectation_is_detected(self):
        design = netlist.load('inv')
        corner = 'extra'
        with patch.object(schematic, 'CORNERS', (*schematic.CORNERS, corner)):
            text = schematic.render(design, corner)
            with self.assertRaisesRegex(KeyError, corner):
                check_schematic(text, design, corner)

    def test_schematic_selector_changes_are_detected(self):
        design = netlist.load('inv')
        corner = 'ss'
        text = schematic.render(design, corner)
        check_schematic(text, design, corner)
        passive_line = next(line for line in text.splitlines(keepends=True)
                            if line.startswith(f'C {{{PASSIVE_SELECTOR}}} '))
        mutations = {
            'wrong transistor corner': text.replace(
                TRANSISTOR_SELECTORS[corner], TRANSISTOR_SELECTORS['ff'], 1
            ),
            'missing passive selector': text.replace(passive_line, '', 1),
            'duplicate passive selector': text + passive_line,
        }
        for mutation, changed in mutations.items():
            with self.subTest(mutation=mutation):
                with self.assertRaisesRegex(AssertionError, 'schematic selectors differ'):
                    check_schematic(changed, design, corner)

    def test_swapped_drain_gate_is_detected(self):
        design = netlist.load('inv')
        text = schematic.render(design)
        # Exchange only the labels attached to the first transistor's D/G.
        labels = re.findall(r'(?m)^C \{net_label.sym\}.*name=l_XMN_\d+ lab=\S+\}', text)
        d, g = labels[:2]
        changed = text.replace(d, d.replace('lab=OUT', 'lab=IN')).replace(g, g.replace('lab=IN', 'lab=OUT'))
        self.assertNotEqual(text, changed)
        with self.assertRaisesRegex(AssertionError, 'terminal nets'):
            check_schematic(changed, design, 'tt')

    def test_conflicting_net_labels_are_detected_in_both_orders(self):
        design = netlist.load('inv')
        text = schematic.render(design)
        out_label = next(line for line in text.splitlines(keepends=True)
                         if line.endswith('{name=l_XMN_0 lab=OUT}\n'))
        in_label = out_label.replace('name=l_XMN_0 lab=OUT', 'name=l_conflict lab=IN')
        for first, second in ((in_label, out_label), (out_label, in_label)):
            with self.subTest(first=first.strip()):
                changed = text.replace(out_label, first + second, 1)
                with self.assertRaisesRegex(
                    AssertionError, r'conflicting net labels at \(180, 20\): IN, OUT'
                ):
                    check_schematic(changed, design, 'tt')

    def test_net_label_record_order_does_not_change_terminal_nets(self):
        design = netlist.load('inv')
        text = schematic.render(design)
        pattern = r'(?m)^C \{net_label\.sym\} [^\n]*'
        labels = iter(reversed(re.findall(pattern, text)))
        changed = re.sub(pattern, lambda _: next(labels), text)
        self.assertNotEqual(text, changed)
        check_schematic(changed, design, 'tt')

    def test_schematic_only_width_change_is_detected(self):
        design = netlist.load('inv')
        text = schematic.render(design)
        changed = text.replace('W=1000 ', 'W=1002.5 ', 1)
        self.assertNotEqual(text, changed)
        with self.assertRaisesRegex(AssertionError, 'devices'):
            check_schematic(changed, design, 'tt')

    def test_reversed_port_order_is_detected(self):
        design = netlist.load('inv')
        text = schematic.render(design)
        ports = re.findall(r'(?m)^C \{analog_port.sym\}[^\n]*', text)
        replacements = iter(reversed(ports))
        changed = re.sub(r'(?m)^C \{analog_port.sym\}[^\n]*', lambda _: next(replacements), text)
        with self.assertRaisesRegex(AssertionError, 'port order'):
            check_schematic(changed, design, 'tt')
