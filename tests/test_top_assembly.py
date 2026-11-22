# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Top placement, net ownership and route geometry without an EDA tool."""
from contextlib import redirect_stderr
from copy import deepcopy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from generators.io.frame import Frame
from generators.top.description import ROTATIONS, bind, block_bounds, pad_ports, point, ring, route_paths
from generators.top.routing import Routing
from tools import zpdk45_top


class PlacementTests(unittest.TestCase):
    def test_rectangular_ring(self):
        pitch = Frame().pitch
        die = 9*pitch, 4*pitch
        pads = [dict(instance='power', cell='IO_VDD', side='north', slot=5),
                dict(instance='probe', cell='IO_ANA', side='east', slot=1)]
        placements = list(ring(die, pads, pitch))
        self.assertEqual(sum(p.cell == 'IO_CORNER' for p in placements), 4)
        instances = {p.instance: p for p in placements}
        self.assertEqual(instances['power'].origin, (6*pitch, 3*pitch))
        self.assertEqual(instances['probe'].origin, (8*pitch, 2*pitch))
        self.assertEqual(instances['probe'].orientation, ROTATIONS[3])
        self.assertEqual(instances['fill_north_0'].cell, 'IO_FILL_5')
        self.assertEqual(instances['fill_north_6'].cell, 'IO_FILL_1')
        self.assertEqual(instances['fill_south_0'].origin, (8*pitch, pitch))
        self.assertEqual(instances['fill_west_0'].origin, (pitch, pitch))
        for invalid in [dict(pads[0], slot=-1), dict(pads[0], slot=7),
                        dict(pads[0], slot=True), dict(pads[0], cell='IO_CORNER')]:
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'power'):
                list(ring(die, [invalid], pitch))
        with self.assertRaisesRegex(ValueError, 'Duplicate pad slot north 5: power, twice'):
            list(ring(die, pads+[dict(pads[0], instance='twice')], pitch))
        with self.assertRaisesRegex(ValueError, 'Die'):
            list(ring((die[0]+1, die[1]), [], pitch))

    def test_block_edges(self):
        boxes = {}
        block_bounds(boxes, 'one', (10, 10, 25, 30), (100, 90), 10)
        block_bounds(boxes, 'two', (25, 10, 40, 30), (100, 90), 10)
        with self.assertRaisesRegex(ValueError, 'three and one'):
            block_bounds(boxes, 'three', (24, 29, 50, 40), (100, 90), 10)
        for bounds in [(9, 20, 12, 40), (50, 9, 60, 30), (80, 20, 91, 30), (50, 70, 60, 81)]:
            with self.assertRaisesRegex(ValueError, 'outside overlaps.*ring'):
                block_bounds(boxes, 'outside', bounds, (100, 90), 10)

    def test_required_plate_ports(self):
        for cell, terminal in [('IO_ANA', 'ANA'), ('IO_IN', 'PAD'), ('IO_OUT', 'PAD'),
                               ('IO_BIDIR', 'PAD')]:
            pad = dict(instance='probe', cell=cell)
            pin = f'probe.{terminal}'
            with self.subTest(cell=cell):
                with self.assertRaisesRegex(ValueError, rf'{pin}: missing external port name'):
                    pad_ports([pad])
                with self.assertRaisesRegex(ValueError, rf'{pin}: Invalid name'):
                    pad_ports([dict(pad, port=None)])
                self.assertEqual(pad_ports([dict(pad, port='External')]), {pin: 'External'})

    def test_plate_port_names_are_unique(self):
        analog = dict(instance='probe', cell='IO_ANA', port='VIN')
        logic = dict(instance='input', cell='IO_IN', port='Vin')
        with self.assertRaisesRegex(ValueError, r'Duplicate pad port Vin.*probe.ANA.*input.PAD'):
            pad_ports([analog, logic])
        with self.assertRaisesRegex(ValueError, r'probe.ANA: port vdd conflicts with ring rail VDD'):
            pad_ports([dict(analog, port='vdd')])

    def test_supply_plates_share_the_rail(self):
        for cell, rail in [('IO_VDD', 'VDD'), ('IO_VSS', 'VSS')]:
            first = dict(instance='first', cell=cell, port=rail)
            second = dict(instance='second', cell=cell)
            expected = {f'first.{rail}': rail, f'second.{rail}': rail}
            with self.subTest(cell=cell):
                self.assertEqual(pad_ports([first, second]), expected)
                self.assertEqual(pad_ports([first, dict(second, port=rail)]), expected)
                with self.assertRaisesRegex(ValueError, f'first.{rail}: port VP must match ring rail {rail}'):
                    pad_ports([dict(first, port='VP')])

    def test_wire_grid(self):
        for bad in (None, [1], [True, 5], [5.0, 0], [3, 5]):
            with self.assertRaises(ValueError):
                point(bad, 5)
        self.assertEqual(point([-5, 0], 5), (-5, 0))


class NetTests(unittest.TestCase):
    def setUp(self):
        self.ports = {'pad.VDD': [('metal1', 100, 200)],
                      'a.A': [('metal4', 300, 200), ('metal4', 400, 200)],
                      'b.B': [('metal2', 400, 600)]}
        self.metals = {'metal1', 'metal2', 'metal3', 'metal4'}
        self.net = dict(name='VDD', pins=list(self.ports), layers=['metal1', 'metal2'],
                        paths=[{'from': 'pad.VDD', 'to': 'a.A', 'points': [[100, 200], [400, 200]]},
                               {'from': 'a.A', 'to': 'b.B', 'points': [[400, 200], [400, 600]]}])

    def paths(self, net):
        return route_paths(net, self.ports, 5, self.metals)

    def test_multi_access_and_connected_branches(self):
        first, second = self.paths(self.net)
        self.assertEqual(first[1:], (['metal1'], ['metal1', 'metal4']))
        self.assertEqual(second[1:], (['metal2'], ['metal4', 'metal2']))
        ports = dict(self.ports, **{'c.q[0]': [], 'pad.VSS': []})
        names = bind([self.net], ports, {'pad.VDD', 'pad.VSS'}, {'c.q[0]': 'Unused output'})
        self.assertEqual([names[pin] for pin in self.ports], ['VDD']*3)
        self.assertEqual((names['c.q[0]'], names['pad.VSS']), ('c_q[0]', 'VSS'))

    def test_bad_paths(self):
        cases = [('pins', ['pad.VDD', 'b.TYPO'], 'unknown pin b.TYPO'),
                 ('layers', ['metal1', 'metal1'], 'invalid horizontal'),
                 ('paths', self.net['paths'][:1], 'disconnected pins.*b.B')]
        for field, value, message in cases:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, message):
                self.paths(dict(self.net, **{field: value}))
        for points, message in [([[105, 200], [400, 200]], 'does not reach pad.VDD'),
                                ([[100, 200], [405, 200]], 'does not reach a.A'),
                                ([[100, 200], [105, 205], [400, 200]], 'straight segment'),
                                ([[100, 200], [100, 200], [400, 200]], 'straight segment')]:
            net = deepcopy(self.net)
            net['paths'][0]['points'] = points
            with self.assertRaisesRegex(ValueError, message):
                self.paths(net)

    def test_net_collisions(self):
        with self.assertRaisesRegex(ValueError, 'Two nets VDD and extra on pin a.A'):
            bind([self.net, dict(name='extra', pins=['a.A', 'b.B'])], self.ports, {'pad.VDD'}, {})
        with self.assertRaisesRegex(ValueError, 'supply net must include'):
            bind([dict(name='VDD', pins=['a.A', 'b.B'])], self.ports, {'pad.VDD'}, {})
        with self.assertRaisesRegex(ValueError, 'name collision'):
            bind([dict(name='pad_VDD', pins=['a.A', 'b.B'])], self.ports, set(), {'pad.VDD': 'Unused'})

    def test_core_pins_require_a_route_or_reason(self):
        for pin in ('input.Y', 'ota.IBIAS', 'a.PAD'):
            ports = dict(self.ports, **{pin: []})
            with self.assertRaisesRegex(ValueError, 'Unconnected pin '+pin):
                bind([self.net], ports, {'pad.VDD'}, {})
            with self.assertRaisesRegex(ValueError, 'Missing reason.*'+pin):
                bind([self.net], ports, {'pad.VDD'}, {pin: ' '})
            self.assertEqual(bind([self.net], ports, {'pad.VDD'}, {pin: 'Unused'})[pin],
                             pin.replace('.', '_'))
        with self.assertRaisesRegex(ValueError, 'Unknown open pin typo.A'):
            bind([self.net], self.ports, {'pad.VDD'}, {'typo.A': 'Unused'})
        with self.assertRaisesRegex(ValueError, 'Open pin a.A is connected'):
            bind([self.net], self.ports, {'pad.VDD'}, {'a.A': 'Unused'})
        ports = dict(self.ports, **{'input.PAD': []})
        self.assertEqual(bind([self.net], ports, {'pad.VDD'}, {}, {'input.PAD': 'CLK_IN'})['input.PAD'],
                         'CLK_IN')

    def test_routed_pad_terminal_uses_its_port_name(self):
        access = dict.fromkeys(('probe.ANA', 'ota.INP', 'input.PAD'))
        pads = {'probe.ANA': 'VIN', 'input.PAD': 'CLK_IN'}
        net = dict(name='VIN', pins=['probe.ANA', 'ota.INP'])
        self.assertEqual(bind([net], access, set(), {}, pads),
                         {'probe.ANA': 'VIN', 'ota.INP': 'VIN', 'input.PAD': 'CLK_IN'})
        for wrong in ('vin', 'signal'):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(
                    ValueError, rf'{wrong}: route to probe.ANA must use pad port VIN'):
                bind([dict(net, name=wrong)], access, set(), {}, pads)
        with self.assertRaisesRegex(ValueError, r'VIN: route to input.PAD must use pad port CLK_IN'):
            bind([dict(net, pins=[*net['pins'], 'input.PAD'])], access, set(), {}, pads)
        with self.assertRaisesRegex(ValueError, r'clk_in: net name is reserved for pad port input.PAD'):
            bind([dict(name='clk_in', pins=['ota.INP'])], access, set(), {}, pads)

    def test_open_analog_pad_keeps_its_port_name(self):
        access = dict.fromkeys(('probe.ANA', 'ota.INP'))
        open_pins = {'ota.INP': 'Unused input'}
        with self.assertRaisesRegex(ValueError, r'Unconnected pin probe.ANA'):
            bind([], access, set(), open_pins, {'probe.ANA': 'VIN'})
        open_pins['probe.ANA'] = 'Unused plate'
        self.assertEqual(bind([], access, set(), open_pins, {'probe.ANA': 'VIN'}),
                         {'probe.ANA': 'VIN', 'ota.INP': 'ota_INP'})
        with self.assertRaisesRegex(ValueError, r'Net name collision at ota.INP: ota_INP'):
            bind([], access, set(), open_pins, {'probe.ANA': 'OTA_inp'})

    def test_top_port_name_cannot_match_cell_name(self):
        for port in ('CHIP', 'chip'):
            with self.subTest(port=port), self.assertRaisesRegex(
                    ValueError, rf'^Port {port} conflicts with top cell name CHIP$'):
                bind([], {'input.PAD': []}, set(), {}, {'input.PAD': port}, top_name='CHIP')
        with self.assertRaisesRegex(ValueError, r'^Port VDD conflicts with top cell name vdd$'):
            bind([], {'power.VDD': []}, {'power.VDD'}, {}, top_name='vdd')
        with self.assertRaisesRegex(ValueError, r'^Port block_A conflicts with top cell name BLOCK_A$'):
            bind([], {'block.A': []}, set(), {'block.A': 'Unused input'}, top_name='BLOCK_A')

    def test_open_pins_must_be_a_mapping(self):
        with self.assertRaisesRegex(ValueError, 'open_pins must map pin names to reasons'):
            bind([self.net], self.ports, {'pad.VDD'}, [])

    def test_binding_starts_with_sorted_rails(self):
        rail_pins = ('right.VSS', 'right.VDD', 'left.VSS', 'left.VDD')
        access = dict.fromkeys((*rail_pins, 'block.A'))
        bound = bind([], access, rail_pins, {'block.A': 'Unused input'})
        self.assertEqual(list(bound), [*sorted(rail_pins), 'block.A'])
        self.assertEqual(list(dict.fromkeys(bound.values())), ['VDD', 'VSS', 'block_A'])

    def test_crossed_supply_pins(self):
        for rail, wrong_port in [('VDD', 'VSS'), ('VSS', 'vdd')]:
            ports = {f'pad.{rail}': [], f'block.{wrong_port}': []}
            with self.assertRaisesRegex(ValueError, f'{rail}: supply pin block.{wrong_port}'):
                bind([dict(name=rail, pins=list(ports))], ports, {f'pad.{rail}'}, {})

    def test_route_width_and_cut_arrays(self):
        inputs = Frame().inputs
        for field in ('width_multiple', 'via_cuts'):
            for invalid in (0, -1, 1.5, True):
                with self.subTest(field=field, value=invalid), self.assertRaisesRegex(ValueError, field):
                    self.paths(dict(self.net, **{field: invalid}))
        route = Routing(inputs, (20000, 20000))
        route.path('wide', [(2000, 2000), (10000, 2000), (10000, 10000)],
                   ['metal1', 'metal4'], ['metal1', 'metal4'], width_multiple=3, via_cuts=4)
        horizontal, vertical = (box for _, box in route.geometry['wide'][:2])
        self.assertEqual(horizontal[3] - horizontal[1], 3 * inputs.value('width', 'metal1'))
        self.assertEqual(vertical[2] - vertical[0], 3 * inputs.value('width', 'metal4'))
        for n in range(1, 4):
            cut = f'via{n}'
            boxes = [box for layer, box in route.geometry['wide'] if layer == cut]
            self.assertEqual(len(boxes), 4)
            for left, right in zip(boxes, boxes[1:]):
                self.assertEqual(right[0] - left[2], inputs.value('space', cut))
            for box in boxes:
                for metal in (f'metal{n}', f'metal{n+1}'):
                    margin = inputs.value('enclosure_two_opposite_sides', metal, cut)
                    self.assertTrue(any(min(box[0]-x1, box[1]-y1, x2-box[2], y2-box[3]) >= margin
                                        for layer, (x1, y1, x2, y2) in route.geometry['wide']
                                        if layer == metal))

    def test_wire_crossings_and_via_span(self):
        inputs = Frame().inputs
        route = Routing(inputs, (20000, 20000))
        route.path('first', [(1000, 5000), (9000, 5000)], ['metal2'], ['metal2', 'metal2'])
        route.path('second', [(5000, 1000), (5000, 9000)], ['metal3'], ['metal3', 'metal3'])
        with self.assertRaisesRegex(ValueError, 'Two nets third and first'):
            route.path('third', [(3000, 3000), (3000, 8000)], ['metal2'], ['metal2', 'metal2'])
        with self.assertRaisesRegex(ValueError, 'Two nets first and second'):
            route.path('first', [(1000, 5000), (5000, 5000)], ['metal2'], ['metal2', 'metal4'])
        for low in range(1, 10):
            for high in range(low+1, 11):
                span = route.stack(low, high)
                self.assertEqual({layer for layer, _ in span},
                                 {f'metal{i}' for i in range(low, high+1)} |
                                 {f'via{i}' for i in range(low, high)})
                for metal, box in span:
                    self.assertTrue(all(v % inputs.grid == 0 for v in box), metal)
                    self.assertTrue(box[0] <= 0 < box[2] and box[1] <= 0 < box[3], metal)

    def test_via_cut_row_wider_than_die(self):
        inputs = Frame().inputs
        cut_width = int(inputs.value('cut_size', 'via1'))
        route = Routing(inputs, (2*cut_width, 2*cut_width))
        with self.assertRaisesRegex(ValueError, '^via1: row of 2 cuts exceeds die width$'):
            route.stack(1, 2, via_cuts=2)


class CommandTests(unittest.TestCase):
    def test_supply_pad_counts_include_a_child_pad(self):
        reference = '''
.subckt IO_VDD VSS VDD
.ends IO_VDD
.subckt IO_VSS VSS VDD
.ends IO_VSS
.subckt UNPLACED VSS VDD
Xunused VSS VDD IO_VDD
.ends UNPLACED
.subckt CHILD VSS VDD
Xground VSS VDD IO_VSS
.ends CHILD
.subckt CHIP VSS VDD
Xchild VSS VDD CHILD
* Xcomment VSS VDD IO_VDD
.ends CHIP
'''
        placements = [dict(cell='CHILD'), dict(cell='IO_VSS')]
        self.assertEqual(list(zpdk45_top.supply_pad_mismatches(placements, reference, 'CHIP')), [])
        self.assertEqual(list(zpdk45_top.supply_pad_mismatches([], reference, 'CHIP')), [
            'Supply pad count mismatch for IO_VSS: reference 1, placement 0',
        ])

    def test_supply_pad_counts_include_direct_pads_and_repeated_descendants(self):
        reference = '''
.subckt IO_VDD VSS VDD
.ends IO_VDD
.subckt LEAF VSS VDD
Xpower VSS VDD IO_VDD
.ends LEAF
.subckt CHILD VSS VDD
Xpower VSS VDD IO_VDD
Xleaf VSS VDD LEAF
.ends CHILD
.subckt CHIP VSS VDD
Xfirst VSS VDD CHILD
Xsecond VSS VDD child
xpower VSS VDD
+ io_vdd
.ends CHIP
'''
        placements = [dict(cell='IO_VDD') for _ in range(5)]
        self.assertEqual(list(zpdk45_top.supply_pad_mismatches(placements, reference, 'CHIP')), [])
        self.assertEqual(list(zpdk45_top.supply_pad_mismatches(placements[:1], reference, 'CHIP')), [
            'Supply pad count mismatch for IO_VDD: reference 5, placement 1',
        ])

    def test_supply_pad_counts_refuse_recursive_references(self):
        for target, cycle in [('chip', 'CHIP -> CHIP'),
                              ('CHILD', 'CHIP -> CHILD -> LEAF -> CHIP')]:
            reference = f'''
.subckt CHIP VSS VDD
Xchild VSS VDD {target}
.ends CHIP
.subckt CHILD VSS VDD
Xleaf VSS VDD LEAF
.ends CHILD
.subckt LEAF VSS VDD
Xparent VSS VDD Chip
.ends LEAF
'''
            with self.subTest(target=target), self.assertRaisesRegex(
                    ValueError, rf'^RECURSIVE_HIERARCHY: {cycle}$'):
                list(zpdk45_top.supply_pad_mismatches([], reference, 'CHIP'))

    def test_reference_top_case_mismatch_refused_before_lvs(self):
        with tempfile.TemporaryDirectory() as temporary:
            reference = Path(temporary)/'reference.cdl'
            reference.write_text('.subckt Chip VSS VDD\n.ends Chip\n')
            diagnostic = io.StringIO()
            with (patch.object(zpdk45_top, 'assemble', return_value='CHIP'),
                  patch.object(zpdk45_top.zpdk45_lvs, 'main', return_value=2) as lvs,
                  redirect_stderr(diagnostic)):
                self.assertEqual(zpdk45_top.main(['chip.json', '--out', 'chip', '--reference',
                                                 str(reference)]), 2)
        lvs.assert_not_called()
        self.assertEqual(diagnostic.getvalue().strip(),
                         'Assembly failed: Reference top subcircuit Chip must match the case of layout cell CHIP')

    def test_missing_reference_refused_before_assembly(self):
        # A file cannot contain the requested reference.
        missing = Path(__file__)/'reference.cdl'
        diagnostic = io.StringIO()
        with patch.object(zpdk45_top, 'assemble') as assemble, redirect_stderr(diagnostic):
            self.assertEqual(zpdk45_top.main(['chip.json', '--out', 'chip', '--reference',
                                             str(missing)]), 2)
        assemble.assert_not_called()
        self.assertEqual(diagnostic.getvalue().strip(),
                         f'Assembly failed: Missing reference netlist: {missing}')

    def test_internal_error_status(self):
        diagnostic = io.StringIO()
        with patch.object(zpdk45_top, 'assemble', side_effect=IndexError('invalid index')), \
                redirect_stderr(diagnostic):
            self.assertEqual(zpdk45_top.main(['chip.json', '--out', 'chip']), 2)
        self.assertIn('Internal assembly error', diagnostic.getvalue())
