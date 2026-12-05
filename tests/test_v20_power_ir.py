# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the fixture, its planted geometry faults and the resistance model."""
from collections import defaultdict
from dataclasses import replace
import unittest

from checks.top import v20_power_ir_check as power
from generators.pcells.tapvia import Inputs, ROOT
from generators.pex import corners
from generators.pex.rules import build_rule_table, load_stack, number
from generators.top.routing import Routing


class PowerIRTest(unittest.TestCase):
    def test_fixture_and_four_planted_faults(self):
        path = ROOT/'tech'/corners.FILENAME
        report = power.run_check(corners.parse_corners(path.read_bytes(), path))

        self.assertEqual(report['status'], 'pass')
        self.assertTrue(report['domain_isolation'])
        self.assertTrue(report['corner_monotonic'])
        self.assertEqual(report['corner_order'], '0 < low < typ < high')
        self.assertEqual(set(report['pads']), {'IO_VDDC', 'IO_VSSC', 'IO_VDDIO', 'IO_VSSIO'})
        for name, pad in report['pads'].items():
            paths = {
                'core': [pad[corner]['plate_to_core_ohm'] for corner in power.CORNERS],
                'rail': [pad[corner]['plate_to_rail_ohm'] for corner in power.CORNERS],
            }
            for feed in ('north', 'south'):
                paths[feed] = [pad[corner]['plate_to_landing_ohm'][feed] for corner in power.CORNERS]
            for path, values in paths.items():
                with self.subTest(pad=name, path=path):
                    self.assertLess(values[0], values[1])
                    self.assertLess(values[1], values[2])
                    self.assertLessEqual(values[2], 5)
        self.assertEqual(set(report['domains']), {'core', 'io', 'analog'})
        for name, peak_ma, limit in (('core', 5, 50), ('io', 10, 90), ('analog', 0.5, 10)):
            with self.subTest(domain=name):
                domain = report['domains'][name]
                high = domain['corners']['high']
                self.assertEqual(domain['peak_current_ma'], peak_ma)
                self.assertAlmostEqual(high['R_total_ohm'], high['R_metal_ohm'] + high['R_via_ohm'])
                self.assertAlmostEqual(high['R_total_ohm'] + high['R_pad_ohm'], high['R_plate_to_load_ohm'])
                self.assertAlmostEqual(domain['worst_case_ir_drop_mv'],
                                       high['R_plate_to_load_ohm'] * domain['peak_current_ma'])
                self.assertLessEqual(domain['worst_case_ir_drop_mv'], limit)
        core = report['trunks']['VDDC']
        self.assertEqual(set(core['loads']), {'ramp_ctrl', 'SRAM'})
        self.assertEqual(core['via_cut_counts']['ramp_ctrl'], {'via9': 4})
        self.assertEqual(core['via_cut_counts']['south'],
                         {f'via{level}': 4 for level in range(1, 9)})

        controls = report['negative_controls']
        for fault, guard, diagnostic in (
            ('narrow_trunk', 'ir_drop', r'core: ramp_ctrl high-corner IR drop .* exceeds 50 mV'),
            ('starved_via', 'via_count', r'VDDC\.south: via1 has 1 cuts, needs 4'),
            ('missed_contact', 'pad_contact', r'VDDC: route misses its metal1 pad contact'),
            ('cross_domain_short', 'domain_isolation', r'VDDC and VDDIO touch on metal9'),
        ):
            with self.subTest(fault=fault):
                result = controls[fault]
                self.assertEqual((result['status'], result['guard']), ('caught', guard))
                self.assertRegex(result['diagnostic'], diagnostic)
        self.assertIn('Two nets VDDIO and VDDC on one point of metal9',
                      controls['cross_domain_short']['router_diagnostic'])

    def test_flat_measured_corners_are_rejected(self):
        path = ROOT/'tech'/corners.FILENAME
        nominal = corners.parse_corners(path.read_bytes(), path)['typ']
        with self.assertRaisesRegex(power.Violation, 'expected 0 < low < typ < high') as caught:
            power.run_check(dict.fromkeys(power.CORNERS, nominal))
        self.assertEqual(caught.exception.guard, 'corner_order')

    def test_straight_sheet_counts_union_of_emitted_rectangles(self):
        inputs = Inputs()
        routing = Routing(inputs, (60_000, 30_000))
        table = build_rule_table(load_stack())
        layer = 'metal9'
        width = 4*int(inputs.value('width', layer))
        half = width//2
        start, end, y = 10_000, 42_000, 10_000
        power.add_trace(routing, 'rail', ((start, y), (26_000, y), (end, y)), layer, 4)
        contacts = {
            name: power.Contact(layer, (x-half, y-half, x+half, y+half))
            for name, x in (('source', start), ('load', end))
        }
        edges, nodes, counts = power.conductor_mesh(routing, 'rail', (), contacts, table)
        result = power.solve_path(edges, nodes['source'], nodes['load'])
        sheet = next(row['sheet_res_ohm_sq'] for row in table['rows'] if row['layer'] == layer)
        self.assertAlmostEqual(result['R_metal_ohm'], number(sheet, layer)*(end-start-width)/width)
        self.assertEqual(result['R_via_ohm'], 0)
        self.assertEqual(counts, {})

    def test_climb_counts_each_drawn_array_in_series(self):
        routing = Routing(Inputs(), (30_000, 30_000))
        arrays = defaultdict(list)
        table = build_rule_table(load_stack())
        shapes = dict(power.add_stack(routing, arrays, 'rail', 'climb', (10_000, 10_000), 1, 4, 4))
        contacts = {label: power.Contact(layer, shapes[layer])
                    for label, layer in (('source', 'metal1'), ('load', 'metal4'))}
        edges, nodes, counts = power.conductor_mesh(routing, 'rail', arrays['rail'], contacts, table)
        result = power.solve_path(edges, nodes['source'], nodes['load'])
        cut_layers = {'via1', 'via2', 'via3'}
        expected = sum(number(row['res_per_cut_ohm'], row['layer'])/4
                       for row in table['rows'] if row['layer'] in cut_layers)
        self.assertEqual(counts, {'climb': dict.fromkeys(cut_layers, 4)})
        self.assertAlmostEqual(result['R_total_ohm'], expected)
        self.assertAlmostEqual(result['R_via_ohm'], expected)

    def test_climb_recounts_surviving_cuts(self):
        routing = Routing(Inputs(), (30_000, 30_000))
        arrays = defaultdict(list)
        table = build_rule_table(load_stack())
        shapes = dict(power.add_stack(routing, arrays, 'rail', 'climb', (10_000, 10_000), 1, 2, 8))
        contacts = {label: power.Contact(layer, shapes[layer])
                    for label, layer in (('source', 'metal1'), ('load', 'metal2'))}
        edges, nodes, counts = power.conductor_mesh(routing, 'rail', arrays['rail'], contacts, table)
        self.assertEqual(counts, {'climb': {'via1': 8}})
        self.assertAlmostEqual(power.solve_path(edges, nodes['source'], nodes['load'])['R_total_ohm'], 0.75)

        removed = {('via1', cut) for cut in arrays['rail'][0].cuts[::2]}
        routing.geometry['rail'][:] = [shape for shape in routing.geometry['rail'] if shape not in removed]
        edges, nodes, counts = power.conductor_mesh(routing, 'rail', arrays['rail'], contacts, table)
        result = power.solve_path(edges, nodes['source'], nodes['load'])
        self.assertEqual(counts, {'climb': {'via1': 4}})
        self.assertAlmostEqual(result['R_total_ohm'], 1.5)
        self.assertAlmostEqual(result['R_via_ohm'], 1.5)

    def test_via_geometry_rejects_invalid_cuts_among_valid_cuts(self):
        routing = Routing(Inputs(), (30_000, 30_000))
        arrays = defaultdict(list)
        table = build_rule_table(load_stack())
        shapes = dict(power.add_stack(routing, arrays, 'rail', 'climb', (10_000, 10_000), 1, 2, 4))
        contacts = {label: power.Contact(layer, shapes[layer])
                    for label, layer in (('source', 'metal1'), ('load', 'metal2'))}
        array, = arrays['rail']
        geometry = routing.geometry['rail'].copy()
        x1, y1, x2, y2 = array.cuts[0]
        for cut, diagnostic in (
            ((x1, y1, x1, y2), 'non-positive width or height'),
            ((x1, y1, x2, y1), 'non-positive width or height'),
            ((x1, y1, x2, y2), 'unique emitted cuts'),
            ((x1 + 1, y1, x2, y2), 'overlapping cuts'),
        ):
            with self.subTest(cut=cut):
                routing.geometry['rail'][:] = [*geometry, ('via1', cut)]
                updated = replace(array, cuts=(*array.cuts, cut))
                with self.assertRaisesRegex(power.Violation, diagnostic) as caught:
                    power.conductor_mesh(routing, 'rail', (updated,), contacts, table)
                self.assertEqual(caught.exception.guard, 'via_geometry')

    def test_parallel_pad_feeds_share_one_trunk(self):
        edges = [(0, 1, 'pad', 2), (0, 2, 'pad', 2),
                 (1, 3, 'metal', 2), (2, 3, 'metal', 2), (3, 4, 'via', 3)]
        result = power.solve_path(edges, 0, 4)
        self.assertAlmostEqual(result['R_pad_ohm'], 1)
        self.assertAlmostEqual(result['R_metal_ohm'], 1)
        self.assertAlmostEqual(result['R_via_ohm'], 3)
        self.assertAlmostEqual(result['R_plate_to_load_ohm'], 5)
