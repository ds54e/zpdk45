# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure-Python measurements and failure detection for the SRAM bit bench."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from examples.sram.bit.bench import control_detected, margin_errors
from examples.sram.bit.measure import (
    functional_errors, load_samples, readback, static_noise_margin, stored_bit, write_trip,
)


class SramMeasurements(unittest.TestCase):
    def test_butterfly_square_uses_both_lobes(self):
        vin = [0, .25, .5, .75, 1]
        left, right = [1, 1, 0, 0, 0], [1, 1, 1, 0, 0]
        self.assertEqual(static_noise_margin(vin, left, right), (.25, .5))
        self.assertEqual(static_noise_margin(vin, right, left), (.5, .25))
        # The transfer curves intersect between samples and stay inside the rails.
        offset_left, offset_right = [.99, .99, .5, .01, .01], [.98, .98, .5, .02, .02]
        for lobe in static_noise_margin(vin, offset_left, offset_right):
            self.assertGreater(lobe, .23)
            self.assertLess(lobe, .25)

    def test_butterfly_without_two_lobes_has_zero_margin(self):
        vin = [0, .25, .5, .75, 1]
        inverter = [1, .75, .5, .25, 0]
        self.assertEqual(static_noise_margin(vin, inverter, inverter), (0, 0))

    def test_butterfly_rejects_transfer_curve_folded_along_diagonal(self):
        vin = [0, .25, .5, .75, 1]
        inverter = [1, .75, .5, .25, 0]
        folded = [1, .5, .85, .15, 0]
        with self.assertRaisesRegex(ValueError, "VTC folds along the square diagonal"):
            static_noise_margin(vin, folded, inverter)

    def test_write_trip_interpolation_and_invalid_sweeps(self):
        drive = [.9, .3, .2, 0]
        self.assertAlmostEqual(write_trip(drive, [.8, .6, .2, .1], [.1, .5, .5, .8]), .275)
        self.assertIsNone(write_trip(drive, [.8, .7, .6, .5], [.1, .2, .3, .4]))
        with self.assertRaisesRegex(ValueError, "start"):
            write_trip(drive, [.1, .2, .3, .4], [.8, .7, .6, .5])
        with self.assertRaisesRegex(ValueError, "returned"):
            write_trip(drive, [.8, .2, .8, .2], [.1, .7, .2, .8])

    def test_wrdata_requires_correct_axis_finite_data_and_complete_range(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "data"
            path.write_text("v-sweep v(q)\n1 0\n0.5 .4\n0 1\n")
            self.assertEqual(load_samples(path, "v-sweep", ("v(q)",), 1, 0),
                             ((1., .5, 0.), {"v(q)": (0., .4, 1.)}))
            for text in ("time v(q)\n1 0\n0 1\n", "v-sweep v(q)\n1 0\n0 nan\n",
                         "v-sweep v(q)\n1 0\n.5 1\n", "v-sweep v(q)\n1 0\n1 .4\n0 1\n"):
                with self.subTest(text=text), self.assertRaises(ValueError):
                    path.write_text(text)
                    load_samples(path, "v-sweep", ("v(q)",), 1, 0)


class SramReadback(unittest.TestCase):
    def measure(self, q, bl, qb=None):
        time = (0, 95, 250, 295, 325, 375, 400, 500)
        if qb is None:
            qb = [1 - value for value in q]
        nodes = {"v(q)": q, "v(qb)": qb, "v(bl)": bl, "v(blb)": [.9] * len(time)}
        return readback(time, nodes, 1, (100, 150), (300, 400), 50)

    def test_stored_one_is_rejected_with_qb_at_half_supply(self):
        self.assertIsNone(stored_bit(q=1, qb=.5, supply=1))

    def test_write_hold_and_read_in_both_directions(self):
        for bit in (0, 1):
            with self.subTest(bit=bit):
                q = [1, 1, 0, 0, .2, .2, .2, 0]
                bl = [.9, .9, .9, .9, .8, .7, .65, .65]
                if bit:
                    q = [1 - value for value in q]
                    bl = [1.8 - value for value in bl]
                result = self.measure(q, bl)
                self.assertEqual(functional_errors(bit, result), [])
                self.assertAlmostEqual(result["bl_minus_blb_v"], .15 * (1 if bit else -1))
                self.assertAlmostEqual(result["min_read_node_separation_v"], .6)

    def test_word_line_off_leaves_the_other_bit_and_fails_readback(self):
        result = self.measure([1] * 8, [1] * 8)
        self.assertIn("readback after write 0 returned the wrong bit", functional_errors(0, result))
        self.assertTrue(control_detected("missed_write", result))
        self.assertFalse(control_detected("weak_pull_down", result))

    def test_weakened_pull_down_flips_during_read(self):
        bl = [.9, .9, .9, .9, .8, .8, .8, .8]
        flipped = self.measure([1, 1, 0, 0, .2, .9, 1, 1], bl)
        recovered = self.measure([1, 1, 0, 0, .2, .9, 0, 0], bl)
        for result in (flipped, recovered):
            self.assertIn("read after write 0 disturbed the stored state", functional_errors(0, result))
            self.assertLess(result["min_read_node_separation_v"], 0)
        self.assertTrue(control_detected("weak_pull_down", flipped))
        self.assertFalse(control_detected("weak_pull_down", recovered))

    def test_hold_checks_rail_levels_and_margin_checks_use_smaller_lobe(self):
        result = self.measure([1, 1, 0, .3, .2, .2, .2, 0], [.8] * 8)
        self.assertIn("hold after write 0 lost rail separation", functional_errors(0, result))
        self.assertEqual(margin_errors({"0": result}, {"read": (.22, .03)}, {"0": .2}),
                         ["read_snm is 30.0 mV, below 50 mV"])
