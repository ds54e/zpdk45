# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Hierarchical LVS refuses SPICE ground and preserves named connections."""
from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout.netlist_ref import parse, parse_hierarchical
from tools import zpdk45_lvs
from tools.zpdk45_lvs import mixed_reference, netgen_reference_spice


PORTS = ['LEFT', 'RIGHT', 'GATE', 'RET']
TOP = '''.subckt TOP LEFT RIGHT GATE RET
Xleft LEFT GATE RET LEAF
Xright RIGHT GATE RET LEAF
.ends TOP
'''
MOS = 'M0 D G LOCAL0 B nfet_core W=1u L=1u AD=0'
LEAF = f'''.subckt LEAF D G B
{MOS}
.ends LEAF
'''
REFERENCE = TOP + LEAF
GROUND_LEAF = LEAF.replace('LOCAL0 B nfet_core', 'LOCAL0 0 nfet_core')
GROUND_REFERENCE = TOP + GROUND_LEAF
PASSIVE_REFERENCE = REFERENCE.replace(MOS, 'X0 D B res_poly W=1000 L=1000')
SCHEMA_READERS = (parse_hierarchical, mixed_reference)
HIERARCHY_READERS = (*SCHEMA_READERS, netgen_reference_spice)


class HierarchicalGround(unittest.TestCase):
    def assert_mos_connections(self, terminals):
        self.assertEqual(len(terminals), 2)
        left, right = terminals
        for drain, pins in zip(('LEFT', 'RIGHT'), terminals):
            self.assertEqual((pins['D'], pins['G'], pins['B']), (drain, 'GATE', 'RET'))
            self.assertNotIn(pins['S'], [*PORTS, 'LOCAL0'])
        self.assertNotEqual(left['S'], right['S'])

    def test_named_body_return_and_private_local_nodes(self):
        for reader in SCHEMA_READERS:
            with self.subTest(reader=reader.__name__):
                spec = reader(REFERENCE, 'TOP')[0]
                self.assert_mos_connections([d['terminals'] for d in spec['devices']])

        spice, ports = netgen_reference_spice(REFERENCE, 'TOP')
        self.assertEqual(ports, PORTS)
        terminals = [dict(zip('DGSB', line.split()[1:5]))
                     for line in spice.splitlines() if line.startswith('M')]
        self.assert_mos_connections(terminals)

    def test_named_passive_return(self):
        for reader in SCHEMA_READERS:
            with self.subTest(reader=reader.__name__):
                spec = reader(PASSIVE_REFERENCE, 'TOP')[0]
                self.assertEqual([d['terminals'] for d in spec['devices']],
                                 [dict(A='LEFT', B='RET'), dict(A='RIGHT', B='RET')])

    def test_reachable_ground_nodes_are_refused(self):
        cases = {
            'MOS body': GROUND_REFERENCE,
            'child actual': REFERENCE.replace('Xleft LEFT GATE RET', 'Xleft LEFT GATE 0'),
            'passive terminal': PASSIVE_REFERENCE.replace('X0 D B', 'X0 D 0'),
            'child formal': REFERENCE.replace('LEAF D G B', 'LEAF D G B 0').replace(
                'GATE RET LEAF', 'GATE RET RET LEAF'),
            'top formal': REFERENCE.replace('TOP LEFT RIGHT GATE RET', 'TOP LEFT RIGHT GATE RET 0'),
        }
        for position, text in cases.items():
            for reader in HIERARCHY_READERS:
                with self.subTest(position=position, reader=reader.__name__):
                    with self.assertRaisesRegex(ValueError, '^UNSUPPORTED_SPICE_GROUND$'):
                        reader(text, 'TOP')

    def test_routed_cli_refuses_ground_before_launching_tools(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / 'reference.cdl'
            source.write_text(GROUND_REFERENCE)
            layout = folder / 'layout.gds'
            layout.touch()
            setup = folder / 'setup.tcl'
            setup.touch()
            with (patch.dict(os.environ, clear=True), redirect_stderr(StringIO()) as errors,
                  patch('subprocess.Popen', side_effect=AssertionError('Native tool started')) as native):
                status = zpdk45_lvs.main(['--layout', str(layout), '--routed-netlist', str(source),
                                          '--cell', 'TOP', '--netgen-setup', str(setup),
                                          '--report', str(folder / 'comparison.rpt')])
            self.assertEqual(status, 2)
            self.assertIn('Error: UNSUPPORTED_SPICE_GROUND', errors.getvalue())
            native.assert_not_called()

    def test_unreached_ground_is_ignored(self):
        unused = '''.subckt UNUSED D G 0
M0 D G 0 0 nfet_core W=1u L=1u
.ends UNUSED
'''
        for reader in HIERARCHY_READERS:
            with self.subTest(reader=reader.__name__):
                self.assertEqual(reader(REFERENCE + unused, 'TOP'), reader(REFERENCE, 'TOP'))

    def test_flat_ground_keeps_legacy_diagnostic(self):
        with self.assertRaisesRegex(ValueError, '^Invalid or duplicate reference label$'):
            parse(GROUND_LEAF, 'LEAF')
