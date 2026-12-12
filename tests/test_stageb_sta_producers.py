# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Coupling extraction, extra comparison designs, SRAM handoff inputs and start-order estimates."""
from contextlib import redirect_stderr
from dataclasses import asdict
import importlib.util
import io
import json
import math
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from checks import run_all
from checks.digital.paths import compare
from checks.digital.paths.physical import Liberty, read_cdl
from checks.digital.paths.results import arrival_interval
from checks.digital.paths.timing import Point, TimingPath
from checks.digital.paths.slice import (CoupledWire, Circuit, Network, audit_network, card_audit,
                                        checked_coupling, finite_number, make_network)
from generators.digital.flow.physical import namespaced_cdl, write_cdl

ROOT = Path(__file__).resolve().parents[1]
DRIVER, RECEIVER = 'u1/Y', 'u2/A'

ROUTED_SPEF = '''*SPEF "IEEE 1481-1998"
*DESIGN "t"
*DATE ""
*VENDOR "ZPDK45"
*PROGRAM "ZPDK45"
*VERSION "1"
*DESIGN_FLOW "PIN_CAP NONE"
*DIVIDER /
*DELIMITER :
*BUS_DELIMITER [ ]
*T_UNIT 1 PS
*C_UNIT 1 FF
*R_UNIT 1 OHM
*L_UNIT 1 HENRY
// ZPDK45_ROUTED {}
*D_NET a 3.5
*CONN
*I u1:Y O *D INV
*I u2:A I *D INV
*CAP
1 u1:Y 1
2 u2:A 2
3 u2:A u4:A 0.5
*RES
1 u1:Y u2:A 10
*END
*D_NET b 1.5
*CONN
*I u3:Y O *D INV
*I u4:A I *D INV
*CAP
1 u3:Y 0.5
2 u4:A 0.5
3 u4:A u2:A 0.5
*RES
1 u3:Y u4:A 20
*END
'''


UNCOUPLED = object()


def coupled_fixture(coupling=UNCOUPLED):
    """A two-terminal routed net with one resistor, as the slice builder consumes it."""
    wire = CoupledWire(terminals={DRIVER: 'O', RECEIVER: 'I'}, masters={},
                       capacitors={DRIVER: 1., RECEIVER: 2.}, resistors=[(DRIVER, RECEIVER, 10.)],
                       coupling={} if coupling is UNCOUPLED else coupling)
    design = SimpleNamespace(signal=lambda terminal: 'n1',
                             instances={'u2': SimpleNamespace(master='INV')})
    liberty = SimpleNamespace(pin_load_ff=lambda master, pin, rising: 3.)
    spef = SimpleNamespace(wires={'n1': wire})
    terminals = {DRIVER: 'output', RECEIVER: 'input'}
    args = (design, liberty, spef, {'n1': terminals}, DRIVER, True, {RECEIVER}, {})
    return make_network(*args), (design, liberty, spef, terminals, {RECEIVER}, {})


def audited_network(spef, net='a', *, masters=('u1', 'u2'), load_ff=3., kinds=None):
    """Build and audit the network of one SPEF net whose receivers are every terminal but the driver."""
    kinds = kinds or {DRIVER: 'output', RECEIVER: 'input'}
    design = SimpleNamespace(signal=lambda terminal: net,
                             instances={name: SimpleNamespace(master='INV') for name in masters})
    liberty = SimpleNamespace(pin_load_ff=lambda *_: load_ff)
    retained = set(kinds) - {DRIVER}
    network = make_network(design, liberty, spef, {net: kinds}, DRIVER, True, retained.copy(), {})
    audit_network(network, design, liberty, spef, kinds, retained, {})
    return network


def write_comparison(directory, record):
    target = Path(directory)/'sram_ctrl'/'run'
    target.mkdir(parents=True)
    (target/'comparison.json').write_text(json.dumps(record))


def deck_caps(network, *, lumped):
    circuit = Circuit()
    circuit.emit_network(network, lumped=lumped)
    return [float(re.fullmatch(r'C\d+ \S+ 0 (\S+)f', line)[1]) for line in circuit.lines if line[0] == 'C']


def simulated_ff(network):
    """The capacitance of the network in the deck: a transistor receiver is simulated, not a load."""
    return network.total_ff - sum(load.ff for load in network.loads if load.kind == 'transistor')


class CouplingFromExtractionTests(unittest.TestCase):
    def test_uncoupled_extraction_has_an_empty_coupling_record(self):
        network, _ = coupled_fixture()
        self.assertEqual(network.coupling_caps, {})
        self.assertEqual(asdict(network)['coupling_caps'], {})
        self.assertEqual(network.total_ff, 6.)
        self.assertEqual(sum(deck_caps(network, lumped=False)), 3.)
        self.assertEqual(simulated_ff(network), 3.)

    def test_placement_wire_without_the_field_gives_no_coupling(self):
        from checks.digital.paths.physical import Wire
        wire = Wire(terminals={DRIVER: 'O', RECEIVER: 'I'}, capacitors={DRIVER: 1., RECEIVER: 2.},
                    resistors=[(DRIVER, RECEIVER, 10.)])
        design = SimpleNamespace(signal=lambda terminal: 'n1',
                                 instances={'u2': SimpleNamespace(master='INV')})
        network = make_network(design, SimpleNamespace(pin_load_ff=lambda *_: 3.),
                               SimpleNamespace(wires={'n1': wire}), {'n1': {DRIVER: 'output', RECEIVER: 'input'}},
                               DRIVER, True, {RECEIVER}, {})
        self.assertEqual(network.coupling_caps, {})

    def test_extracted_coupling_is_audited_and_loads_the_measured_deck_once(self):
        zero, _ = coupled_fixture()
        network, rest = coupled_fixture({RECEIVER: 0.5, DRIVER: 0})
        audit_network(network, *rest)
        self.assertEqual(network.coupling_caps, {RECEIVER: 0.5, DRIVER: 0.})
        self.assertEqual(network.total_ff, 6.5)
        record = json.loads(json.dumps(dict(asdict(network), retained=sorted(network.retained))))
        self.assertTrue(all(math.isfinite(ff) and ff >= 0 for ff in record['coupling_caps'].values()))
        for lumped in (False, True):
            with self.subTest(lumped=lumped):
                # The audited fF and the load of the simulated network agree and count once.
                self.assertEqual(sum(deck_caps(network, lumped=lumped)), simulated_ff(network))
                self.assertEqual(sum(deck_caps(network, lumped=lumped)) - sum(deck_caps(zero, lumped=lumped)), .5)

    def test_changing_the_coupling_changes_the_measured_network(self):
        weak, _ = coupled_fixture({RECEIVER: 0.})
        strong, _ = coupled_fixture({RECEIVER: 100.})
        self.assertEqual(strong.total_ff - weak.total_ff, 100.)
        self.assertEqual(sum(deck_caps(strong, lumped=False)) - sum(deck_caps(weak, lumped=False)), 100.)
        first, second = Circuit(), Circuit()
        first.emit_network(weak, lumped=False)
        second.emit_network(strong, lumped=False)
        self.assertNotEqual(first.lines, second.lines)

    def test_invalid_extracted_coupling_is_rejected(self):
        for label, value in (('nan', math.nan), ('inf', math.inf), ('negative infinity', -math.inf),
                             ('negative', -0.1), ('text', '0.5'), ('boolean', True), ('none', None),
                             ('overflowing integer', 10**401)):
            with self.subTest(label), self.assertRaisesRegex(ValueError, 'Invalid coupling'):
                coupled_fixture({RECEIVER: value})
        with self.assertRaisesRegex(ValueError, 'unknown node'):
            coupled_fixture({'u9/A': 1.})

    def test_coupling_record_must_be_a_dict(self):
        for record in (None, [1.], '1', 1.):
            with self.subTest(record=record), self.assertRaisesRegex(ValueError, 'must map nodes'):
                checked_coupling('n1', record, {RECEIVER})
        self.assertEqual(checked_coupling('n1', {}, set()), {})
        self.assertFalse(finite_number(10**401))
        self.assertTrue(finite_number(3))

    def test_builder_rejects_a_malformed_coupling_field_as_an_input_error(self):
        # The field is checked as the extraction gave it: no conversion may repair it.
        for label, record in (('empty list', []), ('pair list', [(RECEIVER, 0.5)]), ('none', None),
                              ('text', '0.5'), ('number', 1.)):
            with self.subTest(label), self.assertRaisesRegex(ValueError, 'must map nodes'):
                coupled_fixture(record)

    def test_audit_rejects_a_network_that_differs_from_the_extraction(self):
        for label, caps in (('nan', {RECEIVER: math.nan}), ('negative', {RECEIVER: -1.}),
                            ('changed', {RECEIVER: 0.6}), ('extra node', {RECEIVER: 0.5, DRIVER: 0.1}),
                            ('lost', {}), ('null', None), ('list', [0.5]), ('huge', {RECEIVER: 10**401})):
            network, rest = coupled_fixture({RECEIVER: 0.5})
            network.coupling_caps = caps
            with self.subTest(label), self.assertRaises(ValueError):
                audit_network(network, *rest)
        network, rest = coupled_fixture()
        network.coupling_caps = {RECEIVER: 0.5}
        with self.assertRaises(ValueError):
            audit_network(network, *rest)
        network, rest = coupled_fixture()
        network.coupling_caps = None
        with self.assertRaisesRegex(ValueError, 'must map nodes'):
            audit_network(network, *rest)

    def test_network_without_the_field_still_builds(self):
        network = Network('n', 'u/Y', True, set(), [], {}, [], False)
        self.assertEqual(network.coupling_caps, {})


class RoutedSpefTests(unittest.TestCase):
    def test_reads_ground_coupling_resistors_and_terminals_from_one_file(self):
        spef = compare.RoutedSpef(ROUTED_SPEF)
        wire = spef.wires['a']
        self.assertEqual(wire.terminals, {DRIVER: 'O', RECEIVER: 'I'})
        self.assertEqual(wire.masters, {DRIVER: 'INV', RECEIVER: 'INV'})
        self.assertEqual(wire.capacitors, {DRIVER: 1., RECEIVER: 2.})
        self.assertEqual(wire.coupling, {RECEIVER: 0.5})
        self.assertEqual(wire.resistors, [(DRIVER, RECEIVER, 10.)])
        self.assertEqual(spef.wires['b'].coupling, {'u4/A': 0.5})

    def test_network_from_the_extraction_carries_nonzero_coupling(self):
        network = audited_network(compare.RoutedSpef(ROUTED_SPEF))
        self.assertEqual(network.coupling_caps, {RECEIVER: 0.5})
        # The OpenSTA net capacitance of the same SPEF: ground, coupling and the Liberty pin load.
        self.assertEqual(network.total_ff, 1. + 2. + 0.5 + 3.)
        self.assertEqual(sum(deck_caps(network, lumped=False)), simulated_ff(network))

    def test_added_load_keeps_the_ledger_and_the_coupling(self):
        spef = compare.RoutedSpef(ROUTED_SPEF)
        loaded = compare.RoutedSpef(spef.with_load('a', DRIVER, 4.))
        self.assertEqual(loaded.wires['a'].capacitors, {DRIVER: 5., RECEIVER: 2.})
        self.assertEqual(loaded.wires['a'].coupling, {RECEIVER: 0.5})
        self.assertEqual(loaded.wires['b'].capacitors, spef.wires['b'].capacitors)
        self.assertIn('*D_NET a 7.5', loaded.text)
        # A terminal without a ground capacitor gets a new numbered row.
        bare = ROUTED_SPEF.replace('1 u1:Y 1\n2 u2:A 2\n3 u2:A u4:A 0.5', '1 u2:A 2\n2 u2:A u4:A 0.5'
                                   ).replace('*D_NET a 3.5', '*D_NET a 2.5')
        added = compare.RoutedSpef(compare.RoutedSpef(bare).with_load('a', DRIVER, 1.5))
        self.assertEqual(added.wires['a'].capacitors[DRIVER], 1.5)

    def test_added_load_numbers_the_new_capacitor_by_records_not_by_lines(self):
        # A blank line between records does not count: the reader numbers element records only.
        # The driver has no ground capacitor here, so the load is a new record.
        plain = '1 u1:Y 1\n2 u2:A 2\n3 u2:A u4:A 0.5'
        bodies = {'blank between': '1 u2:A 2\n\n2 u2:A u4:A 0.5',
                  'blank first': '\n1 u2:A 2\n2 u2:A u4:A 0.5',
                  'blank last': '1 u2:A 2\n2 u2:A u4:A 0.5\n',
                  'several blanks': '\n1 u2:A 2\n\n\n2 u2:A u4:A 0.5\n\n',
                  'no blank': '1 u2:A 2\n2 u2:A u4:A 0.5'}
        for label, body in bodies.items():
            with self.subTest(label):
                text = ROUTED_SPEF.replace(plain, body).replace('*D_NET a 3.5', '*D_NET a 2.5')
                spef = compare.RoutedSpef(text)
                self.assertNotIn(DRIVER, spef.wires['a'].capacitors)
                loaded = compare.RoutedSpef(spef.with_load('a', DRIVER, 4.))
                self.assertEqual(loaded.wires['a'].capacitors[DRIVER], 4.)
                self.assertEqual(loaded.wires['a'].coupling, {RECEIVER: 0.5})
                self.assertEqual(loaded.wires['b'].coupling, spef.wires['b'].coupling)

    def test_added_load_finds_a_terminal_whose_connection_row_uses_tabs(self):
        # The reader splits connection rows on any whitespace, so the replay must as well.
        # The driver has no ground capacitor here, so the load is a new record found by its row.
        plain = '1 u1:Y 1\n2 u2:A 2\n3 u2:A u4:A 0.5'
        bare = ROUTED_SPEF.replace(plain, '1 u2:A 2\n2 u2:A u4:A 0.5').replace('*D_NET a 3.5', '*D_NET a 2.5')
        row = '*I u1:Y O *D INV'
        for label, tabbed in {'tab after the keyword': '*I\tu1:Y O *D INV',
                              'tabs between all fields': '*I\tu1:Y\tO\t*D\tINV',
                              'several spaces': '*I   u1:Y O *D INV'}.items():
            with self.subTest(label):
                spef = compare.RoutedSpef(bare.replace(row, tabbed))
                self.assertNotIn(DRIVER, spef.wires['a'].capacitors)
                loaded = compare.RoutedSpef(spef.with_load('a', DRIVER, 4.))
                self.assertEqual(loaded.wires['a'].capacitors[DRIVER], 4.)
                self.assertEqual(loaded.wires['a'].capacitors[RECEIVER], 2.)
                self.assertEqual(loaded.wires['a'].coupling, {RECEIVER: 0.5})
        # A port row (`*P`) with a tab is found the same way.
        head, tail = bare.split('*D_NET b')
        port = head.replace(row, '*P\tclk O').replace('u1:Y', 'clk') + '*D_NET b' + tail
        spef = compare.RoutedSpef(port)
        self.assertEqual(compare.RoutedSpef(spef.with_load('a', 'clk', 4.)).wires['a'].capacitors['clk'], 4.)
        # A terminal that no connection row names is still refused.
        with self.assertRaisesRegex(ValueError, 'No SPEF terminal'):
            compare.RoutedSpef(bare.replace(row, '*I\tu1:Y O *D INV')).with_load('a', 'u9/Y', 1.)

    def test_added_load_finds_a_later_net_whose_header_uses_tabs_or_leading_blanks(self):
        # The reader splits `*D_NET` headers on any whitespace, so the replay must find the section.
        for label, header in {'tab after the keyword': '*D_NET\tb 1.5',
                              'leading blanks': '  *D_NET b 1.5',
                              'leading tab and tabs between': '\t*D_NET\tb\t1.5'}.items():
            with self.subTest(label):
                spef = compare.RoutedSpef(ROUTED_SPEF.replace('*D_NET b 1.5', header))
                self.assertEqual(spef.wires['b'].capacitors['u3/Y'], .5)
                loaded = compare.RoutedSpef(spef.with_load('b', 'u3/Y', 4.))
                self.assertEqual(loaded.wires['b'].capacitors['u3/Y'], 4.5)
                self.assertEqual(loaded.wires['b'].coupling, spef.wires['b'].coupling)
                self.assertEqual(loaded.wires['a'].capacitors, spef.wires['a'].capacitors)
                self.assertIn('*D_NET b 5.5', loaded.text)

    def test_added_load_rejects_bad_requests(self):
        spef = compare.RoutedSpef(ROUTED_SPEF)
        for value in (0, -1., math.nan, math.inf, 10**401, '1'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'finite and positive'):
                spef.with_load('a', DRIVER, value)
        with self.assertRaisesRegex(ValueError, 'No SPEF section'):
            spef.with_load('missing', DRIVER, 1.)
        with self.assertRaisesRegex(ValueError, 'No SPEF terminal'):
            spef.with_load('a', 'u9/Y', 1.)

    def test_malformed_or_inconsistent_spef_is_rejected(self):
        for label, text in (('lost reciprocal', ROUTED_SPEF.replace('3 u4:A u2:A 0.5', '3 u4:A 0.5')
                             .replace('*D_NET b 1.5', '*D_NET b 1.0')),
                            ('wrong total', ROUTED_SPEF.replace('*D_NET a 3.5', '*D_NET a 4.5')),
                            ('nan', ROUTED_SPEF.replace('2 u2:A 2', '2 u2:A nan')),
                            ('empty', ROUTED_SPEF.split('*D_NET')[0])):
            with self.subTest(label), self.assertRaises(ValueError):
                compare.RoutedSpef(text)

    def test_zero_ohm_terminal_alias_is_one_electrical_node(self):
        alias = ROUTED_SPEF.replace('1 u1:Y u2:A 10', '1 u1:Y u2:A 0')
        wire = compare.RoutedSpef(alias).wires['a']
        self.assertEqual(wire.resistors, [(DRIVER, RECEIVER, 0.)])
        # Both terminals keep their identity, ground capacitance and coupling.
        self.assertEqual(wire.terminals, {DRIVER: 'O', RECEIVER: 'I'})
        self.assertEqual(wire.capacitors, {DRIVER: 1., RECEIVER: 2.})
        self.assertEqual(wire.coupling, {RECEIVER: 0.5})
        network = audited_network(compare.RoutedSpef(alias))
        self.assertEqual(network.total_ff, 1. + 2. + 0.5 + 3.)
        for lumped in (False, True):
            circuit = Circuit()
            actual = circuit.emit_network(network, lumped=lumped)
            with self.subTest(lumped=lumped):
                self.assertEqual(actual[DRIVER], actual[RECEIVER])
                self.assertEqual([line for line in circuit.lines if line[0] == 'R'], [])
                # No capacitance is lost by joining the nodes.
                self.assertEqual(sum(deck_caps(network, lumped=lumped)), simulated_ff(network))
        # A zero-ohm alias on one net does not stop the others from being read.
        both = ROUTED_SPEF.replace('1 u3:Y u4:A 20', '1 u3:Y u4:A 0').replace('1 u1:Y u2:A 10', '1 u1:Y u2:A 0')
        self.assertEqual(sorted(compare.RoutedSpef(both).wires), ['a', 'b'])

    def test_a_resistor_between_aliased_nodes_adds_no_loop(self):
        wire = CoupledWire(terminals={DRIVER: 'O', RECEIVER: 'I', 'u3/A': 'I'}, masters={},
                           capacitors={DRIVER: 1., RECEIVER: 1., 'u3/A': 1.},
                           resistors=[(DRIVER, RECEIVER, 0.), (DRIVER, RECEIVER, 7.), (RECEIVER, 'u3/A', 5.)])
        network = Network('a', DRIVER, True, set(), wire.resistors, wire.capacitors, [], True)
        circuit = Circuit()
        actual = circuit.emit_network(network, lumped=False)
        rows = [line.split() for line in circuit.lines if line[0] == 'R']
        self.assertEqual(len(rows), 1)
        self.assertEqual(sorted(rows[0][1:3]), sorted([actual[DRIVER], actual['u3/A']]))
        self.assertNotEqual(actual[DRIVER], actual['u3/A'])


LIBERTY = '''library (t) {
  time_unit : "1ns"; capacitive_load_unit (1, pf);
  input_threshold_pct_rise : 50; output_threshold_pct_rise : 50;
  slew_lower_threshold_pct_rise : 20; slew_upper_threshold_pct_rise : 80;
  input_threshold_pct_fall : 50; output_threshold_pct_fall : 50;
  slew_lower_threshold_pct_fall : 20; slew_upper_threshold_pct_fall : 80;
  %s
}
'''
STD_LIBERTY = LIBERTY % ('cell (INV) { pin (A) { direction : input; capacitance : 0.001; }'
                         ' pin (Y) { direction : output; } }')
MACRO_LIBERTY = LIBERTY % '''type (bus2) { base_type : array; data_type : bit; bit_width : 2; bit_from : 1; bit_to : 0; }
  cell (SRAMX) {
    pin (CLK) { direction : input; capacitance : 0.02; }
    pin (CS) { direction : input; }
    bus (A) { bus_type : bus2; direction : input; }
    bus (DOUT) { bus_type : bus2; direction : output; }
  }'''
STD_CDL = '.subckt INV A Y VDD VSS\nM1 Y A VSS VSS nmos\n.ends INV\n'
MACRO_CDL = ('.subckt SRAMX CLK CS A[1] A[0] DOUT[1] DOUT[0] VDD VSS\n'
             'X1 CLK CS VDD VSS BIT\n.ends SRAMX\n'
             '.subckt BIT A B VDD VSS\nM1 A B VSS VSS nmos\n.ends BIT\n')


class MacroInputsTests(unittest.TestCase):
    def routed_cdl(self, directory):
        library = Path(directory)/'lib'
        (library/'cdl').mkdir(parents=True)
        (library/'cdl/zpdk45_std.cdl').write_text(STD_CDL)
        macro = Path(directory)/'SRAMX.cdl'
        macro.write_text(MACRO_CDL)
        cells = {'sram': 'SRAMX', 'u1': 'INV'}
        pins = {'sram': {'CLK': 'clk', 'CS': 'cs', 'A[1]': 'a1', 'A[0]': 'a0', 'DOUT[1]': 'd1',
                         'DOUT[0]': 'd0', 'VDD': 'VDD', 'VSS': 'VSS'},
                'u1': {'A': 'cs', 'Y': 'd1', 'VDD': 'VDD', 'VSS': 'VSS'}}
        ports = [('clk',), ('cs',), ('a1',), ('a0',), ('d0',)]
        target = Path(directory)/'routed.cdl'
        write_cdl('top', cells, pins, ports, library, target, [macro])
        return target.read_text(), STD_CDL, macro

    def test_routed_cdl_with_the_sram_master_needs_the_macro_definitions(self):
        with tempfile.TemporaryDirectory() as directory:
            text, std, macro = self.routed_cdl(directory)
            # Only the standard-cell definitions: the former producer input.
            with self.assertRaisesRegex(ValueError, 'Malformed routed CDL hierarchy'):
                read_cdl(text, 'top', std)
            design = read_cdl(text, 'top', compare.installed_cdl(std, [macro]))
            self.assertEqual({name: inst.master for name, inst in design.instances.items()},
                             {'sram': 'SRAMX', 'u1': 'INV'})
            self.assertEqual(compare.installed_cdl(std, [macro]), '\n'.join([std, namespaced_cdl(macro)]))

    def test_macro_liberty_expands_buses_and_takes_a_missing_capacitance_as_zero(self):
        liberty = compare.merged_liberty([STD_LIBERTY, MACRO_LIBERTY])
        self.assertEqual(liberty.pin('SRAMX', 'A[1]').attrs['direction'], 'input')
        self.assertEqual(liberty.pin('SRAMX', 'DOUT[0]').attrs['direction'], 'output')
        self.assertAlmostEqual(liberty.pin_load_ff('SRAMX', 'CLK', True), 20.)
        self.assertEqual(liberty.pin_load_ff('SRAMX', 'A[0]', True), 0.)
        self.assertAlmostEqual(liberty.pin_load_ff('INV', 'A', False), 1.)
        with self.assertRaises(KeyError):
            liberty.pin_load_ff('INV', 'Y', True)  # a standard cell keeps its strict lookup
        with self.assertRaisesRegex(ValueError, 'Unknown Liberty pin'):
            liberty.pin('SRAMX', 'A[2]')
        with self.assertRaisesRegex(ValueError, 'repeats the cell'):
            compare.merged_liberty([STD_LIBERTY, STD_LIBERTY])
        with self.assertRaisesRegex(ValueError, 'Unknown bus type'):
            compare.merged_liberty([STD_LIBERTY, MACRO_LIBERTY.replace(
                'bus_type : bus2; direction : output', 'bus_type : bus9; direction : output')])
        self.assertIsInstance(compare.merged_liberty([STD_LIBERTY]), Liberty)

    def test_sram_inputs_come_from_the_verified_handoff_only(self):
        from checks.digital.sram_ctrl import spef_handoff
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(spef_handoff, 'verify_handoff',
                                  side_effect=ValueError('Handoff file SHA-256 differs')) as verify:
            flow, pdk = Path(directory)/'sram_ctrl', Path(directory)/'pdk'
            with self.assertRaisesRegex(ValueError, 'SHA-256 differs'):
                compare.routed_inputs('sram_ctrl', flow, pdk)
            verify.assert_called_once_with(flow, pdk)


class PathSelectionTests(unittest.TestCase):
    def path(self, arrival):
        point = lambda time, slew: SimpleNamespace(time_ps=time, slew_ps=slew)
        return SimpleNamespace(
            launch_clock=[point(89., 43.)], capture_clock=[point(89., 43.)],
            data=[point(150., 70.), point(arrival + 89., 50.)], period_ps=2000.,
            origin_ps=0., capture_origin_ps=0., capture_latency_ps=89.,
            arrival_ps=arrival + 89.)

    def test_low_phase_needs_a_path_longer_than_the_capture_pulse(self):
        self.assertFalse(compare.low_phase_reachable(self.path(60.)))
        self.assertFalse(compare.low_phase_reachable(self.path(100.)))
        self.assertTrue(compare.low_phase_reachable(self.path(400.)))

    def test_reachability_refuses_a_nan_or_infinite_arrival(self):
        for value in (math.nan, math.inf, -math.inf):
            self.assertFalse(compare.low_phase_reachable(self.path(value)), value)


class MeasuredRecordTests(unittest.TestCase):
    def record(self):
        network, _ = coupled_fixture({RECEIVER: 0.5})
        audit = card_audit(network)
        run = dict(distributed=dict(rows=[{'metric': 'Data delay', 'sta_ps': 10., 'spice_ps': 10.5}]),
                   arrival_interval=arrival_interval(90., 110., 100.))
        return dict(design='sram_ctrl', status='measured',
                    timing_path=dict(launch_clock=[], capture_clock=[], data=[
                        dict(pin=DRIVER, master='INV', rising=True)]),
                    modes={'ideal clocks': dict(capture_phases={'high': run, 'low': json.loads(json.dumps(run))},
                                                network_audit=[audit])})

    def test_a_complete_record_has_no_problems(self):
        self.assertEqual(compare.measured_record_problems(self.record()), [])

    def test_a_path_as_read_from_a_report_passes_before_any_json_round_trip(self):
        point = lambda pin, master, rising, time: Point(pin, master, rising, time, 10., 20., None)
        path = TimingPath('clk', (point('u0/CLK', 'DFF', True, 89.),),
                          (point('u0/Q', 'DFF', True, 140.), point('u1/D', 'DFF', True, 200.)),
                          (point('u1/CLK', 'DFF', True, 2089.),), 0., 2000., 50., 0., 100.)
        self.assertIsInstance(path.data, tuple)
        record = self.record()
        record.update(timing_path=compare.path_record(path), worst_setup_path=compare.path_record(path))
        for key in ('launch_clock', 'data', 'capture_clock'):
            self.assertIsInstance(record['timing_path'][key], list, key)
        self.assertEqual(compare.measured_record_problems(record), [])
        self.assertEqual(compare.measured_record_problems(json.loads(json.dumps(record))), [])
        # The point checks stay: an emptied data list and a pinless point are still refused.
        record['timing_path']['data'] = []
        self.assertTrue(compare.measured_record_problems(record))
        record['timing_path'] = compare.path_record(path)
        record['timing_path']['data'][0]['pin'] = ''
        self.assertTrue(compare.measured_record_problems(record))
        # A raw tuple sequence from asdict is not accepted as a record.
        raw = asdict(path)
        self.assertTrue(compare.path_point_problems(raw))

    def test_empty_or_vacuous_records_never_pass(self):
        def edit(change, **options):
            record = self.record()
            change(record)
            return compare.measured_record_problems(record, **options)

        cases = {
            'no modes': lambda r: r.update(modes={}),
            'no data points': lambda r: r.update(timing_path={'data': []}),
            'no timing path': lambda r: r.pop('timing_path'),
            'no networks': lambda r: r['modes']['ideal clocks'].update(network_audit=[]),
            'null coupling': lambda r: r['modes']['ideal clocks']['network_audit'][0].update(coupling_caps=None),
            'no phases': lambda r: r['modes']['ideal clocks'].update(capture_phases={}),
            'no rows': lambda r: r['modes']['ideal clocks']['capture_phases']['high'].update(
                distributed=dict(rows=[])),
            'no interval': lambda r: r['modes']['ideal clocks']['capture_phases']['low'].pop('arrival_interval'),
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.assertTrue(edit(change, paired=True), label)
        self.assertTrue(compare.measured_record_problems({}))
        self.assertTrue(compare.measured_record_problems({}, paired=True))

    def test_empty_or_malformed_points_and_rows_are_not_evidence(self):
        def edit(change):
            record = self.record()
            change(record)
            return compare.measured_record_problems(record, paired=True)

        phases = lambda r: r['modes']['ideal clocks']['capture_phases']
        bad = {
            'empty data point': lambda r: r['timing_path'].update(data=[{}]),
            'data point without master': lambda r: r['timing_path']['data'][0].pop('master'),
            'data point blank pin': lambda r: r['timing_path']['data'][0].update(pin=''),
            'data pin with a blank': lambda r: r['timing_path']['data'][0].update(pin='u1 /Y'),
            'text edge': lambda r: r['timing_path']['data'][0].update(rising='yes'),
            'numeric edge': lambda r: r['timing_path']['data'][0].update(rising=1),
            'null point': lambda r: r['timing_path'].update(data=[None]),
            'empty launch point': lambda r: r['timing_path'].update(launch_clock=[{}]),
            'empty capture point': lambda r: r['timing_path'].update(capture_clock=[{}]),
            'point list not a list': lambda r: r['timing_path'].update(capture_clock={}),
            'timing path not a record': lambda r: r.update(timing_path=[1]),
            'empty metric row': lambda r: phases(r)['high'].update(distributed=dict(rows=[{}])),
            'null metric row': lambda r: phases(r)['low'].update(distributed=dict(rows=[None])),
            'row without a name': lambda r: phases(r)['low']['distributed']['rows'][0].pop('metric'),
            'row without spice': lambda r: phases(r)['low']['distributed']['rows'][0].pop('spice_ps'),
            'row nan spice': lambda r: phases(r)['high']['distributed']['rows'][0].update(spice_ps=math.nan),
            'row infinite sta': lambda r: phases(r)['high']['distributed']['rows'][0].update(sta_ps=math.inf),
            'row text sta': lambda r: phases(r)['high']['distributed']['rows'][0].update(sta_ps='1'),
            'one empty row among good ones': lambda r: phases(r)['high']['distributed']['rows'].append({}),
            'rows not a list': lambda r: phases(r)['high'].update(distributed=dict(rows={'metric': 'x'}))}
        for label, change in bad.items():
            with self.subTest(label):
                self.assertTrue(edit(change), label)
        for label, change in {
                'launch and capture points': lambda r: r['timing_path'].update(
                    launch_clock=[dict(pin='u0/CLK', master='DFF', rising=True)],
                    capture_clock=[dict(pin='u9/CLK', master='DFF', rising=False)]),
                'no clock lists': lambda r: None}.items():
            with self.subTest(label):
                self.assertEqual(edit(change), [], label)

    def test_paired_records_need_a_populated_finite_ordered_interval(self):
        def edit(change, **options):
            record = self.record()
            change(record['modes']['ideal clocks']['capture_phases'])
            return compare.measured_record_problems(record, **options)

        bad = {
            'empty interval': lambda p: p['high'].update(arrival_interval={}),
            'missing early': lambda p: p['low']['arrival_interval'].pop('early_ps'),
            'missing spice': lambda p: p['low']['arrival_interval'].pop('spice_ps'),
            'nan late': lambda p: p['low']['arrival_interval'].update(late_ps=math.nan),
            'infinite spice': lambda p: p['high']['arrival_interval'].update(spice_ps=math.inf),
            'text early': lambda p: p['high']['arrival_interval'].update(early_ps='90'),
            'boolean early': lambda p: p['high']['arrival_interval'].update(early_ps=True),
            'overflowing int': lambda p: p['high']['arrival_interval'].update(late_ps=10**401),
            'early above late': lambda p: p['high']['arrival_interval'].update(early_ps=120.),
            'not a record': lambda p: p['low'].update(arrival_interval=[90., 110.]),
            'no interval': lambda p: p['low'].pop('arrival_interval'),
        }
        for label, change in bad.items():
            with self.subTest(label):
                self.assertTrue(edit(change, paired=True), label)
        self.assertEqual(edit(lambda p: None, paired=True), [])

    def test_both_capture_phases_are_required(self):
        for missing in ('high', 'low'):
            with self.subTest(missing=missing):
                record = self.record()
                del record['modes']['ideal clocks']['capture_phases'][missing]
                for paired in (False, True):
                    problems = compare.measured_record_problems(record, paired=paired)
                    self.assertTrue(any(missing in problem for problem in problems), problems)

    def test_single_view_record_has_no_interval_and_still_passes(self):
        # The single-view setup comparison (one Liberty view) never builds an interval.
        record = self.record()
        for run in record['modes']['ideal clocks']['capture_phases'].values():
            del run['arrival_interval']
        self.assertEqual(compare.measured_record_problems(record), [])
        self.assertEqual(compare.measured_record_problems(record, paired=False), [])
        self.assertTrue(compare.measured_record_problems(record, paired=True))
        # The rest of the guard is not relaxed for a single view.
        record['modes']['ideal clocks']['capture_phases']['low']['distributed'] = dict(rows=[])
        self.assertTrue(compare.measured_record_problems(record))
        # An interval that is present is checked even without a pair.
        record = self.record()
        record['modes']['ideal clocks']['capture_phases']['low']['arrival_interval'] = {}
        self.assertTrue(compare.measured_record_problems(record))

    def test_record_matches_the_card_consumer_contract(self):
        record = json.loads(json.dumps(dict(
            self.record(), macro_boundary_paths=compare.macro_boundary_records(
                [dict(path_id='b', early_ps=1., late_ps=2., rows=['row_near', 'row_far'])]))))
        net = record['modes']['ideal clocks']['network_audit'][0]
        caps = dict(net['wire_caps'])
        for load in net['loads']:
            caps[load['terminal']] = caps.get(load['terminal'], 0.) + load['ff']
        self.assertEqual(net['coupling_caps'], {RECEIVER: 0.5})
        self.assertEqual(net['driver'], DRIVER)
        self.assertEqual(net['resistors'], [[DRIVER, RECEIVER, 10.]])
        self.assertEqual(caps[RECEIVER], 5.)
        self.assertTrue(record['timing_path']['data'])
        if importlib.util.find_spec('checks.digital.sta_card') is None:
            self.skipTest('the STA card is not in this tree')
        from checks.digital import sta_card
        with tempfile.TemporaryDirectory() as directory:
            write_comparison(directory, record)
            paths = sta_card.comparison_paths(directory, 'sram_ctrl')
        self.assertEqual(sorted(p['boundary'] for p in paths), [False, False, True])
        measured = [p for p in paths if not p['boundary']]
        self.assertEqual(len({p['physical_id'] for p in measured}), 1)
        for path in measured:
            self.assertEqual(path['networks'][0]['coupling_ff'], {RECEIVER: 0.5})
            self.assertEqual((path['early_ps'], path['late_ps'], path['spice_ps']), (90., 110., 100.))
        sta_card.check_networks('sram_ctrl', measured[0]['networks'])
        # The open-row analysis of the boundary path reads the row condition names.
        candidates, rows = sta_card.candidates_of(paths)
        self.assertEqual(rows, ['row_far', 'row_near'])
        self.assertEqual(len(candidates), 2)


class ZeroOhmAliasCardTests(unittest.TestCase):
    """A zero-ohm terminal alias reaches the STA card as an equivalent network it can solve."""

    def alias_network(self, *, far=True):
        """u1/Y and u2/A coincide (0 ohm); a third receiver u3/A hangs off them through 10 ohm."""
        resistors = [(DRIVER, RECEIVER, 0.)] + ([(RECEIVER, 'u3/A', 10.)] if far else [])
        terminals = {DRIVER: 'O', RECEIVER: 'I', **({'u3/A': 'I'} if far else {})}
        wire = CoupledWire(terminals=terminals, masters={}, resistors=resistors,
                           capacitors={DRIVER: 1., RECEIVER: 2., **({'u3/A': 1.} if far else {})},
                           coupling={RECEIVER: 0.5, **({'u3/A': 0.25} if far else {})})
        kinds = {DRIVER: 'output', RECEIVER: 'input', **({'u3/A': 'input'} if far else {})}
        return audited_network(SimpleNamespace(wires={'a': wire}), masters=('u1', 'u2', 'u3'), kinds=kinds)

    def test_the_record_joins_the_alias_and_keeps_every_capacitance(self):
        network = self.alias_network()
        record = json.loads(json.dumps(card_audit(network)))
        self.assertEqual(record['resistors'], [[DRIVER, 'u3/A', 10.]])
        self.assertEqual(record['wire_caps'], {DRIVER: 3., 'u3/A': 1.})
        self.assertEqual(record['coupling_caps'], {DRIVER: 0.5, 'u3/A': 0.25})
        self.assertEqual([load['terminal'] for load in record['loads']], ['u3/A'])
        self.assertEqual([(load['receiver'], load['ff']) for load in record['root_loads']], [(RECEIVER, 3.)])
        self.assertEqual(record['total_liberty_ff'], network.total_ff)
        self.assertEqual(sum(record['wire_caps'].values()) + sum(record['coupling_caps'].values())
                         + sum(load['ff'] for load in (*record['loads'], *record['root_loads'])),
                         network.total_ff)
        self.assertEqual(compare.network_problems(record), [])

    def test_a_network_with_no_alias_is_recorded_as_it_is(self):
        network, _ = coupled_fixture({RECEIVER: 0.5})
        record = card_audit(network)
        self.assertEqual(record['resistors'], [[DRIVER, RECEIVER, 10.]])
        self.assertEqual(record['root_loads'], [])
        self.assertEqual([load['terminal'] for load in record['loads']], [RECEIVER])

    def test_a_raw_zero_ohm_edge_or_a_bad_number_is_not_a_card_record(self):
        record = json.loads(json.dumps(card_audit(self.alias_network())))
        self.assertEqual(compare.network_problems(record), [])
        for label, change in {
                'zero ohm': lambda r: r['resistors'].append([DRIVER, 'u3/A', 0.]),
                'negative ohm': lambda r: r['resistors'].append([DRIVER, 'u3/A', -1.]),
                'nan ohm': lambda r: r['resistors'].append([DRIVER, 'u3/A', math.nan]),
                'short row': lambda r: r['resistors'].append([DRIVER, 'u3/A']),
                'nan cap': lambda r: r['wire_caps'].update({DRIVER: math.nan}),
                'inf coupling': lambda r: r['coupling_caps'].update({DRIVER: math.inf}),
                'negative load': lambda r: r['loads'][0].update(ff=-1.),
                'no coupling': lambda r: r.update(coupling_caps=None),
                'self loop': lambda r: r['resistors'].append([DRIVER, DRIVER, 0.001]),
                'loop on a sink': lambda r: r['resistors'].append(['u3/A', 'u3/A', 5.])}.items():
            changed = json.loads(json.dumps(record))
            change(changed)
            with self.subTest(label):
                self.assertTrue(compare.network_problems(changed), label)
        self.assertTrue(compare.network_problems('x'))

    def test_an_empty_or_malformed_network_is_not_a_card_record(self):
        # The card reads these fields directly: a missing or mistyped one crashed it at import.
        record = json.loads(json.dumps(card_audit(self.alias_network())))
        self.assertEqual(compare.network_problems(record), [])
        bad = {
            'only a coupling field': lambda r: [r.pop(k) for k in list(r) if k != 'coupling_caps'],
            'empty record': lambda r: r.clear(),
            'no driver': lambda r: r.pop('driver'),
            'blank driver': lambda r: r.update(driver=''),
            'driver not text': lambda r: r.update(driver=3),
            'no loads': lambda r: r.pop('loads'),
            'loads null': lambda r: r.update(loads=None),
            'loads not a list': lambda r: r.update(loads={}),
            'null load': lambda r: r.update(loads=[None]),
            'load without terminal': lambda r: r['loads'][0].pop('terminal'),
            'load blank terminal': lambda r: r['loads'][0].update(terminal=''),
            'load without ff': lambda r: r['loads'][0].pop('ff'),
            'load text ff': lambda r: r['loads'][0].update(ff='1'),
            'sink at the driver': lambda r: r['loads'][0].update(terminal=DRIVER),
            'root load away from the driver': lambda r: r.update(root_loads=[dict(r['loads'][0])]),
            'null root load': lambda r: r.update(root_loads=[None]),
            'root loads not a list': lambda r: r.update(root_loads=3),
            'no wire caps': lambda r: r.pop('wire_caps'),
            'wire caps list': lambda r: r.update(wire_caps=[]),
            'wire cap bool': lambda r: r['wire_caps'].update({DRIVER: True}),
            'wire cap negative': lambda r: r['wire_caps'].update({DRIVER: -1.}),
            'no resistors': lambda r: r.pop('resistors'),
            'resistors null': lambda r: r.update(resistors=None),
            'resistor not a row': lambda r: r.update(resistors=[None]),
            'resistor unnamed end': lambda r: r.update(resistors=[[DRIVER, 3, 1.]]),
            'coupling list': lambda r: r.update(coupling_caps=[]),
            'coupling negative': lambda r: r['coupling_caps'].update({DRIVER: -.5})}
        for label, change in bad.items():
            changed = json.loads(json.dumps(record))
            change(changed)
            with self.subTest(label):
                self.assertTrue(compare.network_problems(changed), label)
                full = MeasuredRecordTests().record()
                full['modes']['ideal clocks']['network_audit'] = [changed]
                self.assertTrue(compare.measured_record_problems(full, paired=True), label)
        # Valid shapes stay valid: no coupling, no resistor (all receivers at the driver), no root loads.
        for label, change in {'empty coupling': lambda r: r.update(coupling_caps={}),
                              'no resistors left': lambda r: r.update(resistors=[], loads=[], wire_caps={DRIVER: 4.},
                                                            coupling_caps={DRIVER: .5}),
                              'no root loads field': lambda r: r.pop('root_loads')}.items():
            changed = json.loads(json.dumps(record))
            change(changed)
            with self.subTest(label):
                self.assertEqual(compare.network_problems(changed), [])

    def test_a_broken_rc_graph_is_not_a_card_record(self):
        # The card solves the tree from the driver through the resistors: a sink or a capacitor that
        # no resistor path reaches changes the delay silently (no edge: 0 ps) or fails the card.
        record = json.loads(json.dumps(card_audit(coupled_fixture({RECEIVER: 0.5})[0])))
        self.assertEqual(compare.network_problems(record), [])
        full = MeasuredRecordTests().record()
        bad = {
            'resistor removed': lambda r: r.update(resistors=[]),
            'receiver end moved to a new node': lambda r: r.update(resistors=[[DRIVER, 'u9/A', 10.]]),
            'detached component': lambda r: r['resistors'].append(['x1', 'x2', 5.]),
            'cap on an unjoined node': lambda r: r['wire_caps'].update({'x1': 1.}),
            'coupling on an unjoined node': lambda r: r['coupling_caps'].update({'x1': .5}),
            'resistor not on the driver': lambda r: r.update(resistors=[['u9/A', RECEIVER, 10.]])}
        for label, change in bad.items():
            changed = json.loads(json.dumps(record))
            change(changed)
            with self.subTest(label):
                self.assertTrue(compare.network_problems(changed), label)
                full['modes']['ideal clocks']['network_audit'] = [changed]
                self.assertTrue(compare.measured_record_problems(full, paired=True), label)
        # Valid: a chain, a fully contracted net with its load at the driver, an unannotated net.
        chain = json.loads(json.dumps(record))
        chain['resistors'] = [[DRIVER, 'm1', 4.], ['m1', RECEIVER, 6.]]
        chain['wire_caps']['m1'] = .5
        contracted = json.loads(json.dumps(record))
        contracted.update(resistors=[], loads=[], wire_caps={DRIVER: 3.}, coupling_caps={},
                          root_loads=[dict(record['loads'][0], terminal=DRIVER)])
        lumped = json.loads(json.dumps(record))
        lumped.update(annotated=False, resistors=[], wire_caps={}, coupling_caps={})
        for label, good in {'chain': chain, 'contracted': contracted, 'lumped placement net': lumped}.items():
            with self.subTest(label):
                self.assertEqual(compare.network_problems(good), [], label)

    def test_a_bookkeeping_resistor_on_a_joined_node_is_dropped(self):
        # The placement exporter writes a tiny resistor from a terminal to itself. With the terminal
        # joined to the driver it left [driver, driver, ohms] as the only edge: no unknown node for
        # the card's matrix. Every resistor whose ends share a node is dropped.
        wire = CoupledWire(terminals={DRIVER: 'O', RECEIVER: 'I'}, masters={},
                           resistors=[(DRIVER, RECEIVER, 0.), (RECEIVER, RECEIVER, 0.001)],
                           capacitors={RECEIVER: 3.}, coupling={})
        network = audited_network(SimpleNamespace(wires={'a': wire}), load_ff=0.)
        record = json.loads(json.dumps(card_audit(network)))
        self.assertEqual(record['resistors'], [])
        self.assertEqual(record['wire_caps'], {DRIVER: 3.})
        self.assertEqual(record['loads'], [])
        self.assertEqual([load['terminal'] for load in record['root_loads']], [DRIVER])
        self.assertEqual(compare.network_problems(record), [])
        # The deck joins the nodes too: no resistor is emitted.
        circuit = Circuit()
        circuit.emit_network(network, lumped=False)
        self.assertFalse([line for line in circuit.lines if line.startswith('R')])
        if importlib.util.find_spec('checks.digital.sta_card') is None:
            self.skipTest('the STA card is not in this tree')
        from checks.digital import sta_card
        with tempfile.TemporaryDirectory() as directory:
            full = MeasuredRecordTests().record()
            full['modes']['ideal clocks']['network_audit'] = [record]
            write_comparison(directory, full)
            for path in sta_card.comparison_paths(directory, 'sram_ctrl'):
                sta_card.check_networks('sram_ctrl', path['networks'])
                self.assertEqual(sta_card.shift_ps(path, 'wire_r_1p3x'), 0.)
                self.assertEqual(sta_card.shift_ps(path, 'cc_zero'), 0.)

    def test_the_card_runs_both_controls_on_the_alias(self):
        if importlib.util.find_spec('checks.digital.sta_card') is None:
            self.skipTest('the STA card is not in this tree')
        from checks.digital import sta_card
        for far in (True, False):
            with self.subTest(far=far), tempfile.TemporaryDirectory() as directory:
                record = MeasuredRecordTests().record()
                record['modes']['ideal clocks']['network_audit'] = [json.loads(json.dumps(card_audit(self.alias_network(far=far))))]
                write_comparison(directory, record)
                paths = sta_card.comparison_paths(directory, 'sram_ctrl')
                self.assertEqual(len(paths), 2)
                for path in paths:
                    sta_card.check_networks('sram_ctrl', path['networks'])
                    wire_r = sta_card.shift_ps(path, 'wire_r_1p3x')
                    coupling = sta_card.shift_ps(path, 'cc_zero')
                    self.assertTrue(math.isfinite(wire_r) and math.isfinite(coupling))
                    if far:
                        self.assertGreater(wire_r, 0.)
                        self.assertGreater(coupling, 0.)
                    else:
                        # A net whose receivers all coincide with the driver has no wire delay.
                        self.assertEqual((wire_r, coupling), (0., 0.))

    def test_the_raw_alias_edge_still_stops_the_card(self):
        # The control: the unjoined edge is what failed before, so the fixture exercises the fix.
        if importlib.util.find_spec('checks.digital.sta_card') is None:
            self.skipTest('the STA card is not in this tree')
        from checks.digital import sta_card
        network = self.alias_network()
        raw = dict(sta_card_net(network))
        with self.assertRaisesRegex(ValueError, 'must be positive'):
            sta_card.rc_delay(dict(raw, resistors=[list(r) for r in network.resistors]), 1.3)


def sta_card_net(network):
    return dict(root=network.driver, driver_r_ohm=0.0, sinks=[load.terminal for load in network.loads],
                resistors=[], node_caps_ff=dict(network.wire_caps),
                coupling_ff=dict(network.coupling_caps))


class AddedLoadReplayTests(unittest.TestCase):
    """The added-load control replays the nominal STA with an edited SPEF and nothing else."""

    def setup(self, directory):
        root = Path(directory)
        (root/'pdk/libs.tech/openroad').mkdir(parents=True)
        (root/'pdk/libs.tech/openroad/config.mk').write_text('export MIN_ROUTING_LAYER = M2\n')
        files = {}
        for name in ('std_min', 'std_max', 'sram_min', 'sram_max', 'drv_min', 'drv_max'):
            files[name] = root/f'{name}.lib'
            files[name].write_text('library (t) { }\n')
        macro = dict(liberty_min=[files['sram_min'], files['drv_min']],
                     liberty_max=[files['sram_max'], files['drv_max']], lef=[])
        views = (files['std_min'], files['std_max'])
        (root/'flow').mkdir()
        return root/'pdk', views, macro, root/'flow'

    def test_loaded_replay_reads_the_same_views_as_the_nominal_one(self):
        with tempfile.TemporaryDirectory() as directory:
            pdk, views, macro, flow = self.setup(directory)
            nominal = compare.timing_base(pdk, views, None, flow, 'nominal.spef', macro=macro)
            loaded = compare.added_load_base(pdk, views, None, flow, 'loaded.spef', nominal, macro)
        self.assertEqual(len(compare.liberty_commands(nominal)), 6)
        self.assertEqual(compare.liberty_commands(loaded), compare.liberty_commands(nominal))
        self.assertIn('loaded.spef', loaded)
        self.assertNotIn('nominal.spef', loaded)

    def test_a_replay_without_the_macro_views_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            pdk, views, macro, flow = self.setup(directory)
            nominal = compare.timing_base(pdk, views, None, flow, 'nominal.spef', macro=macro)
            dropped = compare.timing_base(pdk, views, None, flow, 'loaded.spef')
            self.assertEqual(len(compare.liberty_commands(dropped)), 2)
            with self.assertRaisesRegex(ValueError, 'same Liberty views'):
                compare.added_load_base(pdk, views, None, flow, 'loaded.spef', dropped, macro)
            with self.assertRaisesRegex(ValueError, 'same Liberty views'):
                compare.added_load_base(pdk, views, None, flow, 'loaded.spef', nominal, None)

    def test_the_comparison_builds_its_replay_through_the_checked_helper(self):
        import inspect
        source = inspect.getsource(compare.compare)
        self.assertIn('added_load_base(pdk, views, sdc, flow, load_spef, base, macro)', source)
        self.assertEqual(source.count('timing_base('), 1)
        self.assertIn('measured_record_problems(result, paired=pair)', source)


class ComparisonDesignTests(unittest.TestCase):
    def test_default_designs_are_unchanged(self):
        self.assertEqual(compare.SMALL_DESIGNS, ('counter4', 'divider'))
        self.assertEqual(compare.DESIGNS, ('counter4', 'divider', 'fracn'))
        self.assertEqual(compare.COMPARE_DESIGNS, (*compare.DESIGNS, 'ramp_ctrl', 'sram_ctrl'))
        for design in compare.FLOW_ROOT_DESIGNS:
            self.assertNotIn(design, compare.DESIGNS)
            source = ROOT/'examples/digital'/design
            self.assertTrue((source/f'{design}.sdc').is_file())

    def main_error(self, *args):
        stream = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(stream), \
                self.assertRaises(SystemExit) as raised:
            compare.main(['--out', str(Path(directory)/'out'), *args])
        self.assertEqual(raised.exception.code, 2)
        return stream.getvalue()

    def test_added_designs_need_existing_flow_outputs(self):
        for design in compare.FLOW_ROOT_DESIGNS:
            self.assertIn('need --flow-root', self.main_error('--design', design))
            self.assertIn('setup comparison only', self.main_error(
                '--design', design, '--flow-root', '.', '--hold'))
        self.assertIn('invalid choice', self.main_error('--design', 'nonesuch'))

    def test_boundary_option_is_scoped_and_the_sidecar_coupling_option_is_gone(self):
        self.assertIn('--design sram_ctrl', self.main_error(
            '--design', 'ramp_ctrl', '--flow-root', '.', '--macro-boundary-paths', 'x.json'))
        # Coupling comes from the extraction of the route, never from a separate record.
        self.assertIn('unrecognized arguments', self.main_error(
            '--design', 'ramp_ctrl', '--flow-root', '.', '--coupling-caps', 'x.json'))

    def run_main(self, *args, plant=('trace.dat', 'trace.raw')):
        """Run `main` with the native commands replaced; each call leaves waveform scratch behind."""
        class Native:
            def __init__(self, out):
                self.out = out

            def __call__(self, command, cwd, log, timeout=0):
                for name in plant:
                    (self.out/name).write_text('0 0\n')
                log.write_text('ngspice-44.2\n')

        stream = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(stream), \
                mock.patch.object(compare, 'NativeCommands', Native):
            out = Path(directory)/'out'
            code = compare.main(['--out', str(out), *args])
            leftover = sorted(p.name for p in out.rglob('*') if p.suffix in ('.dat', '.raw'))
        return code, stream.getvalue(), leftover

    def test_early_exits_remove_waveform_scratch(self):
        with tempfile.TemporaryDirectory() as directory:
            bad = Path(directory)/'boundary.json'
            bad.write_text('[{"path_id": "x", "early_ps": NaN}]')
            code, message, leftover = self.run_main(
                '--design', 'sram_ctrl', '--flow-root', directory, '--macro-boundary-paths', str(bad))
        self.assertEqual(code, 2)
        self.assertIn('invalid constant NaN', message)
        self.assertEqual(leftover, [])

    def test_failure_inside_the_comparison_also_removes_waveform_scratch(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(compare, 'compare', side_effect=ValueError('stop')):
            code, message, leftover = self.run_main('--design', 'ramp_ctrl', '--flow-root', directory)
        self.assertEqual((code, leftover), (2, []))
        self.assertIn('stop', message)

    def test_a_preexisting_output_directory_is_not_cleaned(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)/'out'
            out.mkdir()
            (out/'keep.dat').write_text('1')
            with redirect_stderr(io.StringIO()):
                code = compare.main(['--out', str(out), '--design', 'ramp_ctrl', '--flow-root', directory])
            self.assertEqual(code, 2)
            self.assertTrue((out/'keep.dat').exists())

    def test_overflow_in_an_input_is_a_normal_input_error(self):
        with tempfile.TemporaryDirectory() as directory:
            bad = Path(directory)/'boundary.json'
            bad.write_text('[{"path_id": "x", "early_ps": 1, "late_ps": %s, "rows": ["a", "b"]}]' % (10**401))
            code, message, leftover = self.run_main(
                '--design', 'sram_ctrl', '--flow-root', directory, '--macro-boundary-paths', str(bad))
        self.assertEqual(code, 2)
        self.assertIn('finite', message)
        self.assertEqual(leftover, [])

    def test_json_inputs_are_strict(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            cases = {'nan': '[NaN]', 'infinity': '[Infinity]', 'huge float': '[1e999]',
                     'duplicate key': '{"a": 1, "a": 2}', 'not json': '{', 'invalid utf8': None}
            for label, text in cases.items():
                path = base/f'{label}.json'
                if text is None:
                    path.write_bytes(b'\xff\xfe')
                else:
                    path.write_text(text)
                with self.subTest(label), self.assertRaisesRegex(ValueError, 'Cannot read'):
                    compare.read_json_file(path, 'record')
            for label, path in (('missing', base/'none.json'), ('directory', base)):
                with self.subTest(label), self.assertRaisesRegex(ValueError, 'Cannot read'):
                    compare.read_json_file(path, 'record')
            good = base/'good.json'
            good.write_text('{"a": [1, 2.5]}')
            self.assertEqual(compare.read_json_file(good, 'record'), {'a': [1, 2.5]})
            link = base/'link.json'
            link.symlink_to(good)
            with self.assertRaisesRegex(ValueError, 'not a regular file'):
                compare.read_json_file(link, 'record')

    def test_macro_boundary_records(self):
        rows = ['row_near', 'row_far']
        item = dict(path_id='sram/read', early_ps=100, late_ps=200.5, rows=rows)
        records = compare.macro_boundary_records([item, dict(item, path_id='sram/write', spice_ps=180)])
        self.assertEqual([r['path_id'] for r in records], ['sram/read', 'sram/write'])
        self.assertNotIn('spice_ps', records[0])
        self.assertEqual(records[1]['spice_ps'], 180.)
        self.assertEqual(json.loads(json.dumps(records)), records)

    def test_invalid_macro_boundary_records_are_rejected(self):
        item = dict(path_id='p', early_ps=1., late_ps=2., rows=['row_near'])
        bad = [([], 'nonempty'), ({}, 'nonempty'), (None, 'nonempty'), ([1], 'object'),
               ([dict(item, path_id='')], 'path_id'), ([item, item], 'unique'),
               ([dict(item, early_ps=3.)], 'early <= late'),
               ([dict(item, late_ps=math.nan)], 'finite'),
               ([dict(item, early_ps=-math.inf)], 'finite'),
               ([dict(item, early_ps=True)], 'finite'),
               ([dict(item, late_ps=10**401)], 'finite'),
               ([dict(item, spice_ps=math.inf)], 'spice_ps'),
               ([dict(item, spice_ps='1')], 'spice_ps'),
               ([dict(item, spice_ps=10**401)], 'spice_ps'),
               ([dict(item, rows=[])], 'row condition'), ([{k: v for k, v in item.items() if k != 'rows'}], 'row condition'),
               ([dict(item, rows=[{}])], 'row condition'), ([dict(item, rows=[{'metric': 'x'}])], 'row condition'),
               ([dict(item, rows=[''])], 'row condition'), ([dict(item, rows=[1])], 'row condition'),
               ([dict(item, rows=['a', 'a'])], 'row condition'),
               ([dict(item, rows=['row_near', ' '])], 'row condition'),
               ([dict(item, rows=[' ', '\t'])], 'row condition'),
               ([dict(item, rows=['row_near', 'row_near '])], 'row condition'),
               ([dict(item, rows=[' row_near'])], 'row condition'),
               ([dict(item, rows=['row\nnear'])], 'row condition'),
               ([dict(item, rows=['row_near', '\u200b'])], 'row condition')]
        for items, message in bad:
            with self.subTest(items=items), self.assertRaisesRegex(ValueError, message):
                compare.macro_boundary_records(items)

    def test_one_comparison_file_may_hold_fewer_than_two_open_rows(self):
        # The card counts the open rows of the whole design, over all its comparison files, so
        # each file is judged on its own arcs only: one row per file is valid.
        one = dict(path_id='a', early_ps=1., late_ps=2., rows=['row_near'])
        for label, items in {
                'one row on one arc': [one],
                'the same row on two arcs': [one, dict(one, path_id='b')],
                'only measured arcs': [dict(one, spice_ps=1.5, rows=['row_near'])],
                'two rows on one arc': [dict(one, rows=['row_near', 'row_far'])]}.items():
            with self.subTest(label):
                self.assertEqual(len(compare.macro_boundary_records(items)), len(items))
        # Two files, one unresolved row each, are two valid records of one design.
        near = compare.macro_boundary_records([one])
        far = compare.macro_boundary_records([dict(one, path_id='c', rows=['row_far'])])
        self.assertEqual({row for record in (*near, *far) for row in record['rows']}, {'row_near', 'row_far'})

    def test_a_boundary_id_may_not_equal_a_generated_mode_and_phase_id(self):
        item = dict(path_id='ideal clocks/high', early_ps=1., late_ps=2., rows=['row_near', 'row_far'])
        for mode in compare.GENERATED_MODES:
            for phase in ('high', 'low'):
                with self.subTest(mode=mode, phase=phase), self.assertRaisesRegex(ValueError, 'collides'):
                    compare.macro_boundary_records([dict(item, path_id=f'{mode}/{phase}')])
        # The comparison checks the ids of the modes it measured, too.
        with self.assertRaisesRegex(ValueError, 'collides'):
            compare.macro_boundary_records([dict(item, path_id='odd/low')], compare.generated_path_ids(['odd']))
        # Near misses and the ordinary ids stay legal.
        ids = ['ideal clocks/high/x', 'ideal clocks', 'high', 'sram/read']
        records = compare.macro_boundary_records([dict(item, path_id=name) for name in ids])
        self.assertEqual([r['path_id'] for r in records], ids)

    def test_the_cli_refuses_a_colliding_boundary_id_and_leaves_no_scratch(self):
        with tempfile.TemporaryDirectory() as directory:
            bad = Path(directory)/'boundary.json'
            bad.write_text(json.dumps([dict(path_id='ideal clocks/high', early_ps=1., late_ps=2.,
                                            rows=['row_near', 'row_far'])]))
            code, message, leftover = self.run_main(
                '--design', 'sram_ctrl', '--flow-root', directory, '--macro-boundary-paths', str(bad))
        self.assertEqual((code, leftover), (2, []))
        self.assertIn('collides', message)

    def test_a_new_design_needs_both_liberty_views(self):
        views = [Path('tt.lib')]
        for design in compare.FLOW_ROOT_DESIGNS:
            inputs = SimpleNamespace(kit=Path('kit'), flow=Path('flow'), macro=None, libraries=None, views=views)
            with tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(compare, 'routed_inputs', return_value=inputs), \
                    self.assertRaisesRegex(ValueError, 'minimum and maximum Liberty views, found 1'):
                compare.compare(design, Path('flow'), Path(directory)/'out', Path('pdk'), None)

    def test_native_log_diagnostics_are_rejected(self):
        compare.check_native_log('Startpoint: a\nslack (MET)\n', 'log')
        for line in ('[WARNING STA-1212] x', '[ERROR ORD-1] x', 'Warning: v(n1)', 'Error on line 3'):
            with self.subTest(line), self.assertRaisesRegex(ValueError, 'Unexpected tool diagnostic'):
                compare.check_native_log('ok\n' + line + '\n', 'log')

    def test_purge_removes_only_waveform_tables(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'a/b').mkdir(parents=True)
            for name in ('a/x.dat', 'a/b/y.RAW', 'a/keep.log', 'a/b/z.cir'):
                (root/name).write_text('1')
            (root/'a/link.dat').symlink_to(root/'a/keep.log')
            compare.purge_waveforms(root)
            self.assertEqual(sorted(str(p.relative_to(root)) for p in root.rglob('*') if p.is_file()
                                    and not p.is_symlink()), ['a/b/z.cir', 'a/keep.log'])
            self.assertTrue((root/'a/keep.log').exists())


class TypicalSecondsTests(unittest.TestCase):
    REFRESHED = {'mixed': 1047.2, 'sram/pilot': 844.5, 'digital/librelane': 801.3,
                 'models/libraries': 687.3, 'drc': 387.9, 'io': 323.3}

    def test_refreshed_estimates(self):
        for name, seconds in self.REFRESHED.items():
            self.assertEqual(run_all.TYPICAL_SECONDS[name], seconds, name)
            self.assertIn(name, run_all.CHECKS)

    def test_every_estimate_is_finite_positive_and_registered(self):
        self.assertTrue(run_all.TYPICAL_SECONDS)
        for name, seconds in run_all.TYPICAL_SECONDS.items():
            self.assertIn(name, run_all.CHECKS)
            self.assertTrue(isinstance(seconds, (int, float)) and math.isfinite(seconds) and seconds > 0, name)

    def test_long_tail_checks_rank_above_the_short_ones(self):
        for name in self.REFRESHED:
            for short in ('fill', 'models/grid', 'cells', 'pex/post_sim'):
                self.assertGreater(run_all.TYPICAL_SECONDS[name], run_all.TYPICAL_SECONDS[short])

    def test_no_unregistered_check_entry_points(self):
        self.assertEqual(run_all.unregistered(), [])
