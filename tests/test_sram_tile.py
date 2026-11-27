# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Tile-local invariants that also hold after translation or reflection."""
from collections import Counter
import unittest

from checks.sram.tile.measure import lobe
from examples.sram.tile.layout import Site
from generators.pcells.tapvia import Inputs


def overlaps(a, b):
    return max(a.x1,b.x1) < min(a.x2,b.x2) and max(a.y1,b.y1) < min(a.y2,b.y2)


class TappedSite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tech = Inputs()
        cls.site = Site(cls.tech)

    def layer(self, name, site):
        spec = self.tech.layers[name]
        return [r for r in site.rectangles if (r.layer,r.datatype) ==
                (spec['gds_layer'], spec['purposes']['drawing'])]

    def ties(self, kind, site):
        layers = self.tech.tap_layers(kind)
        stripe = self.layer(layers['well'], site)[0]
        implants = self.layer(layers['implant'], site)
        return [r for r in self.layer('active', site)
                if stripe.y1 <= r.y1 < r.y2 <= stripe.y2 and any(overlaps(r,i) for i in implants)]

    def test_each_well_stripe_contains_its_own_tap_and_devices(self):
        site = self.site
        self.assertLess(site.width**2+site.height**2, self.tech.rule('PRJ.WELL.TAP.1')**2)
        for kind, expected_gates in [('ptap',4), ('ntap',2)]:
            layers = self.tech.tap_layers(kind)
            stripe, *islands = self.layer(layers['well'], site)
            self.assertEqual((stripe.x1, stripe.x2), (0, site.width))
            for island in islands:
                self.assertTrue(stripe.x1 <= island.x1 < island.x2 <= stripe.x2 and
                                stripe.y1 <= island.y1 < island.y2 <= stripe.y2)
            active = [r for r in self.layer('active',site) if stripe.y1 <= r.y1 < r.y2 <= stripe.y2]
            ties = self.ties(kind, site)
            self.assertEqual(len(ties), 1)
            self.assertTrue(any(overlaps(ties[0], c) for c in self.layer('contact',site)))
            self.assertEqual(sum(any(overlaps(r,p) for r in active) for p in self.layer('poly',site)),
                             expected_gates)

    def test_missing_tap_drops_substrate_tie_and_keeps_contacted_well_tie(self):
        bad = Site(self.tech, 'missing_tap')
        self.assertEqual(self.ties('ptap', bad), [])
        ties = self.ties('ntap', bad)
        self.assertEqual(len(ties), 1)
        self.assertEqual(ties, self.ties('ntap', self.site))
        self.assertTrue(any(overlaps(ties[0], c) for c in self.layer('contact', bad)))

    def test_wordline_and_supplies_reach_both_column_edges(self):
        site = self.site
        for name,y in [('poly',site.wordline), *(('metal3',v) for v in site.rails.values())]:
            self.assertTrue(any(r.x1 == 0 and r.x2 == site.width and r.y1 < y < r.y2
                                for r in self.layer(name,site)))
        for x in site.bitlines:
            self.assertTrue(any(r.y1 == 0 and r.y2 == site.height and r.x1 < x < r.x2
                                for r in self.layer('metal2',site)))
        for y in (0, site.height):
            self.assertTrue(any(r.y1 < y < r.y2 for r in self.layer('via2',site)))

    def test_access_control_changes_only_its_metal_route(self):
        bad = Site(self.tech, 'swapped_access')
        delta = Counter(bad.rectangles) - Counter(self.site.rectangles)
        self.assertEqual({r.layer for r in delta},
                         {self.tech.layers[k]['gds_layer'] for k in ('metal1','via1','metal2')})
        with self.assertRaises(ValueError):
            Site(self.tech, 'unknown')

    def test_isolated_junction_counts_gate_edge_in_perimeter(self):
        length = 50/self.tech.dbu_nm
        small = lobe('nfet_core', 90/self.tech.dbu_nm, length)
        self.assertEqual(small, lobe('pfet_core', 90/self.tech.dbu_nm, length))
        wide = lobe('nfet_core', 225/self.tech.dbu_nm, length)
        self.assertGreater(wide[0], small[0])
        self.assertGreater(wide[1], small[1])
        # The wide pull-down has rectangular, unshared diffusions.
        width = 225/self.tech.dbu_nm
        self.assertEqual(wide[1], 2*(width + wide[0]/width))
