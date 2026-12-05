# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise dual-domain IO timing with routed layouts and pinned tools."""
from bisect import bisect_left
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
from itertools import product
import json
import math
import os
from pathlib import Path
from random import Random
import re
import subprocess
import sys
from tempfile import mkdtemp
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.contract_core import EvidenceError, run_two_stage
from checks.io import liberty_v16_check as check
from generators.io import liberty_v16 as lib
from tools.shard_plan import canonical, sha256


def load_tests(loader, tests, pattern):
    # The repository discovery runner is tool-free. An explicit module run
    # exercises both the pure tests and the native PEX/ngspice/OpenSTA fixture.
    return loader.loadTestsFromTestCase(GridTests) if pattern is not None else tests


class GridTests(unittest.TestCase):
    def test_native_binding_uses_exact_characterization_and_liberty_bytes(self):
        cfg = lib.Conditions(rc_corner='min')
        provenance = dict(frozen_sha=cfg.frozen_sha, thkox_sha256=lib.THKOX_SHA256, rc_corner=cfg.rc_corner,
                          core_corner=cfg.core_corner, ngspice_version=lib.NGSPICE_VERSION,
                          tool_lock_sha256=lib.digest(lib.ROOT/'env/tools.lock.json'), decks={})
        metrics = dict.fromkeys((*lib.METRICS, *lib.AUX_METRICS), 100)
        metrics['peak_thin_voltage_v'] = 1.0
        grid = lib.SMOKE_GRID
        rows = [(*point, metrics) for point in lib.points(grid)]
        snapshot = lib.emit(cfg, grid, provenance, rows).encode()
        record = dict(provenance=provenance, rails_v=cfg.rails(), temperature_c=cfg.temp,
                      grid=grid, arcs=lib.ARCS, points=rows, liberty_sha256=sha256(snapshot))
        raw = canonical(record) + b'\n'
        _, binding = check.characterization_binding(raw, snapshot, cfg, provenance, grid)
        self.assertEqual(binding, dict(rc_corner='min', characterization_sha256=sha256(raw),
                                       liberty_sha256=sha256(snapshot)))
        for stale in (record | {'provenance': provenance | {'rc_corner': 'typ'}},
                      record | {'liberty_sha256': sha256(b'different Liberty')}):
            with self.assertRaisesRegex(EvidenceError, 'characterization.*differs'):
                check.characterization_binding(canonical(stale), snapshot, cfg, provenance, grid)

    def test_full_grid(self):
        self.assertEqual(tuple(map(len, lib.FULL_GRID)), (7, 9))
        points = lib.points(lib.FULL_GRID)
        self.assertEqual(len(points), len(lib.ARCS) * 7 * 9)
        self.assertEqual(sorted(point for index in range(11) for point in points[index::11]), sorted(points))
        axes = ((20, 80), (10, 40))
        matrix = ((10, 70), (70, 130))
        self.assertEqual(check.interior_points(axes), ((40, 20), (23, 11.5), (23, 38.5), (77, 11.5), (77, 38.5)))
        self.assertAlmostEqual(check.interpolate(matrix, axes, 40, 20), 50)
        with self.assertRaises(ValueError):
            check.interpolate(matrix, axes, 20, 20)

    def test_opensta_value_matching_keeps_base_tolerance(self):
        grid = lib.FULL_GRID
        low, *_, high = grid[0]
        for extra_vertex, slews in ((True, (low, (low + high) / 2, high)),
                                    (False, (0, (low + high) / 2, 5079))):
            for slew in slews:
                with self.subTest(extra_vertex=extra_vertex, slew=slew):
                    self.assertFalse(check.sta_value_matches(1000 * (1 + 3e-6), 1000, grid, slew,
                                                             extra_vertex=extra_vertex))

    def bidir_sta_readback(self, slew, delay, *, load=20, extra_vertex=True):
        arc = next(arc for arc in lib.ARCS if arc[:3] == ('IO_BIDIR_IO', 'PAD', 'Y'))
        grid = ((2, 4, *lib.FULL_GRID[0]), lib.FULL_GRID[1])
        matrix = tuple((0.6 * x + 362.3,) * len(grid[1]) for x in grid[0])
        readback = check.Readback(grid, {}, {arc: dict.fromkeys(lib.METRICS, matrix)})
        coordinates = f'input_net_transition = {slew}\ntotal_output_net_capacitance = {load}\n'
        body = ''.join(f'PAD {edge} -> Y {edge}\nDelay = {delay}\n{coordinates}Slew = {delay}\n{coordinates}'
                       for edge in ('^', 'v'))
        return check.sta_arc_readback(body, arc, readback, (120, 20), extra_vertex=extra_vertex)

    def test_opensta_extra_vertex_accepts_upper_extrapolation_rounding(self):
        for slew, leverage in ((2878, 67.95), (5079, 122.975)):
            with self.subTest(slew=slew):
                self.assertEqual(check.sta_extrapolation_rel_tol(lib.FULL_GRID, slew),
                                 2e-6 + (2 ** -23) * leverage)
        measured = 3409.7 + 0.022
        self.assertEqual(self.bidir_sta_readback(5079, measured), dict.fromkeys(lib.METRICS, measured))

    def test_opensta_extra_vertex_refuses_extrapolated_delay_tampering(self):
        expected = 3409.7
        bound = expected * (2e-6 + (2 ** -23) * 122.975)
        for offset in (0.100, -0.100, 1.01 * bound):
            with self.subTest(offset=offset):
                measured = expected + offset
                diagnostic = (rf'OpenSTA cell_rise {re.escape(repr(measured))} ps differs from Liberty '
                              r'3409\.7\d* ps at slew 5079\.0 ps')
                with self.assertRaisesRegex(EvidenceError, diagnostic):
                    self.bidir_sta_readback(5079, measured)

    def test_opensta_extra_vertex_accepts_lower_extrapolation_rounding(self):
        expected = 362.3
        measured = expected * (1 + 2.05e-6)
        self.assertFalse(check.sta_matches(measured, expected))
        self.assertEqual(self.bidir_sta_readback(0, measured), dict.fromkeys(lib.METRICS, measured))

    def test_opensta_extrapolation_requires_finite_slew_and_positive_span(self):
        for slew in (math.inf, -math.inf, math.nan):
            with self.subTest(slew=slew), self.assertRaisesRegex(EvidenceError, 'finite slew'):
                check.sta_extrapolation_rel_tol(lib.FULL_GRID, slew)
        for xs, slew in (((2, 2, 4), 1), ((2, 4, 4), 5), ((2, 4, 3), 5)):
            with self.subTest(xs=xs, slew=slew), self.assertRaisesRegex(EvidenceError, 'positive slew edge span'):
                check.sta_extrapolation_rel_tol((xs, lib.FULL_GRID[1]), slew)

    def test_opensta_coordinate_matching_keeps_base_tolerance(self):
        for slew, load, extra_vertex, delay in ((5079, 20 * (1 + 3e-6), True, 3409.7),
                                                (120 * (1 + 3e-6), 20, False, 434.3)):
            with self.subTest(slew=slew, load=load), self.assertRaisesRegex(EvidenceError, 'coordinates differ'):
                self.bidir_sta_readback(slew, delay, load=load, extra_vertex=extra_vertex)

    def test_replay_probes_cover_every_node(self):
        for grid in (lib.SMOKE_GRID, lib.FULL_GRID):
            slews, loads = grid
            lower, upper, *node_probes = check.interior_points(grid)
            self.assertEqual(lower, tuple(math.sqrt(axis[0] * axis[1]) for axis in grid))
            self.assertEqual(upper, tuple(math.sqrt(axis[-2] * axis[-1]) for axis in grid))
            for (i, j), (slew, load) in zip(product(range(len(slews)), range(len(loads))), node_probes, strict=True):
                with self.subTest(grid=grid, node=(i, j)):
                    self.assertNotIn(slew, slews)
                    self.assertNotIn(load, loads)
                    matrix = [[0] * len(loads) for _ in slews]
                    matrix[i][j] = 1
                    self.assertAlmostEqual(check.interpolate(matrix, grid, slew, load), 0.95 ** 2)

    def test_replay_thin_oxide_limit(self):
        (lib.ROOT/'build').mkdir(exist_ok=True)
        work = Path(mkdtemp(prefix='test-v16-replay-', dir=lib.ROOT/'build'))
        arc = next(arc for arc in lib.ARCS if arc[3] == 'three_state_enable')
        grid = ((40, 80), (20, 50))

        for peak, status in ((lib.THIN_MAX_V, 0), (1.11, 1)):
            def simulate(_context, _work, _arc, _slew, _load, bias):
                voltage = peak if bias else lib.THIN_MAX_V
                return (), ((), ()), (0, 1, 2), 1.0, 1.8, (voltage, 'Xdut.M1', 'VGB')

            with self.subTest(peak=peak), patch.object(lib, 'simulate', side_effect=simulate), patch.object(
                check, 'edge_timing', return_value=dict(delay_ns=1.0, edge_ns=1.0),
            ):
                def replay():
                    check.replay(None, work/f'peak-{peak}', grid, (arc,))

                result = run_two_stage((), (replay,))
                self.assertEqual(result.status, status, result.diagnostics)
                if status:
                    self.assertRegex(result.diagnostics[0], r'thin-oxide Xdut\.M1 \|VGB\| peak 1\.11 V .*bias=True')

    def test_envelope(self):
        for params in (dict(v_core=0), dict(v_core=1.01), dict(v_io=math.nan),
                       dict(v_io=math.inf), dict(temp=25.01), dict(frozen_sha='bad')):
            with self.subTest(params=params), self.assertRaises(ValueError):
                lib.Conditions(**params).validate()

    def test_body_voltage(self):
        terminals = {'M': {'D': 'd', 'G': 'g', 'S': 's', 'B': 'b'}}
        traces = {'d': [0, 0], 'g': [0, 0], 's': [0, 0], 'b': [0, -1.2]}
        self.assertEqual(lib.peak_thin_voltage(terminals, traces), (1.2, 'M', 'VGB'))

    def test_settled_baseline_matches_per_sample_sums(self):
        rng = Random(31)
        axis = [i / 512 + rng.uniform(0, 0.001) for i in range(4096)]
        noisy = [rng.uniform(-1e-6, 1e-6) for _ in axis]
        cancellation = [1e10, 1e-8, -1e10, -1e-9] * (len(axis) // 4)
        cases = (
            ('empty', [], [], 2, 4, 2),
            ('one before', [0], [1e-12], 2, 4, 2),
            ('one at launch', [3], [0.0], 2, 4, 3),
            ('uniform', list(range(6)), [0.0] * 6, 2, 6, 4),
            ('ramped', list(range(10)), [i * 1e-6 for i in range(10)], 3, 8, 3.5),
            ('noisy', axis, noisy, 2, 7, 4),
            ('cancellation', axis, cancellation, 2, 7, 4),
        )
        for name, grid, samples, start, stop, launch in cases:
            with self.subTest(waveform=name):
                before = samples[bisect_left(grid, start-2):bisect_left(grid, start)]
                after = samples[bisect_left(grid, stop-2):bisect_left(grid, stop)]
                expected = [-math.fsum(before)/len(before) if time < launch else -math.fsum(after)/len(after)
                            for time in grid]
                with patch.object(lib.math, 'fsum', wraps=math.fsum) as sum_window:
                    actual = lib.settled_baseline(grid, samples, start, stop, launch)
                self.assertEqual([x.hex() for x in actual], [x.hex() for x in expected])
                # Bound the summation work independently of machine load.
                self.assertLessEqual(sum_window.call_count, 2)
                self.assertLessEqual(sum(len(call.args[0]) for call in sum_window.call_args_list), 2 * len(grid))

    def test_terminal_vectors_follow_instance_bindings(self):
        cell = 'IO_BIDIR_IO'
        instances = lib.connected_decks(cell)
        decks = {name: lib.ExtractedCell('', {'M': {'D': 'wire', 'G': 'A', 'S': 'Y', 'B': 'wire_b'}})
                 for _, name, _ in instances}
        vectors = lib.terminal_vectors(decks, instances)
        self.assertEqual(vectors, {
            'Xdata_up.M': {'D': 'v(xdata_up.wire)', 'G': 'v(a)', 'S': 'v(drive_io)', 'B': 'v(xdata_up.wire_b)'},
            'Xenable_up.M': {'D': 'v(xenable_up.wire)', 'G': 'v(oe)', 'S': 'v(enable_io)', 'B': 'v(xenable_up.wire_b)'},
            'Xreceive_down.M': {'D': 'v(xreceive_down.wire)', 'G': 'v(receive_io)', 'S': 'v(y)',
                                'B': 'v(xreceive_down.wire_b)'},
            'Xdut.M': {'D': 'v(xdut.wire)', 'G': 'v(drive_io)', 'S': 'v(receive_io)', 'B': 'v(xdut.wire_b)'},
        })

    def test_section_store(self):
        store = lib.ROOT/'build/test-pex-section-store'
        actual = subprocess.check_output(
            [sys.executable, '-c', 'from generators.io.liberty_v16 import SECTION_STORE; print(SECTION_STORE)'],
            cwd=lib.ROOT, env={**os.environ, 'ZPDK45_PEX_SECTION_STORE': str(store)}, text=True,
        )
        self.assertEqual(Path(actual.strip()), store)


class LibertySyntaxTests(unittest.TestCase):
    def setUp(self):
        # Isolate native parser and arc mapping errors from the PEX fixture.
        self.work = Path(mkdtemp(prefix='test-v16-sta-', dir=lib.ROOT/'build'))
        self.path = self.work/'schema.lib'
        self.characterization = self.work/'characterization.json'
        self.support = self.work/'sta-support.json'
        metrics = dict.fromkeys((*lib.METRICS, *lib.AUX_METRICS), 100)
        metrics['peak_thin_voltage_v'] = 1.0
        rows = [(*point, metrics) for point in lib.points(lib.SMOKE_GRID)]
        cfg = lib.Conditions(rc_corner='min')
        provenance = dict(
            frozen_sha=cfg.frozen_sha, thkox_sha256=lib.THKOX_SHA256, rc_corner=cfg.rc_corner,
            core_corner=cfg.core_corner, ngspice_version=lib.NGSPICE_VERSION,
            tool_lock_sha256=lib.digest(lib.ROOT/'env/tools.lock.json'),
            decks={cell: dict(layout_sha256=sha256(cell.encode()), pex_sha256=sha256(f'{cell} PEX'.encode()))
                   for cell in lib.ROLES},
        )
        self.path.write_bytes(lib.emit(cfg, lib.SMOKE_GRID, provenance, rows).encode())
        self.record = dict(provenance=provenance, rails_v=cfg.rails(), temperature_c=cfg.temp, grid=lib.SMOKE_GRID,
                           arcs=lib.ARCS, points=rows, liberty_sha256=lib.digest(self.path))
        self.characterization.write_bytes(canonical(self.record))
        self.target = dict(rc_corner='min', characterization_sha256=lib.digest(self.characterization),
                           liberty_sha256=lib.digest(self.path))
        self.support_data = dict(
            kind='sta', run_id='schema-fixture', tool_lock_sha256=provenance['tool_lock_sha256'],
            plan_sha256=sha256(b'plan'), kit_sha256=sha256(b'kit'), data=dict(outside=[], bidir={}),
        )
        self.support.write_bytes(canonical(self.support_data | self.target))
        self.context = SimpleNamespace(conditions=cfg, provenance=provenance)

    def bind_characterization(self, record):
        raw = canonical(record)
        self.characterization.write_bytes(raw)
        self.support.write_bytes(canonical(self.support_data | self.target | {'characterization_sha256': sha256(raw)}))

    def run_check(self, expected, out=None):
        out = self.work if out is None else out
        observations = {(arc, 60, 35): dict.fromkeys(lib.METRICS, 100) for arc in lib.ARCS}
        message = StringIO()
        with (patch.object(lib, 'prepare', return_value=self.context),
              patch.object(check, 'interior_points', return_value=((60, 35),)),
              patch.object(check, 'replay', return_value=observations),
              redirect_stdout(message), redirect_stderr(message)):
            status = check.main(['--liberty', str(self.path), '--rc-corner', 'min', '--out', str(out),
                                 '--characterization', str(self.characterization), '--sta-support', str(self.support)])
        self.assertEqual(status, expected, message.getvalue())
        receipt = json.loads((out/'verification.json').read_bytes())
        self.assertEqual(receipt['status'], expected)
        self.assertEqual(receipt['code'], 'pass' if expected == 0 else 'invalid_evidence')
        return receipt

    def test_opensta_schema(self):
        details = self.run_check(0)['details']
        sta = details['opensta']
        self.assertEqual((sta['cells'], sta['arcs'], sta['errors'], sta['warnings']), (5, 8, 0, 0))
        self.assertEqual(details['release_reports'].keys(), {'extracted', 'sta'})
        for kind, name in details['release_reports'].items():
            report = (self.work/name).read_bytes()
            native = json.loads(report)
            self.assertEqual(native['kind'], kind)
            self.assertEqual({key: native[key] for key in self.target}, self.target)
            self.assertEqual({key: details[key] for key in self.target}, self.target)
            self.assertEqual(details[f'{kind}_report_sha256'], sha256(report))

    def replace_sta_values(self, value):
        native_run = subprocess.run

        def run(*args, **kwargs):
            result = native_run(*args, **kwargs)
            if args[0][-1] == 'readback.tcl':
                result.stdout, count = re.subn(r'^(Delay|Slew) = 100\.000000000$', rf'\g<1> = {value}', result.stdout,
                                               flags=re.M)
                self.assertEqual(count, 36 * 10)
            return result

        return patch.object(check.subprocess, 'run', side_effect=run)

    def test_opensta_bad_measured_delay_and_slew_are_refused(self):
        with self.replace_sta_values('9999.000000000'):
            receipt = self.run_check(2)
        self.assertIn('OpenSTA cell_rise 9999 ps differs from Liberty 100 ps', receipt['diagnostics'][0])
        self.assertNotIn('release_reports', receipt['details'])

    def test_sta_report_keeps_measured_precision(self):
        with self.replace_sta_values('100.000030000'):
            details = self.run_check(0)['details']
        sta = json.loads((self.work/details['release_reports']['sta']).read_bytes())['data']
        for group, count in (('grid', 288), ('held_out', 32)):
            self.assertEqual(len(sta[group]), count)
            self.assertEqual({row[-1] for row in sta[group]}, {100.00003})

    def test_supplemental_sta_support_requires_exact_binding(self):
        cfg = replace(self.context.conditions, rc_corner='typ')
        provenance = self.record['provenance'] | {'rc_corner': 'typ'}
        liberty = lib.emit(cfg, lib.SMOKE_GRID, provenance, self.record['points']).encode()
        typ_record = self.record | dict(provenance=provenance, liberty_sha256=sha256(liberty))
        typ_target = dict(rc_corner='typ', liberty_sha256=sha256(liberty),
                          characterization_sha256=sha256(canonical(typ_record)))
        faults = [(typ_target, 'rc_corner differs')]
        for field in sorted(self.target):
            missing = self.target.copy()
            del missing[field]
            faults.extend(((missing, f'missing keys [{field!r}]'),
                           (self.target | {field: typ_target[field]}, f'{field} differs')))
        for binding, diagnostic in faults:
            with self.subTest(diagnostic=diagnostic), patch.object(check, 'opensta') as opensta:
                self.support.write_bytes(canonical(self.support_data | binding))
                receipt = self.run_check(2)
                self.assertIn(diagnostic, receipt['diagnostics'][0])
                self.assertNotIn('release_reports', receipt['details'])
                opensta.assert_not_called()

    def test_invalid_decks_overwrites_prior_passing_receipt(self):
        reused = self.work/'reused'
        self.run_check(0, reused)
        for out in (self.work/'fresh', reused):
            invalid = self.record | {'provenance': self.record['provenance'] | {'decks': []}}
            self.characterization.write_bytes(canonical(invalid))
            with self.subTest(out=out.name), patch.object(lib, 'emit') as emit:
                receipt = self.run_check(2, out)
                self.assertIn('provenance.decks must map', receipt['diagnostics'][0])
                self.assertNotIn('release_reports', receipt['details'])
                emit.assert_not_called()

    def test_invalid_point_metrics_overwrites_prior_passing_receipt(self):
        reused = self.work/'reused'
        self.run_check(0, reused)
        points = [list(row) for row in self.record['points']]
        points[0][3] = []
        self.bind_characterization(self.record | {'points': points})
        for out in (self.work/'fresh', reused):
            with self.subTest(out=out.name), patch.object(lib, 'emit') as emit:
                receipt = self.run_check(2, out)
                self.assertIn('points[0]: expected a metrics object', receipt['diagnostics'][0])
                self.assertNotIn('release_reports', receipt['details'])
                emit.assert_not_called()

    def test_invalid_later_characterization_point_is_refused_before_emission(self):
        points = self.record['points']
        arc, slew, load, metrics = points[-1]
        for row, diagnostic in (
            ([arc, slew, load], 'expected four fields'),
            ([arc, [slew], load, metrics], 'invalid or duplicate arc or grid coordinate'),
            (points[0], 'invalid or duplicate arc or grid coordinate'),
            ([arc, slew, load, metrics | {'cell_rise': True}], 'nonfinite, negative, or missing'),
        ):
            with self.subTest(row=row), patch.object(lib, 'emit') as emit:
                self.bind_characterization(self.record | {'points': [*points[:-1], row]})
                self.assertIn(diagnostic, self.run_check(2)['diagnostics'][0])
                emit.assert_not_called()

    def test_single_run_requires_per_cell_pex_digest(self):
        self.run_check(0)
        record = deepcopy(self.record)
        del record['provenance']['decks']['IO_UP']['pex_sha256']
        self.bind_characterization(record)
        with patch.object(lib, 'emit') as emit:
            diagnostic, = self.run_check(2)['diagnostics']
            self.assertIn("characterization provenance.decks.IO_UP has missing keys ['pex_sha256']", diagnostic)
            emit.assert_not_called()

    def test_merged_characterization_requires_valid_shard_pex_digests(self):
        merged = deepcopy(self.record)
        decks = merged['provenance']['decks']
        merged['shard_pex_sha256'] = [{cell: deck.pop('pex_sha256') for cell, deck in decks.items()},
                                      dict.fromkeys(decks, sha256(b'second shard'))]
        self.bind_characterization(merged)
        self.run_check(0)
        decks['IO_UP']['pex_sha256'] = sha256(b'single-run PEX')
        self.bind_characterization(merged)
        for out in (self.work/'fresh', self.work):
            with self.subTest(out=out.name), patch.object(lib, 'emit', wraps=lib.emit) as emit:
                receipt = self.run_check(2, out)
                self.assertIn("provenance.decks.IO_UP has missing keys [] or unknown keys ['pex_sha256']",
                              receipt['diagnostics'][0])
                self.assertNotIn('release_reports', receipt['details'])
                emit.assert_not_called()
        del decks['IO_UP']['pex_sha256']
        first, second = merged['shard_pex_sha256']
        missing = {key: value for key, value in second.items() if key != 'IO_UP'}
        faults = [(None, 'provenance.decks'), ([], 'requires at least two shard inventories'),
                  ([first, []], 'shard_pex_sha256[1] must be a JSON object'),
                  ([first, missing], "shard_pex_sha256[1] has missing keys ['IO_UP']"),
                  ([first, second | {'IO_UP': 'bad'}], 'shard_pex_sha256[1].IO_UP')]
        for shards, diagnostic in faults:
            with self.subTest(diagnostic=diagnostic), patch.object(lib, 'emit') as emit:
                record = merged | {'shard_pex_sha256': shards}
                if shards is None:
                    del record['shard_pex_sha256']
                self.bind_characterization(record)
                self.assertIn(diagnostic, self.run_check(2)['diagnostics'][0])
                emit.assert_not_called()
        decks['IO_UP']['pex_sha256'] = 'bad'
        self.bind_characterization(merged)
        with patch.object(lib, 'emit') as emit:
            self.assertIn("unknown keys ['pex_sha256']", self.run_check(2)['diagnostics'][0])
            emit.assert_not_called()

    def test_supplemental_sta_refusal_coordinates_are_exact(self):
        contract = check.release_contract
        expected = contract._outside(*lib.SMOKE_GRID)[0]
        self.assertEqual(expected, (20, 20))
        key = ['tt', *lib.ARCS[0][:4], 'cell_rise']
        support = self.support_data | self.target | {'data': dict(outside=[[*key, 20, 20, True]], bidir={})}
        raw = canonical(support)
        exact = b'20.000000000000000000'
        self.support.write_bytes(raw.replace(b',20,20,true]', b',' + exact + b',20,true]'))
        details = self.run_check(0)['details']
        report = (self.work/details['release_reports']['sta']).read_bytes()
        self.assertIn(b',' + exact + b',20,true]', report)
        sta = contract._REPORT_READERS['sta'](contract._decode(report, 'sta')['data'], 'sta')
        self.assertTrue(sta['outside'].get((*key, *expected), False))

        shifted = b'20.000000000000000001'
        shifted_report = report.replace(exact, shifted)
        sta = contract._REPORT_READERS['sta'](contract._decode(shifted_report, 'sta')['data'], 'sta')
        self.assertFalse(sta['outside'].get((*key, *expected), False))
        for value, diagnostic in ((shifted, 'coordinates differ'), (b'true', 'coordinates differ'),
                                  (b'NaN', 'nonfinite JSON constant'), (b'Infinity', 'nonfinite JSON constant')):
            with self.subTest(value=value), patch.object(check, 'opensta') as opensta:
                self.support.write_bytes(raw.replace(b',20,20,true]', b',' + value + b',20,true]'))
                receipt = self.run_check(2)
                self.assertIn(diagnostic, receipt['diagnostics'][0])
                self.assertNotIn('release_reports', receipt['details'])
                opensta.assert_not_called()


class NativeLibertyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(mkdtemp(prefix='test-v16-liberty-', dir=lib.ROOT/'build'))
        cls.conditions = lib.Conditions()
        cls.path = lib.characterize(cls.conditions, cls.work)
        cls.receipt = json.loads((cls.work/'characterization.json').read_bytes())
        cls.provenance = cls.receipt['provenance']

    def test_characterization(self):
        self.assertEqual(lib.digest(self.path), self.receipt['liberty_sha256'])
        self.assertEqual(self.receipt['temperature_c'], 25)
        self.assertEqual(self.provenance['ngspice_version'], '44.2')
        self.assertEqual(self.provenance['thkox_sha256'], lib.THKOX_SHA256)
        self.assertEqual(self.provenance['decks'].keys(), lib.ROLES.keys())
        for digests in self.provenance['decks'].values():
            self.assertEqual(digests.keys(), {'layout_sha256', 'pex_sha256'})
            for digest in digests.values():
                self.assertRegex(digest, r'^[0-9a-f]{64}$')
        work, = self.work.glob('characterize-*')
        for cell, digests in self.provenance['decks'].items():
            self.assertEqual(digests['pex_sha256'], lib.digest(work/f'{cell}.spice'))
        rows = self.receipt['points']
        self.assertEqual([tuple(row[:3]) for row in rows], list(lib.points(lib.SMOKE_GRID)))
        for _, _, _, values in rows:
            lib.validate_metrics(values)
        peak = self.receipt['peak_thin_voltage_v']
        self.assertEqual(peak, max(row[3]['peak_thin_voltage_v'] for row in rows))
        self.assertLessEqual(peak, lib.THIN_MAX_V)
        for index, arc in enumerate(lib.ARCS):
            metrics = [row[3] for row in rows if row[0] == index]
            with self.subTest(arc=arc):
                for metric in lib.AUX_METRICS:
                    self.assertGreater(max(row[metric] for row in metrics), 0)
        self.assertGreater(len(list(self.work.glob('characterize-*/*/*/ngspice.log'))), len(rows))
        self.assertEqual(list(self.work.rglob('tran.dat')), [])

    def test_thin_oxide_overdrive_refused(self):
        work = self.work/'overdrive'
        context = lib.prepare(self.conditions, work, merge=True)
        original, = self.work.glob('characterize-*/IO_DOWN.spice')
        reference = original.with_suffix('.cdl').read_text()
        cell = 'IO_DOWN'
        schematic, ignored = lib.netlist_ref.parse(reference, cell)
        self.assertFalse(ignored)
        audited = lib.routed.audit_deck(original.read_text(), cell, schematic)
        terminals = {device['name']: audited.terminals[device['name']] for device in schematic['devices']
                     if device['device'] in lib.THIN_MODELS}
        perturbed = audited.text.replace('.ends IO_DOWN', 'C_overdrive A SENSE 50f\n.ends IO_DOWN')
        context = replace(context, decks={cell: lib.ExtractedCell(perturbed, terminals)})
        points = lib.points(lib.SMOKE_GRID)
        index = next(i for i, point in enumerate(points) if lib.ARCS[point[0]][0] == cell)
        diagnostic = StringIO()
        with patch.object(lib, 'prepare', return_value=context), redirect_stderr(diagnostic):
            status = lib.main(['--out', str(work), '--shard-index', str(index), '--shard-count', str(len(points))])
        (work/'refusal.log').write_text(diagnostic.getvalue())
        self.assertEqual(status, 2, diagnostic.getvalue())
        self.assertRegex(diagnostic.getvalue(), r'thin-oxide Xdut\.\S+ \|V\w+\| peak .* V exceeds 1\.1 V')
        self.assertTrue(list(work.rglob('ngspice.log')))
        self.assertEqual(list(work.rglob('tran.dat')), [])
        self.assertEqual(list(work.glob('shard-*.json')), [])
        self.assertFalse((work/'characterization.json').exists())
        self.assertFalse((work/'zpdk45_io_v16.lib').exists())

    def test_tables(self):
        readback = check.read_library(self.path, self.conditions, self.provenance)
        self.assertEqual(readback.grid, lib.SMOKE_GRID)
        self.assertEqual(readback.tables.keys(), set(lib.ARCS))
        check.audit_domains(readback)
        bad = self.work/'bad-schema.lib'
        text = self.path.read_text()
        for original, changed in (('index_1 ("40, 80, 160")', 'index_1 ("40, 40, 160")'),
                                  ('voltage_map (VDDIO, 1.8)', 'voltage_map (VDDIO, 1.98)')):
            with self.subTest(changed=changed):
                self.assertEqual(text.count(original), 1)
                bad.write_text(text.replace(original, changed, 1))
                with self.assertRaises(EvidenceError):
                    check.read_library(bad, self.conditions, self.provenance)

    def test_shards(self):
        folder = self.work/'shards'
        folder.mkdir()
        rows = self.receipt['points']
        for index in range(3):
            provenance = deepcopy(self.provenance)
            provenance['decks']['IO_BIDIR_IO']['pex_sha256'] = str(index)*64
            data = dict(shard_index=index, shard_count=3, rails_v=self.conditions.rails(),
                        provenance=provenance, grid=lib.SMOKE_GRID, points=rows[index::3])
            lib.publish(folder/f'shard-{index}.json', canonical(data))
        collected, digests = lib.read_shards(folder, self.conditions, lib.SMOKE_GRID, 3, self.provenance)
        self.assertEqual([shard['IO_BIDIR_IO'] for shard in digests], [str(i)*64 for i in range(3)])
        self.assertEqual(self.path.read_text(), lib.emit(self.conditions, lib.SMOKE_GRID, self.provenance, collected))
        with patch.object(lib.routed, 'run_pex', side_effect=AssertionError('merge invoked PEX')) as pex:
            with redirect_stdout(StringIO()):
                status = lib.main(['--out', str(folder), '--merge-shards', '--shard-count', '3'])
            self.assertEqual(status, 0)
            pex.assert_not_called()
        self.assertEqual((folder/self.path.name).read_bytes(), self.path.read_bytes())
        merged = json.loads((folder/'characterization.json').read_bytes())
        self.assertEqual(lib.layout_hashes(merged['provenance']), lib.layout_hashes(self.provenance))
        self.assertEqual(merged['shard_pex_sha256'], digests)
        self.assertEqual(merged['peak_thin_voltage_v'], self.receipt['peak_thin_voltage_v'])
        data['points'].pop()
        lib.publish(folder/'shard-2.json', canonical(data))
        with self.assertRaisesRegex(ValueError, 'coverage differs'):
            lib.read_shards(folder, self.conditions, lib.SMOKE_GRID, 3, self.provenance)

    def test_readback_and_controls(self):
        work = self.work/'verify'
        work.mkdir()
        result = check.verify(self.path, self.conditions, work, controls=True)
        self.assertEqual(result.status, 0, result.diagnostics)
        details = result.details
        self.assertEqual(details['opensta']['version'], '3.1.0')
        self.assertEqual(details['opensta']['errors'], 0)
        self.assertEqual(details['opensta']['warnings'], 0)
        self.assertEqual(details['opensta']['arcs'], len(lib.ARCS))
        node_slews, node_loads = (42, 84, 156), (21.5, 52.5, 97.5)
        probes = ((math.sqrt(40 * 80), math.sqrt(20 * 50)), (math.sqrt(80 * 160), math.sqrt(50 * 100)),
                  *product(node_slews, node_loads))
        self.assertEqual(len(details['off_grid']), len(probes) * len(lib.ARCS) * len(lib.METRICS))
        for arc in lib.ARCS:
            self.assertEqual({(row['slew_ps'], row['load_ff']) for row in details['off_grid'] if row['arc'] == arc},
                             set(probes))
        for row in details['off_grid']:
            self.assertTrue(row['passed'], row)
            self.assertNotIn(row['slew_ps'], lib.SMOKE_GRID[0])
            self.assertNotIn(row['load_ff'], lib.SMOKE_GRID[1])
        controls = {row['name']: row for row in details['controls']}
        self.assertEqual({name: row['status'] for name, row in controls.items() if 'table_node' not in row}, {
            'wrong_model_digest': 2, 'forbidden_temperature': 2, 'supply_outside_envelope': 2,
            'swapped_domain_rail': 1,
        })
        nodes = tuple(product(range(len(node_slews)), range(len(node_loads))))
        mutations = {row['table_node']: row for row in controls.values() if 'table_node' in row}
        self.assertEqual(set(mutations), set(nodes))
        self.assertEqual(len(details['controls']), len(nodes) + 4)
        self.assertTrue(all(row['caught'] for row in controls.values()), controls)
        self.assertFalse(any(row.get('ngspice_invoked') for row in controls.values()))
        self.assertIn('IO_UP.A: related_power_pin', controls['swapped_domain_rail']['diagnostic'])
        good = check.read_library(self.path, self.conditions, self.provenance).tables[lib.ARCS[0]]['cell_rise']
        for i, j in nodes:
            with self.subTest(node=(i, j)):
                control = mutations[i, j]
                self.assertEqual(control['status'], 1, control)
                self.assertIn('IO_UP cell_rise: off-grid error', control['diagnostic'])
                failures = {(row['metric'], row['slew_ps'], row['load_ff'])
                            for row in control['rows'] if not row['passed']}
                self.assertIn(('cell_rise', node_slews[i], node_loads[j]), failures)
                bad = check.read_library(work/f'{control["name"]}.lib', self.conditions, self.provenance)
                table = bad.tables[lib.ARCS[0]]['cell_rise']
                for row, col in nodes:
                    self.assertEqual(table[row][col] - good[row][col], 500 if (row, col) == (i, j) else 0)
        self.assertEqual(list(work.rglob('tran.dat')), [])
