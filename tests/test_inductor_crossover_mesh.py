# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the crossover meshes at the input to the field solve."""
from itertools import groupby
import json
import math
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


PLANES = ('substrate', 'metal8')
TRACES = ('metal9', 'metal10')
# Acquisition order and numerical settings from the crossover study.
STAGES = (('coarse', 24, 32), ('fine', 48, 32), ('large', 48, 64))


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class CrossoverMeshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import numpy as np

        from examples.inductor.capacitance import coupons
        from generators.pex.coefficients import Coefficients
        from generators.pex.rules import ROOT, load_stack

        cls.coupons = coupons
        cls.np = np
        cls.stack = load_stack()
        cls.environments = Coefficients()
        rules = json.loads((ROOT / 'tech/rules.json').read_text())['rules']
        rule_ids = {f'{layer.upper()}.1' for layer in TRACES}
        minimum = {rule['id']: rule['value'] for rule in rules if rule['id'] in rule_ids}
        cls.widths = [{layer: factor * minimum[f'{layer.upper()}.1'] for layer in TRACES}
                      for factor in (1, 2)]
        metals = {row['name']: (row['bottom_nm']['value'], row['top_nm']['value'])
                  for row in cls.stack['rows'] if row['type'] == 'conductor'}
        cls.lower_bottom, cls.lower_top = metals['metal9']
        cls.upper_bottom, cls.upper_top = metals['metal10']
        cls.return_top = {'substrate': -cls.stack['field_oxide_reference']['depth_nm']['value'],
                          'metal8': metals['metal8'][1]}

    def slice_identity(self, grid):
        x, _, rectangles = grid
        self.assertCountEqual([rect.terminal for rect in rectangles], TRACES)
        finite = [rect for rect in rectangles if (rect.left, rect.right) != (x[0], x[-1])]
        self.assertEqual(len(finite), 1, 'expected one finite trace and one spanning trace')
        lower = next(rect for rect in rectangles if rect.terminal == 'metal9')
        rect = finite[0]
        return lower.bottom, rect.right - rect.left, rect.terminal

    def acquire(self):
        matrix = 1e-10 * self.np.array([[2, -1, -1], [-1, 2, -1], [-1, -1, 2]])
        groups = []
        for plane in PLANES:
            for widths in self.widths:
                grids = []

                def record(x, y, rectangles, dielectrics, boundaries):
                    grids.append((tuple(x), tuple(y), tuple(rectangles)))
                    terminals = tuple(sorted({rect.terminal for rect in rectangles}
                                             | set(boundaries.values())))
                    return SimpleNamespace(terminals=terminals, matrix_F_per_m=matrix)

                with patch.object(self.coupons, 'solve', new=record):
                    self.coupons.crossover_coupons(self.stack, self.environments, plane, widths)
                groups.extend((plane, identity, list(group))
                              for identity, group in groupby(grids, self.slice_identity))

        self.assertEqual(len(groups), 8, 'crossover slice group count')
        self.assertEqual([len(grids) for _, _, grids in groups], [3] * 8,
                         'acquisition counts by crossover slice')
        expected = [(plane, width, layer) for plane in PLANES for widths in self.widths
                    for layer, width in widths.items()]
        self.assertCountEqual([(plane, width, layer) for plane, (_, width, layer), _ in groups],
                              expected)

        cases = {}
        for plane, (height, width, layer), grids in groups:
            case = (plane, width, layer)
            self.assertEqual(height, self.lower_bottom - self.return_top[plane], case)
            self.assertEqual(len({(x, y) for x, y, _ in grids}), 3, case)
            self.assertEqual(len({(x[0], x[-1], y[-1]) for x, y, _ in grids}), 2, case)
            cases[case] = grids
        return cases

    def distances(self, cases):
        for case, grids in cases.items():
            plane, width, finite = case
            features = (width, self.lower_bottom - self.return_top[plane],
                        self.lower_top - self.lower_bottom, self.upper_top - self.upper_bottom,
                        self.upper_bottom - self.lower_top)
            upper_env = self.environments.environment('metal10', plane)[2]
            # The last band extends past the upper metal by the full clearance.
            band_sizes = [high - low for low, high, _ in upper_env.bands[:-1]]
            pitch_feature = min(*features, *band_sizes)
            domain_feature = max(features)
            for (stage, divisor, extent), (x, y, rectangles) in zip(STAGES, grids):
                finite_rect = next(rect for rect in rectangles if rect.terminal == finite)
                upper_rect = next(rect for rect in rectangles if rect.terminal == 'metal10')
                self.assertIn(finite_rect.left, x, f'{case} {stage} x: missing finite trace edge')
                self.assertIn(upper_rect.top, y, f'{case} {stage} y: missing upper metal surface')
                edge = x.index(finite_rect.left)
                surface = y.index(upper_rect.top)
                self.assertGreater(edge, 0, f'{case} {stage} x: no cell left of finite trace')
                self.assertLess(surface + 1, len(y), f'{case} {stage} y: no cell above upper metal')
                pitch = pitch_feature / divisor
                clearance = domain_feature * extent
                yield case, stage, 'x pitch', pitch, x[edge] - x[edge - 1]
                yield case, stage, 'y pitch', pitch, y[surface + 1] - y[surface]
                yield case, stage, 'left x clearance', clearance, finite_rect.left - x[0]
                yield case, stage, 'right x clearance', clearance, x[-1] - finite_rect.right
                yield case, stage, 'top y clearance', clearance, y[-1] - upper_rect.top

    def assert_distances(self, cases, disagreements=()):
        for case, stage, axis, expected, observed in self.distances(cases):
            plane, width, finite = case
            with self.subTest(plane=plane, width_nm=width, finite=finite, stage=stage, axis=axis):
                # Allow roundoff from subtracting coordinates hundreds of microns apart.
                agrees = math.isclose(observed, expected, rel_tol=0, abs_tol=1e-9)
                self.assertEqual(agrees, (stage, axis) not in disagreements,
                                 f'expected {expected:.12g} nm, observed {observed:.12g} nm')

    def test_default_mesh_distances(self):
        self.assert_distances(self.acquire())

    def test_wrong_divisions_change_only_fine_and_large_pitches(self):
        build = self.coupons.crossover_section

        def wrong_divisions(lower, upper, finite_layer, width, resolution, extent):
            return build(lower, upper, finite_layer, width,
                         36 if resolution == 48 else resolution, extent)

        with patch.object(self.coupons, 'crossover_section', new=wrong_divisions):
            faulty = self.acquire()
        self.assert_distances(faulty, {(stage, axis) for stage in ('fine', 'large')
                                       for axis in ('x pitch', 'y pitch')})
        self.assert_distances(self.acquire())

    def test_wrong_extent_changes_only_large_clearances(self):
        build = self.coupons.crossover_section

        def wrong_extent(lower, upper, finite_layer, width, resolution, extent):
            return build(lower, upper, finite_layer, width, resolution,
                         48 if extent == 64 else extent)

        with patch.object(self.coupons, 'crossover_section', new=wrong_extent):
            faulty = self.acquire()
        self.assert_distances(faulty, {('large', axis) for axis in
                                      ('left x clearance', 'right x clearance', 'top y clearance')})
        self.assert_distances(self.acquire())

    def test_extra_remote_knot_preserves_distances(self):
        grade = self.coupons.graded_axis

        def add_remote_knot(anchors, step, growth):
            axis = grade(anchors, step, growth)
            if axis[0] < 0:  # The x axis starts at the remote left boundary.
                return self.np.insert(axis, 1, (axis[0] + axis[1]) / 2)
            return axis

        with patch.object(self.coupons, 'graded_axis', new=add_remote_knot):
            self.assert_distances(self.acquire())
