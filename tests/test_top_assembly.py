# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Top placement, net ownership and route geometry without an EDA tool."""
from contextlib import redirect_stderr
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks.top.check import check_supply_routes
from checks.top.controls import check_core_results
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
                               ('IO_BIDIR', 'PAD'), ('IO_CVDD', 'CVDD'), ('IO_CVSS', 'CVSS')]:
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
        for pad in (analog, logic):
            with self.subTest(pad=pad), self.assertRaisesRegex(ValueError, 'Duplicate pad port'):
                pad_ports([pad, dict(pad, instance='other')])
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

    def test_only_same_polarity_core_plates_share_an_exact_port_name(self):
        first = dict(instance='first', cell='IO_CVDD', port='CorePower')
        for cell, port in [('IO_CVDD', 'corepower'), ('IO_CVSS', 'CorePower'),
                           ('IO_ANA', 'CorePower'), ('IO_IN', 'CorePower')]:
            second = dict(instance='second', cell=cell, port=port)
            for pads in ([first, second], [second, first]):
                with self.subTest(pads=pads), self.assertRaisesRegex(ValueError, 'Duplicate pad port'):
                    pad_ports(pads)

    def test_core_plate_cannot_be_named_for_a_ring_rail(self):
        for cell in ('IO_CVDD', 'IO_CVSS'):
            for port in ('VDD', 'vss'):
                with self.subTest(cell=cell, port=port), self.assertRaisesRegex(
                        ValueError, 'conflicts with ring rail'):
                    pad_ports([dict(instance='core', cell=cell, port=port)])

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

    def test_shared_core_supply_requires_all_plates_on_one_routed_net(self):
        for terminal, port in [('CVDD', 'CorePower'), ('CVSS', 'CVSS')]:
            with self.subTest(terminal=terminal):
                pads = pad_ports([dict(instance=i, cell='IO_'+terminal, port=port)
                                  for i in ('left', 'right')])
                left, right = pads
                block = 'ota.' + terminal[1:]
                access = {left: [('metal1', 0, 5)], right: [('metal1', 5, 0)],
                          block: [('metal2', 5, 5)]}
                paths = [{'from': left, 'to': block, 'points': [[0, 5], [5, 5]]},
                         {'from': right, 'to': block, 'points': [[5, 0], [5, 5]]}]
                net = dict(name=port, pins=list(access), layers=['metal1', 'metal2'], paths=paths)
                self.assertEqual(bind([net], access, set(), {}, pads), dict.fromkeys(access, port))
                self.assertEqual(len(route_paths(net, access, 5, self.metals)), 2)
                with self.assertRaisesRegex(ValueError, 'disconnected pins'):
                    route_paths(dict(net, paths=paths[:1]), access, 5, self.metals)
                for missing in (left, right):
                    partial = dict(net, pins=[pin for pin in access if pin != missing])
                    with self.assertRaisesRegex(ValueError, f'reserved for pad port {missing}'):
                        bind([partial], access, set(), {missing: 'Unused'}, pads)
                with self.assertRaisesRegex(ValueError, 'Shared pad port .* requires a route'):
                    bind([], access, set(), dict.fromkeys(access, 'Unused'), pads)

    def test_single_core_plate_can_be_open_but_cannot_join_a_ring_route(self):
        for terminal, rail in [('CVDD', 'VDD'), ('CVSS', 'VSS')]:
            pin = 'core.'+terminal
            pads = pad_ports([dict(instance='core', cell='IO_'+terminal, port='Supply')])
            self.assertEqual(bind([], {pin: []}, set(), {pin: 'Unused'}, pads), {pin: 'Supply'})
            ring_pin = 'power.'+rail
            net = dict(name=rail, pins=[ring_pin, pin])
            with self.assertRaisesRegex(ValueError, f'route to {pin} must use pad port Supply'):
                bind([net], dict.fromkeys(net['pins']), {ring_pin}, {}, pads)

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


class SupplyRouteCheckTests(unittest.TestCase):
    def test_each_cut_has_the_required_width_and_height(self):
        inputs = Frame().inputs
        grid = int(inputs.grid)
        route = Routing(inputs, (20000, 20000))
        for supply, y in (('VDD', 2000), ('VSS', 4000)):
            route.path(supply, [(2000, y), (10000, y)], ['metal1'], ['metal5', 'metal1'],
                       width_multiple=2, via_cuts=2)
        record = json.loads(json.dumps({'routes': route.geometry}))
        check_supply_routes(record)

        for supply, shapes in record['routes'].items():
            first_cut = next(i for i, (layer, _) in enumerate(shapes) if layer == 'via2')
            shared = deepcopy(record)
            shared['routes'][supply].append(deepcopy(shapes[first_cut]))
            check_supply_routes(shared)
            shared['routes'][supply][-1][1][3] -= grid

            narrowed = deepcopy(record)
            # Move the left cut's outside edge so its gap to the next cut stays the same.
            narrowed['routes'][supply][first_cut][1][0] += grid
            for dimension, changed in (('height', shared), ('width', narrowed)):
                with (self.subTest(supply=supply, dimension=dimension),
                      self.assertRaisesRegex(AssertionError, rf'^{supply}: via2 cut size ')):
                    check_supply_routes(changed)


class CoreCheckTests(unittest.TestCase):
    def test_verdict_requires_measurements_and_extracted_faults(self):
        counts = dict(core_devices=10, core_drc_violations=0)
        measurements = {'core_drc': {}, 'core_generated_lvs': {}}
        clean_bodies = [('nfet_core', 'CVSS')]*4 + [('pfet_core', 'CVDD')]*2
        evidence = {
            'clean': dict(supply_conductors=4, power_terminals=6, ota_bodies=clean_bodies),
            'core-supply-cut': [0, 6],
            'unjoined-core-plates': 2,
            'core-ring-bridge': [['CVSS', 'VSS']],
            'exchanged-core-supplies': [('nfet_core', 'CVDD')]*4 + [('pfet_core', 'CVSS')]*2,
        }
        check_core_results(counts, measurements, evidence)
        for key in measurements:
            with self.subTest(missing=key), self.assertRaises(AssertionError):
                check_core_results(counts, {k: v for k, v in measurements.items() if k != key}, evidence)
        for key in evidence:
            with self.subTest(missing=key), self.assertRaises(AssertionError):
                check_core_results(counts, measurements, {k: v for k, v in evidence.items() if k != key})
        for key, value in [('core_devices', 0), ('core_drc_violations', 1)]:
            with self.subTest(key=key), self.assertRaises(AssertionError):
                check_core_results({**counts, key: value}, measurements, evidence)
        for key, value in [('clean', dict(evidence['clean'], supply_conductors=3)),
                           ('clean', dict(evidence['clean'], ota_bodies=[])),
                           ('core-supply-cut', [1, 5]), ('unjoined-core-plates', 1),
                           ('core-ring-bridge', [['CVDD', 'VSS']]), ('exchanged-core-supplies', clean_bodies)]:
            with self.subTest(key=key, value=value), self.assertRaises(AssertionError):
                check_core_results(counts, measurements, {**evidence, key: value})


class CommandTests(unittest.TestCase):
    def test_non_array_lists_refused_before_assembly(self):
        die = 4*Frame().pitch
        empty = dict(name='CHIP', die_dbu=[die, die], pads=[], blocks=[], nets=[])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            description = root/'chip.json'
            reference = root/'reference.cdl'
            # The top-name callback would reject this reference if called.
            reference.write_text('.subckt OTHER VSS VDD\n.ends OTHER\n')
            output = root/'output'
            command = [str(description), '--out', str(output)]
            for field in ('pads', 'blocks', 'nets'):
                for invalid in ({}, '', None, 1, True):
                    description.write_text(json.dumps(dict(empty, **{field: invalid})))
                    for options in ([], ['--reference', str(reference)]):
                        with (self.subTest(field=field, value=invalid, reference=bool(options)),
                              patch('generators.top.assemble.Assembly') as assembly,
                              redirect_stderr(io.StringIO()) as diagnostic):
                            self.assertEqual(zpdk45_top.main(command + options), 2)
                            self.assertEqual(diagnostic.getvalue().strip(),
                                             f"Assembly failed: {field!r} must be a JSON array")
                            assembly.assert_not_called()
                            self.assertFalse(output.exists())

    def test_missing_field_reported_before_non_array_list(self):
        die = 4*Frame().pitch
        data = dict(name='CHIP', die_dbu=[die, die], pads={}, nets=[])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            description = root/'chip.json'
            description.write_text(json.dumps(data))
            reference = root/'reference.cdl'
            reference.write_text('.subckt CHIP VSS VDD\n.ends CHIP\n')
            output = root/'output'
            command = [str(description), '--out', str(output)]
            for options in ([], ['--reference', str(reference)]):
                with (self.subTest(reference=bool(options)),
                      patch('generators.top.assemble.Assembly') as assembly,
                      redirect_stderr(io.StringIO()) as diagnostic):
                    self.assertEqual(zpdk45_top.main(command + options), 2)
                    self.assertEqual(diagnostic.getvalue().strip(),
                                     'Assembly failed: Expected fields name die_dbu pads blocks nets '
                                     f'(optional: open_pins), got {data!r}')
                    assembly.assert_not_called()
                    self.assertFalse(output.exists())

    def test_duplicate_description_fields_refused_before_assembly(self):
        die = 4*Frame().pitch
        cases = {
            'pads': ('"pads": [{"instance": "power", "cell": "IO_VDD", "side": "north", "slot": 0}], '
                     '"pads": []'),
            'slot': ('"pads": [{"instance": "power", "cell": "IO_VDD", "side": "north", '
                     '"slot": 0, "slot": 1}]'),
        }
        for field, pads in cases.items():
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                description = root/'chip.json'
                description.write_text(f'{{"name": "CHIP", "die_dbu": [{die}, {die}], '
                                       f'{pads}, "blocks": [], "nets": []}}')
                output = root/'output'
                diagnostic = io.StringIO()
                with patch('generators.top.assemble.Assembly') as assembly, redirect_stderr(diagnostic):
                    status = zpdk45_top.main([str(description), '--out', str(output)])
                self.assertEqual(status, 2)
                self.assertEqual(diagnostic.getvalue().strip(), f'Assembly failed: Duplicate JSON field {field!r}')
                self.assertFalse(output.exists())
                assembly.assert_not_called()

    def test_description_passes_arrays_to_placement_in_input_order(self):
        die = 4*Frame().pitch
        populated = [dict(instance='ground', cell='IO_VSS', side='north', slot=1),
                     dict(instance='power', cell='IO_VDD', side='north', slot=0)]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            description = root/'chip.json'
            output = root/'output'
            for pads in ([], populated):
                data = dict(name='CHIP', die_dbu=[die, die], pads=pads, blocks=[], nets=[])
                description.write_text(json.dumps(data))
                with self.subTest(pads=pads), patch('generators.top.assemble.Assembly') as assembly:
                    self.assertEqual(zpdk45_top.main([str(description), '--out', str(output)]), 0)
                    assembly.assert_called_once()
                    self.assertEqual(assembly.call_args.args[0], data)
                    assembly.return_value.write.assert_called_once_with(output)

    def test_core_supply_pad_counts_through_repeated_children(self):
        reference = '''
.subckt IO_CVDD VSS VDD CVDD
.ends IO_CVDD
.subckt IO_CVSS VSS VDD CVSS
.ends IO_CVSS
.subckt CHILD VSS VDD P G
Xp VSS VDD P IO_CVDD
Xg VSS VDD G IO_CVSS
.ends CHILD
.subckt CHIP VSS VDD P G
Xa VSS VDD P G CHILD
Xb VSS VDD P G CHILD
.ends CHIP
'''
        pads = [dict(cell=cell, port=port) for cell, port in (('IO_CVSS', 'G'), ('IO_CVDD', 'P'))
                for _ in range(2)]
        self.assertEqual(list(zpdk45_top.supply_pad_mismatches(pads, reference, 'CHIP')), [])
        for pad in pads[::2]:
            placed = pads.copy()
            placed.remove(pad)
            self.assertEqual(list(zpdk45_top.supply_pad_mismatches(placed, reference, 'CHIP')),
                             [f"Supply pad count mismatch for {pad['cell']} on {pad['port']}: "
                              "reference 2, placement 1"])

    def test_core_pad_counts_follow_positional_ports_for_each_instance(self):
        reference = '''
.subckt IO_CVDD cvdd VSS VDD
.ends
.subckt IO_CVSS VSS cvss VDD
.ends
.subckt PAIR Power Ground
Xp POWER ringg ringp io_cvdd
Xg ringg ground ringp IO_CVSS
.ends
.subckt WRAPPER A B
Xpair b a Pair
.ends
.subckt CHIP Analog Digital Return
Xa return Analog WRAPPER
Xd RETURN Digital wrapper
.ends
'''
        pads = [dict(cell='IO_CVDD', port='Analog'), dict(cell='IO_CVDD', port='Digital'),
                dict(cell='IO_CVSS', port='Return'), dict(cell='IO_CVSS', port='Return')]

        def mismatches():
            return list(zpdk45_top.supply_pad_mismatches(pads, reference, 'CHIP'))

        self.assertEqual(mismatches(), [])
        pads[1]['port'] = 'Analog'
        self.assertEqual(mismatches(), [
            'Supply pad count mismatch for IO_CVDD on Analog: reference 1, placement 2',
            'Supply pad count mismatch for IO_CVDD on Digital: reference 1, placement 0',
        ])
        pads[1].update(cell='IO_CVSS', port='Digital')
        pads[2]['cell'] = 'IO_CVDD'
        self.assertEqual(mismatches(), [
            'Supply pad count mismatch for IO_CVDD on Digital: reference 1, placement 0',
            'Supply pad count mismatch for IO_CVDD on Return: reference 0, placement 1',
            'Supply pad count mismatch for IO_CVSS on Digital: reference 0, placement 1',
            'Supply pad count mismatch for IO_CVSS on Return: reference 2, placement 1',
        ])

    def test_child_local_plate_net_cannot_claim_a_top_port(self):
        reference = '''
.subckt IO_CVDD VSS VDD CVDD
.ends
.subckt CHILD G P
Xp G P Core IO_CVDD
.ends
.subckt CHIP VSS VDD Core
Xa VSS VDD CHILD
Xb VSS VDD CHILD
.ends
'''
        pads = [dict(cell='IO_CVDD', port='Core')] * 2
        self.assertEqual(list(zpdk45_top.supply_pad_mismatches(pads, reference, 'CHIP')), [
            'Supply pad count mismatch for IO_CVDD on Core: reference 0, placement 2',
            'Supply pad count mismatch for IO_CVDD on Xa/Core: reference 1, placement 0',
            'Supply pad count mismatch for IO_CVDD on Xb/Core: reference 1, placement 0',
        ])

    def test_core_pad_on_top_wire_uses_its_first_reference_spelling(self):
        reference = '''
.subckt IO_CVDD VSS VDD CVDD
.ends
.subckt BLOCK P
.ends
.subckt CHIP VSS VDD
Xload CorePower BLOCK
Xp VSS VDD corepower IO_CVDD
.ends
'''
        pads = [dict(cell='IO_CVDD', port='CorePower')]
        self.assertEqual(list(zpdk45_top.supply_pad_mismatches(pads, reference, 'CHIP')), [])

    def test_reference_core_pad_needs_its_plate_terminal(self):
        reference = '''
.subckt IO_CVDD VSS VDD other
.ends
.subckt CHIP G P Core
Xp G P Core IO_CVDD
.ends
'''
        with self.assertRaisesRegex(ValueError, 'IO_CVDD: missing plate terminal CVDD in reference'):
            list(zpdk45_top.supply_pad_mismatches([], reference, 'CHIP'))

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

    def assert_reference_top_refused(self, reference_cell, message):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            description = root/'chip.json'
            die = [3*Frame().pitch]*2
            description.write_text(json.dumps(dict(name='CHIP', die_dbu=die, pads=[], blocks=[], nets=[])))
            reference = root/'reference.cdl'
            reference.write_text(f'.subckt {reference_cell} VSS VDD\n.ends {reference_cell}\n')
            output = root/'output'
            output.mkdir()

            def write_layout(destination):
                destination.mkdir()
                (destination/'top.gds').touch()

            diagnostic = io.StringIO()
            with (patch('generators.top.assemble.Assembly') as assembly,
                  patch.object(zpdk45_top.zpdk45_lvs, 'main', return_value=2) as lvs,
                  redirect_stderr(diagnostic)):
                assembly.return_value.top.name = 'CHIP'
                assembly.return_value.write.side_effect = write_layout
                self.assertEqual(zpdk45_top.main([str(description), '--out', str(output/'chip'),
                                                 '--reference', str(reference)]), 2)
            self.assertEqual(diagnostic.getvalue().strip(), f'Assembly failed: {message}')
            self.assertEqual(list(output.iterdir()), [])
            assembly.assert_not_called()
            lvs.assert_not_called()

    def test_reference_top_case_mismatch_refused_before_assembly(self):
        self.assert_reference_top_refused(
            'Chip', 'Reference top subcircuit Chip must match the case of layout cell CHIP')

    def test_reference_without_top_subcircuit_refused(self):
        self.assert_reference_top_refused('OTHER', 'MISSING_SUBCKT')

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
