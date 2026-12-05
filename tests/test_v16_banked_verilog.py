# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise banked IO view readback and planted faults."""
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from checks.common import BUILD
from checks.io import banked_verilog as check


def load_tests(loader, tests, pattern):
    # Use the named unittest command for the native cases. Discovery in
    # tests/run_tests.py keeps the same tool-free contract as the other unit tests.
    if pattern is not None:
        return loader.loadTestsFromTestCase(BankedTextViews)
    return tests


class BankedTextViews(unittest.TestCase):
    def test_installed_lef_ports(self):
        BUILD.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix='banked-text-', dir=BUILD) as directory:
            library, _ = check.install_models(Path(directory))
            ports = {name: check.read_lef(library/'lef'/f'{name}.lef', name).directions for name in check.CELLS}
        self.assertEqual([len(directions) for directions in ports.values()], [6, 6, 4, 4, 6])
        self.assertEqual([ports[name]['PAD'] for name in ('IO_IN_IO', 'IO_OUT_IO', 'IO_BIDIR_IO')],
                         ['INPUT', 'OUTPUT', 'INOUT'])


class BankedNativeViews(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        BUILD.mkdir(parents=True, exist_ok=True)
        directory = cls.enterClassContext(TemporaryDirectory(prefix='banked-native-', dir=BUILD))
        cls.work = Path(directory)
        cls.versions = check.tool_versions(cls.work)
        cls.library, cls.source = check.install_models(cls.work)

    def test_all_five_views_and_three_benches(self):
        ports = check.audit_ports(self.library, self.work)
        self.assertEqual(tuple(ports), check.CELLS)
        for cell in ports.values():
            self.assertEqual(set(cell['gds_label_layers']), set(cell['port_order']))
        for top in check.SIGNALS:
            with self.subTest(bench=top):
                trace = check.simulate(self.work, self.source, top, f'clean-{top}')
                self.assertEqual(check.check_samples(top, trace), 16)
                if top == 'chained':
                    self.assertEqual(len({row[:3] for row in trace}), 8)
                if top == 'floating':
                    self.assertCountEqual([row[2] for row in trace], ['z']*8 + ['x']*4 + ['0', '1']*2)

    def test_inverted_io_up(self):
        result = check.inverted_up_control(self.work, self.source)
        self.assertEqual(result['status'], 'caught')
        self.assertIn('pad_out expected 0, observed 1', result['mismatch'])
        self.assertIn('tri-state assertion failed', result['contention'])

    def test_missing_tristate(self):
        result = check.missing_tristate_control(self.work, self.source)
        self.assertEqual(result['status'], 'caught')
        self.assertIn('pad expected z, observed 0', result['mismatch'])
        self.assertIn('multiple conflicting drivers', result['contention'])

    def test_swapped_cdl_order(self):
        self.assertEqual(check.swapped_cdl_control(self.work, self.library), {
            'status': 'caught', 'mismatch': 'IO_BIDIR_IO: CDL port order mismatch',
        })

    def test_wrong_lef_direction(self):
        self.assertEqual(check.wrong_lef_direction_control(self.work, self.library), {
            'status': 'caught',
            'mismatch': 'IO_OUT_IO: LEF direction mismatch for PAD (expected OUTPUT, observed INPUT)',
        })

    def copy_library(self, label):
        work = self.work/label
        library = work/'library'
        shutil.copytree(self.library, library)
        return library, work

    def test_lef_pin_at_column_zero(self):
        library, work = self.copy_library('column-zero-pin')
        path = library/'lef'/'IO_BIDIR_IO.lef'
        text = path.read_text()
        extra = 'PIN EXTRA\n  DIRECTION INPUT ;\n  USE SIGNAL ;\n  PORT\n'
        extra += '    LAYER metal1 ;\n    RECT 1 0 2 1 ;\n  END\nEND EXTRA\n'
        self.assertEqual(text.count('  OBS\n'), 1)
        path.write_text(text.replace('  OBS\n', extra + '  OBS\n'))
        with self.assertRaisesRegex(AssertionError, 'IO_BIDIR_IO: LEF port set mismatch'):
            check.audit_ports(library, work)

    def test_verilog_ignores_inactive_direction_declaration(self):
        library, work = self.copy_library('preprocessed-verilog')
        path = library/'verilog'/'IO_BIDIR_IO.v'
        text = path.read_text()
        self.assertEqual(text.count('  inout VDDIO;\n'), 1)
        path.write_text(text.replace('  inout VDDIO;\n', '''`ifdef AUDIT_INACTIVE_RAIL
  inout VDDIO;
`endif
`define RAIL_PORT(DIR, PIN) DIR PIN
  `RAIL_PORT(input, VDDIO);
`undef RAIL_PORT
'''))
        with self.assertRaisesRegex(AssertionError, 'IO_BIDIR_IO: Verilog port direction mismatch with catalog'):
            check.audit_ports(library, work)

    def test_multiline_ansi_verilog_ports(self):
        library, work = self.copy_library('ansi-verilog')
        path = library/'verilog'/'IO_BIDIR_IO.v'
        path.write_text('''module IO_BIDIR_IO(
  inout VSSIO,
        VDDIO,
        PAD,
  input A,
        OE,
  output Y
);
  assign PAD = OE ? A : 1'bz;
  assign Y = PAD;
endmodule
''')
        ports = check.audit_ports(library, work)['IO_BIDIR_IO']
        self.assertEqual(ports['port_order'], ['VSSIO', 'VDDIO', 'PAD', 'A', 'OE', 'Y'])
        self.assertEqual(ports['directions'], {
            'VSSIO': 'INOUT', 'VDDIO': 'INOUT', 'PAD': 'INOUT', 'A': 'INPUT', 'OE': 'INPUT', 'Y': 'OUTPUT',
        })

    def test_gds_label_cannot_use_another_terminal_box(self):
        library, work = self.copy_library('shared-gds-pin-box')
        path = library/'gds'/'IO_BIDIR_IO.gds'
        frame = check.Frame()
        layout, cell = check.read_gds(path, 'IO_BIDIR_IO', frame)
        labels = {shape.text.string: shape for shape in check.shapes(layout, cell, frame, 'metal1', 'label')}
        label = labels['A'].text
        label.trans = labels['OE'].text.trans
        labels['A'].text = label
        layout.write(str(path))
        with self.assertRaisesRegex(AssertionError, 'IO_BIDIR_IO: GDS label A does not mark its own metal1 pin box'):
            check.audit_ports(library, work)

    def test_gds_label_and_box_cannot_move_outside_outline(self):
        import klayout.db as db

        library, work = self.copy_library('out-of-bounds-gds-pin')
        path = library/'gds'/'IO_BIDIR_IO.gds'
        frame = check.Frame()
        layout, cell = check.read_gds(path, 'IO_BIDIR_IO', frame)
        label, = (shape for shape in check.shapes(layout, cell, frame, 'metal1', 'label')
                  if shape.text.string == 'A')
        point = db.Point(label.text.x, label.text.y)
        box, = (shape for shape in check.shapes(layout, cell, frame, 'metal1', 'pin')
                if shape.box.contains(point))
        move = db.Trans(cell.bbox().width(), 0)
        box.transform(move)
        label.transform(move)
        layout.write(str(path))
        with self.assertRaisesRegex(AssertionError, 'IO_BIDIR_IO: GDS pin box on metal1 outside the LEF outline'):
            check.audit_ports(library, work)
