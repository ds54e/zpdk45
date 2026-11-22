# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Recover schematic devices and connections independently from rendered text."""
from decimal import Decimal
import re
import unittest

from examples.analog import schematic
from examples.analog.sim import netlist
from generators.symbols import generate as symbols
from test_symbols import parse, expand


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
    labels = {(x, y): attrs['lab'] for symbol, x, y, attrs in components if symbol == 'net_label.sym'}
    ports = [attrs['lab'] for symbol, _, _, attrs in components if symbol == 'analog_port.sym']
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
        nets = {pin: labels[boxes[pin]] for pin, _ in pins}
        values = {key: Decimal(attrs[key]) for key in ('W', 'L', 'NF', 'M')}
        expanded = expand(symbol_text, contract, values, nets)
        if expanded.split()[5] != contract['spice_model']+'_x':
            raise ValueError('expected guarded transistor symbol')
        devices.append(dict(name=attrs['name'].removeprefix('X'), device=kind,
                            parameters=values, terminals=nets))
    return devices, ports


def check_schematic(text, design):
    devices, ports = read_schematic(text)
    expected = [{key: device[key] for key in ('name', 'device', 'parameters', 'terminals')}
                for device in design['devices']]
    if devices != expected:
        raise AssertionError('schematic devices or terminal nets differ from design')
    if ports != design['pins']:
        raise AssertionError('schematic port order differs from design')


class AnalogSchematicTests(unittest.TestCase):
    def test_generated_schematics_match_designs(self):
        for name in netlist.DESIGN_NAMES:
            design = netlist.load(name)
            for corner in schematic.CORNERS:
                with self.subTest(name=name, corner=corner):
                    check_schematic(schematic.render(design, corner), design)

    def test_swapped_drain_gate_is_detected(self):
        design = netlist.load('inv')
        text = schematic.render(design)
        # Exchange only the labels attached to the first transistor's D/G.
        labels = re.findall(r'(?m)^C \{net_label.sym\}.*name=l_XMN_\d+ lab=\S+\}', text)
        d, g = labels[:2]
        changed = text.replace(d, d.replace('lab=OUT', 'lab=IN')).replace(g, g.replace('lab=IN', 'lab=OUT'))
        self.assertNotEqual(text, changed)
        with self.assertRaisesRegex(AssertionError, 'terminal nets'):
            check_schematic(changed, design)

    def test_schematic_only_width_change_is_detected(self):
        design = netlist.load('inv')
        text = schematic.render(design)
        changed = text.replace('W=1000 ', 'W=1002.5 ', 1)
        self.assertNotEqual(text, changed)
        with self.assertRaisesRegex(AssertionError, 'devices'):
            check_schematic(changed, design)

    def test_reversed_port_order_is_detected(self):
        design = netlist.load('inv')
        text = schematic.render(design)
        ports = re.findall(r'(?m)^C \{analog_port.sym\}[^\n]*', text)
        replacements = iter(reversed(ports))
        changed = re.sub(r'(?m)^C \{analog_port.sym\}[^\n]*', lambda _: next(replacements), text)
        with self.assertRaisesRegex(AssertionError, 'port order'):
            check_schematic(changed, design)
