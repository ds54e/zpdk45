# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Require crossover refinement failures to fail the nominal coupon report."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


FINITE_TRACE = 'metal9'
RETURN_PLANE = 'metal8'
WIDTHS_NM = {'metal9': 1600, 'metal10': 1600}
SLICE = 'finite metal9 over metal8, metal9/metal10 widths 1600/1600 nm'
TERM = 'metal10:metal9'
COARSE, FINE, LARGE = (24, 32), (48, 32), (48, 64)


@unittest.skipUnless(kit_version() >= (1, 2), 'Spiral coupons require kit 1.2')
class CrossoverConvergence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tests.test_inductor_coupon_planes import CouponPlanes

        cls.fixture = CouponPlanes()
        cls.fixture.setUpClass()
        key = ('crossover', FINITE_TRACE, RETURN_PLANE, *WIDTHS_NM.values())
        cls.geometry = cls.fixture.expected[key]

    def acquire(self, factors):
        coupons = self.fixture.coupons
        section = coupons.crossover_section
        samples = []
        target_heights = dict(self.geometry['vertical_nm'])

        def change_mutual(lower, upper, finite, width, resolution, extent):
            solution = section(lower, upper, finite, width, resolution, extent)
            heights = {layer: (env.height, env.height + env.thickness)
                       for layer, env in (('metal9', lower), ('metal10', upper))}
            if (finite, width) != (FINITE_TRACE, WIDTHS_NM[FINITE_TRACE]) or heights != target_heights:
                return solution

            settings = resolution, extent
            i, j = map(solution.terminals.index, TERM.split(':'))
            matrix = solution.matrix_F_per_m
            original = matrix[i, j]
            samples.append((settings, original))
            changed = original * factors.get(settings, 1.0)
            # The mutual branch contributes to both incident terminal totals.
            matrix[i, j] = matrix[j, i] = changed
            matrix[i, i] += original - changed
            matrix[j, j] += original - changed
            return solution

        with patch.object(coupons, 'crossover_section', new=change_mutual):
            report, ledger = self.fixture.acquire()
        context = f'{SLICE}, factors {factors}, converged={report["converged"]}'
        self.assertEqual(len(ledger), 132, context)
        self.assertEqual(sum(geometry == self.geometry for _, geometry, _ in ledger), 3, context)
        self.assertCountEqual([settings for settings, _ in samples], (COARSE, FINE, LARGE), context)
        self.assertEqual(len({mutual for _, mutual in samples}), 1, context)
        return report

    def target_slice(self, report):
        straight = [row for case in report['straight'] for row in case['sections']]
        crossovers = [row for case in report['crossovers']
                      for row in case['slices_by_finite_trace'].values()]
        context = f'{SLICE}, converged={report["converged"]}'
        self.assertEqual(len(straight), 36, context)
        self.assertEqual(len(crossovers), 8, context)
        target = [row for case in report['crossovers']
                  if case['return_plane'] == RETURN_PLANE and case['widths_nm'] == WIDTHS_NM
                  for finite, row in case['slices_by_finite_trace'].items() if finite == FINITE_TRACE]
        self.assertEqual(len(target), 1, context)
        return target[0]

    def check_fault(self, stage, factor, meshes):
        clean = self.acquire({})
        faulty = self.acquire(dict.fromkeys(meshes, factor))
        restored = self.acquire({})
        change = self.target_slice(faulty)['sensitivity'][stage]
        expected_percent = 100 * (factor - 1)
        context = (f'{SLICE}, {stage} change {change["percent"]:.12g}% '
                   f'(expected {expected_percent:.12g}%), converged={faulty["converged"]}')

        self.assertIs(clean['converged'], True, f'Clean report for {context}')
        self.assertEqual(restored, clean, f'Restored report for {context}')
        steady_rows = [row for case in clean['straight'] for row in case['sections']]
        steady_rows.extend(row for case in clean['crossovers']
                           for row in case['slices_by_finite_trace'].values())
        for row in steady_rows:
            for refinement, sensitivity in row['sensitivity'].items():
                self.assertEqual(sensitivity['percent'], 0.0, f'Clean {refinement} row for {context}')

        self.assertEqual(change['term'], TERM, context)
        # Allow only roundoff from scaling and dividing the branch values.
        self.assertAlmostEqual(change['percent'], expected_percent, delta=1e-13, msg=context)
        self.assertGreater(change['percent'], faulty['limits_percent'][stage], context)

        expected = deepcopy(clean)
        self.target_slice(expected)['sensitivity'][stage]['percent'] = change['percent']
        expected['converged'] = faulty['converged']
        self.assertEqual(faulty, expected, context)
        self.assertIs(faulty['converged'], False, context)

    def test_mesh_failure_changes_verdict(self):
        self.check_fault('mesh', 1.02, (COARSE,))

    def test_domain_failure_changes_verdict(self):
        self.check_fault('domain', 1.004, (COARSE, FINE))
