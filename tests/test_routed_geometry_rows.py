# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Test ownership of boxes in OpenDB routed geometry tables."""

import unittest

from checks.digital.paths.routed_rc import Pin, Route, Via, read_geometry


PIN_BOX = 'BOX\tmetal1\t40\t40\t60\t60'
VIA_BOX = 'VBOX\tvia1\tCUT\t-5\t-5\t5\t5'
SEGMENT = 'SEG\tmetal1\t70\t0\t0\t50\t0'
SECOND_NET = 'NET\tb\tSIGNAL\t1'
ROWS = (
    'DBU\t1000',
    'NET\ta\tSIGNAL\t1',
    'PIN\tu/Y\tOUTPUT\tBUF_X1',
    'BOX\tmetal1\t-10\t-10\t10\t10',
    PIN_BOX,
    SEGMENT,
    'VIA\tmetal1\tmetal2\t50\t0',
    'VBOX\tmetal1\tROUTING\t-10\t-10\t10\t10',
    VIA_BOX,
    SECOND_NET,
    'PIN\tb\tOUTPUT\t',
    'BOX\tmetal2\t90\t90\t110\t110',
    'VIA\tmetal2\tmetal3\t100\t100',
    'VBOX\tvia2\tCUT\t-6\t-6\t6\t6',
)


class RoutedGeometryRowsTests(unittest.TestCase):
    def test_boxes_belong_to_their_own_net_and_parent(self):
        units, routes = read_geometry('\n'.join(ROWS) + '\n')
        self.assertEqual(units, 1000)
        self.assertEqual(routes, {
            'a': Route('SIGNAL', True,
                       pins={'u/Y': Pin('O', 'BUF_X1', [
                           ('metal1', -10, -10, 10, 10),
                           ('metal1', 40, 40, 60, 60),
                       ])},
                       segments=[('metal1', 70, 0, 0, 50, 0)],
                       vias=[Via('metal1', 'metal2', 50, 0, [
                           ('metal1', 'ROUTING', -10, -10, 10, 10),
                           ('via1', 'CUT', -5, -5, 5, 5),
                       ])]),
            'b': Route('SIGNAL', True,
                       pins={'b': Pin('O', '', [('metal2', 90, 90, 110, 110)])},
                       vias=[Via('metal2', 'metal3', 100, 100, [
                           ('via2', 'CUT', -6, -6, 6, 6),
                       ])]),
        })

    def test_boxes_after_a_new_net_are_orphans(self):
        for child, kind in ((PIN_BOX, 'BOX'), (VIA_BOX, 'VBOX')):
            with self.subTest(kind=kind):
                rows = list(ROWS)
                rows.remove(child)
                rows.insert(rows.index(SECOND_NET) + 1, child)
                with self.assertRaisesRegex(ValueError, rf'^Orphan OpenDB {kind} row$'):
                    read_geometry('\n'.join(rows))

    def test_pin_box_after_a_segment_is_an_orphan(self):
        rows = list(ROWS)
        rows.remove(PIN_BOX)
        rows.insert(rows.index(SEGMENT) + 1, PIN_BOX)
        with self.assertRaisesRegex(ValueError, '^Orphan OpenDB BOX row$'):
            read_geometry('\n'.join(rows))

    def test_via_box_after_a_new_pin_is_an_orphan(self):
        rows = list(ROWS)
        rows.insert(rows.index(VIA_BOX), 'PIN\tv/A\tINPUT\tBUF_X1')
        with self.assertRaisesRegex(ValueError, '^Orphan OpenDB VBOX row$'):
            read_geometry('\n'.join(rows))
