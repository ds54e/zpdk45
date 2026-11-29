# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that the pair report uses the enlarged-domain field solution."""
from collections import Counter
from math import isclose
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


LAYER, RETURN_PLANE = 'metal10', 'metal9'
WIDTH_NM, GAP_NM = 1600, 1500
LARGE_MESH = (48, 64)
# Plane branch per wire and pair mutual, in fF/µm. All three meshes converge.
BRANCH_READINGS = {
    (24, 32): (0.06000, 0.05000),
    (48, 32): (0.06006, 0.05005),
    LARGE_MESH: (0.06010, 0.05008),
}
PAIR_BRANCHES = ('lower:wire0', 'lower:wire1', 'wire0:wire1')


def grid_key(x, y):
    return tuple(x), tuple(y)


@unittest.skipUnless(kit_version() >= (1, 2), 'Spiral coupons require kit 1.2')
class InductorPairRefinement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import numpy as np

        from examples.inductor.capacitance import coupons
        from generators.pex import field_solver
        from generators.pex.coefficients import section_mesh

        cls.np = np
        cls.coupons = coupons
        cls.field_solver = field_solver
        cls.env = coupons.Coefficients().environment(LAYER, RETURN_PLANE)[2]
        cls.mesh_by_grid = {}
        for mesh in BRANCH_READINGS:
            x, y, *_ = section_mesh(cls.env, (WIDTH_NM, WIDTH_NM), GAP_NM, *mesh)
            cls.mesh_by_grid[grid_key(x, y)] = mesh

    def acquire(self, stale_mesh=None):
        coupons = self.coupons
        acquired = Counter()
        saved = {}
        self.assertEqual(len(self.mesh_by_grid), len(BRANCH_READINGS))

        def solve(x, y, rectangles, dielectrics, boundaries):
            self.assertEqual(boundaries, {'bottom': 'lower'}, RETURN_PLANE)
            if len(rectangles) == 1:
                return SimpleNamespace(terminals=('lower', 'wire0'),
                                       matrix_F_per_m=0.08e-9 * self.np.array([[1, -1], [-1, 1]]))

            self.assertEqual(len(rectangles), 2, RETURN_PLANE)
            left, right = sorted(rectangles, key=lambda rect: rect.left)
            self.assertEqual((left.terminal, right.terminal), ('wire0', 'wire1'))
            self.assertEqual(right.left - left.right, GAP_NM, RETURN_PLANE)
            for wire in (left, right):
                self.assertEqual(wire.right - wire.left, WIDTH_NM, RETURN_PLANE)
                self.assertEqual(wire.bottom - y[0], 2000, RETURN_PLANE)
                self.assertEqual(wire.top - wire.bottom, self.env.thickness, RETURN_PLANE)

            mesh = self.mesh_by_grid.get(grid_key(x, y))
            self.assertIsNotNone(mesh, f'{RETURN_PLANE} pair has an unexpected grid')
            acquired[mesh] += 1
            plane, mutual = (branch * 1e-9 for branch in BRANCH_READINGS[mesh])
            return SimpleNamespace(terminals=('lower', left.terminal, right.terminal),
                                   matrix_F_per_m=self.np.array([
                                       [2 * plane, -plane, -plane],
                                       [-plane, plane + mutual, -mutual],
                                       [-plane, -mutual, plane + mutual],
                                   ]))

        section = coupons.section

        def reuse_earlier_matrix(env, widths, spacing, resolution, extent):
            solution = section(env, widths, spacing, resolution, extent)
            if len(widths) == 2:
                mesh = (resolution, extent)
                saved[mesh] = solution
                if mesh == LARGE_MESH:
                    return saved[stale_mesh]
            return solution

        def report():
            return coupons.parallel_coupons(self.env, WIDTH_NM, GAP_NM, (1, 2))

        with patch.object(self.field_solver, 'solve', solve):
            if stale_mesh is None:
                result = report()
            else:
                with patch.object(coupons, 'section', reuse_earlier_matrix):
                    result = report()

        self.assertEqual(acquired, dict.fromkeys(BRANCH_READINGS, 1), RETURN_PLANE)
        rows = result['sections']
        pairs = [row for row in rows if row['count'] == 2]
        self.assertEqual(len(pairs), 1, RETURN_PLANE)
        self.assertTrue(coupons.is_converged([row['sensitivity'] for row in rows]), rows)
        return pairs[0]

    def branch_differences(self, pair):
        plane, mutual = BRANCH_READINGS[LARGE_MESH]
        terms = pair['terms_fF_per_um']
        differences = {}
        for name, expected in zip(PAIR_BRANCHES, (plane, plane, mutual), strict=True):
            observed = terms.get(name)
            if observed is None or not isclose(observed, expected, rel_tol=1e-14):
                differences[name] = (f'{RETURN_PLANE} at {LARGE_MESH[0]} divisions and '
                                     f'extent {LARGE_MESH[1]}, {name}: expected {expected}, '
                                     f'observed {observed} fF/µm')
        return differences

    def check_stale_matrix(self, mesh):
        pair = self.acquire(stale_mesh=mesh)
        differences = self.branch_differences(pair)
        self.assertCountEqual(differences.keys(), PAIR_BRANCHES,
                              f'Reused {mesh} matrix: {differences}')
        if mesh == (48, 32):
            self.assertEqual(pair['sensitivity']['domain']['percent'], 0.0)
        self.assertEqual(self.branch_differences(self.acquire()), {})

    def test_report_uses_enlarged_domain_matrix(self):
        self.assertEqual(self.branch_differences(self.acquire()), {})

    def test_rejects_stale_coarse_matrix(self):
        self.check_stale_matrix((24, 32))

    def test_rejects_stale_small_domain_matrix(self):
        self.check_stale_matrix((48, 32))
