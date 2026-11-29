# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Keep the nominal spiral triplet's mutuals attached to their physical wires."""

from copy import deepcopy
from dataclasses import dataclass, replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from generators.klayout.release import kit_version


WIDTH_NM = 1600
GAP_NM = 1500
# Synthetic branch values in fF/µm.
ADJACENT = 0.25
OUTER = 0.0625
PLANE = 1.25


@dataclass(frozen=True)
class Acquisition:
    mesh: tuple
    coordinates: tuple
    terminals: tuple


@unittest.skipUnless(kit_version() >= (1, 2), 'Spiral coupons require kit 1.2')
class TripletMutuals(unittest.TestCase):
    maxDiff = None

    def acquire(self, edit_rectangles=None, *, outer_mutual=OUTER):
        import numpy as np

        from examples.inductor.capacitance import coupons
        from generators.pex import field_solver
        from generators.pex.rules import load_stack

        stack = load_stack()['rows']
        metal9, = (row for row in stack if row['name'] == 'metal9')
        metal10, = (row for row in stack if row['name'] == 'metal10')
        plane_top = metal9['top_nm']['value']
        vertical = tuple(metal10[edge]['value'] - plane_top for edge in ('bottom_nm', 'top_nm'))
        acquisitions = []

        def solve(x, y, rectangles, dielectrics, boundaries):
            wires = sorted(rectangles, key=lambda rect: rect.left)
            target = (
                len(wires) == 3
                and all(rect.right - rect.left == WIDTH_NM
                        and (rect.bottom - y[0], rect.top - y[0]) == vertical for rect in wires)
                and all(b.left - a.right == GAP_NM for a, b in zip(wires, wires[1:]))
            )
            if target:
                self.assertEqual(boundaries, {'bottom': 'lower'})
                if edit_rectangles is not None:
                    rectangles = edit_rectangles(rectangles)
                    wires = sorted(rectangles, key=lambda rect: rect.left)
                acquisitions.append(Acquisition(
                    (tuple(x), tuple(y)),
                    tuple((rect.left, rect.bottom, rect.right, rect.top) for rect in wires),
                    tuple(rect.terminal for rect in wires),
                ))

            # The numerical solver orders terminals by name independently of
            # rectangle enumeration. Populate that order with physical branches.
            terminals = tuple(sorted({rect.terminal for rect in rectangles} | set(boundaries.values())))
            matrix = np.full((len(terminals), len(terminals)), -1.0)
            np.fill_diagonal(matrix, 0)

            def connect(a, b, value):
                i, j = map(terminals.index, (a, b))
                matrix[i, j] = matrix[j, i] = -value

            if target:
                for i, wire in enumerate(wires):
                    connect(boundaries['bottom'], wire.terminal, PLANE)
                    for distance, other in enumerate(wires[i + 1:], start=1):
                        connect(wire.terminal, other.terminal, ADJACENT if distance == 1 else outer_mutual)
            np.fill_diagonal(matrix, -matrix.sum(axis=1))
            return SimpleNamespace(terminals=terminals, matrix_F_per_m=matrix / 1e9)

        with (patch.object(field_solver, 'solve', solve), patch.object(coupons, 'solve', solve)):
            report = coupons.run()
        self.assertTrue(report['converged'])
        matches = [(group, row) for group in report['straight']
                   if (group['layer'], group['return_plane'], group['width_nm'])
                   == ('metal10', 'metal9', WIDTH_NM)
                   for row in group['sections'] if row['count'] == 3]
        self.assertEqual(len(matches), 1, 'metal10 triplet report rows above metal9')
        self.assertEqual(len(acquisitions), 3, 'physical metal10 triplet solver calls above metal9')
        self.assertEqual(len({call.mesh for call in acquisitions}), 3, 'distinct triplet meshes')
        (group, row), = matches
        self.assertEqual(group['gap_nm'], GAP_NM)
        return row, acquisitions

    def discrepancies(self, row, acquisitions):
        terms = row['terms_fF_per_um']
        # The plane branch tags the reading made on the physical metal9 return.
        self.assertEqual(terms['lower:wire0'], PLANE, 'plane branch for the metal9 reading (fF/µm)')
        differences = {}
        for mesh_number, call in enumerate(acquisitions, start=1):
            left, centre, right = call.terminals
            if centre != 'wire1':
                differences[f'mesh {mesh_number} centre terminal'] = ('wire1', centre)
            outer = tuple(sorted((left, right)))
            if outer != ('wire0', 'wire2'):
                differences[f'mesh {mesh_number} outer terminals'] = (('wire0', 'wire2'), outer)
        for pair, expected in (('wire0:wire2', OUTER), ('wire0:wire1', ADJACENT),
                               ('wire1:wire2', ADJACENT)):
            observed = terms.get(pair)
            if observed != expected:
                differences[f'{pair} (fF/µm)'] = (expected, observed)
        return differences

    def assert_clean(self, row, acquisitions):
        self.assertEqual(self.discrepancies(row, acquisitions), {}, 'Each difference gives (expected, observed)')
        self.assertEqual(row['terms_fF_per_um'], {
            'wire0': PLANE + ADJACENT + OUTER,
            'wire1': PLANE + 2 * ADJACENT,
            'wire2': PLANE + ADJACENT + OUTER,
            'lower:wire0': PLANE,
            'lower:wire1': PLANE,
            'lower:wire2': PLANE,
            'wire0:wire1': ADJACENT,
            'wire0:wire2': OUTER,
            'wire1:wire2': ADJACENT,
        })

    def test_labelled_triplet_mutuals(self):
        row, acquisitions = self.acquire()
        self.assert_clean(row, acquisitions)

        reordered_row, reordered_acquisitions = self.acquire(lambda rectangles: list(reversed(rectangles)))
        self.assert_clean(reordered_row, reordered_acquisitions)
        self.assertEqual(reordered_row, row)
        self.assertEqual(reordered_acquisitions, acquisitions)

        restored_row, restored_acquisitions = self.acquire()
        self.assert_clean(restored_row, restored_acquisitions)
        self.assertEqual(restored_row, row)
        self.assertEqual(restored_acquisitions, acquisitions)

    def test_rejects_consistently_missing_or_renamed_wire(self):
        def omit(rectangles):
            return [rect for rect in rectangles if rect.terminal != 'wire2']

        def rename(rectangles):
            return [replace(rect, terminal='wire7') if rect.terminal == 'wire2' else rect
                    for rect in rectangles]

        missing = ['lower:wire2', 'wire0:wire2', 'wire1:wire2', 'wire2']
        for edit, unexpected in (
            (omit, []),
            (rename, ['lower:wire7', 'wire0:wire7', 'wire1:wire7', 'wire7']),
        ):
            with self.subTest(edit=edit.__name__):
                mutate = Mock(side_effect=edit)
                with self.assertRaises(ValueError) as error:
                    self.acquire(mutate)
                self.assertEqual(mutate.call_count, 3)
                self.assertEqual(str(error.exception), 'straight-section term mismatch for count=3 '
                                 f'(missing {missing}, unexpected {unexpected})')

    def test_accepts_zero_outer_mutual(self):
        row, _ = self.acquire(outer_mutual=0.0)
        self.assertEqual(row['terms_fF_per_um']['wire0:wire2'], 0.0)

    def test_detects_middle_and_outer_terminal_exchange(self):
        def exchange(rectangles):
            names = {'wire1': 'wire2', 'wire2': 'wire1'}
            return [replace(rect, terminal=names.get(rect.terminal, rect.terminal)) for rect in rectangles]

        row, acquisitions = self.acquire(exchange)
        self.assertEqual(self.discrepancies(row, acquisitions), {
            'mesh 1 centre terminal': ('wire1', 'wire2'),
            'mesh 2 centre terminal': ('wire1', 'wire2'),
            'mesh 3 centre terminal': ('wire1', 'wire2'),
            'mesh 1 outer terminals': (('wire0', 'wire2'), ('wire0', 'wire1')),
            'mesh 2 outer terminals': (('wire0', 'wire2'), ('wire0', 'wire1')),
            'mesh 3 outer terminals': (('wire0', 'wire2'), ('wire0', 'wire1')),
            'wire0:wire1 (fF/µm)': (ADJACENT, OUTER),
            'wire0:wire2 (fF/µm)': (OUTER, ADJACENT),
        })
        self.assertEqual(row['terms_fF_per_um']['wire1:wire2'], ADJACENT)

        restored_row, restored_acquisitions = self.acquire()
        self.assert_clean(restored_row, restored_acquisitions)
        self.assertEqual([(call.mesh, call.coordinates) for call in acquisitions],
                         [(call.mesh, call.coordinates) for call in restored_acquisitions])

    def test_detects_report_only_mutual_exchange(self):
        row, acquisitions = self.acquire()
        self.assert_clean(row, acquisitions)
        exchanged = deepcopy(row)
        terms = exchanged['terms_fF_per_um']
        adjacent, outer = 'wire0:wire1', 'wire0:wire2'
        terms[adjacent], terms[outer] = terms[outer], terms[adjacent]

        self.assertEqual(self.discrepancies(exchanged, acquisitions), {
            'wire0:wire1 (fF/µm)': (ADJACENT, OUTER),
            'wire0:wire2 (fF/µm)': (OUTER, ADJACENT),
        })
        self.assertEqual(terms['wire1:wire2'], ADJACENT)
        self.assert_clean(*self.acquire())
