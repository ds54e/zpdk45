# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""64x32 (256 B) composition: determinism, view parity, banked read/write and controls.
Built once per class: fast mode reuses that tile and stubs ngspice; full mode rebuilds and simulates."""
import ast
from collections import Counter
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.digital.harvest_replay import body_digest
from generators.klayout.netlist_ref import subcircuits
from generators.sram import macro_64x32 as macro
from tools.strict_io import canonical_json

ROOT = Path(__file__).resolve().parents[1]
FAST = os.environ.get('ZPDK45_TEST_MODE') == 'fast'


class SRAM64x32Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(cls.enterClassContext(TemporaryDirectory())).resolve()
        cls.out, cls.tile = cls.work / 'baseline', cls.work / 'tile'
        generate = macro.build_tile

        def keep(work):
            generate(work)
            shutil.copytree(work, cls.tile)
        with patch.object(macro, 'build_tile', keep):
            cls.manifest = macro.build_macro(cls.out)
        cls.views = {kind: (cls.out / name).read_bytes() for kind, name in macro.FILES.items()}

    def replay(self):  # Compose from the baseline tile without running the tile generator again.
        return patch.object(macro, 'build_tile', lambda work: shutil.copytree(self.tile, work, dirs_exist_ok=True))

    def fresh(self):
        return Path(self.enterContext(TemporaryDirectory())).resolve() / 'macro'

    def assert_baseline(self, out):
        for kind, name in macro.FILES.items():
            self.assertEqual((out / name).read_bytes(), self.views[kind], kind)

    def test_capacity_and_imports(self):
        self.assertEqual(macro.WORDS * macro.BITS, macro.TOTAL_BITS)
        self.assertEqual((macro.TOTAL_BITS, macro.CAPACITY_BYTES * 8), (2048, 2048))
        self.assertEqual(macro.TILE_ROWS * macro.TILE_COLS * macro.TILE_WORDS * macro.TILE_BITS, 2048)
        source = Path(macro.__file__).read_text()
        for node in ast.walk(ast.parse(source, feature_version=(3, 9))):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [getattr(node, 'module', None) or '', *(a.name for a in node.names)]
                self.assertFalse([n for n in names if n.split('.')[0] == 'checks'])
        probe = 'import sys, generators.sram.macro_64x32; print([m for m in sys.modules if m.startswith("checks")])'
        run = subprocess.run([sys.executable, '-c', probe], cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual(run.stdout, '[]\n')
        self.assertRaises(ValueError, macro.build_macro, self.fresh(), tile_spec=(16, 8))

    def test_composition_is_deterministic_and_keeps_an_existing_directory(self):
        self.addCleanup(os.umask, os.umask(0o022)), self.addCleanup(os.chdir, os.getcwd())
        (here := self.fresh()).mkdir(mode=0o700)
        os.chdir(here)
        before = here.stat()
        with self.replay():
            macro.build_macro('.')  # The current directory: same inode and mode, views readable from inside.
            macro.build_macro(out := self.fresh())
            self.assertRaises(FileExistsError, macro.build_macro, out)
        self.assertTrue(os.path.samestat(os.stat('.'), here.stat()) and os.path.samestat(before, here.stat()))
        self.assertEqual((here.stat().st_mode & 0o777, set(os.listdir())), (0o700, set(macro.FILES.values())))
        self.assert_baseline(Path('.'))
        self.assert_baseline(out)
        print('\n64x32 (256 B) sha256', json.dumps(self.manifest['sha256']))

    def test_unsafe_outputs_are_refused(self):
        (real := self.fresh()).mkdir()
        (link := real.parent / 'link').symlink_to(real)
        for unsafe in (link, link / 'sub', real / '..' / real.name):
            self.assertRaises(ValueError, macro.build_macro, unsafe)
        with self.replay(), patch.object(Path, 'write_bytes', side_effect=[0, 0, OSError('disk full')] * 2):  # View 3.
            for out in (missing := self.fresh(), real):
                self.assertRaisesRegex(OSError, 'disk full', macro.build_macro, out)
        self.assertEqual([*missing.parent.iterdir(), *real.iterdir()], [])  # Nothing published, no staging left.

        def redirect(work):  # While the tile is generated, a link takes the place of `swapped`.
            shutil.copytree(self.tile, work, dirs_exist_ok=True)
            swapped.exists() and swapped.rename(swapped.parent / 'moved'), swapped.symlink_to(real)
        with patch.object(macro, 'build_tile', redirect):
            self.assertRaises(FileExistsError, macro.build_macro, swapped := self.fresh())  # A new output: refused.
            macro.build_macro((swapped := self.fresh()) / 'views')  # Its parent: the held directory is used.
            self.assert_baseline(swapped.parent / 'moved' / 'views')
            (swapped := self.fresh()).mkdir()
            macro.build_macro(swapped)  # An existing output: the held directory is used.
        self.assert_baseline(swapped.parent / 'moved')
        taken = self.fresh()  # An empty directory made during the build is not replaced.
        occupy = lambda work: shutil.copytree(self.tile, work, dirs_exist_ok=True) and taken.mkdir()
        with patch.object(macro, 'build_tile', occupy):
            self.assertRaises(FileExistsError, macro.build_macro, taken)
        self.assertEqual([*real.iterdir(), *taken.parent.iterdir(), *taken.iterdir()], [taken])

    def test_late_writer_is_never_overwritten(self):
        (out := self.fresh()).mkdir()
        (log := out / 'run.log').write_text('log')  # An unrelated file is allowed and stays.
        gds, lef = out / macro.FILES['gds'], out / macro.FILES['lef']
        replace = lambda path: (path.unlink(missing_ok=True), path.write_text('kept'))
        rewrite = lambda path: path.write_text('kept')  # In place: the inode stays ours.
        occupy = lambda path: (path.unlink(), path.mkdir(), (path / 'keep.txt').write_text('kept'))

        def writer(real, position, trigger, edits):  # A second writer edits views just before `real` uses `trigger`.
            def call(*names, **kwargs):
                for path, edit in edits.items() if names[position] == trigger.name else ():
                    edit(path)
                return real(*names, **kwargs)
            return patch.object(os, real.__name__, call)
        # The LEF clashes. Before that, or when the rollback opens the GDS, another writer changes the GDS.
        for early, late in (({gds: replace}, {}), ({}, {gds: replace}), ({}, {gds: rewrite}), ({}, {}),
                            ({gds: rewrite}, {}), ({gds: occupy}, {}), ({}, {gds: occupy})):
            with self.replay(), writer(os.link, 1, lef, {**early, lef: replace}), writer(os.open, 0, gds, late):
                self.assertRaises(FileExistsError, macro.build_macro, out)
            kept = {lef: 'kept', **dict.fromkeys([*early, *late], 'kept')}
            if occupy in (early.get(gds), late.get(gds)):
                kept.update({gds: True, gds / 'keep.txt': 'kept'})  # True marks a directory.
            found = {p: p.is_dir() or p.read_text() for p in out.rglob('*')}
            self.assertEqual(found, {log: 'log', **kept})  # No staging left.
            for path in sorted(kept, reverse=True):
                path.rmdir() if path.is_dir() else path.unlink()

        def opened(name, *args, **kwargs):  # Part way through the read of the GDS, a new file is renamed onto it.
            view = open(name, *args, **kwargs)
            read = view.read

            def interrupted():
                head = read(1)
                if name == gds.name:
                    (spare := out / 'spare').write_text('new'), spare.replace(gds)
                return head + read()
            view.read = interrupted
            return view
        with self.replay(), writer(os.link, 1, lef, {lef: replace}), patch.object(macro, 'open', opened, create=True):
            self.assertRaises(FileExistsError, macro.build_macro, out)
        self.assertEqual({p: p.read_text() for p in out.iterdir()}, {log: 'log', lef: 'kept', gds: 'new'})

    @unittest.skipIf(FAST, 'runs the tile generator a second time')
    def test_independent_rebuild_is_identical(self):
        script = 'import sys; from generators.sram import macro_64x32 as m; m.build_macro(sys.argv[1])'
        subprocess.run([sys.executable, '-c', script, str(out := self.fresh())], cwd=ROOT, check=True,
                       env={**os.environ, 'PYTHONHASHSEED': '7', 'PYTHONPATH': str(ROOT)})
        self.assert_baseline(out)

    def test_views_and_physical_controls(self):
        manifest = self.manifest
        self.assertEqual((manifest['words'], manifest['bits'], manifest['capacity_bytes']), (64, 32, 256))
        self.assertEqual((manifest['honest_label'], manifest['tile_grid']), ('64x32_256B', [2, 4]))
        self.assertIs(manifest['top_level_routed'], False)
        netlist, lef = self.views['cdl'].decode(), self.views['lef'].decode()
        bounds, tiles, pads = macro.read_gds(self.out / macro.FILES['gds'])
        self.assertEqual(macro.check_placement(tiles), 'PASS')
        w, h = tiles[0][2] - tiles[0][0], tiles[0][3] - tiles[0][1]
        self.assertEqual(bounds, (0, 0, 4*w + 3*macro.HALO, 2*h + macro.HALO))
        _, ports, calls = subcircuits(netlist)[0][macro.NAME.lower()]
        self.assertEqual(list(ports), manifest['ports'])
        self.assertEqual(re.findall(r'^  PIN (\S+)$', lef, re.M), manifest['ports'])
        self.assertEqual(sum(c[-1] == macro.TILE for c in calls), 8)
        uses = Counter(net for call in calls for net in call[1:-1])
        self.assertFalse([p for p in ports if not uses[p]])
        self.assertFalse([net for net, count in uses.items() if count < 2 and net not in ports])
        self.assertEqual(set(pads), set(ports))
        self.assertFalse([v for box in (bounds, *tiles, *pads.values()) for v in box if v % 5])
        self.assertIn(f'SIZE {bounds[2] / 2000:g} BY {bounds[3] / 2000:g} ;', lef)
        self.assertIn('CLASS BLOCK BLACKBOX ;', lef)

        ordered = sorted(tiles, key=lambda b: (b[1], b[0]))
        for broken in ([*ordered[:4], (0, 1000, w, 1000 + h), *ordered[5:]], ordered[:7], []):
            self.assertEqual(macro.check_placement(broken), 'FAIL')
        self.assertEqual(macro.check_netlist(netlist), 'PASS')
        for broken in (re.sub(r'(?m)^Xbank_r1_c2 .*\n', '', netlist),
                       netlist.replace('Xcs_r1 CS A[5]', 'Xcs_r1 CS A5_B'),
                       netlist.replace(f'.subckt {macro.TILE} CLK CS WE', f'.subckt {macro.TILE} CLK WE CS')):
            self.assertNotEqual(broken, netlist)
            self.assertEqual(macro.check_netlist(broken), 'FAIL')
        views = {kind: self.views[kind] for kind in ('gds', 'cdl', 'lef')}
        self.assertEqual(macro.check_manifest(manifest, bounds, views), 'PASS')
        for claim in ({'capacity_bytes': 1024}, {'honest_label': '1 KiB'}, {'label': '1 KiB'}, {'words': 256}):
            self.assertEqual(macro.check_manifest({**manifest, **claim}, bounds, views), 'FAIL', claim)

    def test_receipt_and_controls(self):
        sim = patch.object(macro, 'far_corner', return_value=('PASS', 64, 0))
        with self.replay() if FAST else nullcontext(), sim if FAST else nullcontext():
            receipt = macro.verify_macro(self.out)
        print('\n64x32 receipt', receipt['verdict'], 'simulation stubbed' if FAST else receipt['metrics'])
        print(*[(c['control_id'], c['observed']) for c in receipt['negative_controls']], sep='\n')
        self.assertEqual(set(receipt['checks'].values()), {'PASS'})
        self.assertEqual(receipt['verdict'], 'UNSUPPORTED')  # Placement only: never a physical PASS.
        self.assertIn('Milestone 2', receipt['levers'][0])
        self.assertEqual(receipt['metrics']['waveform_bytes_retained'], 0)
        self.assertNotIn('waveform_bytes_retained', receipt)
        self.assertEqual((receipt['words'], receipt['bits'], receipt['honest_label']), (64, 32, '64x32_256B'))
        self.assertEqual({c['measured'] for c in receipt['control_measurements'].values()}, {True})
        self.assertEqual({c['control_id']: c['observed'] for c in receipt['negative_controls']}, dict.fromkeys(
            ('overlapping_tiles_rejected', 'missing_tile_instance_rejected', 'capacity_mislabel_rejected',
             'tampered_receipt_rejected'), 'FAIL'))
        body = {k: v for k, v in receipt.items() if k != 'sha256'}
        self.assertEqual(receipt['sha256'], body_digest(body))
        netlist, raw = self.views['cdl'], canonical_json(receipt)
        with self.replay():  # The loader makes its own trusted build.
            built = macro.trusted_build()  # It also serves every refusal below.
            self.assertEqual(macro.load_receipt(raw, netlist), receipt)
        for change in ({'verdict': 'PASS'}, {'metrics': {**receipt['metrics'], 'q_samples_wrong': 1}}):
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                macro.load_receipt(canonical_json({**receipt, **change}), netlist)

        def sealed(record):  # Sealed independently, as the harvest replay computes it.
            return canonical_json({**record, 'sha256': body_digest(record)})
        single = dict(body, case_id='single-bank-rc', verdict='PASS', negative_controls=[], checks={}, view_sha256={},
                      metrics={'t_aa_ps': 25, 'waveform_bytes_retained': 0})
        reference = macro.load_receipt(sealed(single))
        self.assertEqual(reference['scope'], 'single_bank_rc_sensitivity_reference')
        overlap, *others = body['negative_controls']
        claims = ({'honest_label': '1 KiB'}, {'words': 256}, {'metrics': {**body['metrics'], 'capacity_bytes': 1024}},
                  {'metrics': {**body['metrics'], 'q_samples': 0}}, {'view_sha256': {'cdl': '0' * 64}},
                  {'capacity_bytes': 1024}, {'summary': '64x32 (1 KiB)'},
                  {'measurement_scope': 'single_bank_rc_sensitivity_reference'},
                  {'metrics': {**body['metrics'], 'banks': 1}}, {'negative_controls': []},
                  {'negative_controls': [{**overlap, 'observed': 'PASS', 'passed': False}, *others]})
        self.assertNotEqual(disabled := netlist.replace(b'Xsample_WE WE CLK', b'Xsample_WE VSS CLK'), netlist)
        resealed = {**body, 'view_sha256': {**body['view_sha256'], 'cdl': sha256(disabled).hexdigest()}}  # WE tied low.
        cases = [(sealed(single), netlist), *((sealed({**body, **claim}), netlist) for claim in claims),
                 (sealed(resealed), disabled), (raw, netlist.replace(b'Xbank_r1_c3 ', b'*bank_r1_c3 '))]
        with patch.object(macro, 'trusted_build', return_value=built):
            for record, edited in cases:
                with self.assertRaisesRegex(ValueError, 'not electrical evidence'):
                    macro.load_receipt(record, edited)

    def test_tampered_views_fail(self):
        shutil.copytree(self.out, out := self.fresh())
        gds, cdl = self.views['gds'], self.views['cdl']
        unrun = {'far_column_read_write'}
        edits = (('lef', self.views['lef'].replace(b'BLOCK BLACKBOX', b'BLOCK'), {'abstract', 'manifest'}, unrun),
                 ('cdl', cdl.replace(b'Xbank_r1_c3 ', b'*bank_r1_c3 '), {'netlist', 'manifest'}, unrun),
                 ('cdl', cdl.replace(b'.subckt SRAM_64X32_256B', b'.subckt OTHER'), {'netlist', 'manifest'}, unrun),
                 ('cdl', b'\xff' + cdl, {'netlist', 'manifest'}, unrun),
                 ('gds', gds[:1] + b'\0' + gds[2:], {'manifest'}, unrun | {'placement', 'abstract'}),
                 ('manifest.json', self.views['manifest.json'].replace(b':256,', b':1024,'), {'manifest'}, set()),
                 ('manifest.json', b'{', {'manifest'}, set()))
        with self.replay(), patch.object(macro, 'far_corner', return_value=('PASS', 64, 0)) as sim:
            for kind, raw, failed, skipped in edits:
                self.assertNotEqual(raw, self.views[kind])
                (out / macro.FILES[kind]).write_bytes(raw)
                sim.reset_mock()
                bad = macro.verify_macro(out)
                self.assertEqual((bad['verdict'], sim.called), ('FAIL', not skipped), kind)
                self.assertEqual({k for k, v in bad['checks'].items() if v == 'FAIL'},
                                 failed | ({'regenerated_views'} if skipped else set()), kind)
                self.assertEqual({k for k, v in bad['checks'].items() if v == 'NOT_RUN'}, skipped, kind)
                (out / macro.FILES[kind]).write_bytes(self.views[kind])
            with patch.object(macro, 'check_placement', return_value='PASS'):  # An accepted control.
                self.assertEqual((bad := macro.verify_macro(out))['verdict'], 'FAIL')
                self.assertRaisesRegex(ValueError, 'not electrical', macro.load_receipt, canonical_json(bad), cdl)
            with patch.object(macro, 'load_receipt', side_effect=ValueError('unrelated')):  # A crash is no rejection.
                bad = macro.verify_macro(out)
            self.assertEqual((bad['verdict'], bad['negative_controls'][-1]['passed']), ('FAIL', False))
            self.assertIs(bad['control_measurements']['tampered_receipt_rejected']['measured'], False)

    def test_missing_or_nonfinite_measurements_fail(self):
        read = {2: 165, 3: 90, 4: 90, 5: 90}  # Cycle: byte expected on Q.
        for high, low, expected in (('1', '0', ('PASS', 64, 0)), ('inf', '-inf', ('FAIL', 64, 64)),
                                    ('nan', 'nan', ('FAIL', 64, 64)), (None, None, ('FAIL', 64, 64))):
            text = '' if high is None else ''.join(f's{k}_{j}_{b} = {high if v >> b & 1 else low}\n'
                                                   for k, v in read.items() for j in (0, 1) for b in range(8))
            run = subprocess.CompletedProcess([], 0, stdout=text, stderr='')
            with patch.object(macro, 'executable'), patch.object(macro.subprocess, 'run', return_value=run):
                self.assertEqual(macro.far_corner(self.views['cdl'].decode()), expected, high)

    @unittest.skipIf(FAST, 'requires pinned ngspice')
    def test_swapped_bank_multiplexer_fails_read(self):
        netlist = self.views['cdl'].decode()
        swapped = re.sub(r'(Q_R0\[\d+\]) (Q_R1\[\d+\]) RSEL', r'\2 \1 RSEL', netlist)
        self.assertNotEqual(swapped, netlist)
        verdict, samples, wrong = macro.far_corner(swapped)
        self.assertEqual((verdict, samples), ('FAIL', 64))
        self.assertGreater(wrong, 0)
