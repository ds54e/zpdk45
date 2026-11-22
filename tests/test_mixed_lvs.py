# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Mixed CDL keeps top wiring public and local nets private per instance."""
import importlib.metadata
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from checks.lvs.netlist.mixed_cases import REFERENCE
from tools.zpdk45_lvs import CLIError, ROUTED_NORMALIZER, mixed_reference, outcome


class MixedReferenceTests(unittest.TestCase):
    def test_public_partition_and_private_terminal_incidence(self):
        spec, public, ignored = mixed_reference(REFERENCE, 'TOP')
        self.assertFalse(ignored)
        self.assertEqual(set(public), {'data[2]', 'LOUT', 'ROUT', 'common',
                                       'AN', 'CA', 'RA', 'RB', 'PA', 'PB'})
        self.assertNotEqual(public['data[2]'], 'data[2]')
        declared = {name for name, in spec['expected_nets']}
        private = declared - set(public.values())
        self.assertEqual(len(private), 2)
        devices = spec['devices']
        self.assertCountEqual((d['device'] for d in devices),
                              ['nfet_core']*4 + ['dio_np', 'res_poly', 'cap_mom'])
        for start, out in [(0, 'LOUT'), (2, 'ROUT')]:
            first, second = (d['terminals'] for d in devices[start:start+2])
            self.assertIn(first['D'], private)
            self.assertEqual(first['D'], second['G'])
            self.assertEqual((first['G'], first['S'], second['D']),
                             (public['data[2]'], public['common'], public[out]))
        self.assertNotEqual(devices[0]['terminals']['D'], devices[2]['terminals']['D'])

    def test_positional_child_bus_and_top_local_bus(self):
        text = REFERENCE.replace('data[2] common', 'data[2] wire[13]').replace(
            'M1 mid drive[0]', 'M1 mid DRIVE[0]')
        spec, public, _ = mixed_reference(text, 'top')
        self.assertIn('wire[13]', public)
        self.assertNotIn('drive[0]', public)
        self.assertEqual(spec['devices'][0]['terminals']['G'], public['data[2]'])
        self.assertEqual(spec['devices'][0]['terminals']['S'], public['wire[13]'])

    def test_unused_block_port_still_requires_top_wire(self):
        text = '.subckt BLOCK a b\n.ends\n.subckt TOP pad\nX1 pad wire BLOCK\n.ends'
        spec, public, _ = mixed_reference(text, 'TOP')
        self.assertEqual(set(public), {'pad', 'wire'})
        self.assertCountEqual(spec['expected_nets'], [[p] for p in public.values()])

    def test_missing_label_is_a_mixed_mismatch_only(self):
        tokens = 'ZPDK45_LVS_COMPARE MISMATCH\nZPDK45_LVS_PORTS INCOMPLETE\nZPDK45_LVS_MISMATCH'
        self.assertEqual(outcome(tokens, mixed=True), 1)
        for invalid in [tokens.replace('COMPARE MISMATCH', 'COMPARE MATCH'),
                        tokens.replace('INCOMPLETE', 'UNKNOWN'), tokens+'\nextra']:
            with self.assertRaises(CLIError):
                outcome(invalid, mixed=True)
        with self.assertRaises(CLIError):
            outcome(tokens)

    def test_external_card_not_opened(self):
        spec, public, ignored = mixed_reference('.include absent.spice\n'+REFERENCE, 'TOP')
        self.assertEqual(ignored, ['.include absent.spice'])
        self.assertEqual((spec, public), mixed_reference(REFERENCE, 'TOP')[:2])

    def test_refusals(self):
        encoded = 'B'+'data[2]'.encode().hex()
        for old, new, token in [
                ('LOUT ROUT AN', encoded+' ROUT AN', 'SCALAR_PORT_COLLISION'),
                (' common ', ' '+encoded+' ', 'SCALAR_PORT_COLLISION'),
                ('data[2]', 'data[3:2]', 'INVALID_BUS_PORT'),
                ('LOUT ROUT AN', 'LOUT lout AN', 'DUPLICATE_PORT'),
                ('common ROUT STAGE', 'common STAGE', 'WRONG_NODE_COUNT'),
                ('common ROUT STAGE', 'common ROUT ABSENT', 'MISSING_SUBCKT'),
                ('dio_np W=', 'dio_zz W=', 'MISSING_SUBCKT'),
                ('XD an ca dio_np W=1000 L=2000', 'XD an ca IO', 'RECURSIVE_HIERARCHY'),
                ('W=1000n', 'W=1001n', 'OFF_GRID'),
                ('L=2000\n.ends', 'L=2000 bogus=3\n.ends', 'UNSUPPORTED_PARAMETER')]:
            with self.subTest(new=new), self.assertRaisesRegex(ValueError, token):
                mixed_reference(REFERENCE.replace(old, new), 'TOP')


class MixedNormalizerTests(unittest.TestCase):
    def test_only_exact_top_labels_survive_flattening(self):
        import klayout.db as db

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            layout = db.Layout()
            top = layout.create_cell('TOP')
            child = layout.create_cell('CHILD')
            layer = layout.layer(1, 0)
            for cell in (top, child):
                cell.shapes(layer).insert(db.Box(0, 0, 10, 10))
                cell.shapes(layer).insert(db.Text('q[0]', 5, 5))
            top.shapes(layer).insert(db.Text('Q[0]', 5, 5))
            top.insert(db.CellInstArray(child.cell_index(), db.Trans(20, 0)))
            layout.write(str(work/'input.gds'))
            (work/'public.json').write_text(json.dumps({'q[0]': 'B715b305d'}))
            identity = dict(python=f'{sys.version_info.major}.{sys.version_info.minor}',
                            klayout=importlib.metadata.version('klayout'))
            subprocess.run([sys.executable, '-I', '-c', ROUTED_NORMALIZER,
                            'input.gds', 'flat.gds', json.dumps(identity), 'public.json'],
                           cwd=work, check=True)

            flat = db.Layout()
            flat.read(str(work/'flat.gds'))
            shapes = list(flat.top_cell().shapes(flat.layer(1, 0)).each())
            self.assertEqual(flat.cells(), 1)
            self.assertCountEqual([s.box for s in shapes if s.is_box()],
                                  [db.Box(0, 0, 10, 10), db.Box(20, 0, 30, 10)])
            self.assertEqual([(s.text.string, s.text.x, s.text.y) for s in shapes if s.is_text()],
                             [('q[0]', 5, 5)])
