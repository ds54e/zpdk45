# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Unit controls and opt-in ngspice gates for the fast profile."""

import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from generators.digital.liberty import bench
from generators.digital.liberty.config import GRIDS, ROOT, Grid, contracts, corner_conditions
from generators.digital.liberty.run import Simulator
from tools.v22_fast_characterization import (
    compact_comb_deck, measure_comb, should_audit, verify_settled, warm_bisect_constraint,
)


def bracket(result):
    return result['fail_ps'], result['pass_ps']


class WarmSearchTests(unittest.TestCase):
    def test_exact_brackets_with_integer_and_fractional_hints(self):
        for coordinate in range(-500, 501):
            for threshold in (coordinate, coordinate - 0.25):
                full = bench.bisect_constraint(lambda offset: offset >= threshold, -512, 512)
                for error in (0, -3, 3, -50, 50):
                    with self.subTest(threshold=threshold, error=error):
                        probes = set()

                        def passes(offset):
                            self.assertEqual(offset, int(offset))
                            self.assertNotIn(offset, probes)
                            probes.add(offset)
                            return offset >= threshold

                        result = warm_bisect_constraint(passes, -512, 512, hint_ps=threshold + error)
                        self.assertEqual(bracket(result), bracket(full))
                        self.assertEqual(result['fallback_used'], abs(error) == 50)
                        self.assertEqual(result['simulator_calls'], len(probes))
                        if abs(error) <= 3:
                            self.assertLessEqual(len(probes), 5)

    def test_clamping_narrow_ranges_and_shared_audit_probes(self):
        for lower, upper, threshold, hint, half_window in (
            (-64, 64, -63.75, -100.5, 4),
            (-64, 64, 63.75, 100.5, 4),
            (-3, 1, -0.5, -0.5, 8),
            (-4, -3, -3.5, -3.5, 1),
        ):
            with self.subTest(bounds=(lower, upper), hint=hint):
                predicate = Mock(side_effect=lambda offset: offset >= threshold)
                result = warm_bisect_constraint(predicate, lower, upper, hint_ps=hint,
                                                half_window_ps=half_window, audit_full=True)
                reference = bench.bisect_constraint(lambda offset: offset >= threshold, lower, upper)
                self.assertEqual(bracket(result), bracket(reference))
                self.assertFalse(result['fallback_used'])
                self.assertLessEqual(result['search_probes'], 5)
                self.assertEqual(predicate.call_count, result['simulator_calls'])
                self.assertEqual(predicate.call_count, len({call.args[0] for call in predicate.call_args_list}))

    def test_audit_rejects_nonmonotonic_crossing(self):
        def passes(offset):
            return 0 <= offset < 16 or offset >= 64

        self.assertEqual(bracket(warm_bisect_constraint(passes, -128, 128, hint_ps=64.75)), (63, 64))
        self.assertEqual(bracket(bench.bisect_constraint(passes, -128, 128)), (-1, 0))
        with self.assertRaisesRegex(ValueError, 'Warm-bracket mismatch vs full bisection'):
            warm_bisect_constraint(passes, -128, 128, hint_ps=64.75, audit_full=True)

    def test_bad_arguments_are_refused_before_any_probe(self):
        cases = [
            ((False, 64), {}), ((-64.0, 64), {}), ((64, -64), {}), ((-64, 63), {}),
            ((2**55, 2**55 + 8), {}),
        ] + [
            ((-64, 64), {name: value})
            for name, values in (
                ('hint_ps', (True, math.nan, math.inf, -math.inf)),
                ('half_window_ps', (0, 3, True, 4.0)),
                ('resolution_ps', (0.5, 2, True)),
            )
            for value in values
        ]
        for bounds, options in cases:
            with self.subTest(bounds=bounds, options=options):
                predicate = Mock()
                with self.assertRaises(ValueError):
                    warm_bisect_constraint(predicate, *bounds, **{'hint_ps': 0, **options})
                predicate.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'Unbracketed'):
            warm_bisect_constraint(lambda _: True, -64, 64, hint_ps=0)

    def test_audit_selection_is_canonical_and_hash_seed_independent(self):
        script = ('from tools.v22_fast_characterization import should_audit\n'
                  'print("".join(str(int(should_audit(("tt", "DFF_X1", i)))) for i in range(4096)))')
        first, second = (
            subprocess.check_output([sys.executable, '-B', '-c', script], cwd=ROOT,
                                    env={**os.environ, 'PYTHONHASHSEED': seed})
            for seed in ('1', '42')
        )
        self.assertEqual(first, second)
        self.assertEqual(len(first.strip()), 4096)
        self.assertGreater(first.count(b'1'), 160)
        self.assertLess(first.count(b'1'), 250)
        key = {'cell': 'DFF_X1', 'coordinate': [40, 4]}
        self.assertEqual(should_audit(key, 0.71), should_audit(dict(reversed(list(key.items()))), 0.71))
        self.assertFalse(should_audit(key, 0))
        self.assertTrue(should_audit(key, 1))
        for invalid in (-0.01, 1.01, math.nan, math.inf, True):
            with self.subTest(fraction=invalid), self.assertRaises(ValueError):
                should_audit(key, invalid)


class CompactWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.specs = contracts(('INV_X1',))
        cls.arc = cls.specs['INV_X1']['arcs'][0]

    def test_compact_deck_keeps_stimulus_thresholds_and_max_step(self):
        reference = bench.logic_deck('INV_X1', self.arc, True, 40, 4, self.specs)
        compact = compact_comb_deck('INV_X1', self.arc, True, 40, 4, self.specs)
        expected = reference.replace('.tran 0.1p 5n 0 0.1p', '.tran 0.1p 2n 0 0.1p')
        expected = expected.replace('.meas tran y_before',
                                    '.meas tran y_initial find v(Y) at=0.7n\n.meas tran y_before')
        expected = expected.replace('at=4n\n', 'at=1.75n\n.meas tran y_tail find v(Y) at=1.95n\n')
        self.assertEqual(compact, expected)

        slow = compact_comb_deck('INV_X1', self.arc, True, 160, 16, self.specs)
        stop, = re.findall(r'(?m)^\.tran 0\.1p (\S+)n 0 0\.1p$', slow)
        self.assertGreater(float(stop), 2)
        self.assertAlmostEqual(float(stop), 1.0 + 160e-3 / 0.6 + 3.0)
        for tail in (0.25, 4, math.nan):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                compact_comb_deck('INV_X1', self.arc, True, 40, 4, self.specs, settle_tail_ns=tail)

    def test_rails_and_settling_are_required_at_corner_voltage(self):
        values = dict(y_initial=0.0013, y_before=0.0014, y_after=0.89, y_tail=0.8908)
        self.assertTrue(verify_settled(values, 0.9, True))
        for changes in (dict(y_before=0.003), dict(y_before=0.02, y_initial=0.02),
                        dict(y_after=0.88, y_tail=0.88),
                        dict(y_tail=0.891), dict(y_tail=math.nan), dict(y_tail=math.inf),
                        dict(y_after=0, y_tail=0)):
            with self.subTest(changes=changes):
                self.assertFalse(verify_settled({**values, **changes}, 0.9, True))
        self.assertFalse(verify_settled(dict(y_before=0, y_after=0.9, y_tail=0.9), 0.9, True))

    def test_at_or_above_full_window_runs_once_and_keeps_shipped_samples(self):
        grid = Grid((40, 150), (20, 21.3, 24, 32))
        values = dict(delay=3e-11, transition=2e-11, y_initial=1, y_before=1, y_after=0, y_tail=0)
        log = '\n'.join(f'{name} = {value}' for name, value in values.items())
        for slew, load in ((40, 21.3), (40, 24), (40, 32), (150, 20)):
            with self.subTest(slew_ps=slew, load_ff=load):
                execute = Mock(return_value=log)
                result = measure_comb(execute, 'INV_X1', self.arc, True, slew, load, self.specs, grid=grid)
                self.assertEqual(result, dict(values, extended_to_full=True))
                execute.assert_called_once()
                before = '.meas tran y_before find v(Y) at=0.9n'
                after = '.meas tran y_after find v(Y) at=4n'
                reference = bench.logic_deck('INV_X1', self.arc, True, slew, load, self.specs, grid=grid)
                expected = reference.replace(before, '.meas tran y_initial find v(Y) at=0.7n\n' + before)
                expected = expected.replace(after, after + '\n.meas tran y_tail find v(Y) at=4.95n')
                self.assertEqual(execute.call_args.args[0], expected)
                with self.assertRaisesRegex(ValueError, 'Compact window must be shorter than the full bench'):
                    compact_comb_deck('INV_X1', self.arc, True, slew, load, self.specs, grid=grid)

    def test_fallback_refuses_output_settled_only_after_shipped_sample(self):
        voltage_at_ns = {1.75: 0.1, 1.95: 0.08, 4.0: 0.05, 4.75: 0.0, 4.95: 0.0}

        def simulate(deck):
            samples = re.findall(r'(?m)^\.meas tran (y_after|y_tail) find v\(Y\) at=(\S+)n$', deck)
            return ('delay = 3e-11\ntransition = 2e-11\ny_initial = 1\ny_before = 1\n'
                    + '\n'.join(f'{name} = {voltage_at_ns[float(ns)]}' for name, ns in samples))

        execute = Mock(side_effect=simulate)
        with self.assertRaisesRegex(ValueError, 'Unsettled or nonfunctional.*5 ns'):
            measure_comb(execute, 'INV_X1', self.arc, True, 40, 4, self.specs)
        self.assertEqual(execute.call_count, 2)

    def test_adjacent_duplicate_bench_lines_are_rejected_before_execution(self):
        args = ('INV_X1', self.arc, True, 40, 4, self.specs)
        reference = bench.logic_deck(*args)
        for line in ('.tran 0.1p 5n 0 0.1p', '.meas tran y_before find v(Y) at=0.9n',
                     '.meas tran y_after find v(Y) at=4n'):
            with self.subTest(line=line):
                execute = Mock()
                deck = reference.replace(line, line + '\n' + line)
                with (patch.object(bench, 'logic_deck', return_value=deck),
                      self.assertRaisesRegex(ValueError, 'Unexpected combinational bench window')):
                    measure_comb(execute, *args)
                execute.assert_not_called()

    def test_unsettled_or_unmeasured_output_retries_once_and_fails_closed(self):
        measurements = ('delay = 3e-11\ntransition = 2e-11\ny_initial = 0.9\n'
                        'y_before = 0.9\ny_after = 0.002\n')
        settled = measurements + 'y_tail = 0.0018\n'
        slow = measurements + 'y_tail = 0.0008\n'
        slow_values = dict(y_initial=0.9, y_before=0.9, y_after=0.002, y_tail=0.0008)
        self.assertFalse(verify_settled(slow_values, 0.9, False))
        for invalid in (slow, measurements, settled + 'y_tail = 0\n'):
            with self.subTest(invalid=invalid):
                execute = Mock(side_effect=(invalid, settled))
                result = measure_comb(execute, 'INV_X1', self.arc, True, 40, 4, self.specs, 'ss')
                self.assertTrue(result['extended_to_full'])
                compact, full = [call.args[0] for call in execute.call_args_list]
                self.assertIn('.tran 0.1p 2n 0 0.1p', compact)
                self.assertIn('.tran 0.1p 5n 0 0.1p', full)
                self.assertIn('.meas tran y_after find v(Y) at=4n\n', full)
                self.assertIn('y_tail find v(Y) at=4.95n\n', full)
        execute = Mock(return_value=slow)
        with self.assertRaisesRegex(ValueError, 'Unsettled or nonfunctional.*5 ns'):
            measure_comb(execute, 'INV_X1', self.arc, True, 40, 4, self.specs, 'ss')
        self.assertEqual(execute.call_count, 2)
        execute = Mock(return_value=settled)
        result = measure_comb(execute, 'INV_X1', self.arc, True, 40, 4, self.specs, 'ss')
        self.assertFalse(result['extended_to_full'])
        execute.assert_called_once()


@unittest.skipUnless(os.environ.get('ZPDK45_V22_LIVE') == '1', 'Enable the opt-in v2.2 ngspice gates')
class LiveEquivalenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get('OMP_THREAD_LIMIT') != '1':
            raise ValueError('Live characterization requires OMP_THREAD_LIMIT=1')
        cls.binary = Path(os.environ['TOOLS_PREFIX']).resolve() / 'bin/ngspice'
        version = subprocess.check_output([cls.binary, '--version'], text=True, timeout=30)
        if not re.search(r'\bngspice-44\.2\b', version):
            raise ValueError('Live characterization requires pinned ngspice 44.2')
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(tempfile.mkdtemp(prefix='v22-fast-characterization-', dir=build))

    def test_combinational_delay_and_transition_match_to_seven_digits(self):
        specs = contracts(('INV_X1', 'NAND2_X1', 'NOR4_X1'))
        grid = GRIDS['pilot']
        compact_seconds = adaptive_seconds = full_seconds = max_error = 0.0
        fixed_retries = adaptive_retries = measured_pairs = 0
        incomplete = []
        slow_point = ('ss', 'NOR4_X1', 160, False)

        def compare(values, reference):
            errors = []
            for quantity in ('delay', 'transition'):
                error = abs(values[quantity] - reference[quantity]) / abs(reference[quantity])
                self.assertLessEqual(error, 1e-6, quantity)
                errors.append(error)
            return max(errors)

        for corner in ('tt', 'ss', 'ff'):
            simulator = Simulator(self.work / corner, specs, corner, self.binary, grid=grid)
            for cell, spec in specs.items():
                arc = spec['arcs'][0]
                for slew_ps, load_ff in ((2, 0.25), (40, 4), (160, 16)):
                    for rising in (True, False):
                        with self.subTest(corner=corner, cell=cell, slew=slew_ps, load=load_ff, rising=rising):
                            reference = bench.logic_deck(cell, arc, rising, slew_ps, load_ff, specs,
                                                         corner, grid=grid)
                            start = time.perf_counter()
                            full = bench.measurements(simulator.execute(reference))
                            full_seconds += time.perf_counter() - start

                            windows = (0.7, None) if slew_ps == 160 else (None,)
                            for tail in windows:
                                attempts = []

                                def execute(deck):
                                    log = simulator.execute(deck)
                                    attempts.append((deck, log))
                                    return log

                                def measure():
                                    return measure_comb(execute, cell, arc, rising, slew_ps, load_ff,
                                                        specs, corner, grid=grid, settle_tail_ns=tail)

                                point = (corner, cell, slew_ps, rising)
                                start = time.perf_counter()
                                if tail is not None and point == slow_point:
                                    with self.assertRaisesRegex(ValueError, 'Unsettled or nonfunctional.*5 ns'):
                                        measure()
                                    retried = True
                                    _, log = attempts[-1]
                                    result = bench.measurements(log)
                                    self.assertEqual(result['y_after'], full['y_after'])
                                    tail_sample, = re.findall(r'(?m)^y_tail\s*=\s*(\S+)', log)
                                    self.assertGreater(abs(float(tail_sample) - result['y_after']),
                                                       1e-3 * corner_conditions(corner)[0])
                                else:
                                    result = measure()
                                    retried = result['extended_to_full']
                                elapsed = time.perf_counter() - start
                                self.assertEqual(len(attempts), 2 if retried else 1)
                                if retried:
                                    self.assertIn('.tran 0.1p 5n 0 0.1p\n', attempts[1][0])
                                    self.assertIn('.meas tran y_after find v(Y) at=4n\n', attempts[1][0])
                                max_error = max(max_error, compare(result, full))

                                deck, log = attempts[0]
                                if slew_ps != 160 or tail is not None:
                                    self.assertIn('.tran 0.1p 2n 0 0.1p\n', deck)
                                    compact_seconds += elapsed
                                    fixed_retries += retried
                                    try:
                                        fixed = bench.measurements(log)
                                    except ValueError:
                                        self.assertTrue(retried)
                                        self.assertRegex(log, r'\.meas tran transition .* failed!')
                                        incomplete.append(point)
                                    else:
                                        max_error = max(max_error, compare(fixed, full))
                                        measured_pairs += 1
                                if tail is None:
                                    adaptive_seconds += elapsed
                                    adaptive_retries += retried
                                    if slew_ps == 160:
                                        self.assertIn('.tran 0.1p 4.266666666666667n 0 0.1p\n', deck)
                                        max_error = max(max_error, compare(bench.measurements(log), full))
                                    if slew_ps == 2:
                                        self.assertFalse(retried)
        self.assertEqual(incomplete, [slow_point])
        self.assertEqual(measured_pairs, 53)
        print(f'\nCombinational maximum relative error {max_error:.3g}. '
              f'At 54 points, the default adaptive profile took {adaptive_seconds:.2f} s '
              f'with {adaptive_retries} retries vs 5 ns at {full_seconds:.2f} s '
              f'({full_seconds / adaptive_seconds:.2f}x). '
              f'Forcing 2 ns took {compact_seconds:.2f} s with {fixed_retries} retries '
              f'({full_seconds / compact_seconds:.2f}x).', flush=True)

    def test_live_dff_setup_and_hold_match_full_search(self):
        simulator = Simulator(self.work / 'dff', contracts(('DFF_X1',)), 'tt', self.binary,
                              grid=Grid((20, 40), (4,)))

        def delay(rising, setup, hold, load, slew):
            observed = simulator.sequential('DFF_X1', 'capture', rising, slew, 40, load,
                                            setup, hold, probe=True)
            return None if observed is None else observed['delay'] * 1e12

        for axis in ('setup', 'hold'):
            with self.subTest(axis=axis):
                rising = True
                neighbor = bench.independent_constraint(
                    lambda rising, setup, hold, load: delay(rising, setup, hold, load, 20), rising, axis)
                nominal, settled = (delay(rising, margin, margin, 4, 40) for margin in (256, 512))
                self.assertGreater(nominal, 0)
                self.assertGreater(settled, 0)
                self.assertLessEqual(abs(nominal - settled), 1)

                def passes(offset):
                    setup, hold = (offset, 512) if axis == 'setup' else (512, offset)
                    value = delay(rising, setup, hold, 4, 40)
                    return value is not None and 0 < value <= settled * 1.2

                warm_predicate = Mock(side_effect=passes)
                warm = warm_bisect_constraint(warm_predicate, -512, 512,
                                              hint_ps=neighbor['estimate_ps'], audit_full=True)
                self.assertEqual(warm['simulator_calls'], warm_predicate.call_count)
                probed = {call.args[0] for call in warm_predicate.call_args_list}
                self.assertEqual(warm_predicate.call_count, len(probed))
                executions_after_audit = simulator.executions
                full_predicate = Mock(side_effect=passes)
                full = bench.bisect_constraint(full_predicate, -512, 512)
                self.assertEqual(simulator.executions, executions_after_audit)
                self.assertEqual(bracket(warm), bracket(full))
                self.assertFalse(warm['fallback_used'])
                self.assertLessEqual(warm['search_probes'], 5)
                self.assertEqual(full_predicate.call_count, 12)
                print(f'\nDFF_X1 {axis} {bracket(warm)} ps, hint {neighbor["estimate_ps"]} ps, '
                      f'{warm["search_probes"]} warm vs {full_predicate.call_count} full probes '
                      f'({warm["simulator_calls"]} unique with audit).', flush=True)
