# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""5D gm/Id tables, OTA sizing against ngspice replay and the standalone replay bundle."""
from hashlib import sha256
import errno, io, json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

import numpy as np

from examples.analog.bundle_sizing import replay
from generators.analog import sizing
from generators.klayout import release
from models.fit import gm_id_lut as lut
from models.fit.holdout_vault import canonical_json, parse_json
from models.fit.v40_pipeline import FAMILIES, Card

ROOT = Path(__file__).resolve().parents[1]
BUNDLE, GRID_FILE = ROOT / 'examples/analog/bundle_sizing', ROOT / 'models/fit/gmid5d_grid.json'
SMALL = ([1e-6, 5e-6, 2e-5], [2e-7, 3e-7], [round(.025 * i, 3) for i in range(41)], [0, .1, .2, .3, .4, .5, .6, .8, 1])
BODY = [-.3, -.2, -.1, 0]  # SMALL is a subset of the canonical core grid that holds the operating points.
SPEC = dict(vdd=1.0, vicm=.7, cload_f=1e-12, gain_db_min=34, gbw_hz_min=5e7, pm_deg_min=60, headroom_v_min=.02)
LIMITS = parse_json((BUNDLE / 'capabilities.json').read_bytes())['limits']

THICK = dict(vth0=-.4, k1=.5, k2=0, u0=.03, u0_long=.04, toxe=3e-9, vsat=8e4)


class Checks(unittest.TestCase):
    def synthetic(self, family='nfet_core', corner='tt', widths=(1e-6, 2e-5), lengths=(2e-7, 3e-7), id_w=2.4, old=0):
        """A smooth table from the real generator with a formula for ngspice; old: 0 where Id = 0, as before."""
        def formula(evaluator, card, points, **options):
            w, vgs, vds = (np.array([getattr(point, name) for point in points]) for name in ('w', 'vgs', 'vds'))
            gm = (drain := id_w * w * (vds > 0)) * (40 - 35 * vgs)
            return dict(id=drain, gm=gm, gds=gm / 40, vdsat=.05 + 0 * w, vth=.35 + 0 * w, cgg_terminal=1e-9 * w)
        real = lut._quantities
        zeros = lambda *args: {k: np.nan_to_num(v) if k in ('gm_gds', 'ft') else v for k, v in real(*args).items()}
        with mock.patch.object(lut, 'measure_points', formula), mock.patch.object(
                lut, '_quantities', zeros if old else real):
            lut.generate_lut(path := self.work / f'{family}.{corner}.npz', lut.SealedCard(family, corner=corner),
                             widths, lengths, np.linspace(0, 1, 21), np.linspace(0, 1, 11), vbs=(-.2, 0))
        return lut.Table(path)

    def refused(self, result, limit_id):
        self.assertEqual((result['status'], result['limit_id']), ('UNSUPPORTED', limit_id), result)
        self.assertEqual(result['limit'], LIMITS[limit_id]); self.assertNotIn('value', result)

    def size(self, corner='tt', tables=None, **e): return sizing.size_ota5t(SPEC | e, tables or self.tables, corner)

    def other_library(self):  # Not the library the tables were made with.
        (other := self.work / 'other.lib').write_bytes(lut.LIBRARY.read_bytes() + b'* changed\n')
        return other


class ToolFree(Checks):
    """No simulator, so the fast plan runs these."""
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tables = {family: self.synthetic(family) for family in ('nfet_core', 'pfet_core')}

    def test_queries_interpolate_or_refuse(self):
        table, point, on = self.tables['nfet_core'], (1e-6, 2e-7, .5, .5), (1e-6, 2e-7, .6, .5)
        node = {'status': 'OK', 'value': float(table.arrays['gm_id'][0, 0, 10, 5, 1])}
        self.assertEqual(table.query('gm_id', *point, 0), node)
        self.assertEqual(table.query('id_w', 1e-6, 2e-7, .5125, .5)['status'], 'OK')
        self.assertRaises(ValueError, table.query, 'gain', *point)
        hvt = self.synthetic('nfet_hvt'); self.assertEqual(hvt.query('gm_id', *on)['status'], 'OK')
        for limit, source, quantity, at in (
            ('ANA-FLICKER-NOISE', table, 'flicker_noise', point), ('ANA-NOISE-NOT-TABULATED', table, 'noise', point),
                *(('ANA-LUT-BOUNDS', table, 'gm_id', at) for at in (
                    (5e-7, 2e-7, .5, .5), (1e-6, 2.5e-7, .5, .5), (1e-6, 2e-7, 1.05, .5), (*point, -.35),
                    (*point, float('nan')))),
                ('ANA-UNDEFINED-ZERO-ID', table, 'gm_id', (1e-6, 2e-7, .5, 0)), ('ANA-HVT-FT', hvt, 'ft', on),
                ('ANA-HVT-NOISE', hvt, 'flicker_noise', on), ('ANA-BIAS-DOMAIN', hvt, 'gm_id', (1e-6, 2e-7, 1.05, .5)),
                ('ANA-HVT-PVT', self.synthetic('nfet_hvt', 'ss'), 'gm_id', on),
                ('ANA-THKOX-PVT', self.synthetic('pfet_thkox', 'ff'), 'gm_id', (1e-6, 1.8e-7, .9, .9)),
                ('ANA-BIAS-DOMAIN', self.synthetic('nfet_thkox'), 'gm_id', (1e-6, 1.8e-7, 1.8, .9, -.4))):
            with self.subTest(limit=limit, at=at): self.refused(source.query(quantity, *at), limit)
        old = self.synthetic(old=True)
        with np.load(self.work / 'nfet_core.tt.npz') as data: arrays = dict(data)
        self.assertEqual(arrays['ft'][0, 0, 10, 0, 1], 0)
        for name, vds in ((name, vds) for name in ('gm_gds', 'ft') for vds in (0, .05)):  # the node, then its cell
            self.refused(old.query(name, 1e-6, 2e-7, .5, vds), 'ANA-UNDEFINED-ZERO-ID')
        self.assertEqual(old.query('ft', 1e-6, 2e-7, .5, .1)['status'], 'OK')
        arrays['gm_id'] *= 1.01; np.savez(self.work / 'tampered.npz', **arrays)
        self.assertRaisesRegex(ValueError, 'digests', lut.Table, self.work / 'tampered.npz')
        for changes in (dict(vbs=[0, .1]), dict(batch_mode='sweep')):
            self.assertRaises(ValueError, lut.generate_lut, self.work / 'x.npz', lut.SealedCard('nfet_core'),
                              [1e-6], [1.8e-7], [.9], [.9], **changes)
        self.assertRaises(ValueError, lut.SealedCard, 'nfet_core', corner='xx')

    def test_sizing_queries_the_5nm_width_it_returns(self):
        narrow = self.synthetic('pfet_core', widths=(4.196e-6, 4.197e-6), id_w=4.7828)  # No 5 nm multiple lies inside.
        self.refused(self.size(tables={**self.tables, 'pfet_core': narrow}), 'ANA-LUT-BOUNDS')
        wide = self.synthetic('pfet_core', widths=(4.1e-6, 4.3e-6))
        found = sizing._solve(wide, 2e-7, 1e-5, 12, lambda v: (v, 0.), (.2, 1))['w']
        self.assertTrue(4.1e-6 <= found <= 4.3e-6 and abs(found / 5e-9 - round(found / 5e-9)) < 1e-6, found)

    def test_sizing_refusals_and_validation(self):
        for limit, changes in (
                ('ANA-FLICKER-NOISE', dict(flicker_noise_max=1e-9)), ('ANA-THKOX-SIZING', dict(nfet='nfet_thkox')),
                ('ANA-NOISE-NOT-TABULATED', dict(input_noise_max=1e-9)), ('ANA-LUT-BOUNDS', dict(vdd=1.2)),
                *(('ANA-HVT-FT', {key: f'{key[0]}fet_hvt', 'ft_hz_min': 1e9}) for key in ('nfet', 'pfet')),
                ('ANA-HVT-NOISE', dict(nfet='nfet_hvt', flicker_noise_max=1)),
                *(('ANA-HVT-NOISE', {'pfet': 'pfet_hvt', key: 1}) for key in ('flicker_noise_max', 'input_noise_max')),
                ('ANA-HVT-PVT', dict(corner='ss', pfet='pfet_hvt')), ('ANA-HVT-PVT', dict(pfet='pfet_hvt', vdd=1.05))):
            with self.subTest(changes=changes): self.refused(self.size(**changes), limit)
        for family, length in (('nfet_core', 3e-7), ('pfet_core', 5e-8)):  # No tail, then no load length.
            short = self.synthetic(family, lengths=(length,))
            self.refused(self.size(tables={**self.tables, family: short}), 'ANA-LUT-BOUNDS')
        bad = (dict(power_max=1), dict(vdd=float('nan')), dict(cload_f=0), dict(nfet='pfet_core'), dict(corner='ss'))
        for changes in bad: self.assertRaises(ValueError, self.size, **changes)
        self.assertRaisesRegex(ValueError, 'differ', sizing.size_ota5t, SPEC, self.tables, library=self.other_library())

    def test_inclusion_refuses_a_card_the_table_was_not_made_from(self):
        core, thick = self.tables['nfet_core'], self.synthetic('pfet_thkox')
        other = self.other_library()
        for table, card in ((core, lut.SealedCard('nfet_core', corner='ff')), (core, lut.SealedCard('pfet_core')),
                            (core, lut.SealedCard('nfet_core', other)), (thick, Card('pfet_thkox', THICK))):
            with self.subTest(card=card):
                self.assertRaisesRegex(ValueError, 'not the one', lut.verify_inclusion, table, card, samples=4)

    def staged_cli(self):
        """The CLI with a prepopulated pair; the generator and the held-out run are replaced, staging and publishing are real."""
        (out := self.work / 'out').mkdir(); table, receipt = out / 'table.npz', out / 'table.npz.inclusion.json'
        (out / 'card.json').write_text('{"family":"nfet_core"}')
        (out / 'grid.json').write_bytes(canonical_json(dict(W=[1e-6], L=[2e-7], Vgs=[.5], Vds=[.5])))
        argv = ['gm_id_lut', str(out / 'card.json'), str(out / 'grid.json'), str(table), '--verify-inclusion']
        def run(*fsyncs, inclusion=True):
            for path in (table, receipt): path.is_symlink() or path.write_bytes(b'verified earlier')
            made = lambda path, *args, **kwargs: lut.atomic_write_file(path, b'new table') or {'sha256': '0'}
            with (mock.patch.object(lut, 'generate_lut', made), mock.patch.object(lut, 'Table'), mock.patch.object(
                    lut, 'verify_inclusion', return_value={}), mock.patch.object(sys, 'argv', argv[:4 + inclusion]), mock.patch(
                    'os.fsync', side_effect=fsyncs), mock.patch.object(sys, 'stderr', io.StringIO()) as error):
                try: lut.main()
                except SystemExit as stop: return stop.code, error.getvalue()
            return 0, ''
        return out, table, receipt, run

    def test_a_full_disk_while_staging_the_receipt_keeps_the_published_pair(self):
        out, table, receipt, run = self.staged_cli()
        read = lambda: [path.read_bytes() for path in (table, receipt)]
        self.assertEqual(run(None, None, None), (0, '')); self.assertEqual(read(), [b'new table', b'{}\n'])
        code, message = run(None, OSError(errno.ENOSPC, 'No space left'))  # The table synced, the receipt did not.
        self.assertEqual((code, 'No space' in message, read()), (1, True, [b'verified earlier'] * 2))
        self.assertEqual(len(list(out.iterdir())), 4)

    def test_table_only_generation_ignores_an_unused_dangling_receipt_name(self):
        out, table, receipt, run = self.staged_cli()
        receipt.symlink_to('gone')
        self.assertEqual(run(None, None, inclusion=False), (0, '')); self.assertEqual(table.read_bytes(), b'new table')
        self.assertEqual((receipt.is_symlink(), receipt.exists()), (True, False))
        code, message = run(None, None, None)  # With the receipt requested the same entry is refused, nothing replaced.
        self.assertEqual((code, 'Unsafe path' in message, table.read_bytes()), (1, True, b'verified earlier'))

    def test_a_shared_output_parent_is_refused_and_the_pair_stays(self):
        out, table, receipt, run = self.staged_cli()
        out.chmod(0o777)
        try: code, message = run(*[None] * 3)  # run() first writes the pair that must survive.
        finally: out.chmod(0o700)
        self.assertEqual((code, 'parent' in message), (1, True))
        self.assertEqual([sha256(path.read_bytes()).digest() for path in (table, receipt)], [sha256(b'verified earlier').digest()] * 2)
        self.assertEqual(len(list(out.iterdir())), 4)


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned ngspice 44.2')
class DesignTables(Checks):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.tables = {family: cls.table(family, SMALL, BODY) for family in ('nfet_core', 'pfet_core')}

    @classmethod
    def table(cls, family, axes, vbs, corner='tt', name=None):
        path = cls.work / f'{name or family}.{corner}.npz'
        lut.generate_lut(path, lut.SealedCard(family, corner=corner), *axes, vbs=vbs, batch_mode='dc_alter')
        return lut.Table(path)

    def test_dc_alter_bytes_equal_pointwise_bytes(self):
        thick = ([1e-6, 1.25e-6], [1.8e-7, 1.8e-6], [.7, 1.2], [0, .9])
        core = ([1e-6, 5e-6], [5e-8, 1e-6], [0, .45, .9], [0, .05, 1.0])
        card = Card('pfet_thkox', THICK)
        cases = [(lut.SealedCard(family), thick if 'thkox' in family else core, [-.4, 0]) for family in FAMILIES]
        cases += [(lut.SealedCard('nfet_core', corner='ss'), core, [-.2, 0]),
                  (card, thick, [-.2, 0]), (card, thick, None)]
        for source, axes, vbs in cases:
            with self.subTest(family=source.family, sealed=isinstance(source, lut.SealedCard), vbs=vbs):
                paths = [self.work / f'{mode}.npz' for mode in lut.BATCH_MODES]
                records = [lut.generate_lut(path, source, *axes, vbs=vbs, batch_mode=mode)
                           for path, mode in zip(paths, lut.BATCH_MODES)]
                self.assertEqual((records[0], paths[0].read_bytes()), (records[1], paths[1].read_bytes()))
                self.assertEqual(records[0]['axes'], list(lut.AXES_5D if vbs else lut.AXES))

    def test_body_axis_missing_values_and_the_shipped_wrapper(self):
        table, flat, card = self.tables['nfet_core'], self.work / 'flat.npz', lut.SealedCard('nfet_core')
        lut.generate_lut(flat, card, *SMALL); four = lut.Table(flat)
        for name in ('gm_id', 'id_w', 'gm_gds', 'ft', 'cgg_w'):
            np.testing.assert_array_equal(four.arrays[name], table.arrays[name][..., -1])
        self.assertTrue(np.all(table.arrays['id_w'][:, :, 20, 5, 0] < table.arrays['id_w'][:, :, 20, 5, -1]))
        for name in ('gm_id', 'gm_gds', 'ft'): self.assertTrue(np.isnan(table.arrays[name][:, :, :, 0]).all(), name)
        hvt = self.table('pfet_hvt', ([1e-6], [2e-7], [.6], [.5]), [0])
        self.assertEqual((np.isnan(hvt.arrays['ft']).all(), hvt.metadata['unsupported']), (True, {'ft': 'ANA-HVT-FT'}))
        self.assertRaises(RuntimeError, lut.generate_lut, flat, lut.SealedCard('nfet_thkox'),
                          [1e-6], [5e-7], [.9], [.9], vbs=[0], batch_mode='dc_alter')  # the shipped wrapper refuses it

    def test_held_out_errors_come_from_distinct_off_grid_interior_points(self):
        found = lut.verify_inclusion(table := self.tables['nfet_core'], card := lut.SealedCard('nfet_core'), samples=96)
        unsigned = canonical_json({key: value for key, value in found.items() if key != 'sha256'})
        self.assertEqual((found['table_sha256'], found['sha256']),
                         (table.metadata['sha256'], sha256(unsigned).hexdigest()))
        saturated = {name: errors['saturated'] for name, errors in found['errors'].items()}
        self.assertGreater(saturated['gm_id']['count'], 20)
        for name, limit in (('gm_id', .03), ('id_w', .12), ('gm_gds', .12), ('vdsat', .02), ('vth', .02)):
            self.assertLess(saturated[name]['max_relative'], limit, name)  # Project regression limits.
        wrong = lut.Table(self.work / 'nfet_core.tt.npz'); wrong.arrays['gm_id'] *= 1.2
        errors = lut.verify_inclusion(wrong, card, samples=96)['errors']
        self.assertGreater(errors['gm_id']['saturated']['p95_relative'], .15); rest = ([2e-7], [.5, .7], [.4, .6])
        narrow = self.table('nfet_core', ([1e-6, 1.005e-6, 1.01e-6], *rest), [-.2, 0], name='narrow')
        with mock.patch.object(lut, 'measure_points', wraps=lut.measure_points) as measured:
            lut.verify_inclusion(narrow, card, samples=48)
        points = measured.call_args.args[2]; self.assertEqual(len(set(points)), 48)
        for name, nodes in zip(('w', 'vgs', 'vds', 'vbs'), (narrow.axes[0], *narrow.axes[2:])):
            drawn = np.array([getattr(point, name) for point in points])
            self.assertTrue(np.all((drawn > nodes[0]) & (drawn < nodes[-1])), name)
            self.assertGreater(np.abs(drawn[:, None] - nodes).min(), 1e-12, name)
        for widths, vbs, message in (([1e-6, 2e-6], [0], 'single-value'), ([1e-6], [-.2, 0], 'single-value'),
                                     ([1e-6, 1.0025e-6], [-.2, 0], 'cannot draw')):  # No such point.
            flat = self.table('nfet_core', (widths, *rest), vbs, name='degenerate')
            self.assertRaisesRegex(ValueError, message, lut.verify_inclusion, flat, card, samples=4)

    def test_cli_publishes_privately_and_a_failure_keeps_the_pair(self):
        grid, names = parse_json(GRID_FILE.read_bytes()), {f'{f}.{c}' for f in FAMILIES for c in lut.CORNERS}
        self.assertEqual((GRID_FILE.read_bytes(), grid['library_sha256'], set(grid['tables'])),
                         (canonical_json(grid) + b'\n', sha256(lut.LIBRARY.read_bytes()).hexdigest(), names))
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        table, receipt = out / 'cli.npz', out / 'cli.npz.inclusion.json'
        (self.work / 'card.json').write_text('{"family":"nfet_thkox"}')
        def run(source, mask=0o022):
            (self.work / 'grid.json').write_bytes(canonical_json(source))
            command = [sys.executable, str(ROOT / 'models/fit/gm_id_lut.py'), self.work / 'card.json',
                       self.work / 'grid.json', table, '--batch-mode', 'dc_alter', '--verify-inclusion']
            command += ['--check-manifest'] if 'tables' in source else []
            return subprocess.run(command, capture_output=True, text=True, timeout=300, umask=mask)
        small = dict(W=[1e-6, 1.25e-6], L=[1.8e-7], Vgs=[.7, 1.2], Vds=[.5, .9], Vbs=[-.2, 0])
        for source, mask in ((grid, 0o022), (small, 0o002)):
            done = run(source, mask); self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual([path.stat().st_mode & 0o777 for path in (table, receipt)], [0o600, 0o600])
            if source is grid: self.assertEqual(lut.Table(table).metadata['sha256'], grid['tables']['nfet_thkox.tt'])
        for path in (table, receipt): path.write_bytes(b'verified earlier')
        for source, message in (({'grids': {'thkox': small}, 'tables': {}}, 'differs from the grid manifest'),
                                (dict(small, Vbs=[0]), 'single-value')):
            wrong = run(source); self.assertEqual((wrong.returncode, message in wrong.stderr), (1, True), wrong.stderr)
            self.assertEqual([table.read_bytes(), receipt.read_bytes()], [b'verified earlier'] * 2)
        receipt.unlink(); receipt.mkdir()
        self.assertEqual((run(small).returncode, table.read_bytes()), (1, b'verified earlier'))
        self.assertEqual(sorted(path.name for path in out.iterdir()), [table.name, receipt.name])

    def test_sizing_passes_only_on_ngspice_replay(self):
        result = self.size(); self.assertEqual(result['status'], 'PASS', result)
        measured = replay.simulate(result['circuit'], lut.LIBRARY)
        self.assertEqual(replay.judge(measured, result['targets']), []); self.assertEqual(measured, result['measured'])
        self.assertLess(abs(measured['gain_db'] - result['predicted']['gain_db']), 1.0)
        self.assertLess(abs(measured['gbw_hz'] / result['predicted']['gbw_hz'] - 1), .1)
        for role, name in (('pair', 'm1'), ('load', 'm3'), ('tail', 'm5')):
            self.assertLess(abs(measured['devices'][name]['id'] / result['devices'][role]['id_a'] - 1), .1, role)
            self.assertAlmostEqual(measured['devices'][name]['vgs'], result['devices'][role]['vgs_v'], delta=.02)
        self.assertTrue(replay.judge(dict(measured, gbw_hz=None), result['targets']))  # No crossing, no PASS.
        self.assertRaises(ValueError, replay.judge, measured, {'gain_db_min': 1})
        low = dict(measured, headroom_v=SPEC['headroom_v_min'] - 1e-3)  # Replay below the margin: refusal.
        with mock.patch.object(sizing, 'simulate', return_value=low): self.refused(self.size(), 'ANA-HEADROOM')

    def test_sizing_fail_has_measured_levers(self):
        seen = []
        def spy(circuit, *args):  # The first replay lacks headroom, so it must not become the FAIL.
            seen.append(circuit)
            return replay.simulate(circuit, *args) | ({'headroom_v': 0.0} if len(seen) == 1 else {})
        with mock.patch.object(sizing, 'simulate', side_effect=spy): result = self.size(gain_db_min=60)
        self.assertEqual(result['status'], 'FAIL', result); self.assertTrue(result['failures'])
        self.assertNotEqual(result['circuit'], seen[0])
        self.assertGreaterEqual(result['measured']['headroom_v'], SPEC['headroom_v_min'])
        self.assertEqual({*result['levers']} - {'I_tail'}, {f'{k}_{r}' for k in 'WL' for r in ('pair', 'load', 'tail')})
        current, base = result['levers']['I_tail']['gbw_hz'], result['measured']
        self.assertEqual(current['direction'], 'up'); self.assertGreater(current['sensitivity'], 0)
        after = replay.simulate(dict(result['circuit'], ibias_a=result['circuit']['ibias_a'] * 1.2), lut.LIBRARY)
        step = after['devices']['m5']['id'] / base['devices']['m5']['id'] - 1; self.assertGreater(abs(step - .2), 1e-3)
        self.assertAlmostEqual(current['sensitivity'] / ((after['gbw_hz'] - base['gbw_hz']) / step), 1, places=9)

    def test_sizing_refusals_that_need_the_solver(self):
        for limit, changes in (('ANA-HEADROOM', dict(vicm=.55)), ('ANA-HEADROOM', dict(headroom_v_min=.5)),
                               ('ANA-LUT-BOUNDS', dict(gbw_hz_min=5e10))):
            with self.subTest(changes=changes): self.refused(self.size(**changes), limit)

    def test_bundle_replays_without_a_checkout(self):
        files = [path for path in BUNDLE.rglob('*') if path.is_file() and '__pycache__' not in path.parts]
        self.assertLess(sum(path.stat().st_size for path in files), 50_000)
        for path in (path for path in files if path.suffix == '.json'):
            self.assertEqual(path.read_bytes(), canonical_json(parse_json(path.read_bytes())) + b'\n', path.name)
        installed = ('env/python_requirement.py', 'models/lib/v40/zpdk45_v40_corner.lib')
        self.assertIn(installed[1], release.checkout_ownership().required_installed((4, 5), source='models/lib/v40'))
        outer = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (outer / 'env.py').write_text('raise SystemExit(7)\n'); work = outer / 'a/b'  # Never to be imported.
        shutil.copytree(BUNDLE, work / 'bundle_sizing', ignore=shutil.ignore_patterns('__pycache__'))
        for name in installed:
            (work / 'build/pdk' / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, work / 'build/pdk' / name)
        def run(*options, script='bundle_sizing/replay.py'):
            return subprocess.run([sys.executable, '-I', script, *options], cwd=work,
                                  capture_output=True, text=True, timeout=60)
        good = run('--pdk', 'build/pdk'); self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        shutil.copytree(work / 'bundle_sizing', work / 'examples/analog/bundle_sizing')  # Checkout-shaped, no checkout.
        inside = run('--pdk', 'build/pdk', script='examples/analog/bundle_sizing/replay.py')
        self.assertEqual((inside.returncode, inside.stdout), (0, good.stdout), inside.stderr)
        rows = {line.split()[0]: json.loads(line.split(' ', 1)[1]) for line in good.stdout.splitlines()}
        verdicts = {name: row['verdict'] for name, row in rows.items()}
        self.assertEqual(verdicts, {'nominal': 'PASS', 'fault': 'FAIL', 'repaired': 'PASS'})
        self.assertLess(rows['fault']['headroom_v'], 0)
        kit = (work / 'build/pdk').rename(work / 'build/renamed-pdk'); moved = run('--pdk', 'build/renamed-pdk')
        self.assertEqual((moved.returncode, moved.stdout), (0, good.stdout), moved.stderr)  # Relocated kit.
        for options in ((), ('--pdk', 'build/pdk'), ('--pdk',)): self.assertEqual(run(*options).returncode, 2, options)
        helper = (kit / installed[0]).read_bytes()
        for damage, code in ((b'def broken(:\n', 2), (b'raise RuntimeError("damaged kit")\n', 2), (helper, 0)):
            (kit / installed[0]).write_bytes(damage); self.assertEqual(run('--pdk', kit).returncode, code, damage)
        case, manifest = (work / 'bundle_sizing' / name for name in ('fault.json', 'manifest.json'))
        record = parse_json(manifest.read_bytes())  # Then: wrong expectation, changed library.
        case.write_bytes(case.read_bytes().replace(b'"expect":"FAIL"', b'"expect":"PASS"'))
        self.assertEqual(run('--pdk', kit).returncode, 2)
        record['files']['fault.json'] = sha256(case.read_bytes()).hexdigest()
        manifest.write_bytes(canonical_json(record)); self.assertEqual(run('--pdk', kit).returncode, 1)
        with (kit / installed[1]).open('ab') as stream: stream.write(b'* changed\n')
        self.assertEqual(run('--pdk', kit).returncode, 2)
