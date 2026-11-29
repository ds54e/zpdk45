# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the signed land voltage and goal deviation after both pad drops."""
from math import isclose, ulp
from re import escape
import unittest

from generators.klayout.release import kit_version


SIDES = ('plus', 'minus')
DRIVE_SIGNS = {0: 1, 1: -1}
HALF_LOOP_OHM = 0.140071 / 2
LAND_FIELD = 'differential_land_V'
LAND_DEVIATION = f'deviations.{LAND_FIELD}'
# Allow roundoff at the scale of the pad voltages and the two subtractions.
ROUND_OFF_V = 4 * ulp(1.0)


def land_drop(point, side):
    return HALF_LOOP_OHM * point[f'i(vrloop_{side})']


def land_disagreements(point, state, drive, goal):
    plus, minus = (point[f'v(pad_{side})'] - land_drop(point, side) for side in SIDES)
    expected = plus - minus
    comparisons = (
        (LAND_FIELD, state[LAND_FIELD], expected),
        (LAND_DEVIATION, state['deviations'][LAND_FIELD], expected - DRIVE_SIGNS[drive] * goal),
    )
    return [
        f'drive {drive} V, {field}: observed {observed:+.17g} V, expected {wanted:+.17g} V'
        for field, observed, wanted in comparisons
        if not isclose(observed, wanted, rel_tol=0, abs_tol=ROUND_OFF_V)
    ]


@unittest.skipUnless(kit_version() >= (1, 2), 'loaded IO land voltages require kit 1.2')
class ThickOxideLandVoltageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.models.thkox import loaded_bench
        from tests.test_thkox_loaded import LoadedThickOxideTests

        LoadedThickOxideTests.setUpClass()
        balanced = LoadedThickOxideTests()
        cls.ranges = balanced.ranges
        cls.rows = {(balanced.contracts[p]['name'], length): row
                    for p in 'np' for row in balanced.fits[p][3:5]
                    for length in row['condition']['L_nm']}
        cls.goal = loaded_bench.BoardPath().goal()[LAND_FIELD]
        cls.outputs = {}
        for drive, sign in DRIVE_SIGNS.items():
            circuit = loaded_bench.output_circuit([], balanced.contracts, drive)
            point = balanced.output_point(circuit, drive)
            # The inherited pad readings and 3.57087 mA give a 250.087665885 µV
            # drop from the high pad to its land and a rise at the low pad.
            high, low = SIDES if sign > 0 else SIDES[::-1]
            point[f'v(land_{high})'] = 0.986414912334115
            point[f'v(land_{low})'] = 0.628447087665885
            cls.outputs[drive] = circuit, point

    def score(self, circuit, point, drive):
        from checks.models.thkox import loaded

        audit = loaded.Audit()
        state = loaded.output_state(circuit, point, drive, self.ranges, self.rows, audit)
        self.assertEqual(audit.failures, [], f'drive {drive} V, loaded audit: {audit.failures}')
        self.assertEqual(state['held_input_V'], drive)
        return state

    def assert_land_faults(self, point, state, drive, fields):
        problems = land_disagreements(point, state, drive, self.goal)
        self.assertEqual(len(problems), len(fields), '\n'.join(problems))
        for field, problem in zip(fields, problems, strict=True):
            self.assertRegex(problem, rf'^drive {drive} V, {escape(field)}: '
                             r'observed [+-]\S+ V, expected [+-]\S+ V$')

    def test_land_voltage_and_deviation(self):
        for drive, (circuit, point) in self.outputs.items():
            with self.subTest(drive=drive):
                for side, side_sign in zip(SIDES, (1, -1), strict=True):
                    drop = point[f'v(pad_{side})'] - point[f'v(land_{side})']
                    self.assertGreater(DRIVE_SIGNS[drive] * side_sign * drop, 0, side)
                    self.assertAlmostEqual(drop, land_drop(point, side), delta=ROUND_OFF_V, msg=side)
                state = self.score(circuit, point, drive)
                problems = land_disagreements(point, state, drive, self.goal)
                self.assertEqual(problems, [], '\n'.join(problems))

    def test_pad_substitutions_are_detected(self):
        for drive, (circuit, point) in self.outputs.items():
            clean = self.score(circuit, point, drive)
            for sides in (('plus',), ('minus',), SIDES):
                with self.subTest(drive=drive, substituted_sides=sides):
                    damaged = {**point, **{f'v(land_{side})': point[f'v(pad_{side})'] for side in sides}}
                    state = self.score(circuit, damaged, drive)
                    self.assert_land_faults(damaged, state, drive, (LAND_FIELD, LAND_DEVIATION))
                    for field in ('pad_V', 'differential_pad_V', 'termination_V', 'termination_mean_V',
                                  'differential_V', 'termination_current'):
                        self.assertEqual(state[field], clean[field], field)
                    for field in ('differential_pad_V', 'termination_V', 'termination_mean_V',
                                  'differential_V', 'I_100_A'):
                        self.assertEqual(state['deviations'][field], clean['deviations'][field], field)
            with self.subTest(drive=drive, restored=True):
                restored = self.score(circuit, point, drive)
                problems = land_disagreements(point, restored, drive, self.goal)
                self.assertEqual(problems, [], '\n'.join(problems))

    def test_deviation_only_fault_is_detected(self):
        for drive, (circuit, point) in self.outputs.items():
            with self.subTest(drive=drive):
                clean = self.score(circuit, point, drive)
                deviations = dict(clean['deviations'])
                deviations[LAND_FIELD] += 0.0001
                damaged = dict(clean, deviations=deviations)
                self.assert_land_faults(point, damaged, drive, (LAND_DEVIATION,))
                problems = land_disagreements(point, clean, drive, self.goal)
                self.assertEqual(problems, [], '\n'.join(problems))
