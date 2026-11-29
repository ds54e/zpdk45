# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the scan-chain example against the functional cell's default ports."""
from pathlib import Path
import re
import unittest

from checks.guide.pages import one
from generators.digital.stdcells import verilog
from generators.digital.stdcells.scan import SCAN_CELL
from tests.test_stdcell_verilog import mask_comments, modules


GUIDE = Path(__file__).resolve().parents[1] / 'generators/digital/stdcells/README.md'


def scan_section():
    return one(re.compile(r'^## Wire a scan chain\n(.*?)(?=^#{1,2} |\Z)', re.M | re.S),
               GUIDE.read_text(encoding='utf-8'))


def example_module(section):
    return one(re.compile(r'^```verilog\n(.*?)^```$', re.M | re.S), section)


class ScanChainGuideTests(unittest.TestCase):
    def check_wiring(self, module):
        match = re.fullmatch(r'\s*module\s+\w+\s*\(([^;]+)\)\s*;(.+)\bendmodule\s*',
                             mask_comments(module), re.S)
        self.assertIsNotNone(match, 'Expected one complete scan-chain module')
        header, body = match.groups()
        self.assertCountEqual(
            [' '.join(port.split()) for port in header.split(',')],
            ['input CLK', 'input SE', 'input SI', 'input D0', 'input D1', 'output Q0', 'output Q1'],
        )

        generated = modules(verilog.render((SCAN_CELL,)))[SCAN_CELL]
        header = generated.split(');', 1)[0].split('`ifdef USE_POWER_PINS', 1)[0]
        signal_ports = re.findall(r'\b(?:input|output)\s+(?:(?:wire|reg)\s+)?(\w+)', header)

        *instances, tail = body.split(';')
        self.assertFalse(tail.strip(), 'Expected only instance statements')
        self.assertEqual(len(instances), 2, 'Expected two scan-cell instances')
        names = []
        for index, (statement, serial) in enumerate(zip(instances, ('SI', 'Q0'), strict=True)):
            cell = re.fullmatch(rf'\s*{SCAN_CELL}\s+(\w+)\s*\((.+)\)\s*', statement, re.S)
            self.assertIsNotNone(cell, f'Expected an explicit {SCAN_CELL} instance')
            name, connections = cell.groups()
            names.append(name)
            pins = []
            for connection in connections.split(','):
                binding = re.fullmatch(r'\s*\.(\w+)\s*\(\s*(\w+)\s*\)\s*', connection)
                self.assertIsNotNone(binding, f'{name}: expected a named signal connection')
                pins.append(binding.groups())
            self.assertCountEqual([pin for pin, _ in pins], signal_ports, f'{name}: signal ports')
            self.assertEqual(dict(pins),
                             {'D': f'D{index}', 'SI': serial, 'SE': 'SE', 'CLK': 'CLK',
                              'Q': f'Q{index}'},
                             f'Scan cell {index + 1} wiring')
        self.assertEqual(len(set(names)), 2, 'The two instances need distinct names')

    def check_outcomes(self, section):
        self.assertRegex(section, r'(?m)^\| Mode \| Inputs on rising edges of `CLK` \| '
                         r'`\(Q0, Q1\)` after the last edge \|$')
        for mode, inputs, expected in (
            ('Serial shift', [('SE', '1'), ('SI', '1'), ('SI', '0')], ('0', '1')),
            ('Parallel capture', [('SE', '0'), ('D0', '1'), ('D1', '0')], ('1', '0')),
        ):
            stimulus, q0, q1 = one(rf'^\| {mode} \| ([^|]+) \| `\(([01]), ([01])\)` \|$',
                                   section)
            self.assertEqual(re.findall(r'`(\w+) = ([01])`', stimulus), inputs, f'{mode} inputs')
            self.assertEqual((q0, q1), expected, f'{mode} outcome in (Q0, Q1) order')

    def test_documented_wiring(self):
        self.check_wiring(example_module(scan_section()))

    def test_documented_outcomes(self):
        self.check_outcomes(scan_section())

    def test_wiring_rejects_bypass(self):
        module = example_module(scan_section())
        self.assertEqual(module.count('.SI(Q0)'), 1)
        bypass = module.replace('.SI(Q0)', '.SI(SI)', 1)
        with self.assertRaisesRegex(AssertionError, 'Scan cell 2 wiring'):
            self.check_wiring(bypass)

    def test_outcomes_reject_reversed_shift_bits(self):
        section = scan_section()
        outcome = '| `(0, 1)` |'
        self.assertEqual(section.count(outcome), 1)
        reversed_shift = section.replace(outcome, '| `(1, 0)` |', 1)
        with self.assertRaisesRegex(AssertionError, 'Serial shift outcome'):
            self.check_outcomes(reversed_shift)
