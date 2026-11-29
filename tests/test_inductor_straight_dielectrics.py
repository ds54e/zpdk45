# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the nominal straight pair's solver dielectrics with the stack."""
from collections import Counter
from functools import partial
from itertools import count
import json
from types import SimpleNamespace
from typing import NamedTuple
import unittest
from unittest.mock import patch

from generators.klayout.release import ROOT, kit_version


PLANES = ('substrate', 'metal9')
REFINEMENTS = ((24, 32), (48, 32), (48, 64))


class Case(NamedTuple):
    return_plane: str
    resolution: int
    extent: int


def pair_geometry(rectangles):
    left, right = sorted(rectangles, key=lambda rect: rect.left)
    return ((left.right - left.left, right.right - right.left), right.left - left.right,
            ((left.bottom, left.top), (right.bottom, right.top)))


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class StraightDielectrics(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        from checks.pex.stack_reference import dimensions
        from examples.inductor.capacitance import coupons
        from examples.inductor.tank.design import COIL
        from generators.pex import field_solver
        from tests.test_inductor_crossover_dielectrics import dielectric_issue

        cls.coupons = coupons
        cls.field_solver = field_solver
        cls.dielectric_issue = staticmethod(dielectric_issue)
        cls.width, cls.gap = COIL['W'], COIL['S']
        stack = json.loads((ROOT / 'tech/stack.json').read_text())
        cls.stack_bands, cls.geometry = {}, {}
        for plane in PLANES:
            thickness, height, _, bands = dimensions(stack, 'metal10', plane, 'open')
            cls.stack_bands[plane] = bands
            cls.geometry[plane] = ((cls.width, cls.width), cls.gap,
                                   ((height, height + thickness),) * 2)

    def capture(self, fault_plane=None, replacement=None):
        import numpy as np

        coupons = self.coupons
        build_parallel, build_section = coupons.parallel_coupons, coupons.section
        tags = count(1)
        group_values = refinement = None
        ledger = []
        planes_by_geometry = {geometry: plane for plane, geometry in self.geometry.items()}

        def parallel(*args, **kwargs):
            # Carry a distinct value through the report for each group and wire count.
            nonlocal group_values
            group_values = {}
            try:
                return build_parallel(*args, **kwargs)
            finally:
                group_values = None

        def section(env, widths, spacing, resolution, extent):
            nonlocal refinement
            refinement = resolution, extent
            try:
                return build_section(env, widths, spacing, resolution, extent)
            finally:
                refinement = None

        def solve(x, y, rectangles, bands, boundaries=None, *, straight):
            value = 1e-9
            if straight:
                self.assertIsNotNone(group_values, 'straight solve outside parallel_coupons')
                self.assertIsNotNone(refinement, 'straight solve outside section')
                wire_count = len(rectangles)
                if wire_count not in group_values:
                    group_values[wire_count] = next(tags) * 1e-9
                value = group_values[wire_count]
                if wire_count == 2:
                    geometry_plane = planes_by_geometry.get(pair_geometry(rectangles))
                    if fault_plane is not None and geometry_plane == fault_plane:
                        low, high, _ = self.stack_bands[fault_plane][0]
                        if fault_plane == 'metal9':
                            high = y[-1]
                        bands = tuple((a, b, replacement if low <= a < b <= high else epsilon)
                                      for a, b, epsilon in bands)
                    reading = SimpleNamespace(x=tuple(x), y=tuple(y), bands=tuple(bands),
                                              rectangles=tuple(rectangles), boundaries=boundaries)
                    ledger.append((value * coupons.F_PER_M_TO_FF_PER_UM,
                                   geometry_plane, refinement, reading))

            terminals = tuple(sorted({r.terminal for r in rectangles}
                                     | set((boundaries or {}).values())))
            size = len(terminals)
            matrix = np.full((size, size), -value)
            np.fill_diagonal(matrix, (size - 1) * value)
            return SimpleNamespace(terminals=terminals, matrix_F_per_m=matrix)

        with (patch.object(coupons, 'parallel_coupons', parallel),
              patch.object(coupons, 'section', section),
              patch.object(self.field_solver, 'solve', partial(solve, straight=True)),
              patch.object(coupons, 'solve', partial(solve, straight=False))):
            report = coupons.run()

        self.assertTrue(report['converged'])
        rows = [(group['return_plane'], row['terms_fF_per_um']['wire0:wire1'])
                for group in report['straight']
                if (group['layer'], group['width_nm'], group['gap_nm'])
                == ('metal10', self.width, self.gap) and group['return_plane'] in PLANES
                for row in group['sections'] if row['count'] == 2]
        self.assertEqual(Counter(plane for plane, _ in rows), dict.fromkeys(PLANES, 1))
        report_planes = {value: plane for plane, value in rows}
        self.assertEqual(len(report_planes), len(PLANES), rows)

        acquisitions = []
        for value, geometry_plane, refinement, reading in ledger:
            report_plane = report_planes.get(value)
            if report_plane is None and geometry_plane is None:
                continue
            self.assertEqual(report_plane, geometry_plane,
                             f'{refinement}: report return {report_plane!r}, '
                             f'geometry {pair_geometry(reading.rectangles)}')
            case = Case(report_plane, *refinement)
            self.assertEqual(reading.boundaries, {'bottom': 'lower'}, case)
            for rect in reading.rectangles:
                self.assertTrue(reading.x[0] < rect.left < rect.right < reading.x[-1], case)
            acquisitions.append((case, reading))

        expected = dict.fromkeys((Case(plane, *mesh) for plane in PLANES for mesh in REFINEMENTS), 1)
        self.assertEqual(Counter(case for case, _ in acquisitions), expected)
        for plane in PLANES:
            meshes = {(reading.x, reading.y) for case, reading in acquisitions
                      if case.return_plane == plane}
            self.assertEqual(len(meshes), len(REFINEMENTS), plane)
        return dict(acquisitions)

    def issues(self, readings):
        issues = {}
        for case, reading in readings.items():
            issue = self.dielectric_issue(reading.y, reading.bands, self.stack_bands[case.return_plane])
            if issue is not None:
                issues[case] = issue
        return issues

    def check_fault(self, plane, replacement):
        readings = self.capture(plane, replacement)
        low, stack_high, expected_epsilon = self.stack_bands[plane][0]
        expected = {}
        for case, reading in readings.items():
            if case.return_plane == plane:
                high = reading.y[-1] if plane == 'metal9' else stack_high
                # The comparator reports the first interval, which can be subdivided.
                high = min(high, reading.bands[0][1])
                expected[case] = (f'z interval [{low:g}, {high:g}] nm: '
                                  f'expected eps_r={expected_epsilon:g}, observed eps_r={replacement:g}')
        self.assertEqual(self.issues(readings), expected, f'{plane} fault must be rejected')
        self.assertEqual(self.issues(self.capture()), {})

    def test_dielectrics_match_stack_at_solve(self):
        self.assertEqual(self.issues(self.capture()), {})

    def test_metal9_rejects_doubled_permittivity(self):
        self.check_fault('metal9', 5)

    def test_substrate_requires_field_oxide_permittivity(self):
        self.check_fault('substrate', self.stack_bands['substrate'][1][2])
