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


def mask_comments(text):
    # Preserve offsets and line breaks for callers that slice the original text.
    return re.sub(r'("(?:\\.|[^"\\\n])*")|//[^\n]*|/\*.*?(?:\*/|\Z)',
                  lambda match: match[1] or re.sub(r'[^\n]', ' ', match[0]), text, flags=re.S)


def modules(text):
    code = mask_comments(text)
    generated = {}
    name = None
    for line in re.finditer(r'^[^\S\n]*(?:module|endmodule)\b[^\n]*', code, re.M):
        if name is None:
            if opening := re.match(r'\s*module\s+(\w+)\s*\(', line[0]):
                name = opening[1]
                if name in generated:
                    raise AssertionError(f'Duplicate Verilog module: {name}')
                body_start = line.start() + opening.end()
                continue
        elif line[0].strip() == 'endmodule':
            generated[name] = text[body_start:line.start()]
            name = None
            continue

        number = text.count('\n', 0, line.start()) + 1
        declaration = text[line.start():line.end()].strip()
        raise AssertionError(f'Unparsed Verilog declaration on line {number}: {declaration}')
    if name is not None:
        raise AssertionError(f'Missing Verilog endmodule for {name}')
    return generated


def combinational_names():
    return tuple(name for name in ALL_NAMES if 'Y' in topology(name)[0])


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
        assignments = re.findall(r'\bassign\s+Y\s*=\s*([^;]+);', mask_comments(module))
        self.assertTrue(assignments, f'{name}: missing Y driver')
        self.assertEqual(len(assignments), 1, f'{name}: multiple Y drivers')
        expression = assignments[0].strip()
        pins = topology(name)[0][:-3]
        table = truth_table(name)
        for levels in product('01xz', repeat=len(pins)):
            completions = {str(out) for bits, out in table
                           if all(value in 'xz' or value == str(bit)
                                  for value, bit in zip(levels, bits, strict=True))}
            expected = completions.pop() if len(completions) == 1 else 'x'
            self.assertEqual(evaluate(expression, dict(zip(pins, levels, strict=True))), expected,
                             f'{name} {levels}: {expression}')

    def check_combinational_view(self, text, names):
        generated = modules(text)
        missing = set(names) - generated.keys()
        self.assertFalse(missing, f'Missing combinational modules: {sorted(missing)}')
        for name in names:
            self.check_function(name, generated[name])

    def test_text_matches_topology_for_binary_and_unknown_inputs(self):
        names = combinational_names()
        self.check_combinational_view(verilog.render(names), names)

    def test_full_view_rejects_duplicate_module(self):
        name = 'INV_X1'
        text = verilog.render()
        declaration = f'module {name}('
        diagnostic = rf'Duplicate Verilog module: {name}\b'
        for powered in (False, True):
            with self.subTest(powered=powered):
                self.check_headers(text, powered)
        names = combinational_names()
        self.check_combinational_view(text, names)

        for opening, closing in (
            (declaration, 'endmodule'),
            (f'module {name} (', 'endmodule'),
            (f'module  {name}(', 'endmodule'),
            (f'module\t{name}(', 'endmodule'),
            (declaration, 'endmodule '),
        ):
            duplicate = f'{opening}input A, output wire Y);\n  assign Y = A;\n{closing}\n\n'
            modified = text.replace(declaration, duplicate + declaration, 1)
            with self.subTest(opening=opening, closing=closing):
                for powered in (False, True):
                    with self.subTest(powered=powered):
                        with self.assertRaisesRegex(AssertionError, diagnostic):
                            self.check_headers(modified, powered)
                with self.assertRaisesRegex(AssertionError, diagnostic):
                    self.check_combinational_view(modified, names)

    def test_reader_ignores_module_keywords_in_comments(self):
        text = verilog.render(('INV_X1',))
        comment = '// module INV_X1(\n/*\nmodule INV_X1(\nendmodule\n*/ '
        modified = text.replace('endmodule\n', 'endmodule // comment\n', 1)
        modified = modified.replace('module INV_X1(', comment + 'module INV_X1(', 1)
        self.assertEqual(modules(modified), modules(text))

    def test_reader_rejects_unparsed_module_declarations(self):
        text = verilog.render(('INV_X1',))
        for declaration, invalid in (
            ('module INV_X1(', 'module INV_X1;'),
            ('module INV_X1(', 'endmodule'),
            ('endmodule', 'endmodule unexpected'),
            ('endmodule', 'module OR2_X1('),
        ):
            modified = text.replace(declaration, invalid, 1)
            line = modified.count('\n', 0, modified.index(invalid)) + 1
            diagnostic = rf'Unparsed Verilog declaration on line {line}: {re.escape(invalid)}'
            with self.subTest(declaration=invalid):
                with self.assertRaisesRegex(AssertionError, diagnostic):
                    modules(modified)

    def test_reader_rejects_unclosed_module(self):
        text = verilog.render(('INV_X1',)).replace('endmodule\n', '', 1)
        with self.assertRaisesRegex(AssertionError, r'Missing Verilog endmodule for INV_X1\b'):
            modules(text)

    def test_rendered_subset_rejects_identical_duplicate_module(self):
        name = 'INV_X1'
        names = ('OR2_X1', name)
        text = verilog.render(names)
        generated = modules(text)
        self.assertEqual(tuple(generated), names)
        self.check_combinational_view(text, names)

        declaration = f'module {name}({generated[name]}endmodule\n'
        modified = text.replace(declaration, f'{declaration}\n{declaration}', 1)
        with self.assertRaisesRegex(AssertionError, rf'Duplicate Verilog module: {name}\b'):
            self.check_combinational_view(modified, names)

    def test_combinational_view_rejects_missing_module(self):
        name = 'INV_X1'
        names = combinational_names()
        text = verilog.render()
        self.check_combinational_view(text, names)

        declaration = f'module {name}({modules(text)[name]}endmodule\n'
        modified = text.replace(declaration, '', 1)
        with self.assertRaisesRegex(AssertionError, rf"Missing combinational modules: \['{name}'\]"):
            self.check_combinational_view(modified, names)

    def replace_inverter_assignment(self, text, replacement):
        name = 'INV_X1'
        module = modules(text)[name]
        assignment = 'assign Y = ~A;'
        self.assertEqual(module.count(assignment), 1, name)
        modified = module.replace(assignment, replacement, 1)
        return text.replace(f'module {name}({module}', f'module {name}({modified}', 1)

    def test_combinational_view_rejects_commented_out_driver(self):
        text = verilog.render()
        names = combinational_names()
        for replacement in ('// assign Y = ~A;', '/* assign Y = ~A; */'):
            with self.subTest(replacement=replacement):
                modified = self.replace_inverter_assignment(text, replacement)
                with self.assertRaisesRegex(AssertionError, r'\bINV_X1: missing Y driver\b'):
                    self.check_combinational_view(modified, names)

    def test_combinational_view_rejects_multiple_drivers(self):
        text = verilog.render()
        modified = self.replace_inverter_assignment(text, 'assign Y = ~A; assign Y = A;')
        with self.assertRaisesRegex(AssertionError, r'\bINV_X1: multiple Y drivers\b'):
            self.check_combinational_view(modified, combinational_names())

    def test_combinational_view_ignores_alternative_driver_in_comments(self):
        text = verilog.render()
        names = combinational_names()
        for comment in ('// assign Y = A;\n  ', '/* assign Y = A; */ '):
            with self.subTest(comment=comment):
                replacement = comment + 'assign Y = ~A;'
                modified = self.replace_inverter_assignment(text, replacement)
                self.assertIn(replacement, modules(modified)['INV_X1'])
                self.check_combinational_view(modified, names)

    def test_combinational_view_rejects_binary_equivalent_unknown_output(self):
        name = 'OR2_X1'
        text = verilog.render()
        module = modules(text)[name]
        expression = '(A & ~B) | (~A & B) | (A & B)'
        modified, count = re.subn(r'assign Y = [^;]+;', f'assign Y = {expression};', module)
        self.assertEqual(count, 1, name)
        text = text.replace(f'module {name}({module}', f'module {name}({modified}', 1)

        pins = topology(name)[0][:-3]
        for bits, expected in truth_table(name):
            inputs = dict(zip(pins, map(str, bits), strict=True))
            self.assertEqual(evaluate(expression, inputs), str(expected), f'{name} {inputs}')

        with self.assertRaisesRegex(AssertionError, r"OR2_X1 \('1', 'x'\)"):
            self.check_combinational_view(text, combinational_names())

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

    def check_headers(self, text, powered):
        macro = r'^`ifdef USE_POWER_PINS\n([^\n]+)\n`endif\n'
        self.assertEqual(len(re.findall(macro, text, re.M)), len(ALL_NAMES))
        expanded = re.sub(macro, r'\1\n' if powered else '', text, flags=re.M)
        generated = modules(expanded)
        self.assertCountEqual(generated, ALL_NAMES)
        specs = contracts(ALL_NAMES)
        for name, module in generated.items():
            header, body = module.split(');\n', 1)
            header = header.strip()
            declared = [' '.join(port.split()) for port in header.split(',')] if header else []
            ports, _ = topology(name)
            self.assertEqual(ports[-2:], ('VDD', 'VSS'), name)
            signals = ports[:-2]
            spec = specs[name]
            kinds = dict.fromkeys(spec['inputs'], 'input')
            kinds.update(VDD='inout', VSS='inout')
            if output := spec['output']:
                kinds[output] = 'output reg' if 'sequential' in spec else 'output wire'
            expected = ports if powered else signals
            self.assertEqual(len(declared), len(expected), f'{name}: port count')
            for declaration, pin in zip(declared, expected, strict=True):
                self.assertEqual(declaration, f'{kinds[pin]} {pin}', f'{name}.{pin}')
            if not signals:
                self.assertEqual(body, '', name)

    def test_header_and_power_pin_order_and_empty_physical_modules(self):
        text = verilog.render()
        header = text.split('\n\n', 1)[0]
        self.assertEqual(file_statements(Path('zpdk45_std.v'), text), ((PROJECT,), (APACHE,)))
        self.assertIn('Generated from the standard-cell topology truth tables', header)
        self.assertIn('Functional model only. No delays or timing checks. Timing lives in Liberty.',
                      header)
        for powered in (False, True):
            with self.subTest(powered=powered):
                self.check_headers(text, powered)

    def test_header_rejects_wrong_signal_declarations(self):
        text = verilog.render()
        for name, original, replacement in (
            ('INV_X1', 'input A', 'output wire A'),
            ('INV_X1', 'output wire Y', 'input Y'),
            ('DFF_X1', 'output reg Q', 'output wire Q'),
        ):
            pin = original.split()[-1]
            modified, count = re.subn(rf'^  {original}(?=[,\n])', f'  {replacement}',
                                      text, count=1, flags=re.M)
            self.assertEqual(count, 1, f'{name}.{pin}')
            for powered in (False, True):
                with self.subTest(name=name, pin=pin, powered=powered):
                    with self.assertRaisesRegex(AssertionError, rf'\b{name}\.{pin}\b'):
                        self.check_headers(modified, powered)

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
