# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Receipt rules, physical negative controls and opt-in full proof measurements."""

from dataclasses import replace
from decimal import Decimal
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.digital.stdcells import gds, generate as stdcells
from tools import m2_rtl_pnr_proof as proof

def evidence(**changes):
    row = dict(cell_count=20, synthesized_cell_count=18, synthesized_v1_area_um2=100, synthesized_v2_area_um2=20,
               v1_area_um2=106.4, v2_area_um2=26.6, area_ratio=.25, utilization_pct=70.0, wirelength_um=20,
               global_route_usage_pct=8, global_route_overflow=0, drc_non_density=0,
               lvs_match=True, routing_opens=0, field_poly_routes=0, router_violations=0)
    row.update(changes)
    return dict(row, ks5_triggered=proof.triggered(row))

def receipt(row, util=70, pads=0, names=('ramp_ctrl',)):
    return proof.seal(dict(schema_version=1, seq_pad_sites=pads, rail_profile='mirrored_70nm',
                           target_utilization_pct=util, benchmarks=dict.fromkeys(names, row), ks5_triggered=row['ks5_triggered']))
class ProofTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))

    def test_native_discovery_and_worker_execution(self):
        from tests import run_tests

        module = Path(__file__).stem
        drc = 'test_planted_violation_and_gap'
        with patch.dict(os.environ):
            os.environ.pop('ZPDK45_M2_LIVE', None)
            for mode, methods in ((None, ()), ('drc', (drc,)), ('1', (drc, 'test_run_all')), ('invalid', ())):
                with self.subTest(mode=mode):
                    if mode is not None:
                        os.environ['ZPDK45_M2_LIVE'] = mode
                    suite = unittest.TestLoader().discover(str(run_tests.ROOT / 'tests'), pattern=Path(__file__).name)
                    ids = [test.id() for test in run_tests.flatten(suite)]
                    self.assertTrue(all('<locals>' not in identity for identity in ids), ids)
                    native_ids = [identity for identity in ids if '.NativeProof.' in identity]
                    self.assertEqual(native_ids, [f'{module}.NativeProof.{method}' for method in methods])
                    if mode == 'drc':
                        identity, = native_ids
                        native, = unittest.defaultTestLoader.loadTestsFromName(identity)
                        self.assertEqual(native.id(), identity)
                        with patch.object(type(native), drc, autospec=True, return_value=None) as control:
                            result = run_tests.execute((identity, 0, 1), 'fast')
                        self.assertEqual(result['status'], 'pass', result['output'])
                        control.assert_called_once_with(native)

    def test_ks5_threshold_and_failed_physical_verdicts(self):
        for changes, triggered, failed in (
            ({'area_ratio': .50}, False, 0), ({'area_ratio': .54}, True, 1),
            ({'drc_non_density': 1}, True, 1), ({'routing_opens': 1}, True, 1),
            ({'router_violations': 1}, False, 1), ({'lvs_match': False}, False, 1), ({'field_poly_routes': 1}, False, 1)):
            row = evidence(**changes)
            self.assertIs(row['ks5_triggered'], triggered, changes)
            self.assertEqual(proof.exit_status(receipt(row)), failed, changes)

    def test_canonical_seal_and_tampering(self):
        path = self.work / proof.RECEIPT
        for util in (30, 70, 90):
            data = receipt(evidence(), util)
            path.write_bytes(proof.canonical(data))
            self.assertEqual(proof.verify(self.work), data)
        data['benchmarks']['ramp_ctrl']['area_ratio'] = .54
        unsealed = proof.canonical(data)
        del data['sha256']
        for raw, error in ((unsealed, 'unsealed'), (proof.canonical(proof.seal(data)), 'Inconsistent physical area'),
                           (b'{"x":1,"x":2}', 'Duplicate JSON key'), (b'{"x":1e999}', 'Nonfinite'),
                           (proof.canonical(receipt(evidence(), 91)), 'Invalid proof receipt parameters')):
            path.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, error):
                proof.verify(self.work)

    def test_refuses_existing_and_symlink_outputs(self):
        link, dangling = (self.work / name for name in ('link', 'dangling'))
        link.symlink_to(self.work)
        dangling.symlink_to(self.work / 'missing')
        sentinel = self.work / 'keep'
        sentinel.write_text('original')
        for path, error in ((self.work, 'already exists'), (link, 'Symlink'),
                            (link / 'child', 'Symlink'), (dangling, 'Symlink')):
            with self.assertRaisesRegex((FileExistsError, ValueError), error):
                proof.run(tuple(proof.BENCHMARKS), path, 0)
        self.assertEqual(set(self.work.iterdir()), {sentinel, link, dangling})
        self.assertEqual(sentinel.read_text(), 'original')
    def test_replaced_parent_refuses_publication(self):
        parent = self.work / 'parent'
        parent.mkdir()
        def finish(*_):
            parent.rename(self.work / 'original')
            parent.mkdir()
            return evidence()
        with patch.object(proof, 'run_tool'), patch.object(proof, 'build_views', return_value=({}, None)), \
                patch.object(proof, 'run_rtl', side_effect=finish):
            with self.assertRaisesRegex(ValueError, 'parent changed'):
                proof.run(('ramp_ctrl',), parent / 'proof', 0)
        self.assertFalse(any(parent.iterdir()) or any((self.work / 'original').iterdir()))

    def test_utilities_are_in_both_placed_areas(self):
        manifest = dict(site_pitch_nm=190, row_height_nm=1400,
                        utilities={'TAPCELL_X1': (Decimal('.798'),) * 2, 'FILL_X4': (Decimal('1.064'),) * 2},
                        cells={'INV_X1': dict(sites=2, v1_sites=4)})
        placed = {'INV_X1': 1, 'TAPCELL_X1': 1, 'FILL_X4': 1}
        for field, measured in (('v1_sites', '2.926'), ('sites', '2.394')):
            self.assertEqual(proof.area(placed, manifest, field), Decimal(measured))

    def test_row_tap_spacing_rejects_gap_above_20_um(self):
        manifest = dict(site_pitch_nm=190, row_height_nm=1400, tap_distance_nm=20_000)
        pitch, height = manifest['site_pitch_nm'], manifest['row_height_nm']
        tap_sites = 3
        tap_width = tap_sites * pitch
        allowed_sites = manifest['tap_distance_nm'] // pitch
        rows = self.work / 'rows.tsv'
        orientation = 'R0'
        cells = dict.fromkeys(('left', 'right'), proof.TAP)

        def check_gap(gap_sites):
            rows.write_text(f'{orientation}\t0\t0\t{gap_sites + tap_sites}\n')
            right_x = gap_sites * pitch
            placements = {
                'left': (orientation, 'FIRM', 0, 0, 0, 0, tap_width, height),
                'right': (orientation, 'FIRM', right_x, 0, right_x, 0, right_x + tap_width, height),
            }
            return proof.check_rows(rows, cells, placements, 1000, manifest)

        self.assertEqual(check_gap(allowed_sites), allowed_sites + tap_sites)
        with self.assertRaisesRegex(ValueError, 'Row tap interval exceeds'):
            check_gap(allowed_sites + 1)

    def test_connectivity_rejects_miswired_data_pin(self):
        module = {
            'cells': {'ff': {'type': 'DFF_X1', 'connections': {'D': [2], 'CLK': [3], 'Q': [4]}}},
            'ports': {name: {'bits': [bit]} for name, bit in (('data', 2), ('clk', 3), ('q', 4))},
        }
        cells = {'ff': 'DFF_X1', 'clock_buffer': 'CLKBUF_X1'}
        supplies = {rail: rail for rail in proof.euler.RAILS}
        pins = {'ff': dict(D='data', CLK='clk_branch', Q='q', **supplies),
                'clock_buffer': dict(A='clk', Y='clk_branch', **supplies)}
        ports = [(name, 'metal1', (0, 0, 100, 100)) for name in (*module['ports'], *supplies)]
        proof.check_connectivity(module, cells, pins, ports)
        pins['ff']['D'] = 'q'
        with self.assertRaisesRegex(ValueError, 'Connectivity changed at ff/D'):
            proof.check_connectivity(module, cells, pins, ports)

    def test_tool_env_and_failure(self):
        for detailed, cap in ((False, '1'), (True, '2')):
            script = f'import os; assert (os.environ["OMP_NUM_THREADS"], os.environ["OMP_THREAD_LIMIT"]) == ("1", {cap!r})'
            proof.run_tool([sys.executable, '-B', '-c', script], self.work, 'env', detailed_routing=detailed)
        with self.assertRaisesRegex(ValueError, 'status 7'):
            proof.run_tool([sys.executable, '-B', '-c', 'raise SystemExit(7)'], self.work, 'failure')

    def test_wirelength_and_congestion_require_native_reports(self):
        log = self.work / 'openroad.log'
        log.write_text('Total   3833   254    6.63%   0 /  0 /  0\n')
        self.assertRaisesRegex(ValueError, 'Missing detailed wire length', proof.route_metrics, log)
        log.write_text(log.read_text() + 'Total wire length = 879 um.\nTotal wire length = 861 um.\nROUTE_DRVS 3\n')
        self.assertEqual(proof.route_metrics(log), dict(wirelength_um=861, router_violations=3,
                                                        global_route_usage_pct=6.63, global_route_overflow=0))
        self.assertRaisesRegex(ValueError, 'ROUTE_DRVS 3', proof.route_metrics, log, require_clean=True)

    def test_cli_selections(self):
        output = ['--out', str(self.work)]
        self.enterContext(patch.multiple('sys', stdout=unittest.mock.DEFAULT, stderr=unittest.mock.DEFAULT))
        for missing in ('--wire-corner typ', '--pvt-corner ss', '--wire-corner typ --pvt-corner tt'):
            with self.assertRaisesRegex(SystemExit, '^2$'):
                proof.main(['verify', *missing.split(), *output])
        with patch.object(proof, 'closure', return_value={'passed': True}) as close:
            self.assertEqual(proof.main(['verify', '--rtl', 'fracn', '--wire-corner', 'high',
                                         '--pvt-corner', 'ss', *output]), 0)
            self.assertEqual(close.call_args.args[0].wire_corner, 'high')
        with patch.object(proof, 'run', return_value=receipt(evidence())) as run:
            for selection, params in ((['ramp_ctrl'], []), (['--rtl', 'ramp_ctrl'], ['--util', '80', '--seed', '7'])):
                self.assertEqual(proof.main(['run-rtl', *selection, *params, *output]), 0)
                run.assert_called_with(('ramp_ctrl',), self.work, 0, *((80, 7) if params else (70, 1)))
            self.assertEqual(proof.main(['run-all', *output, '--seq-pad-sites', '4']), 0)
            run.assert_called_with(proof.BENCHMARKS, self.work, 4)
        for selection in ([], ['--rtl', 'fracn', 'ramp_ctrl'], ['ramp_ctrl', '--seed', '0'],
                          ['ramp_ctrl', '--util', '29']):
            with self.assertRaisesRegex(SystemExit, '^2$'):
                proof.main(['run-rtl', *selection, *output])
        for pads, other in ((0, 4), (4, 0)):
            data = receipt(evidence(), pads=pads, names=proof.BENCHMARKS)
            (self.work / proof.RECEIPT).write_bytes(proof.canonical(data))
            for selection in ([], ['--seq-pad-sites', str(pads)]):
                self.assertEqual(proof.main(['verify', *output, *selection]), 0)
            self.assertRaisesRegex(SystemExit, '^1$', proof.main, ['verify', *output, '--seq-pad-sites', str(other)])

    def test_implant_setback_at_mirrored_tap_filler_junction(self):
        import klayout.db as db

        tap = proof.euler.utility_cell(proof.TAP)
        old = stdcells.build('FILL_X4', rail_profile=proof.euler.RAIL_PROFILE)
        fixed = proof.euler.utility_cell(old.name)
        tech = proof.drc.generate.load_tech()
        rules = ('IMPLANT.3', 'IMPLANT.4')
        tap_path = self.work / 'tap.gds'
        gds.write_gds(tap, tap_path)
        for filler, clean in ((old, False), (fixed, True)):
            with self.subTest(setback=clean):
                fill_path = self.work / 'fill.gds'
                gds.write_gds(filler, fill_path)
                layout = db.Layout()
                layout.read(str(tap_path))
                layout.read(str(fill_path))
                top = layout.create_cell('implant_junction')
                tap_index = layout.cell(tap.name).cell_index()
                fill_index = layout.cell(filler.name).cell_index()
                # Align the seams so the two filler corners meet at the shared rail.
                seam = max(tap.width, filler.width)
                for index, transform in (
                    (tap_index, db.Trans(seam - tap.width, 0)),
                    (fill_index, db.Trans(seam, 0)),
                    (fill_index, db.Trans(db.Trans.M0, seam - filler.width, 2 * tap.height)),
                    (tap_index, db.Trans(db.Trans.M0, seam, 2 * tap.height)),
                ):
                    top.insert(db.CellInstArray(index, transform))
                layout.write(str(self.work / 'implant.gds'))
                proof.check_drc(self.work, top.name, 'implant.gds')
                counts, _ = proof.drc.report_counts(self.work / 'drc.lyrdb', tech)
                for rule in rules:
                    if clean:
                        self.assertEqual(counts.get(rule, 0), 0, rule)
                    else:
                        self.assertGreater(counts.get(rule, 0), 0, rule)

    def test_native_lvs_rejects_miswired_inverter(self):
        kit = self.work / 'kit'
        proof.install_lvs_inputs(kit)
        inverter = stdcells.abut(stdcells.build('INV_X1'))
        gds.write_gds(inverter, self.work / 'merged.gds')
        reference = self.work / 'routed.cdl'
        reference.write_text(stdcells.cdl(inverter))
        self.assertIs(proof.check_lvs(self.work, kit, inverter.name), True)
        nfet, pfet = inverter.devices
        name, model, drain, _, source, body, width, length = nfet
        miswired = replace(inverter, devices=(
            (name, model, drain, drain, source, body, width, length), pfet,
        ))
        reference.write_text(stdcells.cdl(miswired))
        self.assertIs(proof.check_lvs(self.work, kit, inverter.name), False)


def native_controls(test):
    import klayout.db as db
    work = Path(test.enterContext(TemporaryDirectory()))
    layout = db.Layout()
    layout.dbu = .0005
    top = layout.create_cell('drc_probe')
    metal = proof.euler.architecture().inputs.layers['metal1']
    shapes = top.shapes(layout.layer(metal['gds_layer'], metal['purposes']['drawing']))
    shapes.insert(db.Box(0, 0, 16000, 400))
    layout.write(str(work / 'clean.gds'))
    test.assertEqual(proof.check_drc(work, top.name, 'clean.gds'), 0)
    nets = {'signal': (True, {('left',): [('metal1', (0, 0, 400, 400))],
                             ('right',): [('metal1', (15600, 0, 16000, 400))]})}
    tech = proof.drc.generate.load_tech()
    test.assertEqual(proof.disconnected_signals(layout, top, tech, 1, nets), [])
    shapes.clear()
    for left, right in ((0, 6000), (10000, 16000)):
        shapes.insert(db.Box(left, 0, right, 400))
    test.assertEqual(proof.disconnected_signals(layout, top, tech, 1, nets), ['signal'])
    shapes.insert(db.Box(800, 800, 820, 1200))
    layout.write(str(work / 'broken.gds'))
    count = proof.check_drc(work, top.name, 'broken.gds')
    test.assertIn('METAL1.1:', (work / 'drc.log').read_text())
    test.assertEqual(proof.exit_status(receipt(evidence(drc_non_density=count))), 1)

def live_run(test):
    out = Path(test.enterContext(TemporaryDirectory())) / 'proof'
    test.assertEqual(proof.main(['run-all', '--out', str(out)]), 0)
    test.assertEqual(proof.verify(out)['benchmarks'].keys(), proof.BENCHMARKS.keys())
    args = ['verify', '--rtl', 'fracn', '--wire-corner', 'typ', '--pvt-corner', 'tt', '--routed-dir', str(out)]
    status = proof.main([*args, '--out', str(out.parent / 'closure')])
    test.assertEqual(status, int(not proof._json((out.parent / 'closure/closure.json').read_bytes(), 'closure')['passed']))


class NativeProof(unittest.TestCase):
    test_planted_violation_and_gap = native_controls
    test_run_all = live_run


def load_tests(loader, suite, pattern):
    suite = loader.suiteClass(
        group for group in suite if not any(isinstance(test, NativeProof) for test in group)
    )
    methods = {
        'drc': ('test_planted_violation_and_gap',),
        '1': ('test_planted_violation_and_gap', 'test_run_all'),
    }.get(os.environ.get('ZPDK45_M2_LIVE'), ())
    suite.addTests(NativeProof(method) for method in methods)
    return suite
