# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check structural Verilog references and marked routed layout admission."""
from importlib.metadata import version
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from generators.digital.stdcells import euler_v2, gds
from generators.klayout import cdl_builder, lvs, netlist_ref
from tools import zpdk45_lvs as cli


LEAF = ('.subckt LEAF D G VDD VSS\n'
        'MN D G VSS VSS nfet_core W=1u L=1u\n'
        'MP D G VDD VDD pfet_core W=1u L=1u\n.ends LEAF\n')


def build_routed(source, libraries, cell):
    return cli.routed_reference(source, libraries, cell)[0]


BUILDERS = (cdl_builder.build, build_routed)


class StructuralVerilog(unittest.TestCase):
    def test_escapes_and_real_comments_share_a_line(self):
        names = (r'\u0.n1', r'\u0//n1', r'\u0/*c*/n1', r'\hi$lo', r'\a-b', r'\a;b')
        source = 'module TOP(A, Y); input A; output Y;\n'
        for index, name in enumerate(names):
            upstream = 'A' if index == 0 else names[index-1]
            source += (f'wire {name} ; // trailing comment\n'
                       f'LEAF x{index}(.D({name}\t), /* comment */ .G({upstream}\n));\n')
        source += f'LEAF last(.D(Y), .G({names[-1]} )); endmodule'
        cdl = cdl_builder.build(source, [LEAF], 'TOP')
        self.assertEqual(build_routed(source, [LEAF], 'TOP'), cdl)
        ports, rows = netlist_ref.subcircuits(cdl)[0]['top'][1:]
        self.assertEqual(ports, ['A', 'Y', 'VDD', 'VSS'])
        internal = [row[1] for row in rows[:-1]]
        self.assertEqual(len(set(internal)), len(names))
        self.assertTrue(all(netlist_ref.IDENT.fullmatch(name) for name in internal))
        self.assertEqual([row[2] for row in rows], ['A', *internal])

    def test_escaped_token_at_eof_and_whitespace(self):
        normalize = cdl_builder.normalize_verilog
        for ending in ('', ' ', '\n', '\t'):
            with self.subTest(ending=ending):
                tokens = normalize(r'wire \u0.n1'+ending).split()
                self.assertEqual(tokens, normalize(r'wire \u0.n1 ;').split()[:-1])
                self.assertEqual(len(tokens), 2)
                self.assertRegex(tokens[1], netlist_ref.IDENT)

    def test_escaped_identifier_cannot_end_a_module(self):
        source = r'module TOP(Y); output Y; LEAF a(.D(Y), .G(VDD)); \endmodule'
        for builder in BUILDERS:
            with self.subTest(builder=builder.__name__):
                with self.assertRaisesRegex(ValueError, '^EXPECTED_ONE_STRUCTURAL_MODULE$'):
                    builder(source, [LEAF], 'TOP')

    def test_escaped_scalar_is_distinct_from_same_spelling_as_vector_bit(self):
        source = (r'module TOP(bus, Y); input [1:0] bus; output Y; wire \bus[0] ; '
                  r'LEAF first(.D(\bus[0] ), .G(bus[0])); '
                  r'LEAF last(.D(Y), .G(\bus[0] )); endmodule')
        for builder in BUILDERS:
            with self.subTest(builder=builder.__name__):
                cdl = builder(source, [LEAF], 'TOP')
                ports, (first, last) = netlist_ref.subcircuits(cdl)[0]['top'][1:]
                bit = 'bus[0]' if builder is cdl_builder.build else 'B'+'bus[0]'.encode().hex()
                self.assertEqual(first[2], bit)
                self.assertIn(bit, ports)
                self.assertNotEqual(first[1], bit)
                self.assertEqual(first[1], last[2])

    def test_constant_ties_on_pins_and_assign_rhs(self):
        for builder in BUILDERS:
            for radix in ('b', 'B'):
                for supply_ports in ('', ', VDD, VSS'):
                    with self.subTest(builder=builder.__name__, radix=radix, supplies=supply_ports):
                        supply_decl = 'input [7:7] VDD, VSS; ' if supply_ports else ''
                        source = (f'module TOP(Y, Z, W, X{supply_ports}); output Y,Z,W,X; {supply_decl}'
                                  f"wire lo, hi; assign lo=1'{radix}0; assign hi=1'{radix}1; "
                                  f"LEAF a(.D(Y), .G(1'{radix}0)); LEAF b(.D(Z), .G(1'{radix}1)); "
                                  'LEAF c(.D(W), .G(lo)); LEAF d(.D(X), .G(hi)); endmodule')
                        cdl = builder(source, [LEAF], 'TOP')
                        ports, rows = netlist_ref.subcircuits(cdl)[0]['top'][1:]
                        supplies = ['VDD', 'VSS']
                        if supply_ports:
                            supplies = [name+'[7]' for name in supplies]
                            if builder is build_routed:
                                supplies = ['B'+name.encode().hex() for name in supplies]
                        power, ground = supplies
                        self.assertEqual(ports, ['Y', 'Z', 'W', 'X', power, ground])
                        self.assertEqual([row[1:5] for row in rows], [
                            ['Y', ground, power, ground], ['Z', power, power, ground],
                            ['W', ground, power, ground], ['X', power, power, ground],
                        ])

    def test_illegal_identifiers_and_constant_syntax_fail_closed(self):
        source = 'module TOP(A, Y); input A; output Y; LEAF a(.D(Y), .G(A)); endmodule'
        cases = [
            ('wire u0.n1;', 'INVALID_DECLARATION'),
            ("assign 1'b0=A;", 'UNSUPPORTED_VERILOG_STATEMENT'),
            *((f'wire tie; assign tie={literal};', 'UNSUPPORTED_VERILOG_STATEMENT')
              for literal in ("1'bx", "1'bz", "2'b01", "1'b2")),
        ]
        for builder in BUILDERS:
            for statement, error in cases:
                with self.subTest(builder=builder.__name__, statement=statement):
                    with self.assertRaisesRegex(ValueError, f'^{error}$'):
                        builder(source.replace('LEAF a', statement+' LEAF a'), [LEAF], 'TOP')
            for literal in ("1'bx", "1'bz", "2'b01", "1'b2"):
                with self.subTest(builder=builder.__name__, literal=literal):
                    with self.assertRaisesRegex(ValueError, '^INVALID_OR_DUPLICATE_CELL_PIN$'):
                        builder(source.replace('.G(A)', f'.G({literal})'), [LEAF], 'TOP')

    def test_constant_ties_refuse_ambiguous_vector_supplies(self):
        for builder in BUILDERS:
            for rail, value in (('VDD', "1'b1"), ('VSS', "1'b0")):
                for assign in (False, True):
                    with self.subTest(builder=builder.__name__, rail=rail, assign=assign):
                        tie = f'wire state; assign state={value}; ' if assign else ''
                        gate = 'state' if assign else value
                        source = (f'module TOP(Y, {rail}); input [2:1] {rail}; output Y; {tie}'
                                  f'LEAF a(.D(Y), .G({gate}), .{rail}({rail}[1])); endmodule')
                        with self.assertRaisesRegex(ValueError, f'^AMBIGUOUS_VECTOR_SUPPLY: {rail}$'):
                            builder(source, [LEAF], 'TOP')

    def test_encoded_identifier_collision_including_cdl_case_folding(self):
        escaped = r'\u0.n1'
        encoded = cdl_builder.normalize_verilog(escaped).strip()
        for builder in BUILDERS:
            for plain in (encoded, encoded.swapcase()):
                with self.subTest(builder=builder.__name__, plain=plain):
                    source = (f'module TOP(Y); output Y; wire {escaped} , {plain}; '
                              f'LEAF a(.D(Y), .G({escaped} )); endmodule')
                    with self.assertRaisesRegex(ValueError, '^ESCAPED_IDENTIFIER_COLLISION$'):
                        builder(source, [LEAF], 'TOP')


class RoutedLayoutPolicy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tech = lvs.load_tech()
        cls.layers = lvs.specification(cls.tech)[0]
        cls.policy = cli.routed_layout_policy(cls.tech, True, prototype=False)

    def test_standard_policy_admits_stdcell_pins_and_excludes_prototype_layers(self):
        self.assertIn((11, 2), self.policy['drawings'])
        self.assertIn((13, 2), self.policy['drawings'])
        prototype = cli.routed_layout_policy(self.tech, True, prototype=True)
        for name in ('metal4', 'pad', 'polyres'):
            with self.subTest(layer=name):
                info = self.layers[name]
                pairs = {(info['gds_layer'], value) for value in info['purposes'].values()}
                self.assertTrue(pairs.isdisjoint(self.policy['drawings'] + self.policy['labels']))
                self.assertIn((info['gds_layer'], info['purposes']['drawing']), prototype['drawings'])

    def test_diode_only_marker_requires_prototype_policy(self):
        # The shipped diode contracts use geometry recognition with shared MOS
        # masks. Add a diode-only marker to exercise the contract layer filter.
        marker = {'name': 'diode', 'gds_layer': 99, 'purposes': {'drawing': 0}}
        layers = self.tech['layers.json']
        diode = self.tech['diodes']['dio_np']
        tech = dict(self.tech, diodes={**self.tech['diodes'],
                                      'dio_np': dict(diode, layers=[*diode['layers'], 'diode'])})
        tech['layers.json'] = dict(layers, layers=[*layers['layers'], marker])
        self.assertNotIn((99, 0), cli.routed_layout_policy(tech, True)['drawings'])
        self.assertIn((99, 0), cli.routed_layout_policy(tech, True, prototype=True)['drawings'])

    def test_normalizer_admits_shipped_pin_geometry_with_a_thick_oxide_marker(self):
        import klayout.db as db

        identity = json.dumps(dict(python=f'{sys.version_info.major}.{sys.version_info.minor}',
                                   klayout=version('klayout')))
        with TemporaryDirectory() as directory:
            inverter, source, target = (Path(directory)/name for name in ('INV_X1.gds', 'input.gds', 'out.gds'))
            gds.write_gds(euler_v2.place('INV_X1').cell, inverter)
            layout = db.Layout()
            layout.read(str(inverter))
            leaf = layout.top_cell()
            pin_layer = layout.find_layer(11, 2)
            self.assertIsNotNone(pin_layer)
            self.assertGreater(leaf.shapes(pin_layer).size(), 0)
            top = layout.create_cell('TOP')
            top.insert(db.CellInstArray(leaf.cell_index(), db.Trans()))
            grid = self.policy['grid']
            x = (leaf.bbox().right//grid + 10)*grid
            box = db.Box(x, 0, x+2*grid, 2*grid)
            top.shapes(layout.layer(*self.policy['marker'])).insert(box)
            command = [sys.executable, '-IB', '-c', cli.ROUTED_NORMALIZER,
                       str(source), str(target), identity, '--routed', json.dumps(self.policy)]

            layout.write(str(source))
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), 'ZPDK45_ROUTED_IO_MARKED')
            normalized = db.Layout()
            normalized.read(str(target))
            pins = normalized.top_cell().shapes(normalized.find_layer(11, 2))
            self.assertEqual(pins.size(), leaf.shapes(pin_layer).size())

            target.unlink()
            for name in ('metal4', 'pad'):
                with self.subTest(layer=name):
                    info = self.layers[name]
                    forbidden = top.shapes(layout.layer(info['gds_layer'], info['purposes']['drawing']))
                    forbidden.insert(box)
                    layout.write(str(source))
                    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('ValueError: UNSUPPORTED_ROUTED_IO_LAYER_OR_SHAPE', result.stderr)
                    self.assertFalse(target.exists())
                    forbidden.clear()
