# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the own-design guide's layout connectivity checks without EDA tools."""
import unittest

from generators.digital.flow.validate import connectivity


class OwnDesignConnectivityTests(unittest.TestCase):
    def setUp(self):
        self.module = {
            'ports': {
                'clk': {'direction': 'input', 'bits': [1]},
                'd': {'direction': 'input', 'bits': [2]},
                'q': {'direction': 'output', 'bits': [3, 4]},
            },
            'cells': {
                'first': {'type': 'DFF_X1', 'connections': {'CLK': [1], 'D': [2], 'Q': [3]}},
                'second': {'type': 'DFF_X1', 'connections': {'CLK': [1], 'D': [3], 'Q': [4]}},
            },
        }
        self.cells = {
            'first': 'DFF_X1', 'second': 'DFF_X1', 'clock': 'CLKBUF_X2',
            'tap_first': 'TAP', 'tap_second': 'TAP', 'tap_clock': 'TAP',
        }
        self.pins = {
            'first': {'CLK': 'clock_out', 'D': 'd', 'Q': 'q[0]'},
            'second': {'CLK': 'clock_out', 'D': 'q[0]', 'Q': 'q[1]'},
            'clock': {'A': 'clk', 'Y': 'clock_out'},
            'tap_first': {}, 'tap_second': {}, 'tap_clock': {},
        }
        self.ports = [(name, 'metal2', (0, 0, 10, 10))
                      for name in ('clk', 'd', 'q[0]', 'q[1]', 'VDD', 'VSS')]

    def check_connectivity(self):
        return connectivity({'modules': {'top': self.module}}, 'top', self.cells,
                            self.pins, self.ports, 'TAP')

    def test_bus_accepts_matching_bits_and_catches_a_swap(self):
        for left, right, bits, metadata in (
            (1, 0, [3, 4], {}),
            (0, 1, [4, 3], {'upto': 1}),
            (9, 8, [3, 4], {'offset': 8}),
            (8, 9, [4, 3], {'offset': 8, 'upto': 1}),
        ):
            with self.subTest(bounds=(left, right)):
                self.module['ports']['q'] = {'direction': 'output', 'bits': bits, **metadata}
                low, high = f'q[{min(left, right)}]', f'q[{max(left, right)}]'
                self.ports = [(name, 'metal2', (0, 0, 10, 10))
                              for name in ('clk', 'd', low, high, 'VDD', 'VSS')]
                self.pins['first']['Q'] = self.pins['second']['D'] = low
                self.pins['second']['Q'] = high
                self.assertEqual(self.check_connectivity(), {'clock_buffers': 1, 'taps': 3})
                self.pins['first']['Q'] = self.pins['second']['D'] = high
                self.pins['second']['Q'] = low
                with self.assertRaisesRegex(ValueError, '^Synthesized connectivity changed$'):
                    self.check_connectivity()

    def test_nonscalar_pin_left_by_synthesis_is_refused(self):
        connections = self.module['cells']['first']['connections']
        for bits in ([], [1, 2]):
            with self.subTest(bits=bits):
                connections['D'] = bits
                with self.assertRaisesRegex(ValueError, '^Non-scalar cell pin$'):
                    self.check_connectivity()

    def test_register_clock_pin_without_a_buffer_is_refused(self):
        self.pins['second']['CLK'] = 'clk'
        with self.assertRaisesRegex(ValueError, '^Unbuffered clock endpoint$'):
            self.check_connectivity()

    def test_clock_connected_to_data_at_merge_is_refused(self):
        self.module['cells']['first']['connections']['D'] = [1]
        for net, error in (('clk', 'Clock buffer on a data path'),
                           ('clock_out', 'Synthesized connectivity changed')):
            with self.subTest(net=net):
                self.pins['first']['D'] = net
                with self.assertRaisesRegex(ValueError, f'^{error}$'):
                    self.check_connectivity()

    def test_two_output_names_for_one_bit_are_refused(self):
        self.module['ports']['copy'] = {'direction': 'output', 'bits': [3]}
        self.ports.append(('copy', 'metal2', (10, 0, 20, 10)))
        with self.assertRaisesRegex(ValueError, '^Synthesized connectivity changed$'):
            self.check_connectivity()

    def test_duplicate_layout_port_name_is_refused(self):
        self.ports.extend((name, 'metal2', (10, 0, 20, 10)) for name in ('VDD', 'VSS'))
        self.assertEqual(self.check_connectivity(), {'clock_buffers': 1, 'taps': 3})
        self.ports.append(('q[1]', 'metal2', (10, 0, 20, 10)))
        with self.assertRaisesRegex(ValueError, r'^Duplicate layout port name: q\[1\]$'):
            self.check_connectivity()

    def test_one_bit_bus_accepts_its_routed_name(self):
        self.pins['first']['Q'] = self.pins['second']['D'] = 'link'
        other_ports = [port for port in self.ports if port[0] not in ('q[0]', 'q[1]')]
        for index, metadata in ((0, {}), (3, {'offset': 3})):
            with self.subTest(index=index):
                name = f'q[{index}]'
                self.module['ports']['q'] = {'direction': 'output', 'bits': [4], **metadata}
                self.pins['second']['Q'] = name
                self.ports = [*other_ports, (name, 'metal2', (0, 0, 10, 10))]
                self.assertEqual(self.check_connectivity(), {'clock_buffers': 1, 'taps': 3})
                wrong_name = 'q' if index else 'q[1]'
                self.pins['second']['Q'] = wrong_name
                self.ports[-1] = (wrong_name, 'metal2', (0, 0, 10, 10))
                with self.assertRaisesRegex(ValueError, '^Public ports changed$'):
                    self.check_connectivity()

    def test_one_bit_bus_and_scalar_cannot_share_a_routed_name(self):
        self.module['ports']['q']['bits'] = [4]
        self.pins['first']['Q'] = self.pins['second']['D'] = 'link'
        self.pins['second']['Q'] = 'q[0]'
        self.ports = [port for port in self.ports if port[0] != 'q[1]']
        self.assertEqual(self.check_connectivity(), {'clock_buffers': 1, 'taps': 3})

        # A scalar named q[0] and the [0:0] bus q alias the same synthesis bit.
        self.module['ports']['q[0]'] = {'direction': 'output', 'bits': [4]}
        with self.assertRaisesRegex(ValueError, '^Public ports changed$'):
            self.check_connectivity()
