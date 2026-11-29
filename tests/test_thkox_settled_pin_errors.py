# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the signed loaded IO voltage error for each termination pin."""
import math
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


PINS = {'plus': 'CLK+', 'minus': 'CLK-'}
MEAN_GOAL_V = 0.850
HALF_DIFFERENTIAL_GOAL_V = 0.400 / 2
HIGH_GOAL_V = MEAN_GOAL_V + HALF_DIFFERENTIAL_GOAL_V
LOW_GOAL_V = MEAN_GOAL_V - HALF_DIFFERENTIAL_GOAL_V
PIN_GOALS = {0: {'plus': HIGH_GOAL_V, 'minus': LOW_GOAL_V},
             1: {'plus': LOW_GOAL_V, 'minus': HIGH_GOAL_V}}
VOLTAGE_ALLOWANCE = 1e-15


def with_pin_errors(state, errors):
    return {**state, 'deviations': {**state['deviations'], 'termination_V': errors}}


@unittest.skipUnless(kit_version() >= (1, 2), 'loaded IO pin errors require kit 1.2')
class ThickOxideSettledPinErrorTests(unittest.TestCase):
    def setUp(self):
        from tests.test_thkox_arm_supply import ThickOxideArmSupplyTests

        self.arm_supply = ThickOxideArmSupplyTests()
        self.arm_supply.setUp()

    def acquire_report(self, *, pin_error_overrides=None, shift_drive_zero=False):
        from checks.models.thkox import loaded

        score = loaded.output_state
        clocks = {}

        def capture(circuit, point, drive, ranges, rows, audit):
            self.assertIn(drive, PIN_GOALS, f'unexpected held drive {drive:g} V')
            self.assertNotIn(drive, clocks, f'duplicate observation at drive {drive:g} V')
            if shift_drive_zero and drive == 0:
                point = {**point, **{f'v(clk_{side})': point[f'v(clk_{side})'] + .001 for side in PINS}}
            clocks[drive] = {side: point[f'v(clk_{side})'] for side in PINS}
            state = score(circuit, point, drive, ranges, rows, audit)
            if pin_error_overrides is not None:
                errors = {**state['deviations']['termination_V'], **pin_error_overrides(drive, point)}
                state = with_pin_errors(state, errors)
            return state

        with patch.object(loaded, 'output_state', capture):
            report, points = self.arm_supply.report_observations()
        return report, clocks, points

    def pin_disagreements(self, report, clocks):
        self.assertCountEqual(clocks, PIN_GOALS, 'one CLK observation per held drive')
        states = report['loaded_states']
        self.assertCountEqual([state['held_input_V'] for state in states], PIN_GOALS,
                              'one reported state per held drive')
        by_drive = {state['held_input_V']: state for state in states}
        problems = []
        for drive, goals in PIN_GOALS.items():
            errors = by_drive[drive]['deviations']['termination_V']
            self.assertCountEqual(errors, PINS, f'drive {drive:g} V termination pins')
            for side, pin in PINS.items():
                expected = clocks[drive][side] - goals[side]
                actual = errors[side]
                if not math.isclose(actual, expected, rel_tol=0, abs_tol=VOLTAGE_ALLOWANCE):
                    problems.append((drive, pin, expected, actual))
        return problems

    def assert_clean_pin_errors(self, report, clocks):
        problems = self.pin_disagreements(report, clocks)
        if problems:
            self.fail('\n'.join(f'drive {drive:g} V, {pin}: expected {expected:+.17g} V, '
                                f'found {actual:+.17g} V'
                                for drive, pin, expected, actual in problems))

    def test_report_pin_errors(self):
        report, clocks, _ = self.acquire_report()
        states = report['loaded_states']
        reversed_pins = [with_pin_errors(state, dict(reversed(state['deviations']['termination_V'].items())))
                         for state in states]
        for ordered in (states, list(reversed(states)), reversed_pins):
            self.assert_clean_pin_errors({**report, 'loaded_states': ordered}, clocks)

    def test_pin_error_faults_and_restoration(self):
        clean, clean_clocks, clean_points = self.acquire_report()
        self.assert_clean_pin_errors(clean, clean_clocks)
        clean_errors = {state['held_input_V']: state['deviations']['termination_V']
                        for state in clean['loaded_states']}

        def fixed_goals(drive, point):
            return {side: point[f'v(clk_{side})'] - goal for side, goal in PIN_GOALS[0].items()}

        def pad_voltage(drive, point):
            return {'plus': point['v(pad_plus)'] - PIN_GOALS[0]['plus']} if drive == 0 else {}

        for fault, expected in (
            (fixed_goals, [
                (1, 'CLK+', -0.021112, -0.421112),
                (1, 'CLK-', -0.064025, +0.335975),
            ]),
            (pad_voltage, [(0, 'CLK+', -0.064025, -0.063335)]),
        ):
            with self.subTest(fault=fault.__name__):
                report, clocks, points = self.acquire_report(pin_error_overrides=fault)
                self.assertEqual(points, clean_points)
                self.assertEqual(clocks, clean_clocks)
                problems = self.pin_disagreements(report, clocks)
                self.assertEqual([item[:2] for item in problems], [item[:2] for item in expected],
                                 f'(drive V, pin, expected V, actual V): {problems}')
                for (drive, pin, want, actual), (_, _, known_want, known_actual) in zip(
                        problems, expected, strict=True):
                    message = f'drive {drive:g} V, {pin}: expected {want:+.17g} V, found {actual:+.17g} V'
                    self.assertAlmostEqual(want, known_want, delta=VOLTAGE_ALLOWANCE, msg=message)
                    self.assertAlmostEqual(actual, known_actual, delta=VOLTAGE_ALLOWANCE, msg=message)
                self.assertEqual(self.arm_supply.report_disagreements(report, points), [])
                states = [with_pin_errors(state, clean_errors[state['held_input_V']])
                          for state in report['loaded_states']]
                self.assertEqual({**report, 'loaded_states': states}, clean)

        restored, clocks, points = self.acquire_report()
        self.assert_clean_pin_errors(restored, clocks)
        self.assertEqual(restored, clean)
        self.assertEqual(points, clean_points)

    def test_pin_errors_follow_shifted_observations(self):
        clean, clean_clocks, clean_points = self.acquire_report()
        shifted, clocks, points = self.acquire_report(shift_drive_zero=True)
        self.assert_clean_pin_errors(clean, clean_clocks)
        self.assert_clean_pin_errors(shifted, clocks)
        self.assertEqual(points, clean_points)
        for state in shifted['loaded_states']:
            drive = state['held_input_V']
            raw = clean_clocks[drive]
            self.assertAlmostEqual(state['differential_V'], raw['plus'] - raw['minus'],
                                   delta=VOLTAGE_ALLOWANCE, msg=f'drive {drive:g} V signed differential')
            for side, pin in PINS.items():
                expected_shift = .001 if drive == 0 else 0
                clean_error = raw[side] - PIN_GOALS[drive][side]
                actual = state['deviations']['termination_V'][side]
                self.assertAlmostEqual(actual - clean_error, expected_shift, delta=VOLTAGE_ALLOWANCE,
                                       msg=f'drive {drive:g} V, {pin} error change')
