# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent spatial quadratures and fault controls for uniform rectangular bars."""

from dataclasses import replace
import math
import unittest
from unittest.mock import patch

import numpy as np

from generators.inductor import segments as model
from tests.test_inductor_filaments import AGREEMENT_TOL, FINE_REFERENCE, _loop, _spiral, _split


def _spatial_gauss(first, second):
    """Direct six-coordinate Neumann quadrature for two separated x-directed bars."""
    nodes, weights = np.polynomial.legendre.leggauss(10)
    weights = weights / 2
    point_weights = (weights[:, None, None] * weights[None, :, None] * weights).ravel()

    def coordinates(bar):
        x = bar.start_m[0] + bar.length_m * (nodes + 1) / 2
        y = bar.start_m[1] + bar.width_m * nodes / 2
        z = bar.z_m + bar.thickness_m * nodes / 2
        return [grid.ravel() for grid in np.meshgrid(x, y, z, indexing="ij")]

    separation_squared = sum(np.subtract.outer(a, b)**2
                             for a, b in zip(coordinates(first), coordinates(second)))
    mean = np.sum(np.multiply.outer(point_weights, point_weights) / np.sqrt(separation_squared))
    return 1e-7 * first.length_m * second.length_m * mean


def _centreline_mutual(first, second):
    """Line-current fault for the square loop and its bisected sides.

    At transverse distance s integrate 1/hypot(x-y,s) twice. The even
    second primitive is u*asinh(u/s)-hypot(u,s), or |u|*log(|u|) for
    collinear disjoint pieces. Directed endpoints supply the current sign.
    """
    axis = first.axis
    if axis != second.axis:
        return 0.0
    s = math.hypot(first.start_m[1 - axis] - second.start_m[1 - axis], first.z_m - second.z_m)

    def primitive(u):
        if s:
            return u * math.asinh(u / s) - math.hypot(u, s)
        return abs(u) * math.log(abs(u)) if u else 0.0

    a, b = first.start_m[axis], first.end_m[axis]
    c, d = second.start_m[axis], second.end_m[axis]
    return 1e-7 * math.fsum((primitive(b - c), primitive(a - d),
                                -primitive(a - c), -primitive(b - d)))


class BarMutualTests(unittest.TestCase):
    def test_mutual_diagonal_against_self_quadrature(self):
        for length, width, thickness in ((1, 1, 1), (10, 3, 1), (1, 1e-12, 2e-12),
                                         (1, 1e-300, 2e-300)):
            bar = model.Segment((0, 0), (length, 0), 0, width, thickness)
            with self.subTest(bar=bar):
                diagonal = model.self_inductance_h(bar)
                self.assertAlmostEqual(model.mutual_inductance_h(bar, bar) / diagonal, 1, places=12)
                reverse = replace(bar, start_m=bar.end_m, end_m=bar.start_m)
                self.assertAlmostEqual(model.mutual_inductance_h(bar, reverse) / diagonal,
                                       -1, places=12)

    def test_touching_and_nearly_touching_faces_against_sector_quadrature(self):
        # Along one coordinate let E(h) be the unnormalized double integral
        # on [0,h] with all other coordinates unchanged. Subtracting intervals
        # at each end leaves 2*M = E(2*h+g) - 2*E(h+g) + E(g) for equal
        # lengths h and gap g. Use the independent spatial-sector self quadrature.
        for width in (0.25, 1e-12):
            first = model.Segment((0, 0), (1, 0), 0, width, width / 2)
            for along_length in (False, True):
                side = first.length_m if along_length else width

                def energy(h):
                    if h == 0:
                        return 0
                    if along_length:
                        return model.self_inductance_h(replace(first, end_m=(h, 0)))
                    # Undo the width normalization for both sections, in
                    # units of the original width, before subtracting intervals.
                    return (h / width)**2 * model.self_inductance_h(replace(first, width_m=h))

                for gap in (0.0, side * 1e-10):
                    x, y = (side + gap, 0) if along_length else (0, side + gap)
                    second = replace(first, start_m=(x, y), end_m=(x + first.length_m, y))
                    reference = (energy(2 * side + gap) - 2 * energy(side + gap) + energy(gap)) / 2
                    with self.subTest(width=width, along_length=along_length, gap=gap):
                        self.assertAlmostEqual(model.mutual_inductance_h(first, second) / reference,
                                               1, places=11)

    def test_unequal_offset_bars_against_direct_volume_quadrature(self):
        first = model.Segment((0, 0), (1, 0), 0, 0.5, 0.25)
        # In the second pair the axial endpoint differences coincide to
        # nearly machine precision. The integral still scales with both lengths.
        for length in (0.75, 2**-48):
            second = model.Segment((2, 0.5), (2 + length, 0.5), 0.25, 0.125, 0.5)
            reference = _spatial_gauss(first, second)
            for pair in ((first, second), (second, first)):
                with self.subTest(length=length, first=pair[0]):
                    self.assertAlmostEqual(model.mutual_inductance_h(*pair) / reference,
                                           1, places=12)

    def test_well_separated_bars_against_direct_volume_quadrature(self):
        first = model.Segment((0, 0), (1, 0), 0, 1e-12, 2e-12)
        second = replace(first, start_m=(2, 1), end_m=(3, 1))
        reference = _spatial_gauss(first, second)
        self.assertAlmostEqual(model.mutual_inductance_h(first, second) / reference,
                               1, places=12)

    def test_positive_gaussian_tail_against_direct_quadrature(self):
        # At q=1 both erf endpoints round to one. The upper endpoint is
        # beyond the clip, with a negligible contribution from x above 27.
        lo, width = 26.125, 1.0
        nodes, weights = np.polynomial.legendre.leggauss(32)
        offset = width * (nodes + 1) / 2
        reference = np.dot(weights, np.exp(-(lo + offset)**2)) / 2

        # Also cover a scale at which casting the unclipped endpoints to
        # double would overflow on platforms with extended precision.
        q = np.array([1, np.finfo(np.longdouble).max / 32], dtype=np.longdouble)
        with np.errstate(over="raise"):
            actual = model._gaussian_panel(q, lo, lo + width, width, ramp=False)
        self.assertAlmostEqual(actual[0] / reference, 1, places=12)
        self.assertEqual(actual[1], 0)

    def test_long_thin_bars_at_extreme_separation(self):
        first = model.Segment((0, 0), (1, 0), 0, 1e-150, 1e-150)
        second = replace(first, z_m=1e200)
        # R is constant to machine precision, so the two line integrals
        # contribute their lengths and the normalized section means are one.
        reference = 1e-7 * first.length_m * second.length_m / second.z_m
        self.assertAlmostEqual(model.mutual_inductance_h(first, second) / reference,
                               1, places=13)

    def test_centreline_mutual_fails_subdivision(self):
        loop = _loop()
        bisected = _split(loop, 2)
        def cut_error():
            return abs(model.inductance_h(bisected) / model.inductance_h(loop) - 1)

        self.assertLessEqual(cut_error(), 1e-9)
        with patch.object(model, "mutual_inductance_h", _centreline_mutual):
            self.assertGreater(cut_error(), 1e-9)

    def test_wrong_section_offset_fails_filament_comparison(self):
        path = _spiral(60, 12, 1.5, 2)
        reference = FINE_REFERENCE(path)
        self.assertLessEqual(abs(model.inductance_h(path) / reference - 1), AGREEMENT_TOL)
        offsets = model._transverse_offsets

        def doubled_offset(delta, p, r):
            return offsets(2 * delta, p, r)

        with patch.object(model, "_transverse_offsets", doubled_offset):
            self.assertGreater(abs(model.inductance_h(path) / reference - 1), AGREEMENT_TOL)
