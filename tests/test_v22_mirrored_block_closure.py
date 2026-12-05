# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Geometry, receipt hardening, and live closure for the mirrored block."""
from contextlib import redirect_stderr, redirect_stdout
import grp
from io import StringIO
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.digital.stdcells import gds, generate as stdcells, rail
from generators.klayout import generate as drc_deck, lvs as lvs_deck
from generators.pcells.tapvia import Inputs
from generators.sram import lef
from generators.sram.contract import resolve_member
from generators.sram.core.layout import Core, OUTLINE_LAYER
from generators.sram.core.schematic import render
from tools import v22_mirrored_block_closure as block
from tools import v22_sram_tile_invariance as sram


class Workspace(unittest.TestCase):
    def setUp(self):
        build = block.ROOT/'build'
        build.mkdir(exist_ok=True)
        temporary = TemporaryDirectory(prefix='test-mirrored-block-', dir=build)
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)

    def cli(self, *args):
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            return block.main([str(arg) for arg in args])


class Geometry(Workspace):
    def test_grid_seams_taps_and_routing(self):
        import klayout.db as db

        geometry = block.build_mirrored_block(self.work)
        inputs = Inputs()
        layout = db.Layout()
        layout.read(str(self.work/'block.gds'))
        top = layout.top_cell()
        width, height = geometry['width_dbu'], geometry['row_height_dbu']
        self.assertEqual(top.name, block.BLOCK_NAME)
        self.assertEqual(layout.dbu, 0.0005)
        self.assertEqual(top.bbox(), db.Box(0, 0, width, 4*height))
        self.assertEqual(geometry['orientations'], ['R0', 'MX', 'R0', 'MX'])
        self.assertGreater(width, inputs.rule('PRJ.WELL.TAP.1'))
        self.assertEqual(width % inputs.grid, 0)
        self.assertEqual(geometry['outer_rail_dbu'], 140)
        self.assertEqual(geometry['shared_rail_dbu'], 280)
        regions = block.row_regions(db, top, layout, inputs)
        for seam in range(5):
            y = seam * height
            rail_band = db.Region(db.Box(0, max(0, y-140), width, min(4*height, y+140)))
            self.assertTrue((rail_band - regions['metal1']).is_empty())
            inner = db.Region(db.Box(0, max(0, y-5), width, min(4*height, y+5)))
            self.assertTrue((inner - regions['nwell' if seam % 2 else 'pwell']).is_empty())
            self.assertTrue((inner & regions['pwell' if seam % 2 else 'nwell']).is_empty())
        self.assertEqual(regions['via1'].count(), 19)
        self.assertEqual(geometry['signal_vias'], 14)
        for name, region in regions.items():
            for polygon in region.each():
                with self.subTest(layer=name):
                    self.assertTrue(all(point.x % inputs.grid == point.y % inputs.grid == 0
                                        for point in polygon.each_point_hull()))
        for taps, spans, bounds in zip(geometry['tap_origins_dbu'], geometry['tap_spans_dbu'],
                                       geometry['active_bounds_dbu'], strict=True):
            self.assertEqual(len(taps), 2)
            self.assertEqual(len(spans), len(taps)+1)
            self.assertGreater(bounds[2]-bounds[0], inputs.rule('PRJ.WELL.TAP.1'))
            self.assertLess(taps[0], bounds[0])
            self.assertLess(bounds[2], taps[-1])

        cdl = (self.work/'block.cdl').read_bytes()
        self.assertEqual(block.erc_result(cdl, geometry['transistors']),
                         {'status': 0, 'violations': 0, 'devices_checked': 46, 'nets_checked': 31})

    def test_tap_insertion_responds_to_the_rule(self):
        inputs = Inputs()
        names = {'TAPCELL_X1', 'FILL_X4', 'FILL_X2', 'FILL_X1'}
        names.update(name for row in block.DESIGN for name, _ in row)
        cells = {name: stdcells.build(name, rail_profile=block.PROFILE) for name in sorted(names)}
        reach = int(inputs.rule('PRJ.WELL.TAP.1'))
        original, _ = block.place_rows(cells, reach)
        tighter, _ = block.place_rows(cells, reach * 3 // 4)
        for before, after in zip(original, tighter, strict=True):
            prev_tap = next(p.x for p in before if p.master == 'TAPCELL_X1')
            new_tap = next(p.x for p in after if p.master == 'TAPCELL_X1')
            self.assertLess(new_tap, prev_tap)

    def test_tap_precheck_accounts_for_both_perimeter_remainders(self):
        self.assertEqual(block.tap_spans([5, 105], 200, 10, 10, 100), [5, 45, 85])
        for taps, width in (([90, 150], 200), ([5, 105], 205)):
            with self.subTest(taps=taps, width=width), self.assertRaises(block.Regression):
                block.tap_spans(taps, width, 10, 10, 100)


class Receipt(Workspace):
    views = {'block.cdl': b'CDL\n', 'block.gds': b'GDS'}

    def setUp(self):
        super().setUp()
        self.out = self.work/'receipt'
        self.record = dict(schema=block.SCHEMA, baseline=block.BASE_COMMIT, rail_profile=block.PROFILE,
                           artifacts=block.artifact_hashes(self.views), kit={}, geometry={'transistors': 44},
                           drc=None, lvs=None, controls=None, erc={}, invariance={})
        self.receipt = self.out/sram.RECEIPT
        with sram.stage_output(self.out) as stage:
            for name, raw in self.views.items():
                sram.write_private_file(stage/name, raw)
            sram.write_private_file(stage/sram.RECEIPT, block.receipt_raw(self.record))

    def test_partial_is_explicit_and_integer_types_are_strict(self):
        self.assertEqual(block.read_publication(self.out, allow_partial=True), (self.record, self.views))
        self.assertEqual(self.cli('verify', '--dir', self.out), 2)
        for token in (b'NaN', b'Infinity', b'-Infinity', b'1e999', b'true', b'44.0', b'44,"transistors":44'):
            with self.subTest(token=token):
                self.receipt.write_bytes(block.receipt_raw(self.record).replace(b':44}', b':' + token + b'}'))
                self.assertEqual(self.cli('verify', '--dir', self.out, '--allow-partial'), 2)

    def test_existing_output_is_private_and_never_clobbered(self):
        original = self.receipt.read_bytes()
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)
        for name in (*block.VIEWS, sram.RECEIPT):
            self.assertEqual(stat.S_IMODE((self.out/name).stat().st_mode), 0o600)
        self.assertEqual(self.cli('capture', '--out', self.out), 2)
        self.assertEqual(self.receipt.read_bytes(), original)

    def test_refuses_linked_files_and_parents(self):
        raw = self.views['block.gds']
        gds_path = self.out/'block.gds'
        gds_path.rename(self.work/'target')
        gds_path.symlink_to(self.work/'target')
        self.assertEqual(self.cli('verify', '--dir', self.out, '--allow-partial'), 2)
        gds_path.unlink()
        os.link(self.work/'target', gds_path)
        self.assertEqual(self.cli('verify', '--dir', self.out, '--allow-partial'), 2)
        gds_path.unlink()
        sram.write_private_file(gds_path, raw)
        alias = self.work/'alias'
        alias.symlink_to(self.out, target_is_directory=True)
        self.assertEqual(self.cli('verify', '--dir', alias/'..'/self.out.name, '--allow-partial'), 2)
        self.work.chmod(0o777)
        self.assertEqual(self.cli('verify', '--dir', self.out, '--allow-partial'), 2)
        self.assertEqual(self.cli('capture', '--out', self.work/'declined'), 2)

    def test_tampered_view_or_receipt_is_a_regression(self):
        path = self.out/'block.cdl'
        path.write_bytes(b'changed\n')
        self.assertEqual(self.cli('verify', '--dir', self.out, '--allow-partial'), 1)
        path.write_bytes(self.views['block.cdl'])
        self.receipt.write_bytes(block.receipt_raw(self.record).replace(b':44}', b':45}'))
        self.assertEqual(self.cli('verify', '--dir', self.out, '--allow-partial'), 1)

    def test_capture_controls_accept_private_parent_with_shared_primary_group(self):
        def capture_evidence(work_fd, _pdk, *, run_drc, run_lvs, run_controls):
            self.assertFalse(run_drc or run_lvs)
            self.assertTrue(run_controls)
            self.assertEqual(stat.S_IMODE(os.fstat(work_fd).st_mode), 0o700)
            probes = block.hardening_probes(work_fd, self.record)
            return {**self.record, 'controls': {'hardening_probes': probes}}, self.views

        with (patch.object(grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=['member_one', 'member_two'])),
              patch.object(block, 'build_record', side_effect=capture_evidence)):
            out = self.work/'shared-group'
            self.assertEqual(self.cli('capture', '--out', out, '--run-controls'), 0)
            record, _ = block.read_publication(out, allow_partial=True)
            probes = record['controls']['hardening_probes']
            self.assertEqual(probes['shared_group'], 2)
            self.assertEqual(probes['upg_0775_umask_0002'], 0)

    def test_capture_and_verify_scratch_survive_ancestor_replacement(self):
        for action in ('capture', 'verify'):
            with self.subTest(action=action):
                ancestor = self.work/action
                parent = ancestor/'parent'
                parent.mkdir(parents=True, mode=0o700)
                out = parent/'receipt'
                moved = ancestor.with_suffix('.moved')
                if action == 'verify':
                    with sram.stage_output(out) as stage:
                        for item in self.out.iterdir():
                            sram.write_private_file(stage/item.name, item.read_bytes())

                def build(work_fd, _pdk, **_options):
                    work = block.descriptor_path(work_fd)
                    relative = work.resolve().relative_to(ancestor)
                    ancestor.rename(moved)
                    substitute = ancestor/relative
                    substitute.mkdir(parents=True)
                    # Exercise scratch I/O from a child process as the native tools do.
                    subprocess.run(
                        [os.sys.executable, '-B', '-c', 'import sys; open(sys.argv[1], "wb").write(b"pinned")',
                         str(work/'input')], check=True,
                    )
                    self.assertEqual((moved/relative/'input').read_bytes(), b'pinned')
                    self.assertFalse((substitute/'input').exists())
                    return self.record, self.views

                args = ('--out', out) if action == 'capture' else ('--dir', out, '--allow-partial')
                with patch.object(block, 'build_record', side_effect=build):
                    self.assertEqual(self.cli(action, *args), 2)
                self.assertFalse(out.exists())
                self.assertEqual((moved/'parent'/'receipt').exists(), action == 'verify')


class LiveClosure(Workspace):
    def install_fixture(self):
        pdk = self.work/'kit'
        master = 'ZPDK45_SRAM_4X2'
        contract = resolve_member(master)
        core = Core(contract)
        core_gds = self.work/'core.gds'
        core.write_gds(core_gds)
        views = dict(gds=core_gds.read_bytes(), cdl=render(contract).encode(),
                     lef=lef.generate(core_gds, outline_layer=OUTLINE_LAYER, contract=contract).encode())
        for suffix, raw in views.items():
            target = pdk/f'libs.ref/zpdk45_sram/{suffix}/{master}.{suffix}'
            target.parent.mkdir(parents=True)
            target.write_bytes(raw)
        inv = pdk/'libs.ref/zpdk45_std/gds/INV_X1.gds'
        inv.parent.mkdir(parents=True)
        gds.write_gds(stdcells.build('INV_X1'), inv)
        drc_deck.generate(pdk)
        lvs_deck.generate(pdk)
        tech = pdk/'libs.tech/lef/zpdk45.tech.lef'
        tech.parent.mkdir(parents=True)
        tech.write_text(block.techlef(block.ROOT/'tech'), encoding='utf-8')
        return pdk

    def test_full_capture_under_two_hash_seeds_and_live_verify(self):
        pdk = self.install_fixture()
        first, second = (self.work/f'capture-{seed}' for seed in (1, 42))
        for seed, out in ((1, first), (42, second)):
            process = subprocess.run(
                [str(block.executable('python')), '-B', str(Path(block.__file__)), 'capture', '--out', str(out),
                 '--pdk', str(pdk), '--run-drc', '--run-lvs', '--run-controls'],
                env={**os.environ, 'PYTHONHASHSEED': str(seed), 'RUBYOPT': '-rzpdk45_missing',
                     'QT_QPA_PLATFORM': 'zpdk45_missing', 'OMP_THREAD_LIMIT': '7'},
                capture_output=True, text=True, timeout=300, check=False,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        for name in (*block.VIEWS, sram.RECEIPT):
            self.assertEqual((first/name).read_bytes(), (second/name).read_bytes(), name)
        record = block.verify(first, pdk)
        self.assertEqual(record['drc']['non_density_errors'], 0)
        self.assertGreater(record['drc']['density_warnings'], 0)
        self.assertEqual(record['lvs']['status'], 0)
        self.assertIn('LVS: match', record['lvs']['message'])
        self.assertEqual(record['lvs']['extracted_mos'], record['lvs']['reference_mos'])
        self.assertEqual(record['lvs']['rail_short'], 0)
        self.assertEqual(record['erc']['violations'], 0)
        self.assertEqual(set(record['controls']), set(block.CONTROLS))
        self.assertTrue(all(record['controls'][name]['status'] == 1 for name in block.CONTROLS[:4]))
        self.assertIn('Wrong well polarity', record['controls'][block.UNFLIPPED]['seam_error'])
        for removed, missing in block.TAP_REMOVALS.items():
            with self.subTest(removed=removed):
                evidence = record['controls'][block.UNTAPPED][removed]
                self.assertEqual(evidence['status'], 1)
                count = evidence['markers']['PRJ.WELL.TAP.1']
                self.assertGreater(count, 0)
                self.assertEqual(evidence['non_density_errors'], count)
                regions = evidence['uncovered_active']
                self.assertEqual([region['row'] for region in regions], list(range(4)))
                self.assertEqual(sum(region['markers'] for region in regions), count)
                midpoint = record['geometry']['width_dbu']//2
                for region, taps, remaining in zip(regions, record['geometry']['tap_origins_dbu'],
                                                   evidence['remaining_tap_origins_dbu'], strict=True):
                    self.assertGreater(region['markers'], 0)
                    self.assertEqual(remaining, [taps[-1] if missing == 0 else taps[0]])
                    x1, _, x2, _ = region['bounds_dbu']
                    if missing == 0:
                        self.assertLess(x2, midpoint)
                    else:
                        self.assertGreater(x1, midpoint)
        self.assertEqual(record['controls'][block.OPEN]['signal_vias'], 13)
        self.assertIn('Discontinuous rail', record['controls'][block.GAP]['seam_error'])
        hardening = record['controls']['hardening_probes']
        self.assertEqual(hardening['upg_0775_umask_0002'], 0)
        self.assertEqual(set(hardening.values()), {0, 2})
        invariance = record['invariance']
        self.assertEqual(invariance['baseline'], invariance['migrated'])
        self.assertEqual(invariance['default_cells_sha256'], block.DEFAULT_CELLS)
        self.assertEqual(invariance['patched_default_cells_sha256'], block.DEFAULT_CELLS)
        self.assertEqual(rail.DEFAULT_RAIL_PROFILE, 'full_140nm')
        sram.validate_members(invariance['baseline'])

        # The receipt binds native inputs even when the block has not changed.
        script = pdk/block.LVS_SCRIPT
        script.write_bytes(script.read_bytes() + b'\n')
        self.assertEqual(self.cli('verify', '--dir', second, '--pdk', pdk), 2)
