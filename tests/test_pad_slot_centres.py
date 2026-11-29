# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Expected plate centres for all four slot directions on a rectangular die."""
from unittest import TestCase

from checks.top.pin_tests import expected_pad_centre
from generators.io.frame import Frame


class PadSlotCentres(TestCase):
    def test_rectangular_die(self):
        frame = Frame()
        die = (600000, 480000)  # Five by four IO pitches.
        left, bottom, right, top = frame.plate_box
        local_centre = (left + right)//2, (bottom + top)//2
        for side, slot, expected in (
            ('north', 0, (180000, 434000)),
            ('north', 1, (300000, 434000)),
            ('west', 0, (46000, 180000)),
            ('west', 1, (46000, 300000)),
            ('south', 0, (420000, 46000)),
            ('south', 1, (300000, 46000)),
            ('east', 0, (554000, 300000)),
            ('east', 1, (554000, 180000)),
        ):
            with self.subTest(side=side, slot=slot):
                self.assertEqual(expected_pad_centre(die, side, slot, frame.pitch, local_centre), expected)
