# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast checks for coupon geometry, convergence and capacitance accounting."""
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from examples.inductor.capacitance import coupons
from generators.pex import closed_form, field_solver
from generators.pex.coefficients import Coefficients, Environment, section
from generators.pex.rules import EPSILON_0_F_PER_M, ROOT, load_stack


TEST_MESHES = (dict(resolution=12, extent=12), dict(resolution=20, extent=12),
               dict(resolution=20, extent=24))


class CapacitanceCoupons(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.environments = Coefficients()

    def test_minimum_and_wide_long_trace_geometry(self):
        rules = {row['id']: row for row in json.loads((ROOT / 'tech/rules.json').read_text())['rules']}
        for layer in ('metal9', 'metal10'):
            with self.subTest(layer=layer):
                self.assertEqual(coupons.dimensions(rules, layer, 1), (800, 800))
                self.assertEqual(coupons.dimensions(rules, layer, 2), (1600, 1500))

    def test_convergence_limits(self):
        steady = {'mesh': {'percent': 0.0}, 'domain': {'percent': 0.0}}
        for check, limit in (('mesh', 1.0), ('domain', 0.2)):
            for offset, accepted in ((-0.01, True), (0.01, False)):
                percent = limit + offset
                with self.subTest(check=check, percent=percent):
                    # Vary one refinement while keeping the other unchanged.
                    if check == 'mesh':
                        branch = (100 - percent, 100, 100)
                        unchanged = 'domain'
                    else:
                        branch = (100 + percent, 100 + percent, 100)
                        unchanged = 'mesh'
                    meshes = tuple({'branch': value} for value in branch)
                    _, sensitivity = coupons.convergence(
                        lambda branch: {'wire0': 200, 'lower:wire0': branch}, meshes)
                    self.assertEqual(coupons.is_converged([steady, sensitivity]), accepted)
                    self.assertEqual(sensitivity[check]['term'], 'lower:wire0')
                    self.assertAlmostEqual(sensitivity[check]['percent'], percent)
                    self.assertEqual(sensitivity[unchanged]['percent'], 0.0)

    def test_refinement_rejects_missing_far_mutual(self):
        intact = {'wire0': 0.4, 'wire0:wire2': 0.010}
        missing = {'wire0': 0.4}
        for comparison, fine in (('domain', intact), ('mesh', missing)):
            with self.subTest(comparison=comparison):
                meshes = tuple({'terms': terms} for terms in (intact, fine, missing))
                with self.assertRaises(ValueError) as error:
                    coupons.convergence(lambda terms: terms, meshes)
                self.assertEqual(str(error.exception),
                                 f"{comparison} refinement term mismatch "
                                 "(missing ['wire0:wire2'], extra [])")

        refined = {'wire0': 0.4, 'wire0:wire2': 0.008}
        meshes = tuple({'terms': terms} for terms in (intact, intact, refined))
        terms, sensitivity = coupons.convergence(lambda terms: terms, meshes)
        self.assertEqual(terms, refined)
        self.assertEqual(sensitivity['mesh']['percent'], 0.0)
        self.assertEqual(sensitivity['domain'], {'term': 'wire0:wire2', 'percent': 25.0})
        self.assertFalse(coupons.is_converged([sensitivity]))

    def test_refinement_rejects_equal_size_term_substitution(self):
        intact = {'wire0': 0.4, 'wire0:wire2': 0.010}
        substituted = {'wire0': 0.4, 'wire1:wire2': 0.010}
        meshes = tuple({'terms': terms} for terms in (intact, intact, substituted))
        with self.assertRaises(ValueError) as error:
            coupons.convergence(lambda terms: terms, meshes)
        self.assertEqual(str(error.exception),
                         "domain refinement term mismatch "
                         "(missing ['wire0:wire2'], extra ['wire1:wire2'])")

    def test_refinement_accepts_reordered_terms_with_screened_mutual(self):
        intact = {'wire0': 0.4, 'wire0:wire2': 0.0}
        reordered = {'wire0:wire2': 0.0, 'wire0': 0.4}
        meshes = tuple({'terms': terms} for terms in (intact, reordered, intact))
        terms, sensitivity = coupons.convergence(lambda terms: terms, meshes)
        self.assertEqual(terms, intact)
        self.assertEqual(sensitivity['mesh']['percent'], 0.0)
        self.assertEqual(sensitivity['domain']['percent'], 0.0)
        self.assertTrue(coupons.is_converged([sensitivity]))

    def test_triplet_refinement_rejects_missing_conductor(self):
        env = Environment(thickness=400, height=1000, upper=None,
                          bands=((0, 500, 2.5), (500, 1400, 5.0)))
        terminals = ('lower', 'wire0', 'wire1', 'wire2')
        intact = SimpleNamespace(terminals=terminals, matrix_F_per_m=1e-9 * np.array([
            [3, -1, -1, -1],
            [-1, 1.1001, -0.1, -0.0001],
            [-1, -0.1, 1.1001, -0.0001],
            [-1, -0.0001, -0.0001, 1.0002],
        ]))
        missing = SimpleNamespace(terminals=terminals[:-1], matrix_F_per_m=1e-9 * np.array([
            [2, -1, -1],
            [-1, 1.1, -0.1],
            [-1, -0.1, 1.1],
        ]))
        with patch.object(field_solver, 'solve', side_effect=(intact, intact, missing)):
            with self.assertRaises(ValueError) as error:
                coupons.parallel_coupons(env, 800, 800, (3,), triplet_meshes=TEST_MESHES)
        self.assertEqual(str(error.exception),
                         "domain refinement term mismatch "
                         "(missing ['lower:wire2', 'wire0:wire2', 'wire1:wire2', 'wire2'], "
                         "extra [])")

        with patch.object(field_solver, 'solve', return_value=intact):
            result = coupons.parallel_coupons(env, 800, 800, (3,), triplet_meshes=TEST_MESHES)
        row, = result['sections']
        self.assertEqual(row['count'], 3)
        self.assertEqual(len(row['terms_fF_per_um']), 9)
        self.assertAlmostEqual(row['terms_fF_per_um']['wire0:wire2'], 0.0001)
        self.assertEqual(row['sensitivity']['mesh']['percent'], 0.0)
        self.assertEqual(row['sensitivity']['domain']['percent'], 0.0)

    def test_invalid_maxwell_matrices(self):
        # Each matrix conserves charge and violates only the named rule.
        cases = (
            ('not reciprocal', [[4, -1, -3], [-3, 4, -1], [-1, -3, 4]]),
            ('negative capacitance branch', [[2, 1, -3], [1, 2, -3], [-3, -3, 6]]),
            ('terminal total', [[2, -2, 0], [-2, 2, 0], [0, 0, 0]]),
        )
        for reason, matrix in cases:
            with self.subTest(reason=reason):
                solution = SimpleNamespace(terminals=('lower', 'wire0', 'wire1'),
                                           matrix_F_per_m=np.array(matrix) * 1e-9)
                with self.assertRaisesRegex(ValueError, reason):
                    coupons.matrix_terms(solution)

    def test_isolated_fringe_subtracts_plate(self):
        env = Environment(thickness=400, height=1000, upper=None,
                          bands=((0, 500, 2.5), (500, 1400, 5.0)))
        solution = SimpleNamespace(terminals=('lower', 'wire0'),
                                   matrix_F_per_m=np.array([[1, -1], [-1, 1]]) * 8e-11)
        with patch.object(coupons, 'section', return_value=solution):
            result = coupons.parallel_coupons(env, 900, 800, (1,), TEST_MESHES)
        # The series dielectric distance is 500/2.5 + 500/5 = 300 nm.
        plate = EPSILON_0_F_PER_M * (900 / 300) * 1e9
        self.assertAlmostEqual(result['plate_fF_per_um'], plate, places=14)
        self.assertAlmostEqual(result['sections'][0]['isolated_fringe_fF_per_um'],
                               0.08 - plate, places=14)

    def test_closed_form_comparison_uses_geometry_and_both_wire_totals(self):
        env = Environment(thickness=600, height=1000, upper=None, bands=((0, 1600, 3.25),))
        straight = [
            {'isolated_fringe_fF_per_um': 0.05},
            {'terms_fF_per_um': {'wire0': 0.11, 'wire1': 0.15, 'wire0:wire1': 0.07}},
        ]
        comparisons = coupons.closed_form_comparison(env, 800, 900, straight)
        expected = {
            'isolated_fringe': (closed_form.single_wire(800, 600, 1000, 3.25)['fringe_F_per_m'],
                                0.05),
            'pair_total': (closed_form.two_wire_total(800, 600, 1000, 900, 3.25), 0.13),
            'pair_mutual': (closed_form.two_wire_mutual(800, 600, 1000, 900, 3.25), 0.07),
        }
        for name, (formula_F_per_m, field) in expected.items():
            with self.subTest(name=name):
                row = comparisons[name]
                formula = formula_F_per_m * 1e9
                self.assertAlmostEqual(row['formula_fF_per_um'], formula, places=14)
                self.assertAlmostEqual(row['field_fF_per_um'], field, places=14)
                self.assertAlmostEqual(row['field_minus_formula_percent'],
                                       100 * (field - formula) / formula, places=12)

    def test_return_plane_changes_triplet_and_formula_applicability(self):
        substrate = coupons.parallel_coupons(
            self.environments.environment('metal10')[2],
            800, 800, (1, 2, 3), TEST_MESHES, TEST_MESHES)
        metal9 = coupons.parallel_coupons(
            self.environments.environment('metal10', 'metal9')[2],
            800, 800, (1, 2, 3), TEST_MESHES, TEST_MESHES)
        wide = coupons.parallel_coupons(
            self.environments.environment('metal10', 'metal9')[2],
            1600, 1500, (1, 2), TEST_MESHES)

        self.assertGreater(metal9['plate_fF_per_um'], substrate['plate_fF_per_um'])
        far = substrate['sections'][2]['terms_fF_per_um']
        near = metal9['sections'][2]['terms_fF_per_um']
        self.assertGreater(near['lower:wire1'], far['lower:wire1'])
        self.assertGreater(far['wire0:wire2'], near['wire0:wire2'])
        self.assertGreater(near['wire0:wire2'], 0)
        self.assertLess(near['wire0:wire2'], near['wire0:wire1'])
        self.assertAlmostEqual(near['wire0:wire1'], near['wire1:wire2'], places=12)
        self.assertAlmostEqual(near['wire1'],
                               near['lower:wire1'] + near['wire0:wire1'] + near['wire1:wire2'],
                               places=12)
        self.assertEqual(substrate['closed_forms'], {'unavailable': 'layered dielectric'})
        self.assertIn('unavailable', metal9['closed_forms']['pair_total'])
        self.assertIn('formula_fF_per_um', metal9['closed_forms']['pair_mutual'])
        self.assertIn('formula_fF_per_um', wide['closed_forms']['pair_total'])

    def test_removed_mutual_is_detected(self):
        env = self.environments.environment('metal10', 'metal9')[2]
        solution = section(env, [800, 800, 800], 800, resolution=12, extent=8)
        _, branches = coupons.matrix_terms(solution)
        self.assertGreater(branches['wire0:wire2'], 0)

        damaged = solution.matrix_F_per_m.copy()
        first, last = map(solution.terminals.index, ('wire0', 'wire2'))
        damaged[first, last] = damaged[last, first] = 0
        with self.assertRaisesRegex(ValueError, 'conserve charge'):
            coupons.matrix_terms(replace(solution, matrix_F_per_m=damaged))

    def test_crossover_plate_and_orthogonal_slice_scaling(self):
        stack = load_stack()
        widths = {'metal9': 800, 'metal10': 1600}
        result = coupons.crossover_coupons(stack, self.environments, 'metal8', widths, TEST_MESHES)
        ild9 = next(row for row in stack['rows'] if row['name'] == 'ild9')
        epsilon = EPSILON_0_F_PER_M * ild9['eps_r']['value']
        gap_nm = ild9['thickness_nm']['value']
        plate = epsilon * 800 * 1600 / gap_nm * 1e6
        self.assertAlmostEqual(result['plate_fF'], plate, places=14)
        for finite, length_um in (('metal9', 1.6), ('metal10', 0.8)):
            with self.subTest(finite=finite):
                row = result['slices_by_finite_trace'][finite]
                self.assertGreater(row['mutual_fF_per_um'], row['plate_fF_per_um'])
                self.assertAlmostEqual(row['plate_fF_per_um'] * length_um, plate, places=14)
                self.assertAlmostEqual(row['slice_times_overlap_length_fF'],
                                       row['mutual_fF_per_um'] * length_um, places=14)
