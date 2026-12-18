# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check butterfly crossings and differential sensing in SRAM replay."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from examples.sram.bit import bench, measure
from generators.sram import kib_replay, v45_sram_kib


class ButterflyTests(unittest.TestCase):
    def test_touching_lobes_in_both_orientations(self):
        vin = [0.0, 0.35, 0.49, 0.85, 0.96]
        left = [0.96, 0.85, 0.49, 0.35, 0.0]
        right = [0.98 - x for x in vin]
        for a, b in ((left, right), (right, left)):
            with self.subTest(left=a):
                self.assertEqual(measure.static_noise_margin(vin, a, b), (0.0, 0.0))
                self.assertEqual(kib_replay.static_noise_margin(vin, a, b), (0.0, 0.0))

    def test_lobe_count_sign_and_order(self):
        # Binary fractions put the outer crossings exactly at the two endpoints.
        vin = [i / 8 for i in range(9)]
        right = [1 - x for x in vin]
        for offsets, expected in (
            ((0, 1, 1, 1, 1, 1, 1, 1, 0), (0, 0)),
            ((0, 1, 0, -1, 0, 1, 1, 1, 0), (0, 0)),
            ((0, 1, 1, 1, 0, 1, 1, 1, 0), (0, 0)),
            ((0, -1, -1, -1, 0, -1, -1, -1, 0), (0, 0)),
            ((0, 1, 2, 0, -1, -1, -1, -1, 0), (1 / 16, 1 / 32)),
            ((0, 1, 2, -1, -1, -1, -1, -1, 0), (1 / 16, 1 / 32)),
        ):
            with self.subTest(offsets=offsets):
                left = [y + offset / 16 for y, offset in zip(right, offsets)]
                self.assertEqual(kib_replay.static_noise_margin(vin, left, right), expected)

    def test_six_transistor_read_butterfly(self):
        with TemporaryDirectory() as work:
            vin, nodes = bench.simulate(bench.spice_command(), Path(work), 'tt', 'read',
                                        bench.butterfly(1, True), f'dc Vin 0 1 {bench.DC_STEP_V:g}',
                                        bench.STORAGE, 'v-sweep', 0, 1)
        curves = (vin, nodes['v(q)'], nodes['v(qb)'])
        margins = kib_replay.static_noise_margin(*curves)
        self.assertGreater(min(margins), 0)
        self.assertEqual(margins, measure.static_noise_margin(*curves))


class ReadbackTests(unittest.TestCase):
    @staticmethod
    def waveforms(delta, q=1.0, qb=0.0):
        times = [0, 200, 600, 795, 900, 1200]
        nodes = {'v(q)': [qb, qb, q, q, q, q], 'v(qb)': [q, q, qb, qb, qb, qb],
                 'v(bl)': [1, 1, 1, 1, max(delta, 0), 0],
                 'v(blb)': [1, 1, 1, 1, max(-delta, 0), 0]}
        return times, nodes, 1.0, v45_sram_kib.WRITE, v45_sram_kib.READ, bench.SENSE_DELAY_PS

    def test_midrail_has_no_separation(self):
        result = kib_replay.readback(*self.waveforms(-0.1, 0.45, 0.55))
        self.assertIsNone(result['held_bit'])
        self.assertIsNone(result['min_read_node_separation_v'])
        self.assertIs(result['read_retained'], False)

    def test_differential_threshold_and_valid_writes(self):
        for bit in (0, 1):
            for magnitude in (0.0, 1e-15, 0.999e-3, 1e-3, 1.001e-3):
                delta = (2 * bit - 1) * magnitude
                with self.subTest(delta=delta, bit=bit):
                    args = self.waveforms(delta, bit, 1 - bit)
                    result = kib_replay.readback(*args)
                    self.assertEqual(result['bl_minus_blb_v'], delta)
                    self.assertEqual(result['held_bit'], bit)
                    self.assertIs(result['read_retained'], True)
                    if magnitude < 1e-3:
                        self.assertIsNone(result['sensed_bit'])
                    else:
                        self.assertEqual(result['sensed_bit'], bit)
                        self.assertEqual(result, measure.readback(*args))

    def test_disturbance_during_read(self):
        args = self.waveforms(0.1)
        args[1]['v(q)'][4], args[1]['v(qb)'][4] = 0.25, 0.75
        result = kib_replay.readback(*args)
        self.assertEqual(result['post_read_bit'], 1)
        self.assertEqual(result['min_read_node_separation_v'], -0.5)
        self.assertIs(result['read_retained'], False)

    def test_configurable_threshold(self):
        args = self.waveforms(-0.5e-3)
        self.assertEqual(kib_replay.readback(*args, min_sense_v=0.5e-3)['sensed_bit'], 0)
        self.assertIsNone(kib_replay.readback(*args, min_sense_v=0.6e-3)['sensed_bit'])
        for threshold in (0, -1e-3, float('nan'), float('inf'), -float('inf')):
            with self.subTest(threshold=threshold), self.assertRaises(ValueError):
                kib_replay.readback(*args, min_sense_v=threshold)
