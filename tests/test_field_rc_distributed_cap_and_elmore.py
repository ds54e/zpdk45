# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify distributed capacitance placement and timing-sensitive SPEF comparison."""

from dataclasses import replace
from itertools import accumulate, pairwise
from math import fsum
import unittest
from unittest.mock import patch

from checks.digital.routed_spef.reader import read_spef
from generators.digital.rcx import spef
from tools import field_rc, stage0_spef_p3_probe as probe


def decode(network, inventory):
    return read_spef(spef.serialize(network, inventory))


def wire_design(long_at_driver, corner):
    tech = probe.extract.technology()
    layer = tech['layers']['metal2']
    units = round(1000 / tech['dbu_nm'])
    width = round(layer['min_width_nm'] / tech['dbu_nm'])
    lengths = [21.8, *([19.8] * 9)]
    if not long_at_driver:
        lengths.reverse()
    positions = tuple(accumulate((round(length * units) for length in lengths), initial=0))
    segments = [field_rc.Segment('wire', 2, (a, 0, b, width)) for a, b in pairwise(positions)]
    nodes = {index: spef.Point(x, width // 2, 'metal2') for index, x in enumerate(positions, 1)}
    terminals = (spef.Terminal('driver/Y', 'O', 'BUF'), spef.Terminal('sink/A', 'I', 'BUF'))
    inventory = spef.Inventory('chain', {'wire': spef.LogicalNet('signal', terminals)})
    sheet_r = layer['resistance'] * float(corner.metal_sheet_r_multiplier)
    resistors = tuple(spef.Resistor(index, index + 1, sheet_r * (b - a) / width)
                      for index, (a, b) in enumerate(pairwise(positions), 1))
    net = spef.RoutedNet('signal', nodes, {'driver/Y': 1, 'sink/A': len(nodes)}, resistors=resistors)
    anchors = {'wire': [(node, (point.x, point.y, point.layer)) for node, point in nodes.items()]}
    return field_rc.Design(segments, inventory, {'wire': net}, units, 'chain-fixture', anchors,
                           field_rc.exposed_boundaries(segments))


class DistributedCapacitanceTests(unittest.TestCase):
    def setUp(self):
        self.corner = probe.corner_for('typ')

    def test_long_segment_at_either_end(self):
        decoded, delays = [], []
        for long_at_driver in (True, False):
            design = wire_design(long_at_driver, self.corner)
            network, report = field_rc.compute(design, self.corner)
            self.assertTrue(report['accepted'], report)
            readback = decode(network, design.inventory)
            net = readback.wires['wire']
            self.assertEqual(net.ground.keys(), net.nodes)
            self.assertEqual(len(net.ground), 11)
            self.assertEqual(len(net.resistors), 10)
            totals = probe.spef_metrics(readback)['wire']
            self.assertAlmostEqual(totals['ground_F'] * 1e15, 8.97, places=2)
            self.assertAlmostEqual(totals['resistance_edge_sum_ohm'], 714.29, places=2)
            delay = probe.elmore_delays(net)['sink/A']
            self.assertLessEqual(probe.relative_pct(delay, 3.20e-12), 2)
            decoded.append(readback)
            delays.append(delay)
        self.assertLessEqual(probe.relative_pct(*delays), 2)
        for candidate, exact in (decoded, decoded[::-1]):
            comparison = probe.compare_spef(candidate, exact)
            self.assertTrue(comparison['accepted'], comparison)
            self.assertLessEqual(comparison['max_relative_error_pct']['elmore_delay_s'], 2)

    def test_lumped_opposite_end_control(self):
        design = wire_design(True, self.corner)
        network, _ = field_rc.compute(design, self.corner)
        net = network.nets['wire']
        cap = fsum(entry.farads for entry in net.ground)
        driver, sink = design.inventory.nets['wire'].terminals
        for source, load in ((driver, sink), (spef.Terminal('in', 'I'), sink),
                             (driver, spef.Terminal('out', 'O'))):
            with self.subTest(driver=source.name, sink=load.name):
                inventory = spef.Inventory(design.inventory.top, {
                    'wire': spef.LogicalNet('signal', (source, load)),
                })
                end = net.landings[sink.name]
                landings = {source.name: net.landings[driver.name], load.name: end}
                lumped = [decode(replace(network, nets={'wire': replace(
                    net, landings=landings, ground=(spef.Ground(node, cap),))}), inventory)
                          for node in (2, end)]
                for readback, expected_ps in zip(lumped, (0.70, 6.41)):
                    delay = probe.elmore_delays(readback.wires['wire'])[load.name]
                    self.assertAlmostEqual(delay * 1e12, expected_ps, places=2)
                self.assertEqual(probe.spef_metrics(lumped[0]), probe.spef_metrics(lumped[1]))
                comparison = probe.compare_spef(*lumped)
                self.assertFalse(comparison['accepted'])
                self.assertTrue(comparison['identity_match'])
                errors = comparison['max_relative_error_pct']
                self.assertGreater(errors['elmore_delay_s'], 2)
                self.assertTrue(all(value == 0 for key, value in errors.items() if key != 'elmore_delay_s'))

    def test_compare_spef_enforces_elmore_at_and_above_ten_fs(self):
        terminals = (spef.Terminal('source', 'I'), spef.Terminal('load', 'O'))
        inventory = spef.Inventory('chain', {'wire': spef.LogicalNet('signal', terminals)})
        nodes = {i: spef.Point(i, 0, 'metal2') for i in range(1, 4)}
        net = spef.RoutedNet('signal', nodes, {'source': 1, 'load': 3},
                             resistors=(spef.Resistor(1, 2, 1), spef.Resistor(2, 3, 1)))
        network = spef.Network(spef.SCHEMA, inventory.top, 2000,
                               spef.Provenance('synthetic', field_rc.EXTRACTOR, self.corner.selector,
                                               'chain-fixture'), {'wire': net})

        # Moving 5% of the ground capacitance from the sink to the midpoint
        # reduces the first moment by 2.5% and preserves all three totals.
        for cap, accepted, error in ((2.5e-15, True, 0), (5e-15, False, 2.5), (1e-14, False, 2.5)):
            with self.subTest(reference_delay_s=2 * cap):
                exact = decode(replace(network, nets={
                    'wire': replace(net, ground=(spef.Ground(3, cap),)),
                }), inventory)
                moved = cap * 0.05
                candidate = decode(replace(network, nets={
                    'wire': replace(net, ground=(spef.Ground(2, moved), spef.Ground(3, cap - moved))),
                }), inventory)
                self.assertEqual(probe.elmore_delays(exact.wires['wire'])['load'], 2 * cap)
                self.assertEqual(probe.spef_metrics(candidate), probe.spef_metrics(exact))
                report = probe.compare_spef(candidate, exact)
                self.assertTrue(report['identity_match'], report)
                self.assertEqual(report['accepted'], accepted, report)
                self.assertAlmostEqual(report['max_relative_error_pct']['elmore_delay_s'], error)

        # With 1 fF at either node, the delay in fs equals the resistance
        # in ohms from the source to that node.
        cap = 1e-15
        for ohms, accepted in ((9, False), (49, True)):
            resistors = (spef.Resistor(1, 2, ohms), spef.Resistor(2, 3, 1))
            midpoint, end = [decode(replace(network, nets={'wire': replace(
                net, resistors=resistors, ground=(spef.Ground(node, cap),))}), inventory)
                             for node in (2, 3)]
            self.assertEqual(probe.spef_metrics(midpoint), probe.spef_metrics(end))
            for candidate, exact, passes, error in (
                    (midpoint, end, accepted, 100 / (ohms + 1)),
                    (end, midpoint, False, 100 / ohms)):
                with self.subTest(first_edge_ohms=ohms, expected_error_pct=error):
                    report = probe.compare_spef(candidate, exact)
                    self.assertTrue(report['identity_match'], report)
                    self.assertEqual(report['accepted'], passes, report)
                    self.assertAlmostEqual(report['max_relative_error_pct']['elmore_delay_s'], error)

    def test_serialized_elmore_boundary_precision(self):
        terminals = (spef.Terminal('driver/Y', 'O', 'BUF'), spef.Terminal('sink/A', 'I', 'BUF'))
        inventory = spef.Inventory('chain', {'wire': spef.LogicalNet('signal', terminals)})
        provenance = spef.Provenance('synthetic', field_rc.EXTRACTOR, self.corner.selector, 'chain-fixture')
        # Node 2 is the candidate load. Node 3 is the reference load and sink.
        cases = (
            ('subdivided', ((1, 2, 16), (2, 4, 143), (4, 3, 1)), 0.0625, 1, 10, False),
            ('combined', ((1, 2, 16), (2, 3, 144)), 0.0625, 1, 10, False),
            ('two percent', ((1, 2, 251.125), (2, 3, 5.125)), 1, 251.125, 256.25, True),
            ('mesh at floor', ((1, 2, 16), (2, 3, 288), (2, 4, 287), (4, 3, 1)),
             0.0625, 1, 10, False),
            ('mesh at two percent', ((1, 2, 251.125), (2, 3, 10.25), (2, 4, 5.125), (4, 3, 5.125)),
             1, 251.125, 256.25, True),
        )
        for label, edges, cap_ff, midpoint_fs, sink_fs, forward_passes in cases:
            nodes = {i: spef.Point(i, 0, 'metal2') for edge in edges for i in edge[:2]}
            resistors = tuple(spef.Resistor(*edge) for edge in edges)
            net = spef.RoutedNet('signal', nodes, {'driver/Y': 1, 'sink/A': 3}, resistors=resistors)
            midpoint, end = [decode(spef.Network(
                spef.SCHEMA, inventory.top, 2000, provenance,
                {'wire': replace(net, ground=(spef.Ground(node, cap_ff * 1e-15),))}), inventory)
                             for node in (2, 3)]
            self.assertEqual(probe.spef_metrics(midpoint), probe.spef_metrics(end))
            for candidate, exact, passes, delay_fs, reference_fs in (
                    (midpoint, end, forward_passes, midpoint_fs, sink_fs),
                    (end, midpoint, False, sink_fs, midpoint_fs)):
                with self.subTest(case=label, reference_fs=reference_fs):
                    delay = probe.elmore_delays(candidate.wires['wire'])['sink/A']
                    self.assertAlmostEqual(delay * 1e15, delay_fs)
                    result = probe.compare_spef(candidate, exact)
                    self.assertTrue(result['identity_match'], result)
                    self.assertEqual(result['accepted'], passes, result)
                    self.assertAlmostEqual(result['max_relative_error_pct']['elmore_delay_s'],
                                           100 * abs(delay_fs - reference_fs) / reference_fs)

    def test_mutual_shares_coalesce_at_same_physical_nodes(self):
        design = wire_design(True, self.corner)
        first = design.nets['wire']
        a = first.nodes[1]
        segment = design.segments[0]
        end = segment.box[2]
        design.segments = [segment, field_rc.Segment('other', 2, (0, 1000, end, 1100))]
        # Both ends of the second segment reach the same node. The first
        # segment has another anchor joined to its driver.
        first = replace(first, nodes={**first.nodes, 12: a}, joins=((1, 12),))
        other = spef.RoutedNet('signal', {1: spef.Point(end // 2, 1050, 'metal2')}, {'source': 1, 'load': 1})
        design.nets = {'wire': first, 'other': other}
        design.anchors['wire'][0] = (12, (a.x, a.y, a.layer))
        other_terms = (spef.Terminal('source', 'O'), spef.Terminal('load', 'I'))
        design.inventory.nets['other'] = spef.LogicalNet('signal', other_terms)
        cap = 4e-15
        rows = [(0, ((1, (cap, cap, cap)),)), (1, ((0, (cap, cap, cap)),))]
        with patch.object(field_rc, 'scan_field', return_value=(rows, 0)):
            network, report = field_rc.compute(design, self.corner)
        self.assertTrue(report['accepted'], report)
        self.assertEqual({(entry.a, entry.b): entry.farads for entry in network.mutual},
                         {(('other', 1), ('wire', node)): cap for node in (1, 2)})
        readback = decode(network, design.inventory)
        for name, row in report['net_totals'].items():
            self.assertAlmostEqual(probe.spef_metrics(readback)[name]['incident_mutual_F'] * 1e15, 8)
            self.assertEqual(row['incident_mutual_F'], 2 * cap)
            self.assertEqual(row['open_vacuum']['mutual_upper_F'], 2 * cap)
            self.assertEqual(row['grounded_boundary']['mutual_lower_F'], 2 * cap)

    def test_mutual_shares_land_at_orthogonal_crossings(self):
        design = probe.synthetic(1, self.corner)
        first, second, vertical = design.segments
        cap = 4e-15
        rows = [(0, ((2, (cap, cap, cap)),)), (1, ((2, (cap, cap, cap)),))]
        with patch.object(field_rc, 'scan_field', return_value=(rows, 0)):
            network, report = field_rc.compute(design, self.corner)
        self.assertTrue(report['accepted'], report)
        self.assertEqual(network.mutual, (spef.Mutual((first.net, 2), (vertical.net, 1), cap),
                                          spef.Mutual((second.net, 2), (vertical.net, 2), cap)))

    def test_mutual_shares_use_the_offset_parallel_overlap(self):
        design = probe.synthetic(1, self.corner)
        first, second = design.segments[:2]
        shift = 2 * design.units
        x0, y0, x1, y1 = second.box
        design.segments = [first, replace(second, box=(x0 + shift, y0, x1 + shift, y1))]
        net = design.nets[second.net]
        design.nets[second.net] = replace(net, nodes={
            node: replace(point, x=point.x + shift) for node, point in net.nodes.items()})

        cap = 4e-15
        rows = [(0, ((1, (cap, cap, cap)),)), (1, ((0, (cap, cap, cap)),))]
        with patch.object(field_rc, 'scan_field', return_value=(rows, 0)):
            network, report = field_rc.compute(design, self.corner)
        self.assertTrue(report['accepted'], report)
        # The overlap runs from the first wire's midpoint to the second wire's midpoint.
        self.assertEqual(network.mutual, (spef.Mutual((first.net, 2), (second.net, 1), cap),
                                          spef.Mutual((first.net, 3), (second.net, 2), cap)))

    def test_signed_correction_preserves_pair_total_and_negative_guard(self):
        design = wire_design(True, self.corner)
        cap = 4e-15
        rows = [(0, ((field_rc.SUBSTRATE, (cap, cap, cap)),)),
                (2, ((field_rc.SUBSTRATE, (-cap / 2, -cap / 2, -cap / 2)),))]
        with patch.object(field_rc, 'scan_field', return_value=(rows, 0)):
            network, report = field_rc.compute(design, self.corner)
        self.assertTrue(report['accepted'], report)
        self.assertEqual(network.nets['wire'].ground,
                         (spef.Ground(1, cap / 4), spef.Ground(2, cap / 4)))
        totals = report['net_totals']['wire']
        self.assertEqual(totals['ground_F'], cap / 2)
        self.assertEqual(totals['open_vacuum']['ground_lower_F'], cap / 2)
        self.assertEqual(totals['grounded_boundary']['ground_upper_F'], cap / 2)
        with patch.object(field_rc, 'scan_field', return_value=(rows[1:], 0)):
            with self.assertRaisesRegex(ValueError, 'Negative local capacitance'):
                field_rc.compute(design, self.corner)

    def test_supply_coupling_grounds_but_stub_coupling_is_refused(self):
        design = wire_design(True, self.corner)
        target = len(design.segments)
        design.segments.append(field_rc.Segment('excluded', 2, (0, 1000, 100, 1100)))
        design.nets['excluded'] = spef.RoutedNet('pg', exclusion='power-ground')
        design.inventory.nets['excluded'] = spef.LogicalNet('pg', (spef.Terminal('supply', 'B'),))
        cap = 4e-15
        rows = [(0, ((target, (cap, cap, cap)),))]
        with patch.object(field_rc, 'scan_field', return_value=(rows, 0)):
            network, report = field_rc.compute(design, self.corner)
            self.assertTrue(report['accepted'], report)
            self.assertEqual(network.mutual, ())
            self.assertEqual(network.nets['wire'].ground,
                             (spef.Ground(1, cap / 2), spef.Ground(2, cap / 2)))
            design.nets['excluded'] = spef.RoutedNet('signal', exclusion='one-terminal-stub')
            design.inventory.nets['excluded'] = spef.LogicalNet('signal', (spef.Terminal('stub', 'I'),))
            with self.assertRaisesRegex(ValueError, 'Coupling to an excluded non-supply net'):
                field_rc.compute(design, self.corner)

    def test_mesh_with_multiple_drivers_and_a_zero_ohm_alias(self):
        corner = self.corner
        directions = {'driver_a/Y': 'O', 'driver_b/Y': 'O', 'load_a/A': 'I', 'load_b/A': 'I', 'alias/A': 'I'}
        landings = {'driver_a/Y': 1, 'driver_b/Y': 2, 'load_a/A': 3, 'load_b/A': 4, 'alias/A': 1}
        nodes = {i: spef.Point(i, 0, 'metal2') for i in range(1, 5)}
        resistors = tuple(spef.Resistor(a, b, 100) for a, b in ((1, 3), (3, 4), (4, 1), (2, 4)))
        net = spef.RoutedNet('signal', nodes, landings, resistors=resistors,
                             ground=(spef.Ground(3, 10e-15), spef.Ground(4, 5e-15)))
        inventory = spef.Inventory('mesh', {'wire': spef.LogicalNet(
            'signal', tuple(spef.Terminal(name, direction, 'BUF') for name, direction in directions.items()))})
        network = spef.Network(spef.SCHEMA, inventory.top, 2000,
                               spef.Provenance('synthetic', field_rc.EXTRACTOR, corner.selector, 'mesh-fixture'),
                               {'wire': net})
        exact = decode(network, inventory)
        delays = probe.elmore_delays(exact.wires['wire'])
        self.assertEqual(delays['alias/A'], 0)
        self.assertAlmostEqual(delays['load_a/A'] * 1e12, 0.7)
        self.assertAlmostEqual(delays['load_b/A'] * 1e12, 0.4)
        self.assertTrue(probe.compare_spef(exact, exact)['accepted'])

        # Swapping the sink landings preserves even the largest delay.
        swapped = replace(net, landings={**landings, 'load_a/A': 4, 'load_b/A': 3})
        candidate = decode(replace(network, nets={'wire': swapped}), inventory)
        report = probe.compare_spef(candidate, exact)
        self.assertFalse(report['accepted'], report)
        self.assertAlmostEqual(report['max_relative_error_pct']['elmore_delay_s'], 75)

        # Both comparisons are below the material-delay floor after scaling R.
        low_r = tuple(replace(edge, ohms=edge.ohms / 1000) for edge in resistors)
        candidate, exact = [decode(replace(network, nets={'wire': replace(wire, resistors=low_r)}), inventory)
                            for wire in (swapped, net)]
        self.assertTrue(probe.compare_spef(candidate, exact)['accepted'])
