# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Install both SRAM members with synthetic timing and real KLayout views."""
import json
from pathlib import Path
import re
from shutil import copytree
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.sram.timing.check import _release_kit, _write_fixtures, _write_synthetic_release
from generators.digital.liberty.record import digest
from generators.sram import install
from generators.sram.contract import resolve_member
from generators.sram.liberty_release import SYNTHETIC


ROOT = Path(__file__).resolve().parents[1]
LEGACY = 'ZPDK45_SRAM_4X2'
NARROW = 'ZPDK45_SRAM_8X2'
WIDE = 'ZPDK45_SRAM_8X4'
OPENROAD = Path('libs.tech/openroad')
LEGACY_LIBRARY = Path('libs.ref/zpdk45_sram')
LEGACY_LOADER = OPENROAD / 'zpdk45_sram.tcl'


def contents(path):
    if path.is_file():
        return path.read_bytes()
    return {entry.relative_to(path): entry.read_bytes() if entry.is_file() else None
            for entry in path.rglob('*')}


class SramMemberInstall(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(prefix='sram-member-kit-', dir=build)))
        cls.original = cls.work / 'original kit'
        _release_kit(cls.original)
        install.install_views(cls.original)
        cls.legacy_verified = install.verify_views(cls.original)
        cls.legacy_files = contents(cls.original / LEGACY_LIBRARY)
        cls.legacy_loader = contents(cls.original / LEGACY_LOADER)

        cls.sources, cls.destinations = {}, {}
        for master in (NARROW, WIDE):
            contract = resolve_member(master)
            fixture = cls.work / f'{master}-fixture'
            source = cls.work / f'{master}-release'
            measurements = _write_fixtures(fixture, contract)
            _write_synthetic_release(source, fixture, measurements, contract)
            cls.sources[master] = source
            cls.destinations[master] = install.install_member_views(
                cls.original, master, source, provenance=SYNTHETIC)

    def setUp(self):
        self.scratch = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        self.kit = copytree(self.original, self.scratch / 'relocated kit')
        self.library = self.kit / 'libs.ref' / NARROW.lower()
        self.loader = self.kit / OPENROAD / f'{NARROW.lower()}.tcl'

    def test_install_and_verify_both_members_without_changing_legacy_views(self):
        for master in (NARROW, WIDE):
            with self.subTest(master=master):
                expected_library = Path('libs.ref') / master.lower()
                self.assertEqual(self.destinations[master], self.original / expected_library)
                contract, views = install.verify_member_views(self.kit, master, provenance=SYNTHETIC)
                self.assertEqual(contract, resolve_member(master))
                self.assertEqual(Path(contract.data['library']), expected_library)
                library = self.kit / expected_library
                names = (f'gds/{master}.gds', f'cdl/{master}.cdl', f'lef/{master}.lef',
                         f'verilog/{master}.v', f'verilog/{master}_blackbox.v')
                self.assertEqual(views, tuple(library / name for name in names))
                self.assertEqual((library / 'macro.json').read_bytes(), contract.raw)
                release = self.sources[master]
                self.assertEqual(len(list(release.glob('*.lib'))), 6)
                self.assertEqual(contents(library / 'liberty'), contents(release))
                loader = (self.kit / OPENROAD / f'{master.lower()}.tcl').read_text(encoding='ascii')
                self.assertIn(f'{{{expected_library}/{names[2]}}}', loader)
                for path in release.glob('*.lib'):
                    self.assertIn(f'{{{expected_library}/liberty/{path.name}}}', loader)

        contract, views = install.verify_views(self.kit)
        before_contract, before_views = self.legacy_verified
        self.assertEqual(contract, before_contract)
        self.assertEqual(views, tuple(self.kit / path.relative_to(self.original) for path in before_views))
        self.assertEqual(contents(self.kit / LEGACY_LIBRARY), self.legacy_files)
        self.assertEqual(contents(self.kit / LEGACY_LOADER), self.legacy_loader)

    def test_rejects_unsupported_masters_and_cross_member_releases(self):
        for master in (LEGACY, 'ZPDK45_SRAM_16X4'):
            with self.subTest(master=master):
                with self.assertRaisesRegex(ValueError, master):
                    install.install_member_views(self.kit, master, self.sources[NARROW])
                with self.assertRaisesRegex(ValueError, master):
                    install.verify_member_views(self.kit, master)

        before = contents(self.kit)
        with self.assertRaisesRegex(ValueError, 'unexpected SRAM Liberty entry'):
            install.install_member_views(self.kit, WIDE, self.sources[NARROW], provenance=SYNTHETIC)
        with self.assertRaisesRegex(ValueError, 'expected measured'):
            install.install_member_views(self.kit, NARROW, self.sources[NARROW])
        with self.assertRaisesRegex(ValueError, 'expected measured'):
            install.verify_member_views(self.kit, NARROW)
        self.assertEqual(contents(self.kit), before)

        raw = (self.kit / 'libs.ref' / WIDE.lower() / 'macro.json').read_bytes()
        (self.library / 'macro.json').write_bytes(raw)
        with self.assertRaisesRegex(ValueError, 'macro.json: contract library differs'):
            install.verify_member_views(self.kit, NARROW, provenance=SYNTHETIC)

    def test_rejects_missing_or_empty_sources_without_changing_the_kit(self):
        missing = self.scratch / 'missing release'
        empty = self.scratch / 'empty release'
        empty.mkdir()
        before = contents(self.kit)
        for source in (missing, empty):
            with self.subTest(source=source.name):
                with self.assertRaisesRegex(ValueError, 'missing or empty SRAM Liberty source'):
                    install.install_member_views(self.kit, NARROW, source, provenance=SYNTHETIC)
                self.assertEqual(contents(self.kit), before)

    def test_rejects_installed_member_missing_timing_and_loader(self):
        (self.library / 'liberty').rename(self.scratch / 'removed liberty')
        self.loader.unlink()
        with self.assertRaisesRegex(ValueError, 'missing SRAM Liberty release and loader'):
            install.verify_member_views(self.kit, NARROW, provenance=SYNTHETIC)

    def test_rejects_single_byte_tampering_in_each_view(self):
        liberty = sorted((self.library / 'liberty').glob('*.lib'))[0]
        paths = (self.library / f'lef/{NARROW}.lef', self.library / f'cdl/{NARROW}.cdl',
                 self.library / f'gds/{NARROW}.gds', liberty, self.library / 'macro.json', self.loader)
        for path in paths:
            with self.subTest(view=path.name):
                original = path.read_bytes()
                if path.name == 'macro.json':
                    self.assertTrue(original.endswith(b'\n'))
                    path.write_bytes(original[:-1] + b' ')
                else:
                    path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                try:
                    with self.assertRaisesRegex(ValueError, re.escape(path.name)):
                        install.verify_member_views(self.kit, NARROW, provenance=SYNTHETIC)
                finally:
                    path.write_bytes(original)

    def test_rejects_symlinked_member_paths_before_publication(self):
        for path in (self.library, self.library.parent, self.loader, self.loader.parent):
            with self.subTest(path=path.relative_to(self.kit)):
                target = self.scratch / 'link target'
                path.rename(target)
                path.symlink_to(target, target_is_directory=target.is_dir())
                before = contents(target)
                try:
                    with self.assertRaisesRegex(ValueError, re.escape(path.name)):
                        install.install_member_views(
                            self.kit, NARROW, self.sources[NARROW], provenance=SYNTHETIC)
                    with self.assertRaisesRegex(ValueError, re.escape(path.name)):
                        install.verify_member_views(self.kit, NARROW, provenance=SYNTHETIC)
                    self.assertTrue(path.is_symlink())
                    self.assertEqual(contents(target), before)
                finally:
                    path.unlink()
                    target.rename(path)

    def test_verifies_core_connections_and_array_labels_after_rebinding(self):
        import klayout.db as db

        cdl = self.library / f'cdl/{NARROW}.cdl'
        gds = self.library / f'gds/{NARROW}.gds'
        record_path = self.library / 'views.json'
        original_record = record_path.read_bytes()
        original_cdl = cdl.read_bytes()
        call = b'Xsample_CS CS CLK CS_Q'
        self.assertIn(call, original_cdl)
        cdl.write_bytes(original_cdl.replace(call, b'Xsample_CS CS CLK WE_Q', 1))
        self.rebind_view(cdl)
        with self.assertRaisesRegex(ValueError, 'Xsample_CS: connections or parameters differ'):
            install.verify_member_views(self.kit, NARROW, provenance=SYNTHETIC)
        cdl.write_bytes(original_cdl)
        record_path.write_bytes(original_record)

        layout = db.Layout()
        layout.read(str(gds))
        array = layout.cell('SRAM_ARRAY_8X2')
        label = next(shape for index in layout.layer_indexes() for shape in array.shapes(index).each()
                     if shape.is_text())
        name = label.text.string
        label.delete()
        layout.write(str(gds))
        self.rebind_view(gds)
        with self.assertRaisesRegex(ValueError, re.escape(name) + r': label on layer .* differs'):
            install.verify_member_views(self.kit, NARROW, provenance=SYNTHETIC)

    def rebind_view(self, path):
        record_path = self.library / 'views.json'
        record = json.loads(record_path.read_bytes())
        record['files'][path.relative_to(self.library).as_posix()] = digest(path.read_bytes())
        record_path.write_text(json.dumps(record), encoding='ascii')

    def test_failed_member_loader_swap_restores_the_previous_installation(self):
        self.assert_failed_loader_swap_preserves_kit(self.kit)

    def test_failed_first_member_loader_swap_removes_new_loader_directory(self):
        kit = self.scratch / 'fresh kit'
        _release_kit(kit)
        self.assertFalse((kit / OPENROAD).exists())
        self.assert_failed_loader_swap_preserves_kit(kit)
        self.assertFalse((kit / OPENROAD).exists())

    def assert_failed_loader_swap_preserves_kit(self, kit):
        before = contents(kit)
        rename = Path.rename

        def fail_loader(source, destination):
            if source.name == 'new-loader':
                raise OSError('test member loader publication failure')
            return rename(source, destination)

        with patch.object(Path, 'rename', autospec=True, side_effect=fail_loader):
            with self.assertRaisesRegex(OSError, 'test member loader publication failure'):
                install.install_member_views(kit, NARROW, self.sources[NARROW], provenance=SYNTHETIC)
        self.assertEqual(contents(kit), before)
        self.assertEqual(list((kit / 'libs.ref').glob('.sram-views-*')), [])
