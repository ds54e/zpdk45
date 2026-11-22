# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Converter die pin plan, net ownership and top-wire estimates without EDA."""
from collections import defaultdict
from copy import deepcopy
from unittest import TestCase

from checks.mixed.converter import connections
from checks.mixed.layout_check import check_slots
from checks.mixed.wire_loads import CLAMP_FF, wire_paths
from examples.mixed.converter.layout import description
from examples.mixed.converter.supply_budget import current_bounds, read_record, supply_drops
from generators.io.cells import build
from generators.io.frame import Frame
from generators.top.description import ROTATIONS, ring
from models.passive.generate import Inputs as PassiveInputs


class ConverterLayout(TestCase):
    def setUp(self):
        self.design = connections()
        self.spec = description(self.design)

    def test_route_ownership(self):
        routed = {p: n['name'].lower() for n in self.spec['nets'] for p in n['pins']}
        expected = {block + '.' + port: net for block, b in self.design['blocks'].items()
                    for port, net in b['nets'].items()}
        for pad in self.design['pins'].values():
            for port, net in pad['nets'].items():
                if port != 'PAD' and (port == pad['plate'] or port not in ('VDD', 'VSS')):
                    expected[pad['instance'] + '.' + port] = net
        layout_names = {pad['nets']['ANA']: pin for pin, pad in self.design['pins'].items()
                        if pad['plate'] == 'ANA'}
        layout_names.update({pin: 'core_' + pin for pin, pad in self.design['pins'].items()
                             if pad['plate'] == 'PAD'})
        self.assertEqual(routed, {endpoint: layout_names.get(net, net) for endpoint, net in expected.items()})
        self.assertEqual({p['instance'] for p in self.spec['pads']},
                         {p['instance'] for p in self.design['pins'].values()})
        swapped = self.design['blocks']['comparator']['nets']
        swapped['VIN'], swapped['VRAMP'] = swapped['VRAMP'], swapped['VIN']
        changed = description(self.design)
        self.assertEqual(changed['pads'], self.spec['pads'])
        nets = {n['name']: n for n in changed['nets']}
        self.assertEqual(nets['vin']['pins'], ['pad_vin.ANA', 'comparator.VRAMP'])
        self.assertEqual(nets['vramp']['pins'], ['pad_vramp.ANA', 'comparator.VIN'])

    def test_implicit_pad_bindings(self):
        for port, net, message in [('VSS', 'vdd', 'IO ring'), ('PAD', 'pad_rst_n', 'external plate')]:
            with self.subTest(port=port):
                design = deepcopy(self.design)
                design['pins']['clk']['nets'][port] = net
                with self.assertRaisesRegex(ValueError, message):
                    description(design)
        self.design['pins']['extra'] = self.design['pins']['vin']
        with self.assertRaisesRegex(ValueError, 'every external pin'):
            description(self.design)

    def test_slots_observed_independently(self):
        pitch = Frame().pitch
        placed = []
        for location in ring(self.spec['die_dbu'], self.spec['pads'], pitch):
            x, y = location.origin
            # Rotate the two opposite corners of a square IO pad.
            quarter_turns = ROTATIONS.index(location.orientation)
            dx, dy = ((pitch, pitch), (-pitch, pitch), (-pitch, -pitch), (pitch, -pitch))[quarter_turns]
            placed.append(dict(instance=location.instance, cell=location.cell,
                               orientation=location.orientation,
                               bounds=[min(x, x+dx), min(y, y+dy), max(x, x+dx), max(y, y+dy)]))
        record = dict(die_dbu=self.spec['die_dbu'], placements=placed)
        check_slots(self.design, record, pitch)
        held, = (p for p in placed if p['instance'] == 'pad_vin')
        rising, = (p for p in placed if p['instance'] == 'pad_vramp')
        held['bounds'], rising['bounds'] = rising['bounds'], held['bounds']
        with self.assertRaisesRegex(AssertionError, 'vin is outside west slot 0'):
            check_slots(self.design, record, pitch)

    def test_clamp_floor_from_simulated_devices(self):
        capacitance = 0
        models = PassiveInputs().junctions
        for diode in build('IO_ANA').devices:
            model = models[diode.kind]
            self.assertEqual(model['tnom'], 27)
            area = diode.width_nm * diode.length_nm * 1e-18
            perimeter = 2 * (diode.width_nm + diode.length_nm) * 1e-9
            capacitance += area * model['cjd'] / (1 + 1/model.get('pbd', 1))**model.get('mjd', .5)
            capacitance += perimeter * model['cjswd'] / (1 + 1/model.get('pbswd', 1))**model.get('mjswd', .33)
        self.assertEqual(int(capacitance * 1e18) / 1000, CLAMP_FF)

    def estimates(self, spec, *, metal_r=1, via_r=1, cap_pf_per_um=.0001):
        # Unit resistances distinguish each endpoint transition from each
        # segment. The public assembler checks real access points in GDS.
        pins = defaultdict(dict)
        for net in spec['nets']:
            for path in net['paths']:
                for key, position in [('from', path['points'][0]), ('to', path['points'][-1])]:
                    instance, port = path[key].split('.')
                    layer = {'controller': 'metal4', 'comparator': 'metal2'}.get(instance, 'metal1')
                    pins[instance][port] = [(layer, *position)]
        record = dict(dbu_um=.0005, placements=[dict(instance=k, pins=v) for k, v in pins.items()])
        table = [f'set_layer_rc -layer metal{i} -resistance {metal_r} -capacitance {cap_pf_per_um}'
                 for i in range(1, 8)]
        table.extend(f'set_layer_rc -via via{i} -resistance {via_r}' for i in range(1, 7))
        return wire_paths(spec, record, Frame().inputs, '\n'.join(table), self.design)

    def drops(self, *, metal_r=1, via_r=1):
        paths, _, _ = self.estimates(self.spec, metal_r=metal_r, via_r=via_r)
        record = read_record()
        return supply_drops(current_bounds(record), paths, record['pad_paths'])

    def test_wire_rc_and_via_stacks(self):
        paths, analog, outputs = self.estimates(self.spec)
        rail = paths['comparator.VDD']
        # M1 -> M7 -> M1 -> M2, six parallel cuts at each of 13 levels.
        self.assertAlmostEqual(rail['via_ohm'], 13/6)
        self.assertAlmostEqual(rail['wire_ohm'], (16.3025 + 99.53)/8)
        avg_ua, _ = current_bounds(read_record())['comparator.VDD']
        self.assertAlmostEqual(self.drops()['comparator.VDD']['average_mv'],
                               ((16.3025 + 99.53)/8 + 13/6) * avg_ua/1000)
        self.assertAlmostEqual(analog['vramp']['wire_ff'], (6.5025+28.53)*.1)
        self.assertAlmostEqual(outputs['cmp']['wire_ff'], (71.7975+84.88)*.1)

    def test_missing_output_path(self):
        self.spec['nets'] = [n for n in self.spec['nets'] if n['name'] != 'core_done']
        with self.assertRaisesRegex(AssertionError, 'Missing block output wire load'):
            self.estimates(self.spec)

    def test_electrical_limits_and_shared_trunk(self):
        with self.assertRaisesRegex(AssertionError, 'wire exceeds'):
            self.estimates(self.spec, cap_pf_per_um=.001)
        with self.assertRaisesRegex(AssertionError, 'peak drop'):
            self.drops(metal_r=8)
        with self.assertRaisesRegex(AssertionError, 'average drop'):
            self.drops(via_r=1000)
        rail, = (n for n in self.spec['nets'] if n['name'] == 'VDD')
        comparator, controller = rail['paths']
        comparator['points'][1][0] = comparator['points'][2][0] = controller['points'][1][0]-1000
        with self.assertRaisesRegex(AssertionError, 'share a trunk'):
            self.estimates(self.spec)
