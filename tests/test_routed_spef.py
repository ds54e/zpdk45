# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0

from dataclasses import replace
from decimal import Decimal
import math
from types import SimpleNamespace as NS
import unittest

from checks.digital.routed_spef.fixture import (
    CORNERS, DATA, INVENTORY, PORTLESS_INVENTORY, TAP, network, portless_network,)
from checks.digital.routed_spef.oracle import EXCLUSIONS, hand_oracle, negative_controls, remove_net
from checks.digital.routed_spef.reader import equivalent_resistance, read_spef
from generators.digital.rcx.native import node_coordinates
from generators.digital.rcx.spef import (
    Ground, Mutual, Point, Resistor, escape_name, read_identity, serialize, unescape_name,)

class RoutedSpefTest(unittest.TestCase):
    def setUp(self):
        self.network = network()
        self.text = serialize(self.network, INVENTORY)

    def _with_wire(self, name, **changes):
        wire = replace(self.network.nets[name], **changes)
        return replace(self.network, nets={**self.network.nets, name: wire})

    def test_hand_round_trip_at_each_corner(self):
        for corner in CORNERS:
            with self.subTest(corner=corner):
                model = network(corner)
                text = serialize(model, INVENTORY)
                result = hand_oracle(text, corner)
                identity = read_identity(text)
                self.assertEqual(result.design, model.top)
                self.assertEqual(identity.provenance, model.provenance)
                self.assertEqual(identity.dbu_per_micron, model.dbu_per_micron)
                self.assertEqual(identity.exclusions, EXCLUSIONS)
                self.assertEqual(result.wires['out'].total, 0)

    def test_order_and_edge_orientation_do_not_change_bytes(self):
        nets = {}
        for name, wire in reversed(self.network.nets.items()):
            nets[name] = replace(wire, nodes=dict(reversed(wire.nodes.items())),
                landings=dict(reversed(wire.landings.items())),
                joins=tuple((b, a) for a, b in reversed(wire.joins)), resistors=tuple(Resistor(edge.b, edge.a,
                        edge.ohms) for edge in reversed(wire.resistors)), ground=tuple(reversed(wire.ground)),)
        caps = tuple(Mutual(cap.b, cap.a, cap.farads) for cap in reversed(self.network.mutual))
        inventory = replace(INVENTORY, nets={name: replace(net, terminals=net.terminals[::-1]) for name,
            net in reversed(INVENTORY.nets.items())})
        model = replace(self.network, nets=nets, mutual=caps)
        self.assertEqual(serialize(model, inventory).encode('ascii'), self.text.encode('ascii'))

    def test_name_codec_reserves_hierarchy_and_bus_syntax(self):
        spellings = {'data[0]': 'data[0]', 'stage$0': r'stage\$0', 'stage.1': r'stage\.1',
            '$gen+bit-1[12]': r'\$gen\+bit\-1[12]',}
        for logical, encoded in spellings.items():
            with self.subTest(logical=logical):
                self.assertEqual(escape_name(logical), encoded)
                self.assertEqual(unescape_name(encoded), logical)
        for logical in ('01', 'port[00]', 'pin[-1]', 'pin[0][1]', 'pin:1', 'pin/name',
                        r'pin\[1\]', 'pin name', 'π', '*1'):
            with self.subTest(logical=logical), self.assertRaisesRegex(ValueError, 'SPEF name'):
                escape_name(logical)
        for raw in ('stage$0', r'\data[0]', r'data\[0\]'):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, 'SPEF name'):
                unescape_name(raw)
        self.assertIn(r'*I chain/stage\.1:A I *D BUF_X1', self.text)

    def test_independent_reader_negative_controls(self):
        for name, (text, error) in negative_controls(self.text).items():
            with self.subTest(control=name), self.assertRaisesRegex(ValueError, error):
                hand_oracle(text)

    def test_reader_requires_matching_declarations_for_each_connected_port(self):
        header, port_section = self.text.split('*PORTS\n', 1)
        _, nets = port_section.split('\n*D_NET ', 1)
        cases = (
            (header + '*D_NET ' + nets, r'Missing SPEF \*PORTS declaration'),
            (self.text.replace('\nout O\n', '\n'), r'Missing SPEF \*PORTS declaration for out'),
            (self.text.replace('*P out O\n', '*P out I\n'), 'Conflicting SPEF port direction for out'),
            (self.text.replace('*P clk I\n', '*P clk I\n*P out I\n'), 'Conflicting SPEF port direction for out'),
        )
        for text, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                read_spef(text)

    def test_reader_checks_excluded_ports_against_inventory_when_available(self):
        expected = read_spef(self.text, inventory=INVENTORY).ports
        self.assertEqual(read_spef(self.text).ports, expected)
        self.assertEqual({name: expected[name] for name in ('stub', 'vdd', 'vss')},
                         {'stub': 'I', 'vdd': 'I', 'vss': 'I'})
        cases = (
            (self.text.replace('\nstub I\n', '\n'), r'Missing SPEF \*PORTS declarations.*stub'),
            (self.text.replace('\nstub I\n', '\nstub O\n'), 'Conflicting SPEF port direction for stub'),
            (self.text.replace('*PORTS\n', '*PORTS\nextra O\n'), 'unused ports.*extra'),
        )
        for text, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                read_spef(text, inventory=INVENTORY)

    def test_reader_bounds_unused_ports_by_excluded_stubs(self):
        nets = PORTLESS_INVENTORY.nets.copy()
        source = nets['src']
        nets['src'] = replace(source, terminals=(replace(source.terminals[0], name='sense', master=None),))
        inventory = replace(PORTLESS_INVENTORY, nets=nets)
        text = serialize(portless_network(), inventory)
        self.assertEqual(read_spef(text).ports, {'sense': 'I'})
        self.assertEqual(read_spef(text, inventory=inventory).ports, {'sense': 'I'})
        with self.assertRaisesRegex(ValueError, 'unused ports'):
            read_spef(text.replace('*PORTS\n', '*PORTS\nextra1 O\nextra2 O\n'))

    def test_reader_requires_strict_identity_object(self):
        lines = self.text.splitlines()
        index = next(i for i, line in enumerate(lines) if line.startswith('// ZPDK45_ROUTED '))
        for payload, error in (
            ('["list_with_nan", NaN]', 'non-standard constant NaN'),
            ('{"value": Infinity}', 'non-standard constant Infinity'),
            ('{"schema": 1, "schema": 1}', 'duplicate key'),
            ('[]', 'must be a JSON object'),
            ('null', 'must be a JSON object'),
        ):
            lines[index] = '// ZPDK45_ROUTED ' + payload
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, error):
                read_spef('\n'.join(lines))

    def test_charge_and_reciprocity_are_checked_separately(self):
        cases = ((self.text.replace('*D_NET near 5.0\n', '*D_NET near 4.0\n'), 'Charge total differs on near'),
            (self.text.replace('2 near_mon tap[0]:2 2.0\n', '') .replace('*D_NET near 5.0', '*D_NET near 3.0'),
                'Charge ledger lacks an identical reciprocal capacitor'),
            (self.text.replace('2 near_mon tap[0]:2 2.0\n', '2 near_mon tap[0]:2 3.0\n')
                .replace('*D_NET near 5.0', '*D_NET near 6.0'), 'Charge ledger lacks an identical reciprocal'))
        for text, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                read_spef(text)

    def test_inventory_requires_exact_top_net_pin_and_classification(self):
        cases = ((replace(self.network, top='other'), 'Design name differs'),
            (replace(self.network, nets={name: wire for name, wire in self.network.nets.items() if name != 'clk'}),
                'Net coverage.*clk'), (self._with_wire(DATA, landings={DATA: 1, 'stage$0/A[1]': 2}),
                r'Terminal name coverage.*stage\$0/A\[1\]'),
            (self._with_wire('clk', kind='signal'), 'Net classification differs on clk'))
        for model, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                serialize(model, INVENTORY)
        out = INVENTORY.nets['out']
        collision = replace(INVENTORY, nets={**INVENTORY.nets, 'out': replace(
            out, terminals=out.terminals + (out.terminals[0],))})
        self.assertRaisesRegex(ValueError, 'Terminal name collision.*out', serialize, self.network, collision)

    def test_physical_nodes_must_be_connected_after_ideal_joins(self):
        tap, near = self.network.nets[TAP], self.network.nets['near']
        nodes = {**tap.nodes, 6: Point(12, 34, 'metal1'), 7: Point(12, 35, 'metal1')}
        cases = ((self._with_wire(TAP, joins=()), 'Coincident nodes.*need an ideal join'),
            (self._with_wire(TAP, resistors=tap.resistors[1:]), 'Connectivity error'), (self._with_wire(TAP,
                    nodes={**tap.nodes, 6: nodes[6]}), 'Orphan nodes'), (self._with_wire(TAP, nodes=nodes,
                    resistors=tap.resistors + (Resistor(6, 7, 1),)), 'Connectivity error.*6, 7'), (self._with_wire(
                    'near', nodes={**near.nodes, 2: tap.nodes[2]}), 'Short between nets'), (self._with_wire(TAP,
                    resistors=tap.resistors + (Resistor(3, 5, 1),)), 'Resistor shorted by an ideal join'),
            (self._with_wire(TAP, nodes={**tap.nodes, 2: Point(100.5, 0, 'metal1')}), 'Invalid layout node'),
            (self._with_wire(TAP, nodes={**tap.nodes, 2**31: Point(1, 2, 'metal1')}), 'Invalid layout node'),
            (self._with_wire(TAP, joins=((3, 99),)), 'Unknown node'))
        for model, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                serialize(model, INVENTORY)

    def test_colliding_polygon_ports_move_only_to_a_free_unclaimed_centre(self):
        node = lambda i, kind, x: NS(object_id=lambda: i, layer=lambda: 0, port_index=lambda: i, type=lambda: kind,
                                     location=lambda: NS(center=lambda: NS(x=x * .0005, y=0.)))  # micrometres
        for kinds, own, *spots in (('VP', 400, 100, 400), ('VP', 200, 100, 100), ('VV', 400, 100, 100), ('PP', 300, 100, 100), ('PP', 400, 300, 400)):
            nodes, ids = [node(*row) for row in zip(range(1, 6), f'V{kinds}VV', (0, 100, 100, 200, 500))], range(6)
            poly = {0: {i: NS(bbox=lambda x=x: NS(center=lambda: NS(x=x, y=0))) for i, x in ((2, 300), (3, own))}}
            points, anchors = node_coordinates(NS(RNode=NS(PolygonPort='P')), nodes, ids, ids, poly, {0: 'metal4'}, .0005)
            model, want = self._with_wire(TAP, nodes={i: Point(*points[i]) for i in points}), [[x, 0, 'metal4'] for x in spots]
            self.assertEqual(([points[2], points[3]], anchors[1:3]), (want, [[2, want[0]], [3, want[1]]]))
            if spots == [100, 100]: self.assertRaisesRegex(ValueError, 'Coincident.*ideal join', serialize, model, INVENTORY)
            else: self.assertEqual(serialize(model, INVENTORY), self.text)

    def test_equal_coordinates_on_different_layers_are_distinct(self):
        tap, near = self.network.nets[TAP], self.network.nets['near']
        network = self._with_wire('near', nodes={**near.nodes, 2: replace(tap.nodes[2], layer='metal2')})
        self.assertEqual(serialize(network, INVENTORY), self.text)

    def test_shared_landing_has_exact_zero_resistance_without_physical_elements(self):
        out = self.network.nets['out']
        model = self._with_wire('out', nodes={1: out.nodes[1]},
                                landings={'out': 1, 'chain/stage.1/Y': 1}, resistors=())
        wire = read_spef(serialize(model, INVENTORY)).wires['out']
        self.assertEqual(wire.total, 0)
        self.assertEqual(wire.resistors, [('chain/stage.1/Y', 'out', Decimal(0))])
        self.assertEqual(equivalent_resistance(wire, 'out', 'chain/stage.1/Y'), 0)

    def test_parallel_resistors_are_combined_after_ideal_joins(self):
        tap = self.network.nets[TAP]
        model = self._with_wire(TAP, resistors=tap.resistors + (Resistor(4, 2, 60), Resistor(5, 2, 30)))
        wire = read_spef(serialize(model, INVENTORY)).wires[TAP]
        self.assertEqual(len(wire.resistors), 4)
        self.assertIn(('spur', 'tap[0]:2', Decimal(20)), wire.resistors)
        self.assertIn(('tap[0]', 'tap[0]:2', Decimal(15)), wire.resistors)
        self.assertEqual(equivalent_resistance(wire, 'spur', TAP), 35)

    def test_capacitance_only_combines_ground_and_represents_mutual_once_physically(self):
        model = self._with_wire(TAP, ground=(Ground(3, 1e-15), Ground(5, 3e-15)))
        hand_oracle(serialize(model, INVENTORY))
        first = self.network.mutual[0]
        for caps in ((first, Mutual(first.b, first.a, first.farads)),
                     (Mutual(('near', 2), (TAP, 3), 2e-15), Mutual((TAP, 5), ('near', 2), 1e-15))):
            with self.subTest(caps=caps), self.assertRaisesRegex(ValueError, 'Duplicate physical mutual'):
                serialize(replace(self.network, mutual=caps), INVENTORY)
        for cap in (Mutual((TAP, 2), (TAP, 3), 2e-15), Mutual(('stub', 1), (TAP, 2), 2e-15)):
            with self.subTest(cap=cap), self.assertRaisesRegex(ValueError, 'two distinct included nets'):
                serialize(replace(self.network, mutual=(cap,)), INVENTORY)
        with self.assertRaisesRegex(ValueError, 'Unknown mutual capacitance node'):
            serialize(replace(self.network, mutual=(replace(first, b=(TAP, 99)),)), INVENTORY)

    def test_nonpositive_and_nonfinite_elements_are_rejected(self):
        tap = self.network.nets[TAP]
        for value in (0., -2., math.inf, -math.inf, math.nan, True):
            variants = ((self._with_wire(TAP, resistors=(replace(tap.resistors[0], ohms=value),)),
                    'Wire resistance'), (self._with_wire(TAP, ground=(Ground(3, value),)), 'Ground capacitance'),
                (replace(self.network, mutual=(replace(self.network.mutual[0], farads=value),)),
                    'Mutual capacitance'))
            for model, error in variants:
                with self.subTest(value=value, element=error), self.assertRaisesRegex(ValueError, error):
                    serialize(model, INVENTORY)
        with self.assertRaisesRegex(ValueError, 'Capacitance in FF'):
            serialize(self._with_wire(TAP, ground=(Ground(3, 1e300),)), INVENTORY)

    def test_reader_numeric_range_does_not_turn_elements_into_zero_or_infinity(self):
        tap = self.network.nets[TAP]
        for value in (1e-100, 1e100):
            wire = (replace(tap.resistors[0], ohms=value), *tap.resistors[1:])
            with self.subTest(resistance=value), self.assertRaisesRegex(ValueError, 'OpenSTA numeric range'):
                serialize(self._with_wire(TAP, resistors=wire), INVENTORY)
        for value in (1e-46, 1e100):
            with self.subTest(capacitance=value), self.assertRaisesRegex(ValueError, 'OpenSTA numeric range'):
                serialize(self._with_wire(TAP, ground=(Ground(3, value),)), INVENTORY)
        tiny = Resistor(2, 4, 2.0**-149)
        with self.assertRaisesRegex(ValueError, 'Equivalent wire resistance.*numeric range'):
            serialize(self._with_wire(TAP, resistors=tap.resistors[:2] + (tiny, tiny)), INVENTORY)

    def test_capacitance_rounds_to_float_before_opensta_unit_conversion(self):
        underflow = math.nextafter(2.0**-150, math.inf)
        minimum = 2.0**-149
        for value in (underflow, minimum):
            ground = self._with_wire(TAP, ground=(Ground(3, value),))
            for model in (ground, replace(self.network, mutual=(replace(self.network.mutual[0], farads=value),))):
                with self.subTest(value=value, model='ground' if model is ground else 'mutual'):
                    if value == underflow:
                        with self.assertRaisesRegex(ValueError, 'Capacitance in F.*numeric range'):
                            serialize(model, INVENTORY)
                    else:
                        result = read_spef(serialize(model, INVENTORY))
                        actual = (result.wires[TAP].ground[TAP] if model is ground else
                                  next(iter(result.mutual.values())))
                        self.assertEqual(float(actual), minimum)

    def test_element_and_total_at_int32_boundary_have_real_tokens(self):
        value = 2**31
        model = replace(self._with_wire(DATA, resistors=(Resistor(1, 2, value),),
                                        ground=(Ground(2, value * 1e-15),)), mutual=())
        text = serialize(model, INVENTORY)
        self.assertIn(f'*D_NET {DATA} {value}.0\n', text)
        self.assertIn(rf'1 stage\$0:A {value}.0' '\n', text)
        self.assertIn(rf'1 {DATA} stage\$0:A {value}.0' '\n', text)

    def test_portless_top_omits_ports_section(self):
        text = serialize(portless_network(), PORTLESS_INVENTORY)
        self.assertNotIn('*PORTS', text)
        result = read_spef(text)
        self.assertEqual(result.ports, {})
        self.assertEqual(set(result.wires), {'link'})
        self.assertEqual(equivalent_resistance(result.wires['link'], 'source_buf/Y', 'load_buf/A'), 20)
        with self.assertRaisesRegex(ValueError, 'Empty SPEF PORTS section'):
            read_spef(text.replace('\n*D_NET', '\n*PORTS\n*D_NET'))

    def test_at_least_one_included_net_is_required(self):
        network = portless_network()
        model = replace(network, nets={name: network.nets[name] for name in ('src', 'sink')})
        inventory = replace(PORTLESS_INVENTORY, nets={name: PORTLESS_INVENTORY.nets[name] for name in model.nets})
        self.assertRaisesRegex(ValueError, 'requires at least one included net', serialize, model, inventory)
        with self.assertRaisesRegex(ValueError, 'requires at least one included net'):
            read_spef(remove_net(serialize(network, PORTLESS_INVENTORY), 'link'))

    def test_exclusions_need_reasons_and_cannot_hide_elements(self):
        cases = ((self._with_wire('stub', exclusion=None), 'one-terminal-stub exclusion on stub'),
            (self._with_wire('vss', exclusion=None), 'classification or exclusion on vss'),
            (self._with_wire(TAP, exclusion='one-terminal-stub'), 'Unexpected exclusion on tap'), (self._with_wire(
                    'stub', nodes={1: Point(1, 1, 'metal1')}), 'Excluded net contains routed elements on stub'))
        for model, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                serialize(model, INVENTORY)

    def test_schema_dbu_and_release_consumer_fail_closed(self):
        for schema, dbu, error in ((2, 1000, 'schema'), (True, 1000, 'schema'), (1, 0, 'DBU'), (1, 1000., 'DBU')):
            model = replace(self.network, schema=schema, dbu_per_micron=dbu)
            with self.subTest(schema=schema, dbu=dbu), self.assertRaisesRegex(ValueError, error):
                serialize(model, INVENTORY)
        with self.assertRaisesRegex(ValueError, 'Release mode requires extracted provenance'):
            read_identity(self.text, release=True)
        with self.assertRaisesRegex(ValueError, 'Release mode requires extracted provenance'):
            serialize(self.network, INVENTORY, release=True)
        for bad in (self.text.replace('*DESIGN "routed_top"', '*DESIGN "other"'),
                    '\n'.join(line for line in self.text.splitlines() if not line.startswith('//')),
                    self.text.replace('"schema":1', '"schema":10,"schema":1')):
            with self.subTest(identity=bad[:40]), self.assertRaisesRegex(ValueError, 'identity'):
                read_identity(bad, release=True)
        identity = replace(self.network.provenance, kind='extracted')
        model = replace(self.network, provenance=identity)
        self.assertEqual(read_identity(serialize(model, INVENTORY, release=True), release=True)
                         .provenance, identity)
