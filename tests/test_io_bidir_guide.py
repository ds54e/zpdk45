# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the documented bidirectional pad instance against the IO model."""

from collections import Counter
from pathlib import Path
import re
import unittest

from generators.io.cells import build
from generators.io.views import LIBRARY, verilog


GUIDE = Path(__file__).resolve().parents[1] / 'generators/io/README.logic.md'
VERILOG_BLOCK = re.compile(r'^```verilog[ \t]*\n(.*?)^```[ \t]*$', re.M | re.S)
IDENTIFIER = r'[A-Za-z_][A-Za-z0-9_$]*'
INSTANCE = re.compile(rf'IO_BIDIR\s+{IDENTIFIER}\s*\((.*?)\)\s*;', re.S)
BINDING = re.compile(rf'\s*\.({IDENTIFIER})\s*\(\s*({IDENTIFIER})\s*\)\s*')
NET_ROLES = {
    'VSS': 'connects to ground.',
    'VDD': 'connects to the positive supply.',
    'PAD': 'is the shared wire to the board.',
    'A': 'carries the value to drive.',
    'OE': 'controls when the pad drives the wire.',
    'Y': 'carries the value read from the shared wire.',
}


class IOBidirGuideTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        model = verilog(build('IO_BIDIR'))
        header, = re.findall(r'^module IO_BIDIR\(([^\n]+)\);$', model, re.M)
        cls.ports = tuple(port.strip() for port in header.split(','))

    def setUp(self):
        guide = GUIDE.read_text(encoding='utf-8')
        _, heading, body = guide.partition('\n## Functional Verilog\n')
        self.assertTrue(heading, 'Missing Functional Verilog section')
        self.section = body.split('\n## ', 1)[0]
        examples = [block.strip() for block in VERILOG_BLOCK.findall(self.section)
                    if re.search(r'\bIO_BIDIR\b', block)]
        self.assertEqual(len(examples), 1, 'Expected one IO_BIDIR Verilog example')
        instance = INSTANCE.fullmatch(examples[0])
        self.assertIsNotNone(instance, 'Expected a single IO_BIDIR instance')
        self.connections = instance[1].split(',')

    def assert_bindings(self, connections):
        bindings = []
        for connection in connections:
            binding = BINDING.fullmatch(connection)
            self.assertIsNotNone(binding, f'Expected a named port and net in {connection!r}')
            bindings.append(binding.groups())

        counts = Counter(port for port, _ in bindings)
        for port in self.ports:
            self.assertEqual(counts[port], 1, f'{port} must be bound exactly once')
        self.assertEqual(counts.keys(), set(self.ports), 'Unexpected ports in the IO_BIDIR instance')
        self.assertEqual(len({net for _, net in bindings}), len(bindings),
                         'The IO_BIDIR ports must use separate nets')

        roles = re.findall(rf'^- `({IDENTIFIER})` ([^\n]+)$', self.section, re.M)
        for port, net in bindings:
            role = NET_ROLES[port]
            self.assertIn((net, role), roles, f'{port} must connect to the net that {role}')

    def assert_floating_readback(self, section):
        claim = re.search(r'If both drivers release the wire, the functional model shows '
                          r'`([^`]+)` on `PAD` and `([^`]+)` on `Y`\.', ' '.join(section.split()))
        self.assertIsNotNone(claim, 'Missing functional readback when both drivers release the wire')
        self.assertEqual(claim[1], 'z', 'Floating PAD must read z')
        self.assertEqual(claim[2], 'z', 'Floating Y must read z')

    def test_documented_instance_and_readback(self):
        self.assertIn(f'`libs.ref/{LIBRARY}/verilog/{LIBRARY}.v`', self.section)
        self.assert_bindings(self.connections)
        self.assert_floating_readback(self.section)

    def test_swapped_data_and_enable_are_rejected(self):
        swaps = {'A': 'OE', 'OE': 'A'}
        swapped = [re.sub(r'\.(A|OE)\b', lambda match: '.' + swaps[match[1]], connection)
                   for connection in self.connections]
        with self.assertRaisesRegex(AssertionError, r'(?:A|OE) must connect to the net that'):
            self.assert_bindings(swapped)

    def test_missing_ground_binding_is_rejected(self):
        missing_ground = [connection for connection in self.connections
                          if not re.match(r'\s*\.VSS\b', connection)]
        with self.assertRaisesRegex(AssertionError, 'VSS must be bound exactly once'):
            self.assert_bindings(missing_ground)

    def test_wrong_floating_readback_is_rejected(self):
        wrong_readback = self.section.replace('`z` on `Y`', '`0` on `Y`')
        with self.assertRaisesRegex(AssertionError, 'Floating Y must read z'):
            self.assert_floating_readback(wrong_readback)
