# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check bit-cell butterfly geometry, read validity and installed releases."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.status_inputs import installed_digest
from examples.sram.bit import bench, measure
from generators.klayout import pdk
from generators.sram import v45_sram_kib as kib


class ButterflyTests(unittest.TestCase):
    def test_touch_is_not_a_crossing(self):
        vin = [0, .35, .49, .85, .96]
        curve = [.96, .85, .49, .35, 0]
        line = [.98 - x for x in vin]
        for left, right in ((curve, line), (line, curve)):
            with self.subTest(left=left):
                self.assertEqual(measure.static_noise_margin(vin, left, right), (0, 0))

    def test_square_sizes_and_lobe_count(self):
        # The right curve has x+y = 1. Each offset is a signed diagonal
        # gap in units of 1/32 V, so its square side is |offset|/64 V.
        vin = [i / 8 for i in range(9)]
        right = [1 - x for x in vin]
        for offsets, expected in (
                ((0, 1, 2, 1, 0, -1, -2, -1, 0), (2/64, 2/64)),
                ((0, 1, 3, 1, 0, -1, -2, -1, 0), (3/64, 2/64)),
                ((-1, 1, 2, 1, -1, -2, -1, -1, 1), (2/64, 2/64)),
                ((-1, 1, 2, 1, -1, -3, -1, -1, 1), (2/64, 3/64)),
                ((0, 1, 2, 1, 1, 1, 2, 1, 0), (0, 0)),
                ((0, 1, 0, -1, 0, 1, 2, 1, 0), (0, 0))):
            left = [y + offset / 32 for y, offset in zip(right, offsets)]
            with self.subTest(offsets=offsets):
                self.assertEqual(measure.static_noise_margin(vin, left, right), expected)
                self.assertEqual(measure.static_noise_margin(vin, right, left), expected[::-1])

    def test_kib_observations_reject_touching_read_curves(self):
        # Feed the full DC reader and margin gate, isolating transient timing.
        def traces(touch):
            rows = [' '.join(('v-sweep', *kib.DC))]
            for i in range(1001):
                x = i / 1000
                gap = min(x, abs(.5 - x), 1 - x) / 2
                left = 1 - x + (gap if touch or x < .5 else -gap)
                rows.append(f'{x} {left} {1 - x} -1e-9 -1e-9 0 1')
            return {'dc.dat': '\n'.join(rows).encode(), 'bit0.dat': b'', 'bit1.dat': b''}

        with patch.object(kib, 'timing', return_value={}):
            self.assertEqual(kib.observations('64x16', traces(False))['rsnm_mv'], 62.5)
            with self.assertRaisesRegex(ValueError, 'Invalid read SNM'):
                kib.observations('64x16', traces(True))


class ReadbackTests(unittest.TestCase):
    @staticmethod
    def read(q, qb, delta):
        times = [0, 195, 600, 795, 900, 1200]
        nodes = {'v(q)': [qb, qb, q, q, q, q], 'v(qb)': [q, q, qb, qb, qb, qb],
                 'v(bl)': [max(delta, 0)] * len(times), 'v(blb)': [max(-delta, 0)] * len(times)}
        return measure.readback(times, nodes, 1, kib.WRITE, kib.READ, bench.SENSE_DELAY_PS)

    def test_midrail_has_no_signed_separation(self):
        row = self.read(.45, .55, -.1)
        self.assertIsNone(row['held_bit'])
        self.assertIsNone(row['min_read_node_separation_v'])
        self.assertIs(row['read_retained'], False)
        self.assertIn('read after write 0 disturbed the stored state', measure.functional_errors(0, row))
        self.assertFalse(bench.control_detected('weak_pull_down', row))

    def test_sense_floor_and_both_polarities(self):
        for bit in (0, 1):
            for magnitude in (0, 1e-15, .999e-3, 1e-3, bench.LIMITS_V['read_delta'], .1):
                delta = (2 * bit - 1) * magnitude
                with self.subTest(bit=bit, delta=delta):
                    row = self.read(bit, 1 - bit, delta)
                    self.assertEqual(row['bl_minus_blb_v'], delta)
                    self.assertEqual(row['min_read_node_separation_v'], 1)
                    self.assertIs(row['read_retained'], True)
                    self.assertEqual(row['sensed_bit'], bit if magnitude >= 1e-3 else None)
                    errors = measure.functional_errors(bit, row)
                    self.assertEqual(errors, [f'readback after write {bit} returned the wrong bit']
                                     if magnitude < 1e-3 else [])


class InstallationTests(unittest.TestCase):
    def test_frozen_installations(self):
        build = kib.ROOT / 'build'
        build.mkdir(exist_ok=True)
        for version, expected in (
                ((4, 5), 'c86a7f8c76bc11932219d19212601df665ec1c3add4d13ca07d7e26cb6709d20'),
                ((5, 0), 'bcba925f824c351981d0d896b733d5045dbce717d12fd124b9783b653c9164a1'),
                ((5, 5), 'f3332dc43b71cbade44d756f3f1617df224464a7cf038016ccfd8bd3bb7223cb')):
            with self.subTest(version=version), TemporaryDirectory(dir=build) as work:
                kit = pdk.build(Path(work) / 'kit', selected=version)
                self.assertEqual(installed_digest(kit), expected)
