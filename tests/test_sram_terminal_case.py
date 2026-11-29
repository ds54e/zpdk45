# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that the shared SRAM interface has distinct CDL terminal names."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout.netlist_ref import subcircuits
from generators.sram.contract import CONTRACT_PATH, load_contract
from generators.sram.core import schematic


class SramTerminalCaseTest(unittest.TestCase):
    def load_copy(self, ground_name, bit_format=None):
        data = json.loads(CONTRACT_PATH.read_bytes())
        ground = next(port for port in data['ports_in_order'] if port['role'] == 'primary_ground')
        ground['name'] = ground_name
        if bit_format is not None:
            data['scalar_bit_format'] = bit_format
        with TemporaryDirectory() as scratch:
            path = Path(scratch) / 'macro.json'
            path.write_text(json.dumps(data), encoding='utf-8')
            return load_contract(path)

    def test_rail_names_collide_ignoring_case(self):
        with self.assertRaisesRegex(ValueError, "'VDD' and 'vDd' collide case-insensitively"):
            self.load_copy('vDd')

    def test_ground_collides_with_expanded_address_ignoring_case(self):
        with self.assertRaisesRegex(ValueError, "'A0' and 'a0' collide case-insensitively"):
            self.load_copy('a0', '%s%d')

    def test_shipped_cdl_preserves_terminal_order_and_digest(self):
        contract = load_contract()
        expected = ('CLK', 'CS', 'WE', 'A[1]', 'A[0]', 'DIN[1]', 'DIN[0]',
                    'DOUT[1]', 'DOUT[0]', 'VDD', 'VSS')
        self.assertEqual(contract.terminals, expected)
        digest = hashlib.sha256(CONTRACT_PATH.read_bytes()).hexdigest()
        self.assertEqual(contract.sha256, digest)

        cdl = schematic.render()
        self.assertEqual(cdl.splitlines()[0], f'* SRAM contract SHA-256: {digest}')
        definitions, _ = subcircuits(cdl)
        master = contract.data['master']
        name, ports, _ = definitions[master.lower()]
        self.assertEqual(name, master)
        self.assertEqual(tuple(ports), expected)

    def test_unseparated_bus_bits_with_distinct_ground(self):
        contract = self.load_copy('VSS', '%s%d')
        expected = ('CLK', 'CS', 'WE', 'A1', 'A0', 'DIN1', 'DIN0',
                    'DOUT1', 'DOUT0', 'VDD', 'VSS')
        self.assertEqual(contract.terminals, expected)

        with patch.object(schematic, 'load_contract', return_value=contract):
            cdl = schematic.render()
        definitions, _ = subcircuits(cdl)
        self.assertEqual(len(definitions), 11)
        master = contract.data['master']
        name, ports, _ = definitions[master.lower()]
        self.assertEqual(name, master)
        self.assertEqual(tuple(ports), expected)

    def test_unique_mixed_case_terminal_keeps_its_spelling(self):
        contract = self.load_copy('vSs')
        self.assertEqual(contract.port_bits['vSs'], ('vSs',))
        self.assertEqual(contract.terminals[-1], 'vSs')
