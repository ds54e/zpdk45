# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the routed rail connections before writing standard-cell CDL."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from generators.digital.flow import physical, validate
from generators.digital.platform.choices import TAP_MASTER
from generators.digital.stdcells.generate import build, cdl
from generators.klayout.netlist_ref import subcircuits


class RoutedCellSuppliesTests(unittest.TestCase):
    def setUp(self):
        self.synth = {'modules': {'top': {
            'ports': {
                'clk': {'direction': 'input', 'bits': [1]},
                'd': {'direction': 'input', 'bits': [2]},
                'q': {'direction': 'output', 'bits': [3, 4]},
            },
            'cells': {
                'first': {'type': 'DFF_X1', 'connections': {'CLK': [1], 'D': [2], 'Q': [3]}},
                'second': {'type': 'DFF_X1', 'connections': {'CLK': [1], 'D': [3], 'Q': [4]}},
            },
        }}}
        self.cells = {
            'first': 'DFF_X1', 'second': 'DFF_X1', 'clock': 'CLKBUF_X2',
            'tap_first': TAP_MASTER, 'tap_second': TAP_MASTER, 'tap_clock': TAP_MASTER,
        }
        self.pins = {
            'first': {'CLK': 'clock_out', 'D': 'd', 'Q': 'q[0]'},
            'second': {'CLK': 'clock_out', 'D': 'q[0]', 'Q': 'q[1]'},
            'clock': {'A': 'clk', 'Y': 'clock_out'},
            'tap_first': {}, 'tap_second': {}, 'tap_clock': {},
        }
        for connections in self.pins.values():
            connections.update(VDD='VDD', VSS='VSS')
        self.ports = [(name, 'metal2', (0, 0, 10, 10))
                      for name in ('clk', 'd', 'q[0]', 'q[1]', 'VDD', 'VSS')]

        self.library = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.library/'cdl').mkdir()
        masters = ''.join(cdl(build(master)) for master in sorted(set(self.cells.values())))
        (self.library/'cdl/zpdk45_std.cdl').write_text(masters)
        self.definitions, _ = subcircuits(masters)
        self.target = self.library/'routed.cdl'

    def validate(self):
        return validate.connectivity(self.synth, 'top', self.cells, self.pins, self.ports, TAP_MASTER)

    def write_cdl(self):
        physical.write_cdl('top', self.cells, self.pins, self.ports, self.library, self.target)

    def assert_connected(self):
        self.assertEqual(self.validate(), {'clock_buffers': 1, 'taps': 3})

    def assert_routed_cdl(self):
        self.assert_connected()
        self.write_cdl()
        definitions, _ = subcircuits(self.target.read_text())
        _, public, instances = definitions['top']
        self.assertEqual(public, ['VDD', 'VSS', 'clk', 'd', 'q[0]', 'q[1]'])
        encoded_nets = {'clock_out': 'N' + b'clock_out'.hex()}
        by_instance = {name: connections for name, *connections in instances}
        self.assertEqual(len(instances), len(self.cells))
        for name, master in self.cells.items():
            _, order, _ = self.definitions[master.lower()]
            *nets, actual_master = by_instance['X' + name.encode().hex()]
            self.assertEqual(actual_master, master)
            expected = {pin: encoded_nets.get(net, net) for pin, net in self.pins[name].items()}
            self.assertEqual(dict(zip(order, nets, strict=True)), expected, name)

    def test_clean_supplies_follow_master_cdl_order(self):
        self.assert_routed_cdl()

    def test_swapped_supplies_are_rejected_on_each_cell_type(self):
        for name in ('first', 'clock', 'tap_first'):
            with self.subTest(instance=name):
                with patch.dict(self.pins[name], VDD='VSS', VSS='VDD'):
                    with self.assertRaisesRegex(
                            ValueError, rf'^Supply pin {name}/VDD connects to VSS, expected VDD$'):
                        self.validate()
                self.assert_routed_cdl()

    def test_supply_connected_to_signal_is_rejected(self):
        with patch.dict(self.pins['first'], VSS='d'):
            with self.assertRaisesRegex(ValueError, r'^Supply pin first/VSS connects to d, expected VSS$'):
                self.validate()
        self.assert_routed_cdl()

    def test_missing_supply_pin_is_rejected_by_cdl_writer(self):
        with patch.dict(self.pins['tap_first'], VDD='VDD', clear=True):
            self.assert_connected()
            with self.assertRaisesRegex(ValueError, rf'^Physical pins differ from installed CDL: {TAP_MASTER}$'):
                self.write_cdl()
        self.assert_routed_cdl()
