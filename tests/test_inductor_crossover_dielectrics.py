# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare crossover solver dielectrics and mesh interfaces with the stack."""
from bisect import bisect_left
from collections import Counter
from itertools import pairwise
import json
from math import isfinite
from types import SimpleNamespace
from typing import NamedTuple
import unittest
from unittest.mock import patch

from generators.klayout.release import ROOT, kit_version


PLANES = ('substrate', 'metal8')
TRACES = ('metal9', 'metal10')


class Case(NamedTuple):
    plane: str
    width_nm: int
    finite_trace: str
    resolution: int
    extent: int


def permittivity_at(bands, z):
    return next((epsilon for low, high, epsilon in bands if low <= z < high), None)


def dielectric_issue(y, bands, stack_bands):
    top = y[-1]
    low, stack_top, epsilon = stack_bands[-1]
    if top < stack_top:
        return (f'z interval [{top:g}, {stack_top:g}] nm: '
                f'expected eps_r={epsilon:g}, observed no mesh coverage')
    expected = (*stack_bands[:-1], (low, top, epsilon))

    previous = y[0]
    if previous != expected[0][0]:
        return (f'bottom interface: expected z={expected[0][0]:g} nm with '
                f'eps_r={expected[0][2]:g}, observed z={previous:g} nm with '
                f'eps_r={permittivity_at(bands, previous)}')
    for low, high, epsilon in bands:
        if not previous == low < high <= top or not isfinite(epsilon) or epsilon <= 0:
            return (f'z interval [{low:g}, {high:g}] nm: expected a positive band '
                    f'starting at {previous:g} nm with eps_r={permittivity_at(expected, low)}, '
                    f'observed eps_r={epsilon:g}')
        previous = high
    if previous != top:
        return (f'z interval [{previous:g}, {top:g}] nm: '
                f'expected eps_r={permittivity_at(expected, previous)}, observed no band')

    # Compare on the union of endpoints so equal-material subdivisions are harmless.
    cuts = sorted({z for low, high, _ in (*expected, *bands) for z in (low, high)})
    for low, high in pairwise(cuts):
        wanted = permittivity_at(expected, low)
        observed = permittivity_at(bands, low)
        if observed != wanted:
            return (f'z interval [{low:g}, {high:g}] nm: '
                    f'expected eps_r={wanted:g}, observed eps_r={observed:g}')

    for (_, interface, below), (_, _, above) in pairwise(bands):
        if below != above and interface not in y:
            index = bisect_left(y, interface)
            return (f'missing mesh interface at z={interface:g} nm: '
                    f'expected eps_r={below:g} -> {above:g} at a mesh knot, '
                    f'observed eps_r={below:g} -> {above:g} inside mesh interval '
                    f'[{y[index - 1]:g}, {y[index]:g}] nm')
    return None


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class CrossoverDielectrics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import numpy as np

        from checks.pex.stack_reference import dimensions
        from examples.inductor.capacitance import coupons
        from generators.pex.coefficients import Coefficients

        cls.coupons = coupons
        cls.stack = json.loads((ROOT / 'tech/stack.json').read_text())
        cls.stack_bands = {plane: dimensions(cls.stack, 'metal10', plane, 'open')[3]
                           for plane in PLANES}
        cls.environments = Coefficients()
        rules = {row['id']: row for row in json.loads((ROOT / 'tech/rules.json').read_text())['rules']}
        cls.widths = [{trace: coupons.dimensions(rules, trace, multiplier)[0] for trace in TRACES}
                      for multiplier in (1, 2)]
        cls.solution = SimpleNamespace(
            terminals=('lower', 'metal10', 'metal9'),
            matrix_F_per_m=1e-9 * np.array([[2, -1, -1], [-1, 2, -1], [-1, -1, 2]]),
        )

    def capture(self, fault_plane=None, fault=None):
        coupons = self.coupons
        calls = []
        refinement = None

        class MeshSettings:
            def __iter__(self):
                # Observe each production setting as convergence takes it for a solve.
                nonlocal refinement
                for mesh in coupons.MESHES:
                    refinement = mesh['resolution'], mesh['extent']
                    yield mesh

        def solve(x, y, rectangles, dielectrics, boundaries):
            self.assertEqual(boundaries, {'bottom': 'lower'})
            finite, = [r for r in rectangles if (r.left, r.right) != (x[0], x[-1])]
            case = Case(plane, finite.right - finite.left, finite.terminal, *refinement)
            bands = tuple(dielectrics)
            # Only the selected vertical axis or bands can change in a control.
            if plane == fault_plane:
                y, bands = fault(y, bands)
            calls.append((case, y, bands))
            return self.solution

        with patch.object(coupons, 'solve', new=solve):
            for plane in PLANES:
                for widths in self.widths:
                    coupons.crossover_coupons(
                        self.stack, self.environments, plane, widths, meshes=MeshSettings())

        self.assertEqual(len(calls), 24)
        self.assertEqual(Counter(case.plane for case, _, _ in calls), dict.fromkeys(PLANES, 12))
        expected_cases = {
            Case(plane, widths[trace], trace, mesh['resolution'], mesh['extent'])
            for plane in PLANES for widths in self.widths for trace in TRACES
            for mesh in coupons.MESHES
        }
        self.assertEqual(Counter(case for case, _, _ in calls), dict.fromkeys(expected_cases, 1))
        return {case: dielectric_issue(y, bands, self.stack_bands[case.plane])
                for case, y, bands in calls}

    def assert_intact(self, issues):
        for case, issue in issues.items():
            with self.subTest(case=case):
                self.assertIsNone(issue)

    def check_fault(self, plane, fault, diagnosis):
        issues = self.capture(plane, fault)
        detected = {case: issue for case, issue in issues.items() if issue is not None}
        self.assertEqual(len(detected), 12, detected)
        self.assertEqual(detected.keys(), {case for case in issues if case.plane == plane}, detected)
        for case, issue in detected.items():
            with self.subTest(case=case):
                self.assertIn(diagnosis, issue)
        self.assert_intact(self.capture())

    def test_dielectrics_match_stack_at_solve(self):
        self.assert_intact(self.capture())

    def test_substrate_requires_field_oxide(self):
        low, high, oxide = self.stack_bands['substrate'][0]
        upper = self.stack_bands['substrate'][-1][2]

        def flatten(y, bands):
            return y, ((y[0], y[-1], upper),)

        self.check_fault('substrate', flatten,
                         f'z interval [{low:g}, {high:g}] nm: '
                         f'expected eps_r={oxide:g}, observed eps_r={upper:g}')

    def test_metal8_excludes_field_oxide(self):
        basal_band = self.stack_bands['substrate'][0]
        low, high, oxide = basal_band
        upper = self.stack_bands['metal8'][0][2]

        def insert(y, bands):
            return y, (basal_band, *((max(a, high), b, eps) for a, b, eps in bands if b > high))

        self.check_fault('metal8', insert,
                         f'z interval [{low:g}, {high:g}] nm: '
                         f'expected eps_r={upper:g}, observed eps_r={oxide:g}')

    def test_oxide_interface_requires_mesh_knot(self):
        _, interface, _ = self.stack_bands['substrate'][0]

        def displace(y, bands):
            index = bisect_left(y, interface)
            self.assertEqual(y[index], interface)
            shifted = y.copy()
            shifted[index] = (y[index] + y[index + 1]) / 2
            return shifted, bands

        self.check_fault('substrate', displace, f'missing mesh interface at z={interface:g} nm')

    def test_uniform_band_can_be_split(self):
        def split(y, bands):
            low, high, epsilon = bands[0]
            knot = y[bisect_left(y, (low + high) / 2)]
            self.assertLess(low, knot)
            self.assertLess(knot, high)
            return y, ((low, knot, epsilon), (knot, high, epsilon), *bands[1:])

        self.assert_intact(self.capture('metal8', split))
