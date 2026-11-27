# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the bundled SRAM views and refuse malformed installations."""
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout.pdk import install_inputs
from generators.sram import install, lef

ROOT = Path(__file__).resolve().parents[1]
LIBRARY = Path('libs.ref/zpdk45_sram')
MASTER = 'ZPDK45_SRAM_4X2'
GDS = f'gds/{MASTER}.gds'
CDL = f'cdl/{MASTER}.cdl'
LEF = f'lef/{MASTER}.lef'
BEHAVIOR = f'verilog/{MASTER}.v'
STUB = f'verilog/{MASTER}_blackbox.v'


class SramInstalledViews(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(prefix='sram-views-', dir=build)))
        cls.source = cls.work / 'original'
        cls.shipped_release = ROOT / 'sram/liberty'
        if cls.shipped_release.is_dir():
            from checks.sram.timing.check import _release_kit

            _release_kit(cls.source)
        else:
            install_inputs(cls.source)
        install.install_views(cls.source)

    def setUp(self):
        self.kit = Path(self.enterContext(TemporaryDirectory(dir=self.work))) / 'relocated kit'
        shutil.copytree(self.source, self.kit)
        self.library = self.kit / LIBRARY
        self.record = self.library / 'views.json'

    def update_hash(self, *names):
        record = json.loads(self.record.read_bytes())
        for name in names:
            record['files'][name] = sha256((self.library / name).read_bytes()).hexdigest()
        self.record.write_text(json.dumps(record), encoding='ascii')

    def assert_refused(self, name, reason, *, geometry=False):
        with (patch('subprocess.Popen', side_effect=AssertionError('external tool started')) as start,
              patch.object(lef, 'read_layout', wraps=lef.read_layout) as read_layout):
            with self.assertRaisesRegex(ValueError, re.escape(name) + '.*' + re.escape(reason)):
                install.verify_views(self.kit)
            start.assert_not_called()
            if not geometry:
                read_layout.assert_not_called()

    def test_verify_relocated_kit(self):
        with patch.object(install, 'load_contract', wraps=install.load_contract) as load:
            contract, paths = install.verify_views(self.kit)
        load.assert_called_once_with(self.library / 'macro.json')
        self.assertEqual(contract.data['master'], MASTER)
        self.assertEqual((contract.data['words'], contract.data['bits_per_word']), (4, 2))
        self.assertEqual(contract.terminals, ('CLK', 'CS', 'WE', 'A[1]', 'A[0]',
                         'DIN[1]', 'DIN[0]', 'DOUT[1]', 'DOUT[0]', 'VDD', 'VSS'))
        self.assertEqual(paths, tuple(self.library / name for name in (GDS, CDL, LEF, BEHAVIOR, STUB)))
        record = json.loads(self.record.read_bytes())
        self.assertEqual(record['contract_sha256'], contract.sha256)
        self.assertEqual(record['files'], {
            path.relative_to(self.library).as_posix(): sha256(path.read_bytes()).hexdigest()
            for path in paths
        })

    def test_installed_timing_matches_shipped_record_and_views(self):
        from generators.sram.liberty_release import read_release_pairs, regenerate_release

        loader = self.kit / 'libs.tech/openroad/zpdk45_sram.tcl'
        release = self.library / 'liberty'
        self.assertTrue(self.shipped_release.is_dir(), 'missing shipped SRAM Liberty release')
        contract, _ = install.verify_views(self.kit)

        pairs = read_release_pairs(release, contract)
        receipt = release / 'record.json'
        rendered = regenerate_release(json.loads(receipt.read_bytes()), contract=contract)
        self.assertEqual(len(pairs), 3)
        self.assertEqual({path.name for path in release.iterdir()}, {'record.json', *rendered})
        self.assertEqual(receipt.read_bytes(), (self.shipped_release / receipt.name).read_bytes())
        for filename, raw in rendered.items():
            self.assertEqual((release / filename).read_bytes(), raw)
            self.assertEqual((self.shipped_release / filename).read_bytes(), raw)
        self.assertTrue(loader.is_file())

    def test_verify_relocated_kit_in_fresh_process_without_source_data(self):
        code = self.kit.parent / 'verifier code'
        # Copy the Python modules only. Their source-tree defaults cannot find
        # any technology, device, macro or other project data here.
        for package in ('generators', 'env'):
            for source in (ROOT / package).rglob('*.py'):
                destination = code / source.relative_to(ROOT)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
        script = '''
import sys
sys.path.insert(0, sys.argv[1])
from generators.sram.install import verify_views
contract, views = verify_views(sys.argv[2])
print(contract.data['master'], len(contract.terminals), len(views))
'''
        result = subprocess.run(
            [sys.executable, '-I', '-B', '-c', script, str(code), str(self.kit)],
            cwd=code, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f'{MASTER} 11 5')

    def test_missing_view(self):
        (self.library / GDS).unlink()
        self.assert_refused(GDS, 'missing SRAM view file')

    def test_extra_view(self):
        name = 'verilog/extra.v'
        (self.library / name).write_bytes((self.library / BEHAVIOR).read_bytes())
        self.assert_refused(name, 'unexpected SRAM view entry')

    def test_swapped_verilog_views_with_refreshed_hashes(self):
        behavior, stub = self.library / BEHAVIOR, self.library / STUB
        source, blackbox = behavior.read_bytes(), stub.read_bytes()
        behavior.write_bytes(blackbox)
        stub.write_bytes(source)
        self.update_hash(BEHAVIOR, STUB)
        self.assert_refused(BEHAVIOR, 'contract-generated behavioral model')

    def test_change_after_hashing(self):
        path = self.library / CDL
        path.write_bytes(path.read_bytes() + b'\n')
        self.assert_refused(CDL, 'SHA-256 differs')

    def test_wrong_size_with_refreshed_hash(self):
        path = self.library / LEF
        source, replaced = re.subn(r'(?m)^  SIZE \S+ BY ', '  SIZE 1 BY ', path.read_text())
        self.assertEqual(replaced, 1)
        path.write_text(source)
        self.update_hash(LEF)
        self.assert_refused(LEF, 'LEF size differs from the GDS outline', geometry=True)

    def test_wrong_cdl_order_with_refreshed_hash(self):
        path = self.library / CDL
        source = path.read_text()
        line = f'.subckt {MASTER} CLK CS WE A[1] A[0]'
        self.assertEqual(source.count(line), 1)
        path.write_text(source.replace(line, line.replace('A[1] A[0]', 'A[0] A[1]')))
        self.update_hash(CDL)
        self.assert_refused(CDL, 'port order at position 4: expected A[1], got A[0]')

    def test_missing_storage_site_with_refreshed_hash(self):
        path = self.library / CDL
        source, replaced = re.subn(r'(?m)^Xsite31 .*\n', '', path.read_text())
        self.assertEqual(replaced, 1)
        path.write_text(source)
        self.update_hash(CDL)
        self.assert_refused(CDL, 'expected a 4 by 2 storage array')

    def test_swapped_cdl_samplers_refused_before_publication(self):
        from generators.sram.core import schematic

        def swapped(path):
            source = schematic.render()
            for bit in range(2):
                line = f'Xsample_D{bit} DIN[{bit}] '
                self.assertEqual(source.count(line), 1)
                source = source.replace(line, f'Xsample_D{bit} DIN[{1 - bit}] ')
            path.write_text(source, encoding='ascii')

        before = (self.library / CDL).read_bytes()
        with (patch.object(schematic, 'write_cdl', side_effect=swapped),
              patch('subprocess.Popen', side_effect=AssertionError('external tool started'))):
            with self.assertRaisesRegex(ValueError, re.escape(CDL) + r'.*/Xsample_D0:.*accepted core'):
                install.install_views(self.kit)
        self.assertEqual((self.library / CDL).read_bytes(), before)
        install.verify_views(self.kit)

    def remove_site_active(self, path, *, keep_gates=False):
        import klayout.db as db
        from generators.pcells.tapvia import Inputs

        layers = Inputs(self.kit).layers
        layout = db.Layout()
        layout.read(str(path))
        site = layout.cell('SITE')

        def shapes_on(name):
            layer = layers[name]
            index = layout.find_layer(layer['gds_layer'], layer['purposes']['drawing'])
            return site.shapes(index)

        shapes = shapes_on('active')
        self.assertGreater(shapes.size(), 0)
        if keep_gates:
            poly = db.Region(shapes_on('poly'))
            shape = next(shape for shape in shapes.each()
                         if (db.Region(shape.box) & poly).is_empty())
            shape.delete()
        else:
            shapes.clear()
        layout.write(str(path))

    def test_missing_site_active_with_refreshed_hash(self):
        self.remove_site_active(self.library / GDS)
        self.update_hash(GDS)
        self.assert_refused(GDS, 'SITE MOS counts differ from CDL')

    def assert_staged_gds_refused(self, change, reason):
        from generators.sram.core.layout import Core

        writer = Core.write_gds

        def write_fault(core, path):
            writer(core, path)
            change(path)

        before = {name: (self.library / name).read_bytes() for name in (GDS, LEF, 'views.json')}
        with (patch.object(Core, 'write_gds', write_fault),
              patch('subprocess.Popen', side_effect=AssertionError('external tool started')) as start):
            with self.assertRaisesRegex(ValueError, re.escape(GDS) + '.*' + reason):
                install.install_views(self.kit)
            start.assert_not_called()
        for name, raw in before.items():
            self.assertEqual((self.library / name).read_bytes(), raw)
        install.verify_views(self.kit)

    def test_changed_site_shape_refused_before_publication(self):
        self.assert_staged_gds_refused(lambda path: self.remove_site_active(path, keep_gates=True),
                                       r'SITE: drawing.*accepted core')

    def test_swapped_output_labels_refused_before_publication(self):
        import klayout.db as db
        from generators.pcells.tapvia import Inputs

        def swap_labels(path):
            layout = db.Layout()
            layout.read(str(path))
            layer = Inputs(self.kit).layers['metal4']
            index = layout.find_layer(layer['gds_layer'], layer['purposes']['label'])
            swapped = {'DOUT[0]': 'DOUT[1]', 'DOUT[1]': 'DOUT[0]'}
            for shape in layout.top_cell().shapes(index).each():
                label = shape.text
                if label.string in swapped:
                    label.string = swapped.pop(label.string)
                    shape.text = label
            self.assertEqual(swapped, {})
            layout.write(str(path))

        self.assert_staged_gds_refused(swap_labels, r'DOUT\[0\]: label.*accepted core')

    def test_changed_pin_marker_refused_before_publication(self):
        import klayout.db as db
        from generators.pcells.tapvia import Inputs

        def shrink_marker(path):
            layout = db.Layout()
            layout.read(str(path))
            inputs = Inputs(self.kit)
            layer = inputs.layers['metal4']
            top = layout.top_cell()
            labels = top.shapes(layout.find_layer(layer['gds_layer'], layer['purposes']['label']))
            label, = [shape.text for shape in labels.each() if shape.text.string == 'DOUT[0]']
            pins = top.shapes(layout.find_layer(layer['gds_layer'], layer['purposes']['pin']))
            marker, = [shape for shape in pins.each() if shape.box.contains(db.Point(label.x, label.y))]
            box = marker.box
            marker.box = db.Box(box.left + int(inputs.grid), box.bottom, box.right, box.top)
            layout.write(str(path))

        self.assert_staged_gds_refused(shrink_marker, r'DOUT\[0\]: pin marker.*accepted core')

    def test_widened_gds_outline_refused_before_publication(self):
        import klayout.db as db
        from generators.sram.core.layout import OUTLINE_LAYER

        def widen_outline(path):
            layout = db.Layout()
            layout.read(str(path))
            outline, = layout.top_cell().shapes(layout.find_layer(*OUTLINE_LAYER)).each()
            box = outline.box
            outline.box = db.Box(box.left, box.bottom, box.right + round(1 / layout.dbu), box.top)
            layout.write(str(path))

        self.assert_staged_gds_refused(widen_outline, r'outline differs from accepted core bounds')

    def test_missing_obstruction_rule_width_with_refreshed_hash(self):
        path = self.library / LEF
        source = path.read_text()
        width = 'LAYER metal1 DESIGNRULEWIDTH 0.14 ;'
        self.assertEqual(source.count(width), 1)
        path.write_text(source.replace(width, 'LAYER metal1 ;'))
        self.update_hash(LEF)
        self.assert_refused(LEF, 'LEF metal1 obstruction: expected DESIGNRULEWIDTH 0.14',
                            geometry=True)

    def test_missing_device_contracts(self):
        (self.kit / 'devices').rename(self.kit.parent / 'unused devices')
        self.assert_refused('devices/nfet_core.json', 'missing installed input')

    def test_missing_parameter_in_installed_device_contract(self):
        name = 'devices/nfet_core.json'
        path = self.kit / name
        device = json.loads(path.read_bytes())
        del device['parameters']['W']
        path.write_text(json.dumps(device), encoding='ascii')
        self.assert_refused(name, 'MOS parameter W is absent from the device contract')

    def test_missing_or_unknown_width_semantics_with_refreshed_hash(self):
        cdl = self.library / CDL
        source = cdl.read_text(encoding='ascii')
        card = next(line for line in source.splitlines() if line.startswith('MN0 '))
        self.assertIn('nfet_core W=200n ', card)
        self.assertIn(' NF=1 ', card)
        changed = card.replace('W=200n', 'W=100n').replace('NF=1', 'NF=2')
        cdl.write_text(source.replace(card, changed, 1), encoding='ascii')
        self.update_hash(CDL)
        self.assert_refused(CDL, 'AND2_X1/MN0: W is outside its range or grid')

        contract = self.kit / 'devices/nfet_core.json'
        device = json.loads(contract.read_bytes())
        del device['width_semantics']
        for fields, diagnostic in (
            ({}, "'width_semantics'"),
            ({'width_semantics': 'total'}, 'Expected core MOS interface for nfet_core'),
        ):
            with self.subTest(fields=fields):
                contract.write_text(json.dumps(device | fields), encoding='ascii')
                self.assert_refused('devices/nfet_core.json', 'invalid installed MOS interface: ' + diagnostic)

    def test_missing_finger_count_from_cdl_and_contract_with_refreshed_hash(self):
        cdl = self.library / CDL
        lines = cdl.read_text(encoding='ascii').splitlines(keepends=True)
        cards = [i for i, line in enumerate(lines)
                 if line.startswith('M') and line.split()[5:6] == ['nfet_core']]
        self.assertTrue(cards)
        for index in cards:
            lines[index], count = re.subn(r' NF=\S+', '', lines[index], flags=re.I)
            self.assertEqual(count, 1, lines[index])
        cdl.write_text(''.join(lines), encoding='ascii')
        self.update_hash(CDL)
        self.assert_refused(CDL, 'missing MOS parameters: NF')

        contract = self.kit / 'devices/nfet_core.json'
        device = json.loads(contract.read_bytes())
        del device['parameters']['NF']
        contract.write_text(json.dumps(device), encoding='ascii')
        self.assert_refused('devices/nfet_core.json', 'Expected core MOS interface for nfet_core')

    def test_invalid_cdl_parameters_with_refreshed_hash(self):
        path = self.library / CDL
        source = path.read_text(encoding='ascii')
        card = next(line for line in source.splitlines() if line.startswith('MN0 '))
        for old, new, reason in (
            ('W=200n', 'W=201n', 'W is outside its range or grid'),
            ('L=50n', 'L=45n', 'L is outside its range or grid'),
            ('NF=1', 'NF=1.5', 'NF must be a positive integer'),
            ('M=1', 'M=101', 'M is outside its range or grid'),
            ('M=1', 'M=1 m=1', 'duplicate MOS parameter M'),
            ('M=1', 'M=1 EXTRA=1', 'MOS parameter EXTRA is absent from the device contract'),
            ('AS=0.0000000000000265', 'AS=-1e-15', 'negative MOS junction parameter AS'),
        ):
            with self.subTest(parameter=new):
                self.assertIn(old, card)
                path.write_text(source.replace(card, card.replace(old, new), 1), encoding='ascii')
                self.update_hash(CDL)
                self.assert_refused(CDL, f'devices/nfet_core.json: AND2_X1/MN0: {reason}')

    def test_technology_directory_leaves_kit(self):
        tech = self.kit / 'tech'
        outside = tech.rename(self.kit.parent / 'external tech')
        tech.symlink_to(outside, target_is_directory=True)
        self.assert_refused('tech/layers.json', 'resolves outside the installed kit')

    def test_device_contract_leaves_kit(self):
        device = self.kit / 'devices/nfet_core.json'
        outside = device.rename(self.kit.parent / device.name)
        device.symlink_to(outside)
        self.assert_refused('devices/nfet_core.json', 'resolves outside the installed kit')

    def test_shared_mos_interface_inputs_stay_in_kit(self):
        for name in ('tech/hvt.json', 'devices/hvt', 'devices/var_nmos.json'):
            with self.subTest(name=name):
                path = self.kit / name
                outside = path.rename(self.kit.parent / path.name)
                path.symlink_to(outside, target_is_directory=outside.is_dir())
                try:
                    self.assert_refused(name, 'resolves outside the installed kit')
                finally:
                    path.unlink()
                    outside.rename(path)

    def test_filename_leaves_library(self):
        record = json.loads(self.record.read_bytes())
        name = f'../{MASTER}.gds'
        record['files'][name] = record['files'].pop(GDS)
        self.record.write_text(json.dumps(record))
        self.assert_refused('views.json', f'unsafe view filename {name!r}')

    def test_symlinked_view_directory(self):
        folder = self.library / 'gds'
        elsewhere = self.kit / 'elsewhere'
        folder.rename(elsewhere)
        folder.symlink_to(elsewhere, target_is_directory=True)
        self.assert_refused('gds', 'unexpected SRAM view entry')

    def test_rejected_stage_keeps_working_set(self):
        before = self.record.read_bytes()
        libraries = set(self.library.parent.iterdir())
        original = lef.generate

        def wrong_size(*args, **kwargs):
            return re.sub(r'(?m)^  SIZE \S+ BY ', '  SIZE 1 BY ', original(*args, **kwargs))

        with patch.object(lef, 'generate', side_effect=wrong_size):
            with self.assertRaisesRegex(ValueError, 'LEF size differs'):
                install.install_views(self.kit)
        self.assertEqual(self.record.read_bytes(), before)
        install.verify_views(self.kit)
        self.assertEqual(set(self.library.parent.iterdir()), libraries)

    def test_failed_publish_restores_working_set(self):
        before = self.record.read_bytes()
        libraries = set(self.library.parent.iterdir())
        rename = Path.rename

        def fail_stage(source, destination):
            if source.name == 'new':
                raise OSError('test publication failure')
            return rename(source, destination)

        with patch.object(Path, 'rename', autospec=True, side_effect=fail_stage):
            with self.assertRaisesRegex(OSError, 'test publication failure'):
                install.install_views(self.kit)
        self.assertEqual(self.record.read_bytes(), before)
        install.verify_views(self.kit)
        self.assertEqual(set(self.library.parent.iterdir()), libraries)
