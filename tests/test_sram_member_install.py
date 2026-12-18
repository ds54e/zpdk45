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

from checks.sram.abstract import check as abs_check
from checks.sram.functional.scoreboard import replay_samples
from checks.sram.timing.check import _release_kit, _write_fixtures, _write_synthetic_release
from generators.digital.liberty.record import digest
from generators.klayout.release import kit_version
from generators.pcells.tapvia import Inputs
from generators.sram import install, lef
from generators.sram.contract import _load_contract, resolve_member
from generators.sram.core.layout import OUTLINE_LAYER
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
    return {entry.relative_to(path): entry.read_bytes() if entry.is_file() else None for entry in path.rglob('*')}

def waveform(clock, pin_levels, *, data='0p 0', rise=200, fall=700):
    return dict(period_ps=1000, clock_rise_ps=rise, clock_fall_ps=fall,
                normalized_sources=[f'Vclk clk 0 PWL({clock})', f'Vd0 d0 0 PWL({data})',
                                    'Vcs cs 0 PWL(0p 1)', 'Vwe we 0 PWL(0p 1)',
                                    *(f'V{node} {node} 0 PWL(0p 0)' for node in ('a0', 'a1', 'd1'))],
                sampled_pin_levels=pin_levels)


class SramWaveformReplay(unittest.TestCase):
    def test_period_end_belongs_to_the_next_cycle(self):
        contract = resolve_member(LEGACY)
        clock = '0p 0 190p 0 210p 1 690p 1 710p 0'
        first = [1, 1, 1, 0, 0, 0, 0, None, None, 1, 0]
        second = [1, 1, 1, 0, 0, 0, 1, None, None, 1, 0]
        data = '0p 0 990p 0 1010p 1'
        with self.assertRaisesRegex(ValueError, '^SRAM waveform extends beyond the exported cycles$'):
            list(replay_samples(contract, waveform(clock, [first], data=data)))

        clock += ' 1190p 0 1210p 1 1690p 1 1710p 0'
        samples = list(replay_samples(contract, waveform(clock, [first, second], data=data)))
        self.assertEqual([(sample.cycle, sample.phase, sample.access.data) for sample in samples], [
            (0, 'pin transition', 0), (0, 'sample edge', 0), (0, 'pin transition', 0), (0, 'settled', 0),
            (1, 'pin transition', 1), (1, 'sample edge', 1), (1, 'pin transition', 1), (1, 'settled', 1),
        ])

    def test_falling_edge_requires_clock_to_fall_before_it_rises(self):
        data = json.loads(resolve_member(LEGACY).raw)
        data['sample']['edge'] = 'falling'
        data['timing']['propagation'][0]['type'] = 'falling_edge'
        data['timing']['input_check_types'] = ['setup_falling', 'hold_falling']
        contract = _load_contract(json.dumps(data).encode('ascii'))
        clock = '0p 1 190p 1 210p 0 690p 0 710p 1'
        pins = [0, 1, 1, 0, 0, 0, 0, None, None, 1, 0]
        export = waveform(clock, [pins], rise=700, fall=200)
        samples = list(replay_samples(contract, export))
        self.assertEqual([(sample.phase, sample.clock) for sample in samples],
                         [('pin transition', 1), ('sample edge', 0), ('pin transition', 1), ('settled', 1)])
        self.assertEqual(samples[-1].sampled_access, samples[1].access)

        with self.assertRaisesRegex(ValueError, '^Invalid exported clock timing$'):
            list(replay_samples(contract, export | {'clock_rise_ps': 100}))
        with self.assertRaisesRegex(ValueError, 'waveform differs from exported clock timing'):
            reversed_clock = '0p 0 190p 0 210p 1 690p 1 710p 0'
            list(replay_samples(contract, waveform(reversed_clock, [[1, *pins[1:]]], rise=700, fall=200)))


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
            fixture, source = cls.work / f'{master}-fixture', cls.work / f'{master}-release'
            _write_synthetic_release(source, fixture, _write_fixtures(fixture, contract), contract)
            cls.sources[master] = source
            cls.destinations[master] = install.install_member_views(
                cls.original, master, source, provenance=SYNTHETIC)

    def setUp(self):
        self.scratch = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        self.kit = copytree(self.original, self.scratch / 'relocated kit')
        self.library = self.kit / 'libs.ref' / NARROW.lower()
        self.loader = self.kit / OPENROAD / f'{NARROW.lower()}.tcl'

    def refused(self, reason, call, *args, **options):
        self.assertRaisesRegex(ValueError, reason, lambda: call(*args, **options))

    def narrow_refused(self, reason):
        self.refused(reason, install.verify_member_views, self.kit, NARROW, provenance=SYNTHETIC)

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
                self.refused(master, install.install_member_views, self.kit, master, self.sources[NARROW])
                self.refused(master, install.verify_member_views, self.kit, master)
        before = contents(self.kit)
        self.refused('unexpected SRAM Liberty entry', install.install_member_views, self.kit, WIDE,
                     self.sources[NARROW], provenance=SYNTHETIC)
        self.refused('expected measured', install.install_member_views, self.kit, NARROW, self.sources[NARROW])
        self.refused('expected measured', install.verify_member_views, self.kit, NARROW)
        self.assertEqual(contents(self.kit), before)
        raw = (self.kit / 'libs.ref' / WIDE.lower() / 'macro.json').read_bytes()
        (self.library / 'macro.json').write_bytes(raw)
        self.narrow_refused('macro.json: contract library differs')

    def test_rejects_missing_or_empty_sources_without_changing_the_kit(self):
        missing, empty = self.scratch / 'missing release', self.scratch / 'empty release'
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
        self.narrow_refused('missing SRAM Liberty release and loader')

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
                    self.narrow_refused(re.escape(path.name))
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
                    self.refused(re.escape(path.name), install.install_member_views, self.kit, NARROW,
                                 self.sources[NARROW], provenance=SYNTHETIC)
                    self.narrow_refused(re.escape(path.name))
                    self.assertTrue(path.is_symlink())
                    self.assertEqual(contents(target), before)
                finally:
                    path.unlink()
                    target.rename(path)

    def test_verifies_core_connections_and_array_labels_after_rebinding(self):
        import klayout.db as db
        cdl, gds = self.library / f'cdl/{NARROW}.cdl', self.library / f'gds/{NARROW}.gds'
        record_path = self.library / 'views.json'
        original_record = record_path.read_bytes()
        original_cdl = cdl.read_bytes()
        call = b'Xsample_CS CS CLK CS_Q'
        self.assertIn(call, original_cdl)
        cdl.write_bytes(original_cdl.replace(call, b'Xsample_CS CS CLK WE_Q', 1))
        self.rebind_view(cdl)
        self.narrow_refused('Xsample_CS: connections or parameters differ')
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
        self.narrow_refused(re.escape(name) + r': label on layer .* differs')

    def test_lef_checker_preserves_stepped_metal_runs(self):
        import klayout.db as db

        contract = resolve_member(LEGACY)
        inputs = Inputs(self.kit)
        library = self.kit / LEGACY_LIBRARY
        layout = db.Layout()
        layout.read(str(library / f'gds/{LEGACY}.gds'))
        spec = inputs.layers['metal6']
        metal = layout.top_cell().shapes(layout.layer(spec['gds_layer'], spec['purposes']['drawing']))
        x, y = abs_check.STEPPED_RAIL_ORIGIN
        # Also double the metal1 coupon to exercise the wider metal6 spacing rule.
        wide_y = y + 1000
        for left, bottom, right, top in abs_check.STEPPED_RAIL_PIECES:
            metal.insert(db.Box(x + left, y + bottom, x + right, y + top))
            metal.insert(db.Box(x + 2 * left, wide_y + 2 * bottom, x + 2 * right, wide_y + 2 * top))
        gds = self.scratch / 'stepped.gds'
        layout.write(str(gds))

        cdl = (library / f'cdl/{LEGACY}.cdl').read_text(encoding='ascii')
        selected = kit_version(self.kit / 'tech')
        generated = lef.generate(gds, outline_layer=OUTLINE_LAYER, contract=contract, cdl=cdl, selected=selected)
        physical = lef.read_layout(gds, outline_layer=OUTLINE_LAYER, contract=contract, inputs=inputs)
        areas = lef.pin_antenna_areas(contract, cdl, selected)
        install._check_lef_view(generated.encode('ascii'), physical, contract, inputs, areas)

        with patch.object(lef, '_preserve_runs', side_effect=lambda layer, occupied, exposed, groups, inputs: groups):
            missing_run = lef.generate(gds, outline_layer=OUTLINE_LAYER, contract=contract, cdl=cdl, selected=selected)
        self.refused('LEF metal6', install._check_lef_view,
                     missing_run.encode('ascii'), physical, contract, inputs, areas)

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
            self.assertRaisesRegex(OSError, 'test member loader publication failure', install.install_member_views,
                                   kit, NARROW, self.sources[NARROW], provenance=SYNTHETIC)
        self.assertEqual(contents(kit), before)
        self.assertEqual(list((kit / 'libs.ref').glob('.sram-views-*')), [])
