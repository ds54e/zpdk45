# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the labelled coupon sections against the geometry reaching the solver."""

from collections import Counter, defaultdict
from functools import partial
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


CROSSING_LAYERS = ('metal9', 'metal10')


def expected_sections(stack, rules):
    conductors = {row['name']: row for row in stack['rows'] if row['type'] == 'conductor'}
    plane_tops = {layer: row['top_nm']['value'] for layer, row in conductors.items()}
    plane_tops['substrate'] = -stack['field_oxide_reference']['depth_nm']['value']

    def vertical(layer, plane):
        row = conductors[layer]
        return tuple(row[edge]['value'] - plane_tops[plane] for edge in ('bottom_nm', 'top_nm'))

    widths, gaps = {}, {}
    for layer, factor in product(CROSSING_LAYERS, (1, 2)):
        layer_rules = [row for row in rules if row['layers'] == [layer]]
        minimum, = (row['value'] for row in layer_rules if row['kind'] == 'width')
        width = factor * minimum
        widths[layer, factor] = width
        gaps[layer, factor] = max(row['value'] for row in layer_rules
                                  if row['kind'] == 'space' or (
                                      row['kind'] == 'wide_space'
                                      and width > row['conditions']['width_gt_nm']))

    sections = {}
    for (layer, factor), width in widths.items():
        planes = ('substrate', 'metal6', 'metal8')
        counts = (1, 2)
        if layer == 'metal10':
            planes += ('metal9',)
            counts += (3,)
        for plane, count in product(planes, counts):
            key = ('straight', layer, plane, width, count)
            sections[key] = dict(widths_nm=(width,) * count,
                                 gaps_nm=(gaps[layer, factor],) * (count - 1),
                                 vertical_nm=(vertical(layer, plane),) * count)

    for finite, plane, factor in product(CROSSING_LAYERS, ('substrate', 'metal8'), (1, 2)):
        key = ('crossover', finite, plane, widths['metal9', factor], widths['metal10', factor])
        sections[key] = dict(spanning=tuple(layer for layer in CROSSING_LAYERS if layer != finite),
                             finite_widths_nm=((finite, widths[finite, factor]),),
                             vertical_nm=tuple((layer, vertical(layer, plane))
                                               for layer in sorted(CROSSING_LAYERS)))
    return sections


def reported_sections(report):
    for group in report['straight']:
        for row in group['sections']:
            key = ('straight', group['layer'], group['return_plane'], group['width_nm'], row['count'])
            yield key, row['terms_fF_per_um']['lower:wire0']
    for group in report['crossovers']:
        widths = group['widths_nm']
        for finite, row in group['slices_by_finite_trace'].items():
            key = ('crossover', finite, group['return_plane'], widths['metal9'], widths['metal10'])
            yield key, row['mutual_fF_per_um']


# The runner also filters jobs by kit ownership. Keep direct unittest loads
# safe without calling ownership(), which reads device declarations.
@unittest.skipUnless(kit_version() >= (1, 2), 'Spiral coupons require kit 1.2')
class CouponPlanes(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        from examples.inductor.capacitance import coupons
        from generators.pex import field_solver

        cls.coupons = coupons
        cls.field_solver = field_solver
        tech = Path(__file__).resolve().parents[1] / 'tech'
        stack = json.loads((tech / 'stack.json').read_text())
        rules = json.loads((tech / 'rules.json').read_text())['rules']
        cls.expected = expected_sections(stack, rules)

    def acquire(self):
        import numpy as np

        ledger = []

        def solve(kind, x, y, rectangles, dielectrics, boundaries=None):
            self.assertEqual(boundaries, {'bottom': 'lower'})
            ground = float(y[0])

            def vertical(rect):
                return rect.bottom - ground, rect.top - ground

            if kind == 'straight':
                wires = sorted(rectangles, key=lambda rect: rect.left)
                geometry = dict(widths_nm=tuple(rect.right - rect.left for rect in wires),
                                gaps_nm=tuple(b.left - a.right for a, b in zip(wires, wires[1:])),
                                vertical_nm=tuple(vertical(rect) for rect in wires))
                branch = 'lower', 'wire0'
            else:
                spanning, finite = [], []
                for rect in sorted(rectangles, key=lambda rect: rect.terminal):
                    if (rect.left, rect.right) == (x[0], x[-1]):
                        spanning.append(rect.terminal)
                    else:
                        self.assertTrue(x[0] < rect.left < rect.right < x[-1], rect)
                        finite.append((rect.terminal, rect.right - rect.left))
                geometry = dict(spanning=tuple(spanning), finite_widths_nm=tuple(finite),
                                vertical_nm=tuple(sorted((r.terminal, vertical(r)) for r in rectangles)))
                branch = 'metal10', 'metal9'

            # Encode the physical geometry, omitting remote mesh distances and
            # the changing width of a spanning trace. This value is a fixture.
            digest = sha256(json.dumps(geometry, sort_keys=True).encode()).digest()
            value = (1 + int.from_bytes(digest[:6], 'big') / 2**48) * 1e-9
            domain = (x[0], x[-1], y[-1] - y[0])
            ledger.append((value * 1e9, geometry, (domain, len(x), len(y))))

            terminals = tuple(sorted({r.terminal for r in rectangles} | set(boundaries.values())))
            first, second = map(terminals.index, branch)
            matrix = np.full((len(terminals), len(terminals)), -1e-9)
            np.fill_diagonal(matrix, 0)
            matrix[first, second] = matrix[second, first] = -value
            np.fill_diagonal(matrix, -matrix.sum(axis=1))
            return SimpleNamespace(terminals=terminals, matrix_F_per_m=matrix)

        with (patch.object(self.field_solver, 'solve', partial(solve, 'straight')),
              patch.object(self.coupons, 'solve', partial(solve, 'crossover'))):
            report = self.coupons.run()
        return report, ledger

    def compare_report(self, report, ledger):
        self.assertTrue(report['converged'])
        rows = list(reported_sections(report))
        self.assertEqual(Counter(key[0] for key, _ in rows), {'straight': 36, 'crossover': 8})
        self.assertEqual(Counter(key for key, _ in rows), Counter(self.expected.keys()))
        self.assertEqual(len(ledger), 132)

        # Join by the reported branch value so a label on the wrong reading
        # stays paired with the rectangles that produced that reading.
        copies = Counter(value for _, value in rows)
        self.assertEqual(Counter(value for value, _, _ in ledger),
                         Counter({value: 3 * count for value, count in copies.items()}))
        acquisitions = defaultdict(list)
        for value, geometry, mesh in ledger:
            acquisitions[value].append((geometry, mesh))

        differences = {}
        for key, value in rows:
            samples = acquisitions[value]
            observed = samples[0][0]
            meshes = Counter(mesh for _, mesh in samples)
            self.assertEqual(sorted(meshes.values()), [copies[value]] * 3, key)
            domains = Counter(domain for domain, _, _ in meshes)
            self.assertEqual(sorted(domains.values()), [1, 2], key)
            for geometry, _ in samples:
                self.assertEqual(geometry, observed, key)
            expected = self.expected[key]
            changed = {name: (wanted, observed[name]) for name, wanted in expected.items()
                       if wanted != observed[name]}
            if changed:
                differences[key] = changed
        return differences

    def assert_clean(self, report, ledger):
        self.assertEqual(self.compare_report(report, ledger), {})
        self.assertEqual(len({value for _, value in reported_sections(report)}), 44)

    def test_labelled_sections_and_report_order(self):
        report, ledger = self.acquire()
        self.assert_clean(report, ledger)
        report['straight'].reverse()
        report['crossovers'].reverse()
        for group in report['straight']:
            group['sections'].reverse()
        for group in report['crossovers']:
            slices = group['slices_by_finite_trace']
            group['slices_by_finite_trace'] = dict(reversed(slices.items()))
        self.assert_clean(report, ledger)

    def test_detects_metal8_in_place_of_metal9_return(self):
        environment = self.coupons.Coefficients.environment

        def misroute(instance, layer, lower='substrate', upper='open'):
            if (layer, lower, upper) == ('metal10', 'metal9', 'open'):
                lower = 'metal8'
            return environment(instance, layer, lower, upper)

        with patch.object(self.coupons.Coefficients, 'environment', misroute):
            differences = self.compare_report(*self.acquire())

        expected = {}
        for key, geometry in self.expected.items():
            if key[:3] == ('straight', 'metal10', 'metal9'):
                replacement = self.expected[('straight', 'metal10', 'metal8', *key[3:])]
                expected[key] = {'vertical_nm': (geometry['vertical_nm'], replacement['vertical_nm'])}
        self.assertEqual(len(expected), 6)
        self.assertEqual(differences, expected)
        self.assert_clean(*self.acquire())

    def test_detects_metal9_finite_in_both_crossover_slices(self):
        section = self.coupons.crossover_section

        def metal9_finite(lower, upper, finite_layer, width, resolution, extent):
            return section(lower, upper, 'metal9', width, resolution, extent)

        with patch.object(self.coupons, 'crossover_section', metal9_finite):
            differences = self.compare_report(*self.acquire())

        expected = {}
        for key, geometry in self.expected.items():
            if key[:2] == ('crossover', 'metal10'):
                expected[key] = dict(spanning=(geometry['spanning'], ('metal10',)),
                                     finite_widths_nm=(geometry['finite_widths_nm'], (('metal9', key[4]),)))
        self.assertEqual(len(expected), 4)
        self.assertEqual(differences, expected)
        self.assert_clean(*self.acquire())
