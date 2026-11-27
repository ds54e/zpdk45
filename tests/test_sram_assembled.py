# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the assembled SRAM intent and the controller replay comparison."""
from copy import deepcopy
import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from checks.sram.assembled.check import TraceMismatch, compare_trace, controller_interface, pad_terminals
from generators.io.frame import Frame, SUPPLIES
from generators.klayout.netlist_ref import subcircuits
from generators.sram.contract import load_contract
from generators.top import description
from generators.top.description import ROTATIONS, fields, pad_ports, point, ring

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'examples/sram/assembled'
REFERENCE = ROOT / 'checks/sram/assembled/reference.cdl'


class SramAssembledTest(unittest.TestCase):
    def setUp(self):
        self.chip = json.loads((EXAMPLE / 'chip.json').read_text())
        self.reference = REFERENCE.read_text()
        self.contract = load_contract()

    def controller_ports(self):
        source = (EXAMPLE / 'controller.v').read_text()
        master, ports = controller_interface(source)
        terminals = (*SUPPLIES, *(bit for bits in ports.values() for bit in bits))
        # The routed digital writer sorts scalar ports, including the supply pins.
        return master, tuple(sorted(terminals))

    def assert_matches_intent(self, chip, reference):
        macro = self.contract.data['master']
        controller, controller_ports = self.controller_ports()
        masters = {macro: self.contract.terminals, controller: controller_ports}
        instances = {}
        for block in chip['blocks']:
            instance, master = block['instance'], block['cell']
            self.assertIn(master, masters, f'{instance}: unknown master {master}')
            self.assertNotIn(instance, instances, f'Duplicate instance {instance}')
            instances[instance] = master
        self.assertCountEqual(instances.values(), [macro, controller],
                              'Expected one SRAM and one controller block')

        rail_pins = set()
        for pad in chip['pads']:
            instance, master = pad['instance'], pad['cell']
            self.assertNotIn(instance, instances, f'Duplicate instance {instance}')
            instances[instance] = master
            masters[master] = pad_terminals(master)
            rail_pins.update(f'{instance}.{pin}' for pin in SUPPLIES)

        definitions, ignored = subcircuits(reference)
        self.assertEqual(ignored, [], 'Unexpected CDL directives')
        self.assertEqual(set(definitions), {chip['name'].lower()})
        name, top_ports, body = definitions[chip['name'].lower()]
        self.assertEqual(name, chip['name'])
        expected, calls = {}, {}
        for call, *nets, master in body:
            self.assertTrue(call.startswith('X'), call)
            instance = call[1:]
            self.assertNotIn(instance, calls, f'Duplicate CDL instance {instance}')
            calls[instance] = master
            self.assertIn(master, masters, f'{call}: unknown master {master}')
            terminals = masters[master]
            self.assertEqual(len(nets), len(terminals), f'{call}: wrong terminal count')
            expected.update((f'{instance}.{pin}', net) for pin, net in zip(terminals, nets, strict=True))
        self.assertEqual(calls, instances, 'CDL calls differ from placed instances')

        for net in chip['connections']:
            fields(net, 'name pins')
            pins = net['pins']
            self.assertGreaterEqual(len(pins), 2, net['name'])
            self.assertEqual(len(set(pins)), len(pins), net['name'])
        # Binding needs the terminal inventory. Pin geometry arrives with the routed views.
        access = dict.fromkeys(expected)
        actual = description.bind(chip['connections'], access, rail_pins, chip.get('open_pins', {}),
                                  pad_ports(chip['pads']), top_name=name)
        self.assertEqual(actual.keys(), expected.keys(), 'Bound terminals differ from CDL terminals')
        for pin, net in expected.items():
            self.assertEqual(actual[pin], net, f'{pin}: got {actual[pin]}, expected {net}')
        self.assertCountEqual(top_ports, set(expected.values()), 'CDL top ports differ from the called nets')

    def assert_valid_placement(self, chip):
        fields(chip, 'name die_dbu pads blocks connections', 'open_pins')
        frame = Frame()
        grid = int(frame.inputs.grid)
        die = point(chip['die_dbu'], grid)
        list(ring(die, chip['pads'], frame.pitch))
        origins = []
        for block in chip['blocks']:
            fields(block, 'instance cell gds netlist origin orientation')
            self.assertIn(block['orientation'], ROTATIONS)
            origin = point(block['origin'], grid)
            for coordinate, span in zip(origin, die, strict=True):
                self.assertTrue(frame.pitch < coordinate < span - frame.pitch, block['instance'])
            origins.append(origin)
        self.assertEqual(len(set(origins)), len(origins))

    def test_top_connections_match_circuit_intent(self):
        self.assert_valid_placement(self.chip)
        self.assert_matches_intent(self.chip, self.reference)

    def test_missing_placement_fields_are_refused(self):
        for section, field, required in (
            ('pads', 'slot', 'instance cell side slot'),
            ('blocks', 'gds', 'instance cell gds netlist origin orientation'),
        ):
            with self.subTest(section=section):
                chip = deepcopy(self.chip)
                del chip[section][0][field]
                with self.assertRaisesRegex(ValueError, f'Expected fields {required}'):
                    self.assert_valid_placement(chip)

    def test_routed_input_fields_are_refused(self):
        chip = dict(self.chip)
        chip['nets'] = chip.pop('connections')
        with self.assertRaisesRegex(ValueError, 'Expected fields name die_dbu pads blocks connections'):
            self.assert_valid_placement(chip)

        chip = deepcopy(self.chip)
        chip['connections'][0].update(layers=['metal1', 'metal2'], paths=[])
        with self.assertRaisesRegex(ValueError, 'Expected fields name pins'):
            self.assert_matches_intent(chip, self.reference)

    def test_missing_macro_block_is_refused(self):
        macro = self.contract.data['master']
        chip = dict(self.chip, blocks=[block for block in self.chip['blocks'] if block['cell'] != macro])
        with self.assertRaisesRegex(AssertionError, 'Expected one SRAM and one controller block'):
            self.assert_matches_intent(chip, self.reference)

    def test_cdl_call_without_placed_instance_is_refused(self):
        chip = dict(self.chip, pads=[pad for pad in self.chip['pads'] if pad['instance'] != 'data_low'])
        with self.assertRaisesRegex(AssertionError, 'CDL calls differ from placed instances'):
            self.assert_matches_intent(chip, self.reference)

    def test_wrong_cdl_terminal_count_is_refused(self):
        macro = self.contract.data['master']
        reference = self.reference.replace(f' CVDD CVSS {macro}', f' CVDD {macro}', 1)
        with self.assertRaisesRegex(AssertionError, 'Xsram: wrong terminal count'):
            self.assert_matches_intent(self.chip, reference)

    def test_missing_cdl_top_port_is_refused(self):
        reference = self.reference.replace(' CLK_IN RESET_IN DATA_1', ' CLK_IN DATA_1', 1)
        with self.assertRaisesRegex(AssertionError, 'CDL top ports differ from the called nets'):
            self.assert_matches_intent(self.chip, reference)

    def test_extra_bound_terminal_is_refused(self):
        bind = description.bind

        def bind_with_extra_terminal(*args, **kwargs):
            return bind(*args, **kwargs) | {'spare.PAD': 'VDD'}

        with patch.object(description, 'bind', side_effect=bind_with_extra_terminal):
            with self.assertRaisesRegex(AssertionError, 'Bound terminals differ from CDL terminals'):
                self.assert_matches_intent(self.chip, self.reference)

    def test_ignored_cdl_directive_is_refused(self):
        reference = self.reference + '.include extra.cdl\n'
        with self.assertRaisesRegex(AssertionError, 'Unexpected CDL directives'):
            self.assert_matches_intent(self.chip, reference)

    def test_swapped_bus_bits_are_refused(self):
        for bus in ('A', 'DIN', 'DOUT'):
            with self.subTest(bus=bus):
                chip = deepcopy(self.chip)
                high, low = (f'sram.{pin}' for pin in self.contract.port_bits[bus])
                pins_high, pins_low = (next(net['pins'] for net in chip['connections'] if pin in net['pins'])
                                       for pin in (high, low))
                i, j = pins_high.index(high), pins_low.index(low)
                pins_high[i], pins_low[j] = low, high
                with self.assertRaisesRegex(AssertionError, rf'{re.escape(high)}:.*expected'):
                    self.assert_matches_intent(chip, self.reference)

    def test_missing_core_supply_is_refused(self):
        for net, terminal in (('CVDD', 'VDD'), ('CVSS', 'VSS')):
            with self.subTest(net=net):
                chip = dict(self.chip, connections=[entry for entry in self.chip['connections']
                                                    if entry['name'] != net])
                with self.assertRaisesRegex(ValueError, rf'Unconnected pin sram\.{terminal}:'):
                    self.assert_matches_intent(chip, self.reference)

    def test_unknown_master_is_refused(self):
        block = next(block for block in self.chip['blocks'] if block['cell'] == self.contract.data['master'])
        block['cell'] += '_UNKNOWN'
        with self.assertRaisesRegex(AssertionError, r'sram: unknown master .*_UNKNOWN'):
            self.assert_matches_intent(self.chip, self.reference)


class ControllerTraceTest(unittest.TestCase):
    pins = ('CS', 'WE', 'A', 'DIN')
    # Project values, in macro pin order followed by the two output pad bits.
    trace = tuple(tuple(row.split()) for row in (
        '0 x xx xx 00',
        '1 1 00 01 00', '1 1 01 10 00', '1 1 10 11 00', '1 1 11 00 00',
        '1 0 00 xx 00', '1 0 01 xx 01', '1 0 10 xx 10', '1 0 11 xx 11',
        '1 1 00 01 00', '1 1 01 10 00',
    ))
    held_words = tuple(row[-1] for row in trace[:-1])

    def assert_difference(self, edge, column, observed, signal, expected):
        trace = [list(row) for row in self.trace]
        trace[edge - 1][column] = observed
        with self.assertRaises(TraceMismatch) as failure:
            compare_trace(trace, self.held_words, self.pins)
        exc = failure.exception
        self.assertEqual((exc.edge, exc.signal, exc.expected, exc.observed),
                         (edge, signal, expected, observed))
        self.assertEqual(str(exc), f'Edge {edge}, {signal}: expected {expected}, observed {observed}')

    def test_complete_trace_matches(self):
        compare_trace(self.trace, self.held_words, self.pins)

    def test_truncated_trace_is_refused(self):
        with self.assertRaisesRegex(AssertionError, 'Expected 11 rising edges, got 10'):
            compare_trace(self.trace[:-1], self.held_words, self.pins)

    def test_incomplete_falling_edge_trace_is_refused(self):
        for held_words, count in ((self.held_words[:-1], 9), ((), 0)):
            with self.subTest(falling_edges=count):
                with self.assertRaisesRegex(AssertionError, f'^Expected 10 falling edges, got {count}$'):
                    compare_trace(self.trace, held_words, self.pins)

    def test_required_macro_inputs(self):
        for edge, column, got, pin, want in (
            (1, 0, '1', 'CS', '0'), (6, 1, '1', 'WE', '0'),
            (3, 2, '10', 'A', '01'), (2, 3, '10', 'DIN', '01'),
        ):
            with self.subTest(edge=edge, pin=pin):
                self.assert_difference(edge, column, got, pin, want)

    def test_readback_reset_hold_and_capture(self):
        for edge, got, want in (
            (1, 'xx', '00'), (6, 'xx', '00'), (7, '10', '01'),
            (10, '11', '00'), (11, '11', '00'),
        ):
            with self.subTest(edge=edge):
                self.assert_difference(edge, 4, got, 'DATA_1/DATA_0', want)

    def test_readback_holds_between_rising_edges(self):
        held_words = list(self.held_words)
        held_words[6] = '10'
        with self.assertRaisesRegex(TraceMismatch, 'Falling edge after edge 7, DATA_1/DATA_0: '
                                    'expected 01, observed 10'):
            compare_trace(self.trace, held_words, self.pins)
