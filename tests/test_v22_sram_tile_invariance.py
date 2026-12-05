# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Frozen rail geometry, SRAM emissions, and receipt refusal modes."""
from contextlib import redirect_stderr
from dataclasses import replace
from functools import lru_cache
from io import StringIO
from pathlib import Path
import os
from shutil import copytree
import stat
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.digital.stdcells import gds, generate as stdcells, rail
from generators.klayout import generate as klayout
from generators.pcells.tapvia import Inputs
from generators.sram.contract import CATALOG_CONTRACT_SHA256, resolve_member
from generators.sram.core import layout
from tools import _receipt_io
from tools import v22_sram_tile_invariance as guard

MASTER = 'ZPDK45_SRAM_4X2'
BASE_COMMIT = '450dff9700adc40b09eb19d5900333be93129e25'
SRAM_VIEWS = {
    'libs.ref/zpdk45_sram/gds/ZPDK45_SRAM_4X2.gds': 'core.gds',
    'libs.ref/zpdk45_sram/cdl/ZPDK45_SRAM_4X2.cdl': 'core.cdl',
    'libs.ref/zpdk45_sram/lef/ZPDK45_SRAM_4X2.lef': 'macro.lef',
}
PERIPHERAL = 'libs.ref/zpdk45_std/gds/INV_X1.gds'
DECK = 'libs.tech/klayout/drc/zpdk45.drc'
# Hash of the default canonical cell/CDL digest map before enabling profiles.
DEFAULT_CELLS_SHA256 = '31131e348f80d25ec254f4e27cef946dce63a7473e8a63c12a7d2fa1b21ef516'


class RailProfiles(unittest.TestCase):
    def test_default_and_mirrored_profiles_for_every_template(self):
        full, half = map(rail.profile_rail_width, rail.RAIL_PROFILES)
        inputs = Inputs()
        self.assertEqual(full, rail.rail_width())
        self.assertEqual((full*inputs.dbu_nm, half*inputs.dbu_nm), (140, 70))
        identities = {}
        for name in (*stdcells.ALL_NAMES, stdcells.SRAM_CLOCK_PROTOTYPE):
            with self.subTest(name=name):
                current = stdcells.build(name)
                explicit = stdcells.build(name, rail_profile=guard.FROZEN_PROFILE)
                self.assertEqual(current.canonical_bytes(), explicit.canonical_bytes())
                mirrored = stdcells.build(name, rail_profile=guard.MIRRORED_PROFILE)
                guard.assert_rails(current, full, inputs)
                guard.assert_rails(mirrored, half, inputs)
                self.assertEqual(current.rectangles[2:], mirrored.rectangles[2:])
                self.assertEqual(current.pins[2:], mirrored.pins[2:])
                self.assertEqual(current.labels[2:], mirrored.labels[2:])
                cdl = stdcells.cdl(current).encode()
                self.assertEqual(cdl, stdcells.cdl(mirrored).encode())
                identities[name] = (guard.digest(current.canonical_bytes()), guard.digest(cdl))
        self.assertEqual(guard.digest(guard.canonical(identities)), DEFAULT_CELLS_SHA256)

    def test_explicit_rail_compatibility_and_profile_refusal(self):
        width = rail.rail_width()
        self.assertEqual(stdcells.build('INV_X1'), stdcells.build('INV_X1', rail=width))
        for value in ('half', 70, True, None, []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                rail.profile_rail_width(value)
            with self.subTest(value=value), self.assertRaises(ValueError):
                stdcells.build('INV_X1', rail_profile=value)
        with self.assertRaises(ValueError):
            stdcells.build('INV_X1', rail=width, rail_profile=guard.MIRRORED_PROFILE)
        with patch.object(rail, 'rail_width', return_value=width + int(Inputs().grid)):
            with self.assertRaisesRegex(ValueError, 'GRID.1'):
                rail.profile_rail_width(guard.MIRRORED_PROFILE)

    def test_sram_build_explicitly_requests_the_frozen_profile(self):
        with guard.clean_standard_cache(), patch.object(layout, 'build', wraps=stdcells.build) as build:
            layout.standard('INV_X1')
            build.assert_called_once_with('INV_X1', rail_profile='full_140nm')

    def test_abut_preserves_the_drawn_profile(self):
        half = rail.profile_rail_width(guard.MIRRORED_PROFILE)
        mirrored = stdcells.build('INV_X1', rail_profile=guard.MIRRORED_PROFILE)
        inputs = Inputs()
        joined = guard.abut_with_profile(mirrored)
        guard.assert_rails(joined, half, inputs)
        self.assertEqual(joined, guard.abut_with_profile(mirrored, rail_profile=guard.MIRRORED_PROFILE))
        with self.assertRaisesRegex(guard.Regression, 'wrong follow-pin rail'):
            guard.assert_rails(stdcells.abut(mirrored), half, inputs)
        full = stdcells.build('INV_X1', rail_profile=guard.FROZEN_PROFILE)
        self.assertEqual(guard.abut_with_profile(full).canonical_bytes(),
                         stdcells.abut(stdcells.build('INV_X1')).canonical_bytes())

    def test_abut_refuses_invalid_mismatched_and_ambiguous_profiles(self):
        full = stdcells.build('INV_X1', rail_profile=guard.FROZEN_PROFILE)
        for profile in (guard.MIRRORED_PROFILE, 'half', 70, True, []):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                guard.abut_with_profile(full, rail_profile=profile)
        mirrored = stdcells.build('INV_X1', rail_profile=guard.MIRRORED_PROFILE)
        for rectangles in ((full.rectangles[0], *mirrored.rectangles[1:]),
                           (*full.rectangles, *mirrored.rectangles[:2])):
            with self.subTest(rails=len(rectangles)), self.assertRaises(ValueError):
                guard.abut_with_profile(replace(mirrored, rectangles=rectangles))

    def test_abut_refuses_mismatched_row_height_with_matching_rail_widths(self):
        inputs = Inputs()
        half = rail.profile_rail_width(guard.MIRRORED_PROFILE)
        mirrored = stdcells.build('INV_X1', rail_profile=guard.MIRRORED_PROFILE)
        extra = 200 // inputs.dbu_nm

        def shift_top(rect):
            return replace(rect, y1=rect.y1+extra, y2=rect.y2+extra)

        taller = replace(mirrored, height=mirrored.height+extra,
                         rectangles=(mirrored.rectangles[0], shift_top(mirrored.rectangles[1]),
                                     *mirrored.rectangles[2:]),
                         pins=(mirrored.pins[0], shift_top(mirrored.pins[1]), *mirrored.pins[2:]))
        guard.assert_rails(taller, half, inputs)
        with self.assertRaisesRegex(ValueError, 'row height'):
            guard.abut_with_profile(taller)

    def test_tap_insertion_depends_on_rule_reach(self):
        inv, nand, tap = (stdcells.build(name, rail_profile=guard.MIRRORED_PROFILE)
                         for name in ('INV_X1', 'NAND2_X1', 'TAPCELL_X1'))
        self.assertEqual(guard.tap_groups((inv, nand), tap, Inputs().rule('PRJ.WELL.TAP.1')), (inv, nand, tap))
        # At a smaller reach, each group needs a tap before starting the next.
        reduced_reach = tap.height + nand.width + tap.width
        cells = (inv, nand, inv, nand, inv, nand)
        row = guard.tap_groups(cells, tap, reduced_reach)
        self.assertEqual(tuple(cell for cell in row if cell != tap), cells)
        self.assertGreater(row.count(tap), 1)


class Receipts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.work = Path(temp.name)
        cls.views = cls.work/'views'
        guard.make_private_directory(cls.views)
        cls.members, _ = guard.build_members(cls.views)
        cls.tech = klayout.load_tech()
        cls.pdk = cls.work/'kit'
        for path, view in SRAM_VIEWS.items():
            target = cls.pdk/path
            target.parent.mkdir(parents=True)
            target.write_bytes((cls.views/MASTER/view).read_bytes())
        inv = cls.pdk/PERIPHERAL
        inv.parent.mkdir(parents=True)
        gds.write_gds(stdcells.build('INV_X1', rail_profile='full_140nm'), inv)
        deck = cls.pdk/DECK
        deck.parent.mkdir(parents=True)
        deck.write_bytes(klayout.render(cls.tech)['drc/zpdk45.drc'].encode())
        cls.installed = {path: guard.digest((cls.pdk/path).read_bytes()) for path in (*SRAM_VIEWS, PERIPHERAL, DECK)}

    def setUp(self):
        self.enterContext(patch.object(guard, 'ROOT', self.work))
        directory = TemporaryDirectory(dir=self.work)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def record(self):
        return dict(schema=guard.SCHEMA, baseline=BASE_COMMIT, rail_profile=guard.FROZEN_PROFILE, members=self.members,
                    pdk=dict(root=self.pdk.relative_to(guard.ROOT).as_posix(), files=self.installed),
                    drc=None, controls=None)

    def publish(self, target, record=None):
        with guard.stage_output(target) as stage:
            copytree(self.views, stage/'members')
            guard.write_receipt(stage, self.record() if record is None else record)

    def verify_status(self, path, *options, allow_partial=True):
        argv = ['verify', '--receipt', str(path), *options]
        if allow_partial:
            argv.append('--allow-partial')
        with redirect_stderr(StringIO()):
            return guard.main(argv)

    def test_frozen_views_and_private_receipt(self):
        self.assertEqual({name: row['contract.sha256'] for name, row in self.members.items()},
                         CATALOG_CONTRACT_SHA256)
        self.root.chmod(0o775)
        target = self.root/'receipt'
        self.publish(target)
        file = target/guard.RECEIPT
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        self.assertEqual(self.verify_status(target), 0)

    def test_selected_deck_binds_the_title_and_refuses_rule_drift(self):
        expected, deck = guard.expected_pdk(self.tech)
        self.assertEqual(expected[guard.DECK], self.installed[DECK])
        different_deck = deck.decode().replace('flat\n', 'flat\n# changed deck\n', 1)
        self.assertNotEqual(different_deck.encode(), deck)
        with patch.object(klayout, 'render', return_value={'drc/zpdk45.drc': different_deck}):
            with self.assertRaisesRegex(ValueError, 'differs from the frozen baseline'):
                guard.expected_pdk(self.tech)

    def test_leak_fails_capture_and_changes_frozen_hashes(self):
        mirrored = lru_cache(None)(lambda name: stdcells.build(name, rail_profile=guard.MIRRORED_PROFILE))
        with patch.object(layout, 'standard', mirrored), guard.clean_standard_cache():
            with self.assertRaisesRegex(guard.Regression, 'wrong follow-pin rail'):
                guard.build_members(self.root)
            core = layout.Core(resolve_member(MASTER))
            target = self.root/'leak.gds'
            self.assertEqual(guard.check_mutation(target, core), 1)

    def test_leak_requires_native_rail_markers_on_every_member(self):
        rules = guard.drc_rules(guard.drc_tech(self.tech))
        markers = {guard.RAIL_PROTRUSION: 2}
        detected = dict(markers=markers, non_density_errors=2, metal1_protrusions=2)
        valid = dict.fromkeys(self.members, detected)
        guard.validate_drc(valid, rules, control=True)
        for master in self.members:
            with self.subTest(master=master):
                clean = dict(markers={}, non_density_errors=0, metal1_protrusions=0)
                with self.assertRaises(guard.Regression):
                    guard.validate_drc({**valid, master: clean}, rules, control=True)
                with self.assertRaises(ValueError):
                    guard.validate_drc({**valid, master: {**clean, 'metal1_protrusions': 2}}, rules, control=True)

    def test_single_grid_coordinate_tamper_changes_both_hashes(self):
        @lru_cache(None)
        def shifted(name):
            cell = stdcells.build(name, rail_profile=guard.FROZEN_PROFILE)
            if name == 'INV_X1':
                first, *rest = cell.rectangles
                return replace(cell, rectangles=(replace(first, y2=first.y2+int(Inputs().grid)), *rest))
            return cell

        with patch.object(layout, 'standard', shifted), guard.clean_standard_cache():
            core = layout.Core(resolve_member(MASTER))
            self.assertEqual(guard.check_mutation(self.root/'shift.gds', core, name='INV_X1'), 1)

    def test_resealed_changed_artifacts_are_regressions(self):
        for field in guard.FROZEN_FIELDS:
            with self.subTest(field=field):
                members = {**self.members, MASTER: {**self.members[MASTER], field: 'a'*64}}
                target = self.root/field
                self.publish(target, {**self.record(), 'members': members})
                self.assertEqual(self.verify_status(target), 1)

    def test_strict_json_and_receipt_permissions(self):
        target = self.root/'receipt'
        self.publish(target)
        file = target/guard.RECEIPT
        original = file.read_bytes()
        for malformed in (b'\xff', b'{"a":1,"a":1}', b'{"a":NaN}', b'{"a":Infinity}', b'{"a":1e999}',
                          original.replace(b'"schema":2', b'"schema":true'),
                          original.replace(b'"schema":2', b'"schema":2.0'), b' '+original):
            with self.subTest(malformed=malformed[:32]):
                file.write_bytes(malformed)
                self.assertEqual(self.verify_status(target), 2)
        file.write_bytes(original)
        file.chmod(0o644)
        self.assertEqual(self.verify_status(target), 2)

    def test_no_clobber_and_symlink_refusal(self):
        target = self.root/'receipt'
        self.publish(target)
        original = (target/guard.RECEIPT).read_bytes()
        with self.assertRaises(FileExistsError):
            self.publish(target, {**self.record(), 'schema': 0})
        self.assertEqual((target/guard.RECEIPT).read_bytes(), original)
        alias = self.root/'alias'
        alias.symlink_to(target, target_is_directory=True)
        for path in (alias, alias/'..'/target.name):
            self.assertEqual(self.verify_status(path), 2)
            with self.assertRaisesRegex(ValueError, 'Symlink'):
                self.publish(path)

    def test_receipt_file_links_fifo_and_replaced_inode_are_refused(self):
        target = self.root/'receipt'
        self.publish(target)
        file = target/guard.RECEIPT
        saved = self.root/'saved'
        file.rename(saved)
        file.symlink_to(saved)
        self.assertEqual(self.verify_status(target), 2)
        file.unlink()
        os.mkfifo(file, 0o600)
        self.assertEqual(self.verify_status(target), 2)
        file.unlink()
        saved.rename(file)
        opened = _receipt_io.open_entry

        def replace_before_open(parent, name, **kwargs):
            if name == guard.RECEIPT:
                file.rename(saved)
                file.write_bytes(saved.read_bytes())
                file.chmod(0o600)
            return opened(parent, name, **kwargs)

        with patch.object(_receipt_io, 'open_entry', replace_before_open):
            self.assertEqual(self.verify_status(target), 2)

    def test_insecure_parents_and_named_acl_are_refused(self):
        target = self.root/'receipt'
        self.root.chmod(0o777)
        with self.assertRaisesRegex(ValueError, 'owner or mode'):
            self.publish(target)
        self.root.chmod(0o775)
        with patch.object(_receipt_io.grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=['another_user'])):
            with self.assertRaisesRegex(ValueError, 'private user group'):
                self.publish(target)
        with patch.object(_receipt_io.grp, 'getgrgid', side_effect=KeyError):
            with self.assertRaisesRegex(ValueError, 'Unresolved'):
                self.publish(target)
        self.root.chmod(0o700)
        for tag in (0x02, 0x08):
            with self.subTest(tag=tag), patch.object(os, 'getxattr', return_value=struct.pack('<IHHI', 2, tag, 2, 1)):
                with self.assertRaisesRegex(ValueError, 'ACL'):
                    self.publish(target)
        self.assertFalse(target.exists())

    def test_getpwall_error_refuses_verification(self):
        target = self.root/'receipt'
        self.publish(target)
        self.root.chmod(0o775)
        stderr = StringIO()
        with patch.object(_receipt_io.pwd, 'getpwall', side_effect=KeyError) as getpwall, redirect_stderr(stderr):
            status = guard.main(['verify', '--receipt', str(target), '--allow-partial'])
        getpwall.assert_called_once_with()
        self.assertEqual(status, 2)
        self.assertIn('Receipt parent group is not a private user group', stderr.getvalue())

    def test_partial_verification_must_be_explicit(self):
        clean = dict(markers={}, non_density_errors=0, metal1_protrusions=0)
        leak = dict(markers={guard.RAIL_PROTRUSION: 1}, non_density_errors=1, metal1_protrusions=1)
        complete = {
            **self.record(),
            'drc': dict.fromkeys((*self.members, guard.COUPON), clean),
            'controls': dict(rail_leak=dict(status=1, drc=dict.fromkeys(self.members, leak)),
                             rail_coordinate=1, invalid_profiles=2, hardening=dict.fromkeys(guard.HARDENING, 2)),
        }
        target = self.root/'complete'
        self.publish(target, complete)
        self.assertEqual(self.verify_status(target, allow_partial=False), 0)
        for field in ('drc', 'controls'):
            with self.subTest(missing=field):
                target = self.root/field
                self.publish(target, {**complete, field: None})
                self.assertEqual(self.verify_status(target, allow_partial=False), 2)
                self.assertEqual(self.verify_status(target), 0)

    def test_invalid_receipt_root_is_refused_even_with_a_pdk_override(self):
        roots = ('../../outside', 'build/../../outside', 'build/../kit', r'build\pdk',
                 'build//pdk', '.', '', '/outside', 'build/\x00pdk', None)
        for index, root in enumerate(roots):
            with self.subTest(root=root):
                record = self.record()
                record['pdk']['root'] = root
                target = self.root/str(index)
                self.publish(target, record)
                self.assertEqual(self.verify_status(target, '--pdk', str(self.pdk)), 2)

    def test_capture_refuses_outside_root_and_backslash_paths(self):
        target = self.root/'receipt'
        backslash = copytree(self.pdk, self.root/r'build\pdk')
        for root, pdk in ((self.root, self.pdk), (self.pdk, self.pdk), (self.root, backslash)):
            with self.subTest(pdk=pdk.name, root=root.name), patch.object(guard, 'ROOT', root):
                with redirect_stderr(StringIO()) as stderr:
                    self.assertEqual(guard.main(['capture', '--out', str(target), '--pdk', str(pdk)]), 2)
                self.assertIn('SRAM invariance refused', stderr.getvalue())
                self.assertFalse(target.exists())
        pdk = copytree(self.pdk, self.root/'kit')
        with patch.object(guard, 'ROOT', self.root):
            self.assertEqual(guard.main(['capture', '--out', str(target), '--pdk', str(pdk)]), 0)
            self.assertEqual(self.verify_status(target, '--pdk', str(self.pdk)), 0)

    def test_capture_publishes_files_and_verify_refuses_each_byte_flip(self):
        pdk = copytree(self.pdk, self.root/'kit')
        target = self.root/'receipt'
        self.assertEqual(guard.main(['capture', '--out', str(target), '--pdk', str(pdk)]), 0)
        receipt = target/guard.RECEIPT
        original_receipt = receipt.read_bytes()
        record = guard.parse_json(original_receipt)
        self.assertEqual(record['pdk'], dict(root=pdk.relative_to(guard.ROOT).as_posix(), files=self.installed))
        self.assertEqual(record['baseline'], BASE_COMMIT)
        self.assertEqual(self.verify_status(target), 0)

        published = target/'members'
        self.assertEqual(stat.S_IMODE(published.stat().st_mode), 0o700)
        for master in self.members:
            self.assertEqual(stat.S_IMODE((published/master).stat().st_mode), 0o700)
            for name in guard.ARTIFACTS:
                path = published/master/name
                with self.subTest(published=path):
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                    original = path.read_bytes()
                    self.assertEqual(original, (self.views/master/name).read_bytes())
                    path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                    self.assertEqual(self.verify_status(target), 2)
                    path.write_bytes(original)
        for relative in (*SRAM_VIEWS, PERIPHERAL, DECK):
            path = pdk/relative
            with self.subTest(installed=relative):
                original = path.read_bytes()
                path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                self.assertEqual(self.verify_status(target), 2)
                self.assertEqual(self.verify_status(target, '--pdk', str(pdk)), 2)
                self.assertEqual(self.verify_status(target, '--pdk', str(self.pdk)), 0)
                path.write_bytes(original)
        self.assertEqual(receipt.read_bytes(), original_receipt)
        self.assertEqual(self.verify_status(target), 0)
