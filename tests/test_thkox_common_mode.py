# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the loaded termination mean against the two signed pad-arm currents."""
from math import isclose, ulp
import unittest

from generators.klayout.release import kit_version


SIDES = ('plus', 'minus')
ARM_OHM = 500
GOAL_V = 0.850
MEAN = 'termination_mean_V'
DEVIATION = f'deviations.{MEAN}'
ROUND_OFF_V = 4 * ulp(1.0)


def mean_comparisons(point, state):
    # Equal series resistances and opposite currents cancel the two board drops.
    # Positive arm currents flow from the pads toward the observed arm node.
    mean = point['v(arm)'] + ARM_OHM * (point['i(vrarm_plus)'] + point['i(vrarm_minus)']) / 2
    return {
        MEAN: (state[MEAN], mean),
        DEVIATION: (state['deviations'][MEAN], mean - GOAL_V),
    }


@unittest.skipUnless(kit_version() >= (1, 2), 'loaded IO common mode requires kit 1.2')
class ThickOxideCommonModeTests(unittest.TestCase):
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
        cls.outputs = {}
        for drive in (0, 1):
            circuit = loaded_bench.output_circuit([], balanced.contracts, drive)
            point = balanced.output_point(circuit, drive)
            high, low = SIDES[::-1] if drive else SIDES
            # Match the pad mean while retaining the inherited 0.357087 V difference.
            point[f'v(clk_{high})'] = 0.9859745
            point[f'v(clk_{low})'] = 0.6288875
            cls.outputs[drive] = circuit, point

    def score(self, points):
        from checks.models.thkox import loaded

        states = {}
        for drive, point in points.items():
            circuit, _ = self.outputs[drive]
            for section in ('rloop', 'rline_in', 'rline_out'):
                plus, minus = (point[f'i(v{section}_{side})'] for side in SIDES)
                label = f'drive {drive}, {section}: {plus:+.9g} A, {minus:+.9g} A'
                self.assertGreater((-1)**drive * plus, 0, label)
                self.assertEqual(plus, -minus, label)
            audit = loaded.Audit()
            state = loaded.output_state(circuit, point, drive, self.ranges, self.rows, audit)
            self.assertEqual(audit.failures, [], f'drive {drive}, loaded audit: {audit.failures}')
            self.assertEqual(state['held_input_V'], drive)
            states[drive] = state
        return states

    def assert_mean_disagreements(self, drive, point, state, expected):
        comparisons = mean_comparisons(point, state)
        details = '\n'.join(
            f'drive {drive}, {field}: observed {observed:+.17g} V, reconstructed {wanted:+.17g} V'
            for field, (observed, wanted) in comparisons.items()
        )
        residuals = {field: observed - wanted for field, (observed, wanted) in comparisons.items()
                     if not isclose(observed, wanted, rel_tol=0, abs_tol=ROUND_OFF_V)}
        self.assertEqual(residuals.keys(), expected.keys(), details)
        for field, delta in expected.items():
            self.assertAlmostEqual(residuals[field], delta, delta=ROUND_OFF_V, msg=details)

    def test_mean_and_deviation(self):
        points = {drive: point for drive, (_, point) in self.outputs.items()}
        for drive, state in self.score(points).items():
            with self.subTest(drive=drive):
                self.assert_mean_disagreements(drive, points[drive], state, {})

    def test_paired_clk_shift(self):
        from checks.models.thkox import loaded_bench
        from tests.test_thkox_arm_supply import ThickOxideArmSupplyTests

        points = {drive: point for drive, (_, point) in self.outputs.items()}
        shift = 0.050
        for changed in points:
            with self.subTest(shifted_drive=changed):
                shifted = dict(points[changed])
                for side in SIDES:
                    shifted[f'v(clk_{side})'] += shift
                observed = {**points, changed: shifted}
                states = self.score(observed)
                report = dict(project_goals=loaded_bench.BoardPath().goal(), loaded_states=list(states.values()))
                self.assertEqual(ThickOxideArmSupplyTests().report_disagreements(report, observed), [])
                for drive, state in states.items():
                    current = state['termination_current']
                    signed = points[drive]['i(vr100)']
                    self.assertGreater((-1)**drive * signed, 0, f'drive {drive}, signed termination current')
                    self.assertEqual(current['measured_A'], signed)
                    self.assertAlmostEqual(current['calculated_A'], signed, delta=4 * ulp(0.01),
                                           msg=f'drive {drive}, signed termination current')
                    expected = {MEAN: shift, DEVIATION: shift} if drive == changed else {}
                    self.assert_mean_disagreements(drive, observed[drive], state, expected)
            with self.subTest(restored_drive=changed):
                for drive, state in self.score(points).items():
                    self.assert_mean_disagreements(drive, points[drive], state, {})

    def test_observed_arm_translation(self):
        points = {drive: point for drive, (_, point) in self.outputs.items()}
        baseline = self.score(points)
        shift = 0.001
        nodes = {'arm', *(f'{node}_{side}' for node in ('pad', 'land', 'line', 'clk') for side in SIDES)}
        for drive, (circuit, point) in self.outputs.items():
            with self.subTest(drive=drive):
                shifted = {**point, **{f'v({node})': point[f'v({node})'] + shift for node in nodes}}
                for bank in circuit.banks.values():
                    for pin, net in zip(bank.pins.values(), bank.nets, strict=True):
                        if net in nodes:
                            shifted[f'v({pin})'] = shifted[f'v({net})']
                state = self.score({drive: shifted})[drive]
                self.assert_mean_disagreements(drive, shifted, state, {})
                before = mean_comparisons(point, baseline[drive])
                for field, (_, reconstructed) in mean_comparisons(shifted, state).items():
                    self.assertAlmostEqual(reconstructed - before[field][1], shift, delta=ROUND_OFF_V,
                                           msg=f'drive {drive}, {field}: arm voltage translation')
