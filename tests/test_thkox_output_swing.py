# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the loaded IO swing across the termination in both held states."""
from collections import Counter
from contextlib import nullcontext
from math import isclose, ulp
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


DRIVES = (0, 1)
TERMINATION_OHM = 100
GOAL_V = 0.800
SWING = 'differential_swing_V'
GOAL = 'goal_V'
DEVIATION = 'deviation_V'
# Allow a few rounding steps at the scale of the original CLK voltages.
ROUND_OFF_V = 4 * ulp(1.0)


def swing_disagreements(report, currents):
    # The meter is positive from CLK+ to CLK−.
    swing = TERMINATION_OHM * (currents[0] - currents[1])
    expected = {SWING: swing, GOAL: GOAL_V, DEVIATION: swing - GOAL_V}
    return {
        field: f'{field}: expected {wanted:+.17g} V, found {report[field]:+.17g} V'
        for field, wanted in expected.items()
        if not isclose(report[field], wanted, rel_tol=0, abs_tol=ROUND_OFF_V)
    }


@unittest.skipUnless(kit_version() >= (1, 2), 'loaded IO swing requires kit 1.2')
class ThickOxideOutputSwingTests(unittest.TestCase):
    def acquire_report(self, pad_drives=()):
        from checks.models.thkox import loaded
        from tests.test_thkox_arm_supply import ThickOxideArmSupplyTests

        fixture = ThickOxideArmSupplyTests()
        fixture.setUp()
        observations = []
        output_state = loaded.output_state
        output_pair = loaded.output_pair

        def capture(circuit, point, drive, ranges, rows, audit):
            observations.append((drive, point['i(vr100)']))
            return output_state(circuit, point, drive, ranges, rows, audit)

        def pad_pair(audit, states):
            copies = [dict(state) for state in states]
            for state in copies:
                if state['held_input_V'] in pad_drives:
                    state['differential_V'] = state['differential_pad_V']
            return output_pair(audit, copies)

        pair_patch = patch.object(loaded, 'output_pair', pad_pair) if pad_drives else nullcontext()
        with patch.object(loaded, 'output_state', capture), pair_patch:
            report, _ = fixture.report_observations()

        self.assertEqual(Counter(drive for drive, _ in observations), Counter(DRIVES),
                         'raw termination observations by held drive')
        self.assertEqual(Counter(state['held_input_V'] for state in report['loaded_states']), Counter(DRIVES),
                         'reported states by held drive')
        return report, dict(observations)

    def assert_swing_disagreements(self, report, currents, fields):
        problems = swing_disagreements(report, currents)
        self.assertEqual(tuple(problems), fields, '\n'.join(problems.values()))

    def test_report_uses_both_termination_currents(self):
        clean, currents = self.acquire_report()
        self.assertGreater(currents[0], 0)
        self.assertLess(currents[1], 0)
        self.assert_swing_disagreements(clean, currents, ())

        for drives, swing, deviation in [
            ((0,), 0.715555, -0.084445),
            ((1,), 0.715555, -0.084445),
            (DRIVES, 0.716936, -0.083064),
        ]:
            with self.subTest(pad_drives=drives):
                report, observed = self.acquire_report(drives)
                self.assertEqual(observed, currents)
                self.assertEqual(report['loaded_states'], clean['loaded_states'])
                self.assert_swing_disagreements(report, observed, (SWING, DEVIATION))
                self.assertAlmostEqual(report[SWING], swing, delta=ROUND_OFF_V, msg=SWING)
                self.assertAlmostEqual(report[DEVIATION], deviation, delta=ROUND_OFF_V, msg=DEVIATION)

        restored, observed = self.acquire_report()
        self.assert_swing_disagreements(restored, observed, ())
        self.assertEqual(observed, currents)
        self.assertEqual(restored, clean)

    def test_goal_and_deviation_are_compared_independently(self):
        report, currents = self.acquire_report()
        for field in (GOAL, DEVIATION):
            with self.subTest(field=field):
                altered = {**report, field: report[field] + 0.001}
                self.assert_swing_disagreements(altered, currents, (field,))
        self.assert_swing_disagreements(report, currents, ())

    def test_pair_uses_both_signed_differentials_in_either_order(self):
        from checks.models.thkox import loaded

        currents = {0: +3.57087e-3, 1: -3.50000e-3}
        positive = dict(state='positive', differential_V=+0.357087)
        negative = dict(state='negative', differential_V=-0.350000)
        for states in ([positive, negative], [negative, positive]):
            with self.subTest(first=states[0]['state']):
                audit = loaded.Audit()
                report = loaded.output_pair(audit, states)
                self.assertEqual(audit.failures, [])
                self.assert_swing_disagreements(report, currents, ())

                doubled = {**report, SWING: 2 * positive['differential_V']}
                self.assert_swing_disagreements(doubled, currents, (SWING,))
