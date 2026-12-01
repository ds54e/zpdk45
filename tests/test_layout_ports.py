# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast saved-layout dialect, coordinate and release checks without native tools."""
from copy import deepcopy
from contextlib import redirect_stdout
from importlib import import_module
import io
import json
from pathlib import Path
from struct import pack
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from checks import common
from generators.klayout import release
from generators.pcells.tapvia import Inputs, Rectangle
from generators.pex import generate, layout_ports

with patch.object(sys, 'path', sys.path.copy()):
    from checks.pex.layout_ports import check

ROOT = Path(__file__).resolve().parents[1]
SCHEMATIC = '''* A full-line comment
.subckt SAMPLE VSS OUT IN VDD
Xnf OUT IN VSS VSS nfet_core_x w=400n l=100n
+ nf=1 m=1
Xp OUT IN VDD VDD pfet_core_x w=800n l=100n nf=1 m=1
.ends SAMPLE
'''
PLACEMENTS = {
    'schema_version': 1,
    'instances': {
        'Xp': {'mos': {'origin_nm': [0, 2000], 'rotation': 0, 'mirror': True},
               'tap': {'origin_nm': [-650, 2000], 'rotation': 0, 'mirror': True}},
        'Xnf': {'mos': {'origin_nm': [2.5, -5], 'rotation': 0, 'mirror': False},
                'tap': {'origin_nm': [-650, 0], 'rotation': 0, 'mirror': False}},
    }
}


class SchematicTests(unittest.TestCase):
    def test_order_names_and_exact_parameters(self):
        actual = layout_ports.parse_schematic(SCHEMATIC)
        self.assertEqual(actual.pins, ('VSS', 'OUT', 'IN', 'VDD'))
        self.assertEqual(actual.substrate, 'VSS')
        self.assertEqual(actual.reference['circuit'], 'SAMPLE')
        self.assertEqual(actual.reference['expected_nets'], [['VSS'], ['OUT'], ['IN'], ['VDD']])
        n, p = actual.reference['devices']
        self.assertEqual(n, dict(name='Xnf', device='nfet_core',
                                 terminals=dict(D='OUT', G='IN', S='VSS', B='VSS'),
                                 parameters=dict(W=400, L=100, NF=1, M=1)))
        self.assertEqual(p, dict(name='Xp', device='pfet_core',
                                 terminals=dict(D='OUT', G='IN', S='VDD', B='VDD'),
                                 parameters=dict(W=800, L=100, NF=1, M=1)))
        internal = SCHEMATIC.replace('Xp OUT IN', 'Xp OUT LINK').replace('Xnf OUT IN', 'Xnf LINK IN')
        self.assertIn(['LINK'], layout_ports.parse_schematic(internal).reference['expected_nets'])

    def test_strict_schematic_cards_and_parameters(self):
        for old, new, diagnostic in (
            ('* A full-line comment', '.include model.spice', 'unsupported schematic directive'),
            ('+ nf=1 m=1', '.lib library.lib tt', 'unsupported schematic directive'),
            ('.ends SAMPLE', '.ends SAMPLE\n.end', 'unsupported schematic directive'),
            ('.ends SAMPLE', '.ends ANOTHER', 'invalid .ends'),
            ('.ends SAMPLE', '', 'complete .subckt'),
            ('* A full-line comment', '+ nf=1', 'orphan'),
            ('VSS OUT IN VDD', 'VSS OUT IN out', 'case-colliding schematic pins'),
            ('Xnf OUT IN', 'Xnf OUT In', 'case-colliding schematic net'),
            ('Xp OUT', 'xNF OUT', 'case-colliding schematic instance'),
            ('Xp OUT', 'Xnf OUT', 'duplicate or case-colliding schematic instance'),
            ('Xnf OUT', 'Mnf OUT', 'guarded-X core MOS'),
            ('nfet_core_x', 'nfet_core', 'unsupported device or hierarchy'),
            ('nfet_core_x', 'nfet_hvt_x', 'unsupported device or hierarchy'),
            ('nfet_core_x', 'custom_subcircuit', 'unsupported device or hierarchy'),
            ('nfet_core_x', 'res_poly', 'unsupported device or hierarchy'),
            ('Xp OUT', '.subckt OTHER P Q\nXp OUT', 'one flat .subckt'),
            ('w=400n', 'w=89n', 'OFF_GRID|OUT_OF_RANGE'),
            ('w=400n', 'w=85n', 'OUT_OF_RANGE'),
            ('w=400n', 'w=401n', 'OFF_GRID'),
            ('l=100n', 'l=21000n', 'OUT_OF_RANGE'),
            ('l=100n', 'l=49n', 'OFF_GRID|OUT_OF_RANGE'),
            ('l=100n', 'l=102n', 'OFF_GRID'),
            ('+ nf=1 m=1', '+ nf=2 m=1', 'NF=1 and M=1'),
            ('+ nf=1 m=1', '+ nf=1 m=2', 'NF=1 and M=1'),
            ('+ nf=1 m=1', '+ nf=1.5 m=1', 'NOT_INTEGER'),
            ('+ nf=1 m=1', '+ nf=1', 'MISSING_PARAMETER'),
            ('+ nf=1 m=1', '+ nf=1 m=1 NF=1', 'DUPLICATE_PARAMETER'),
            ('+ nf=1 m=1', '+ nf=1 m=1 ad=0', 'unsupported parameter'),
            ('Xp OUT IN VDD VDD pfet', 'Xp OUT IN VDD VDD nfet', 'common nMOS body'),
        ):
            with self.subTest(old=old, new=new), self.assertRaisesRegex(layout_ports.LayoutPortError, diagnostic):
                layout_ports.parse_schematic(SCHEMATIC.replace(old, new, 1))


class PlacementTests(unittest.TestCase):
    def setUp(self):
        self.inputs = Inputs(ROOT)
        self.schematic = layout_ports.parse_schematic(SCHEMATIC)

    def parse(self, text):
        return layout_ports.parse_placements(text, self.schematic, self.inputs)

    def test_reordered_entries_and_exact_db_units(self):
        parsed = self.parse(json.dumps(PLACEMENTS))
        self.assertEqual(tuple(parsed), ('Xnf', 'Xp'))
        self.assertEqual(parsed['Xnf'].mos.origin, (5, -10))
        self.assertEqual(parsed['Xp'].tap.origin, (-1300, 4000))
        self.assertIs(parsed['Xp'].tap.mirror, True)
        self.assertEqual(parsed['Xnf'].tap.rotation, 0)

    def test_exact_mirror_then_rotation(self):
        rect = Rectangle(0, 0, 10, 15, 30, 45)
        expected = (
            ((210, -85, 230, -55), (210, -145, 230, -115)),
            ((155, -90, 185, -70), (215, -90, 245, -70)),
            ((170, -145, 190, -115), (170, -85, 190, -55)),
            ((215, -130, 245, -110), (155, -130, 185, -110)),
        )
        for rotation, options in enumerate(expected):
            for mirror, wanted in zip((False, True), options, strict=True):
                with self.subTest(rotation=rotation, mirror=mirror):
                    document = deepcopy(PLACEMENTS)
                    document['instances']['Xnf']['mos'] = dict(origin_nm=[100, -50],
                                                               rotation=rotation, mirror=mirror)
                    parsed = self.parse(json.dumps(document))
                    self.assertEqual(parsed['Xnf'].mos.box(rect), wanted)

    def test_duplicate_and_case_colliding_keys(self):
        raw = json.dumps(PLACEMENTS)
        for before, duplicate in (
            ('"schema_version": 1', '"schema_version": 1, "schema_version": 1'),
            ('"mirror": true', '"mirror": true, "mirror": false'),
            ('"rotation": 0', '"rotation": 0, "Rotation": 0'),
            ('"Xnf": {', '"xNF": {}, "Xnf": {'),
            ('"Xnf": {', '"Xnf": {}, "Xnf": {'),
        ):
            with self.subTest(duplicate=duplicate), self.assertRaisesRegex(
                    layout_ports.LayoutPortError, 'duplicate or case-colliding placement key'):
                self.parse(raw.replace(before, duplicate, 1))

    def test_invalid_fields_and_off_grid_origins(self):
        raw = json.dumps(PLACEMENTS)
        for before, after, diagnostic in (
            ('"schema_version": 1', '"schema_version": true', 'schema version'),
            ('"schema_version": 1', '"schema_version": 2', 'schema version'),
            ('"schema_version": 1', '"schema_version": 1.0', 'schema version'),
            ('"Xnf"', '"xnf"', 'exactly match schematic instance names'),
            ('"Xp"', '"Xextra", null, "Xp"', 'invalid placement JSON'),
            ('"Xp": {', '"Xextra": {}, "Xp": {', 'exactly match schematic'),
            ('"mos": {', '"pcell": {', 'requires fields mos, tap'),
            ('"mirror": true', '"mirror": 1', 'Boolean mirror'),
            ('"rotation": 0', '"rotation": 4', 'quarter turns'),
            ('"rotation": 0', '"rotation": true', 'quarter turns'),
            ('"rotation": 0', '"rotation": 0.0', 'quarter turns'),
            ('[2.5, -5]', '[2.5]', 'two-coordinate origin'),
            ('[2.5, -5]', '["2.5", -5]', 'numeric coordinates'),
            ('[2.5, -5]', '[NaN, -5]', 'invalid placement number'),
            ('[2.5, -5]', '[1e-1000000, -5]', 'off-grid transform'),
            ('[2.5, -5]', '[2.50000000000000000001, -5]', 'off-grid transform'),
            ('[2.5, -5]', '[0.5, -5]', 'off-grid transform'),
            ('[2.5, -5]', '[2.6, -5]', 'off-grid transform'),
            ('[2.5, -5]', '[1073741825, -5]', 'GDS coordinate range'),
        ):
            with self.subTest(after=after), self.assertRaisesRegex(layout_ports.LayoutPortError, diagnostic):
                self.parse(raw.replace(before, after, 1))
        self.assertEqual(self.parse(raw)['Xnf'].mos.origin, (5, -10))


class GDSBoundaryTests(unittest.TestCase):
    def test_only_contract_masks_and_metal_text_purposes(self):
        inputs = Inputs(ROOT)
        drawing = ('active', 'poly', 'contact', 'nimplant', 'pimplant', 'vtg',
                   'pwell', 'nwell', 'metal1', 'metal2', 'metal3', 'via1', 'via2')
        for name in drawing:
            layer = inputs.layers[name]
            number = layer['gds_layer']
            with self.subTest(name=name):
                self.assertEqual(layout_ports.decode_layer(inputs, number, layer['purposes']['drawing']),
                                 (name, 'drawing'))
                if name in ('metal1', 'metal2', 'metal3'):
                    for purpose in ('label', 'pin'):
                        self.assertEqual(layout_ports.decode_layer(inputs, number, layer['purposes'][purpose]),
                                         (name, purpose))
                    with self.assertRaisesRegex(layout_ports.LayoutPortError, 'unsupported GDS purpose'):
                        layout_ports.decode_layer(inputs, number, layer['purposes']['fill'])
                with self.assertRaisesRegex(layout_ports.LayoutPortError, 'unsupported GDS purpose'):
                    layout_ports.decode_layer(inputs, number, 250)
        for number in (250, inputs.layers['metal4']['gds_layer'], inputs.layers['text']['gds_layer']):
            with self.subTest(layer=number), self.assertRaisesRegex(
                    layout_ports.LayoutPortError, 'unknown or unsupported GDS layer'):
                layout_ports.decode_layer(inputs, number, 0)

    def read_metal2(self, layers):
        inputs = Inputs(ROOT)
        db = Mock()
        layout = db.Layout.return_value
        top = Mock(name='top')
        top.name = 'SAMPLE'
        layout.top_cells.return_value = [top]
        layout.dbu = float(inputs.dbu_nm / 1000)
        layout.layer_indexes.return_value = layers.keys()
        layout.get_info.side_effect = lambda index: SimpleNamespace(layer=13, datatype=index)
        top.shapes.side_effect = lambda index: SimpleNamespace(each=lambda: iter(layers[index]))
        with patch.object(layout_ports, '_check_gds_stream'):
            return layout_ports._read_gds(db, 'sample.gds', inputs, 'SAMPLE')

    def test_coincident_metal2_label_and_pin_are_read_separately(self):
        shape = Mock(is_text=Mock(return_value=True), text=SimpleNamespace(string='VSS', x=10, y=15))
        masks, labels, pins = self.read_metal2({1: [shape], 2: [shape]})
        self.assertFalse(masks)
        self.assertEqual(labels, [('VSS', 'metal2', 10, 15)])
        self.assertEqual(pins, labels)

    def test_metal2_rejects_fill_non_text_pin_and_off_grid_pin(self):
        purposes = Inputs(ROOT).layers['metal2']['purposes']
        text = Mock(is_text=Mock(return_value=True), text=SimpleNamespace(string='VSS', x=11, y=15))
        box = Mock(is_text=Mock(return_value=False), is_box=Mock(return_value=True))
        for purpose, shape, diagnostic in (
            ('fill', text, 'unsupported GDS purpose'),
            ('pin', box, r'expected text on metal2\.pin'),
            ('pin', text, 'off-grid pin anchor VSS'),
        ):
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(
                    layout_ports.LayoutPortError, diagnostic):
                self.read_metal2({purposes[purpose]: [shape]})

    def test_stream_boundary_refuses_hierarchy_paths_nodes_and_non_gds(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder/'probe.gds'

        def record(tag, kind=0, data=b''):
            return pack('>HBB', 4 + len(data), tag, kind) + data

        header = record(0, 2, pack('>H', 600))
        begin, end = record(5, 2, bytes(24)), record(4)
        for data, diagnostic in (
            (b'%SEMI-OASIS', 'expected a GDS stream'),
            (header + begin, 'malformed GDS stream'),
            (header + begin + begin + end, 'one flat GDS top'),
            (header + begin + record(0x0a) + end, 'layout hierarchy'),
            (header + begin + record(0x0b) + end, 'layout hierarchy'),
            (header + begin + record(0x09) + end, 'unsupported GDS element'),
            (header + begin + record(0x15) + end, 'unsupported GDS element'),
        ):
            path.write_bytes(data)
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(
                    layout_ports.LayoutPortError, diagnostic):
                layout_ports._check_gds_stream(path)


class PinBindingTests(unittest.TestCase):
    def bind(self, pins):
        inputs = Inputs(ROOT)
        reference = {'circuit': 'SAMPLE', 'expected_nets': [['VSS'], ['LINK']], 'devices': []}
        schematic = layout_ports.Schematic(reference, ('VSS',), 'VSS')
        masks = {layer: layer for layer in layout_ports.METALS}
        for layer in layout_ports.VIAS:
            cut = MagicMock(name=layer)
            cut.__sub__.return_value.is_empty.return_value = True
            masks[layer] = cut
        labels = [('VSS', 'metal2', 10, 15), ('LINK', 'metal1', 30, 35)]
        vss, link = (SimpleNamespace(cluster_id=index) for index in (1, 2))
        probes = {('metal2', (10, 15)): vss, ('metal3', (20, 25)): vss, ('metal1', (30, 35)): link}
        db = Mock()
        db.Point.side_effect = lambda x, y: (x, y)
        graph = db.LayoutToNetlist.return_value
        graph.netlist.return_value.top_circuit.return_value.each_net.return_value = [vss, link]
        graph.probe_net.side_effect = lambda layer, point: probes.get((layer, point))
        with patch.object(layout_ports, '_contains', return_value=True):
            return layout_ports._bind_ports(db, inputs, schematic, masks, labels, pins, {})

    def test_pin_on_label_or_connected_metal_preserves_label_access(self):
        label_only = self.bind([])
        self.assertEqual(label_only.nets['VSS'], layout_ports.Port('VSS', 'metal2', (10, 15, 15, 20)))
        for pin in (('VSS', 'metal2', 10, 15), ('VSS', 'metal3', 20, 25)):
            with self.subTest(pin=pin):
                self.assertEqual(self.bind([pin]), label_only)

    def test_refuses_pin_text_that_cannot_confirm_the_label(self):
        pin = ('VSS', 'metal2', 10, 15)
        for pins, diagnostic in (
            ([('UNKNOWN', 'metal2', 10, 15)], 'pin text UNKNOWN does not name an external'),
            ([('LINK', 'metal1', 30, 35)], 'pin text LINK does not name an external'),
            ([('vss', 'metal2', 10, 15)], 'pin text vss does not name an external'),
            ([('VSS', 'metal1', 10, 15)], 'misplaced pin text VSS on metal1'),
            ([('VSS', 'metal1', 30, 35)], 'pin text VSS on metal1 touches net LINK'),
            ([pin, ('VSS', 'metal3', 20, 25)], 'duplicate pin text VSS'),
        ):
            with self.subTest(pins=pins), self.assertRaisesRegex(layout_ports.LayoutPortError, diagnostic):
                self.bind(pins)


class CheckRowTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.kit = self.folder/'pdk'
        generate.install_layout_ports(self.kit, selected=release.version('1.4'))
        self.db = Mock()
        self.enterContext(patch.dict(sys.modules, klayout=SimpleNamespace(db=self.db)))
        package = import_module('checks.pex.layout_ports')
        self.enterContext(patch.dict(package.__dict__))
        self.fixtures = import_module('checks.pex.layout_ports.fixtures')
        self.enterContext(patch.object(self.fixtures, 'db', self.db))
        for module in (layout_ports, self.fixtures):
            relative = Path(module.__file__).relative_to(ROOT)
            self.enterContext(patch.object(module, '__file__', str(self.kit/relative)))
        self.enterContext(patch.object(check, 'KIT', self.kit))
        inputs = Inputs(ROOT)
        for module in (check, layout_ports, self.fixtures):
            self.enterContext(patch.object(module, 'Inputs', return_value=inputs))
        self.enterContext(patch.object(common, 'BUILD', self.folder/'checks'))

    def run_row(self):
        output = self.folder/'result.json'
        with patch.object(sys, 'argv', ['check', '--out', str(output)]), redirect_stdout(io.StringIO()):
            code = common.main('pex/layout_ports', check.run)
        row = json.loads(output.read_text())
        self.assertNotIn(str(self.folder), row['error'])
        self.assertNotIn(str(ROOT), row['error'])
        return code, row

    def positive_case(self):
        # Structurally complete for the stream pre-check, with an invalid XY payload.
        gds = self.folder/'sample.gds'
        gds.write_bytes(pack('>HBBH', 6, 0, 2, 600) + pack('>HBB', 28, 5, 2) +
                        bytes(24) + pack('>HBBH', 6, 0x10, 3, 0) + pack('>HBB', 4, 4, 0))
        schematic = self.folder/'sample.spice'
        schematic.write_text(SCHEMATIC)
        placements = self.folder/'placement.json'
        placements.write_text(json.dumps(PLACEMENTS))
        case = self.fixtures.Case(gds, schematic, placements, 'SAMPLE', (), {}, {})
        self.enterContext(patch.object(self.fixtures, 'guide', return_value=case))
        self.enterContext(patch.object(self.fixtures, 'two_stage', return_value=case))

    def test_guide_missing_output_refuses_fresh_and_stale_drawings_without_path(self):
        work = common.BUILD/'pex/layout_ports/guide'
        drawing = work/'build/own-layout/inverter.gds'

        def rename_output(*args, cwd):
            (cwd/'build/own-layout/renamed.gds').touch()

        def open_case(gds, *args, **kwargs):
            gds.read_bytes()
            raise AssertionError('accepted a stale guide drawing')

        with patch.object(self.fixtures, 'command', side_effect=rename_output), \
             patch.object(self.fixtures, 'placement', return_value={}), \
             patch.object(self.fixtures, 'two_stage'), \
             patch.object(layout_ports, 'read_layout_ports', side_effect=open_case):
            for stale in (False, True):
                with self.subTest(stale=stale):
                    if stale:
                        drawing.write_bytes(b'stale drawing')
                    code, row = self.run_row()
                    self.assertEqual((code, row['status']), (2, 'could not run'))
                    self.assertIn('guide drawing did not write build/own-layout/inverter.gds', row['error'])
                    self.assertFalse(drawing.exists())

    def test_native_gds_import_error_reports_no_snapshot_path(self):
        self.positive_case()

        def reject_xy(path):
            raise RuntimeError(f'Invalid XY record, in file: {path}')

        self.db.Layout.return_value.read.side_effect = reject_xy
        _, row = self.run_row()
        read = self.db.Layout.return_value.read
        read.assert_called_once()
        self.assertNotIn(read.call_args.args[0], row['error'])
        self.assertEqual(row['error'], 'invalid GDS drawing; see build/checks/pex/layout_ports/error.log')

    def test_os_error_reports_no_input_path(self):
        self.positive_case()
        missing = self.folder/'fixture.gds'
        with patch.object(self.fixtures, 'two_stage', side_effect=FileNotFoundError(2, 'missing', missing)):
            code, row = self.run_row()
        self.assertEqual((code, row['status']), (2, 'could not run'))
        self.assertIn('layout-port check could not access its inputs or outputs', row['error'])

    def test_positive_layout_refusal_fails_the_row(self):
        self.positive_case()
        reason = 'bad landing for Xnf: missing active mask'
        drawings = dict.fromkeys(layout_ports.DRAWING, ())
        with patch.object(layout_ports, '_read_gds', return_value=(drawings, [], [])), \
             patch.object(layout_ports, '_require_lvs'), \
             patch.object(layout_ports, '_region'), \
             patch.object(layout_ports, '_match_placements', side_effect=layout_ports.LayoutPortError(reason)):
            code, row = self.run_row()
        self.assertIn(reason, row['error'])
        self.assertEqual((code, row['status']), (1, 'fail'))

    def test_missing_klayout_application_cannot_run_the_row(self):
        self.positive_case()
        with patch.object(layout_ports, '_read_gds', return_value=({}, [], [])), \
             patch('generators.klayout.manifest.executable', return_value=str(self.folder/'klayout')):
            code, row = self.run_row()
        self.assertEqual((code, row['status']), (2, 'could not run'))
        self.assertIn('KLayout application is missing', row['error'])

    def test_stale_installed_fixtures_cannot_run_the_row(self):
        Path(self.fixtures.__file__).write_text('# old installed copy\n')
        with patch.object(self.fixtures, 'guide') as draw:
            code, row = self.run_row()
        draw.assert_not_called()
        self.assertEqual((code, row['status']), (2, 'could not run'))
        self.assertIn('run make pdk for kit 1.4', row['error'])


class LayoutPortsReleaseTests(unittest.TestCase):
    def test_install_and_downgrade(self):
        source = 'generators/pex/layout_ports.py'
        current = release.version('1.4')
        previous = release.version('1.3')
        owners = release.checkout_ownership()
        paths = {source, 'checks/pex/layout_ports/check.py',
                 'checks/pex/layout_ports/fixtures.py', 'tests/test_layout_ports.py'}
        self.assertEqual(owners.required_installed(current, source=source), paths)
        self.assertFalse(owners.required_installed(previous, source=source))
        kit = Path(self.enterContext(tempfile.TemporaryDirectory()))
        generate.install_layout_ports(kit, selected=previous)
        for name in paths:
            with self.subTest(name=name):
                self.assertEqual(owners.files[name], '1.4')
                self.assertTrue(owners.includes(name, current))
                self.assertFalse(owners.includes(name, previous))
                self.assertTrue(release.later_file(name, release.later_components(previous)))
                self.assertFalse((kit/name).exists())
        generate.install_layout_ports(kit, selected=current)
        for name in paths:
            with self.subTest(name=name):
                self.assertEqual((kit/name).read_bytes(), (ROOT/name).read_bytes())
        generate.install_layout_ports(kit, selected=previous)
        for name in paths:
            with self.subTest(name=name):
                self.assertFalse((kit/name).exists())
