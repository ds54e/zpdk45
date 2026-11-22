# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check generated Verilog text and cell function without EDA."""
from itertools import product
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from generators.digital.liberty.config import FINAL_CELLS, contracts, truth_table
from generators.digital.liberty.parse import parse
from generators.digital.liberty.record import filename
from generators.digital.stdcells import verilog
from generators.digital.stdcells.install import VERILOG_VIEW, install
from generators.digital.stdcells.candidate_topology import CANDIDATES, SCAN_CELL
from generators.digital.stdcells.generate import ALL_NAMES, topology
from tests.test_licence_headers import APACHE, PROJECT, file_statements


def modules(text):
    return dict(re.findall(r'^module (\w+)\((.*?)^endmodule$', text, re.M | re.S))


def literal_value(token, values):
    if token.startswith("1'b"):
        return token[-1]
    if token.startswith('~'):
        return {'0': '1', '1': '0', 'x': 'x', 'z': 'x'}[values[token[1:]]]
    return values[token]


def reduce_bits(bits, decisive):
    if len(bits) == 1:
        return bits[0]
    if decisive in bits:
        return decisive
    if 'x' in bits or 'z' in bits:
        return 'x'
    return '0' if decisive == '1' else '1'


def evaluate(expression, values):
    terms = [reduce_bits([literal_value(token, values) for token in term.strip('()').split(' & ')], '0')
             for term in expression.split(' | ')]
    return reduce_bits(terms, '1')


class StdCellVerilog(unittest.TestCase):
    def check_function(self, name, module):
        expression, = re.findall(r'assign Y = ([^;]+);', module)
        pins = topology(name)[0][:-3]
        table = truth_table(name)
        for levels in product('01xz', repeat=len(pins)):
            completions = {str(out) for bits, out in table
                           if all(value in 'xz' or value == str(bit)
                                  for value, bit in zip(levels, bits, strict=True))}
            expected = completions.pop() if len(completions) == 1 else 'x'
            self.assertEqual(evaluate(expression, dict(zip(pins, levels, strict=True))), expected,
                             f'{name} {levels}: {expression}')

    def test_text_matches_topology_for_binary_and_unknown_inputs(self):
        names = ('INV_X1', 'BUF_X1', 'NOR2_X1', 'XOR2_X1', 'MUX2_X1',
                 'AOI211_X1', 'TIEHI', 'TIELO')
        generated = modules(verilog.render(names))
        self.assertEqual(tuple(generated), names)
        for name, module in generated.items():
            self.check_function(name, module)

    def check_storage(self, module, output, kind, attrs):
        _, body = module.split(');\n', 1)

        def edge(expression):
            pin = expression.removeprefix('!')
            return f'negedge {pin}' if expression.startswith('!') else f'posedge {pin}'

        if kind == 'latch':
            self.assertEqual(attrs.keys(), {'enable', 'data_in'})
            expected = ['always @*', f"if ({attrs['enable']}) {output} <= {attrs['data_in']};"]
        else:
            self.assertEqual(kind, 'ff')
            clock = edge(attrs['clocked_on'])
            capture = f"{output} <= {attrs['next_state']};"
            if 'clear' in attrs:
                self.assertEqual(attrs.keys(), {'clocked_on', 'next_state', 'clear'})
                clear = attrs['clear']
                expected = [f'always @({clock} or {edge(clear)})',
                            f"if ({clear}) {output} <= 1'b0;", f'else {capture}']
            else:
                self.assertEqual(attrs.keys(), {'clocked_on', 'next_state'})
                expected = [f'always @({clock})', capture]
        self.assertEqual([line.strip() for line in body.splitlines()], expected)

    def test_storage_text_matches_contracts(self):
        specs = {name: spec for name, spec in contracts(FINAL_CELLS).items() if 'sequential' in spec}
        generated = modules(verilog.render(specs))
        self.assertEqual(set(generated), set(specs))
        for name, spec in specs.items():
            with self.subTest(name=name):
                mode, clock = spec['clock'].split()
                state, data = spec['state'].split(' = ')
                self.assertEqual(state, spec['function'])
                if spec['sequential'] == 'latch':
                    self.assertEqual(mode, 'level')
                    attrs = dict(enable=clock, data_in=data)
                else:
                    self.assertIn(mode, ('posedge', 'negedge'))
                    attrs = dict(clocked_on=clock if mode == 'posedge' else '!'+clock, next_state=data)
                if scan := spec.get('scan'):
                    low, high, select = scan
                    self.assertEqual(data, f'(!{select} & {low}) | ({select} & {high})')
                    attrs['next_state'] = f'{select} ? {high} : {low}'
                if 'clear' in spec:
                    attrs['clear'] = spec['clear']
                self.check_storage(generated[name], spec['output'], spec['sequential'], attrs)

    def test_storage_behavior_matches_published_liberty(self):
        from generators.digital.library import read

        directory = Path(__file__).resolve().parents[1]/'liberty'
        receipt = json.loads((directory/'record.json').read_text())
        if receipt['schema'] == 2:
            path, names = directory/filename('tt'), tuple(contracts())
        else:
            path = read(directory).path('tt')
            names = tuple(receipt['cell_set']['cells'])
        cells = parse(path.read_text()).children('cell')
        generated = modules(verilog.render())
        checked = set()
        for cell in cells:
            name, = cell.args
            groups = cell.children('ff') + cell.children('latch')
            if not groups:
                continue
            with self.subTest(name=name):
                group, = groups
                state, _ = group.args
                pin, = [pin for pin in cell.children('pin') if pin.attrs['direction'] == 'output']
                output, = pin.args
                self.assertEqual(pin.attrs['function'], state)
                attrs = group.attrs
                if name == SCAN_CELL:
                    self.assertEqual(attrs['next_state'], '(!SE & D) | (SE & SI)')
                    attrs = dict(attrs, next_state='SE ? SI : D')
                self.check_storage(generated[name], output, group.name, attrs)
                checked.add(name)
        self.assertEqual(checked, {name for name, spec in contracts(names).items() if 'sequential' in spec})

    def test_header_and_power_pin_order_and_empty_physical_modules(self):
        text = verilog.render()
        header = text.split('\n\n', 1)[0]
        self.assertEqual(file_statements(Path('zpdk45_std.v'), text), ((PROJECT,), (APACHE,)))
        self.assertIn('Generated from the standard-cell topology truth tables', header)
        self.assertIn('Functional model only. No delays or timing checks. Timing lives in Liberty.',
                      header)
        macro = r'^`ifdef USE_POWER_PINS\n([^\n]+)\n`endif\n'
        self.assertEqual(len(re.findall(macro, text, re.M)), len(ALL_NAMES))
        for powered in (False, True):
            expanded = re.sub(macro, r'\1\n' if powered else '', text, flags=re.M)
            for name, module in modules(expanded).items():
                header, body = module.split(');\n', 1)
                declared = re.findall(r'\b(input|output\s+\w+|inout) (\w+)', header)
                ports = topology(name)[0]
                self.assertEqual(tuple(pin for _, pin in declared), ports if powered else ports[:-2], name)
                self.assertEqual([pin for kind, pin in declared if kind == 'inout'],
                                 ['VDD', 'VSS'] if powered else [], name)
                if len(ports) == 2:
                    self.assertEqual(body, '', name)

    def test_installed_models_include_the_larger_drives_and_scan(self):
        storage_units = {'DFFR_X2': 'DFFR_X1', 'DFF_X2': 'DFF_X1', 'DFF_X4': 'DFF_X1'}
        self.assertLessEqual(storage_units.keys(), set(CANDIDATES))
        units = {unit: modules(verilog.render((unit,)))[unit] for unit in set(storage_units.values())}
        with tempfile.TemporaryDirectory() as directory:
            library = install(Path(directory))
            generated = modules((library/VERILOG_VIEW).read_text())
            self.assertEqual(tuple(generated), ALL_NAMES)
            for name in CANDIDATES:
                with self.subTest(name=name):
                    if name in storage_units:
                        self.assertEqual(generated[name], units[storage_units[name]])
                    elif name == SCAN_CELL:
                        header, _ = generated[name].split(');\n', 1)
                        self.assertEqual(re.findall(r'input (\w+)', header), ['D', 'SI', 'SE', 'CLK'])
                        self.assertIn('output reg Q', header)
                        self.check_storage(generated[name], 'Q', 'ff',
                                           dict(clocked_on='CLK', next_state='SE ? SI : D'))
                    else:
                        self.check_function(name, generated[name])

    def test_storage_requires_its_own_valid_contract(self):
        name = 'DFFR_X2'
        specs = contracts((name,))
        del specs[name]['sequential']
        with patch.object(verilog, 'contracts', return_value=specs):
            with self.assertRaisesRegex(ValueError, f'{name}: no storage contract'):
                verilog.render((name,))

    def test_storage_requires_the_contract_pin_list_in_order(self):
        name = 'DFFR_X2'
        ports, rows = topology(name)
        swapped = (ports[1], ports[0], *ports[2:])
        with patch.object(verilog, 'topology', return_value=(swapped, rows)):
            with self.assertRaisesRegex(ValueError, f'{name}: ports differ from the storage contract'):
                verilog.render((name,))
