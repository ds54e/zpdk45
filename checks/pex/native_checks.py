# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native API regressions beyond the frozen coupons; run in the application."""
import gc
import math
import unittest

import pya
from generators.pex.extract import (OpenCircuit, _network_resistance,
    net_resistance, plate_capacitance_regions, polygon, read_gds, regions,
    validate_regions, write_gds)


def run(tech, output):
    class RegionAPIs(unittest.TestCase):
        def test_parallel_network_zero_edges_and_open(self):
            net = pya.RNetwork()
            a = net.create_node(pya.RNode.PolygonPort, 0, 0)
            b = net.create_node(pya.RNode.PolygonPort, 1, 0)
            internal_type = getattr(pya.RNode, 'Internal')
            middle = net.create_node(internal_type, 0, 0)
            duplicate = net.create_node(internal_type, 1, 0)
            unused = net.create_node(internal_type, 2, 0)
            net.create_element(0, a, duplicate)
            net.create_element(10, duplicate, middle)
            net.create_element(10, middle, b)
            net.create_element(20, a, b)
            self.assertAlmostEqual(_network_resistance(net, [a.object_id(), b.object_id()]), 10)
            with self.assertRaises(OpenCircuit):
                _network_resistance(net, [a.object_id(), unused.object_id()])

        def test_region_wire_rotation_and_translation(self):
            geometry = {'layers': {'metal1': [[5, 10, 2005, 104010]]}}
            geo = regions(geometry, tech)
            ports = [('metal1', polygon(rect, tech)) for rect in
                     ([5, 10, 2005, 2010], [5, 102010, 2005, 104010])]
            value = net_resistance(geo, ports, tech)
            # SquareCounting samples polygon ports at bbox centres: this
            # 104 um strip with 2 um end ports has a 102 um / 2 um span.
            # The body-only coupon references remain unchanged.
            self.assertAlmostEqual(value, 51 * tech['layers']['metal1']['resistance'], places=7)
            with self.assertRaises(ValueError):
                net_resistance(geo, [('metal1', polygon([5, 0, 2005, 2000], tech)), ports[1]], tech)

        def test_area_overlap_and_shield_union(self):
            a = pya.Region(pya.Box(0, 0, 20000, 20000))
            b = pya.Region(pya.Box(10000, 0, 30000, 20000))
            shield = pya.Region(pya.Box(10000, 0, 20000, 10000))
            coeff = {'dbu_um': tech['dbu_nm']/1000, 'f_per_um2': 2e-15}
            base = plate_capacitance_regions(a, b, [], coeff)
            self.assertTrue(math.isclose(base, 50 * 2e-15, rel_tol=1e-12))
            self.assertEqual(plate_capacitance_regions(a, b, [shield, shield], coeff), base/2)
            other = pya.Region(pya.Box(10000, 10000, 20000, 20000))
            self.assertEqual(plate_capacitance_regions(a, b, [shield, other], coeff), 0)
            self.assertEqual(plate_capacitance_regions(a, b, [a], coeff), 0)
            self.assertEqual(plate_capacitance_regions(a, pya.Region(), [], coeff), 0)
            with self.assertRaises(ValueError):
                plate_capacitance_regions(a, b, [], {**coeff, 'f_per_um2': -1})

        def test_gds_singleton_regions_own_their_polygons(self):
            geometry = {'layers': {'metal1': [[0, 0, 5000, 5000]],
                                   'metal2': [[0, 0, 5000, 5000]]}}
            path = output / 'roundtrip-singletons.gds'
            write_gds(geometry, path, tech)
            loaded = read_gds(path, tech)
            gc.collect()  # read_gds has released its local Layout.
            expected = regions(geometry, tech)
            for name in expected:
                self.assertEqual(len(list(loaded[name].each())), 1)
                self.assertEqual(str(loaded[name].bbox()), str(expected[name].bbox()))
                self.assertTrue((loaded[name] ^ expected[name]).is_empty())
            self.assertEqual((loaded['metal1'] & loaded['metal2']).area(),
                             expected['metal1'].area())

        def test_native_fail_closed(self):
            for geo in [
                {'active': pya.Region(pya.Box(0, 0, 200, 200))},
                {'metal1': pya.Region(pya.Box(1, 0, 201, 200))},
                {'metal1': pya.Region(pya.Box(0, 0, 200, 125))},
            ]:
                with self.assertRaises(ValueError):
                    validate_regions(geo, tech)
            for name, layer, box in [
                ('unknown', (999, 0), (0, 0, 200, 200)),
                ('off-grid', tech['layers']['metal1']['gds'], (1, 0, 201, 200)),
                ('narrow', tech['layers']['metal1']['gds'], (0, 0, 200, 125)),
            ]:
                with self.subTest(import_case=name):
                    layout = pya.Layout()
                    layout.dbu = tech['dbu_nm']/1000
                    cell = layout.create_cell('INVALID')
                    cell.shapes(layout.layer(*layer)).insert(pya.Box(*box))
                    path = output / ('invalid-import-'+name+'.gds')
                    layout.write(str(path))
                    with self.assertRaises(ValueError):
                        read_gds(path, tech)

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(RegionAPIs)
    with (output / 'api-tests.log').open('w') as stream:
        result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    return {'run': result.testsRun, 'failures': len(result.failures),
            'errors': len(result.errors), 'ok': result.wasSuccessful()}
