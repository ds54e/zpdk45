# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify that LVS distinguishes instance multiplicity from the parallel sum."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from checks.lvs.mult.fixtures import fixture, shifted, write_layout
from generators.klayout import lvs, pdk, release
from generators.klayout.manifest import executable
from generators.pcells import via_stack
from generators.pcells.tapvia import Inputs


PARAMETERS = dict(W=1000, L=100, NF=1)
TERMINALS = dict(D='VSS', G='VDD', S='VSS', B='VSS')


def reference(counts):
    devices = [dict(name=f'M{index}', device='nfet_core',
                    parameters=dict(PARAMETERS, M=count), terminals=TERMINALS)
               for index, count in enumerate(counts, 1)]
    return dict(schema_version=2, circuit='TOP', expected_nets=[['VDD'], ['VSS']], devices=devices)


def write_bank(path, count):
    case = fixture(dict(id='TOP', device='nfet_core', parameters=dict(PARAMETERS, M=1)), copies=count)
    inputs = Inputs()
    _, _, dx, dy = next(label for label in case['labels'] if label[1] == 'D')
    _, _, _, sy = next(label for label in case['labels'] if label[1] == 'S')
    _, _, bx, by = next(label for label in case['labels'] if label[1] == 'B')
    grid = int(inputs.grid)
    dx, dy, sy, bx, by = (coordinate - grid for coordinate in (dx, dy, sy, bx, by))
    wire = max(inputs.rule('METAL1.1'), inputs.rule('METAL2.1'))
    for layer, box in (
        ('metal1', (bx, by, bx+wire, dy+wire)),
        ('metal2', (bx, dy, dx+wire, dy+wire)),
        ('metal2', (dx, dy, dx+wire, sy+wire)),
    ):
        case['shapes'].append(inputs.rectangle(layer, tuple(map(int, box))))
    case['shapes'].extend(shifted(via_stack(bottom='metal1', top=2, rows=1, columns=1), bx, dy))
    _, _, gx, gy = next(label for label in case['labels'] if label[1] == 'G')
    case['labels'] = [('metal2', 'VSS', dx+grid, dy+grid), ('metal2', 'VDD', gx, gy)]
    write_layout(case, path)


class PerInstanceMultiplicity(unittest.TestCase):
    def test_reference_release_boundary(self):
        for selected in ((4, 5), (5, 5), (6, 0), (6, 1)):
            doc = lvs.load_tech(selected=selected)
            namespace = {'__name__': 'reference_test'}
            exec(lvs.reference_helper(doc).replace('__EXPECTED_TOOLS__', '{}'), namespace)
            combine = namespace['combined_reference_devices']
            with self.subTest(selected=selected):
                self.assertEqual(combine(reference((50, 50)))[0][1]['M'], 100)
                if selected < (6, 0):
                    with self.assertRaisesRegex(ValueError, '^OUT_OF_RANGE: M$'):
                        combine(reference((50, 50, 50)))
                else:
                    self.assertEqual(combine(reference((50, 50, 50)))[0][1]['M'], 150)
                for counts in ((101,), (0,), (50, 101), (50, 0)):
                    with self.assertRaisesRegex(ValueError, '^OUT_OF_RANGE: M$'):
                        combine(reference(counts))

    def test_layout_and_input_multiplicity_in_all_modes(self):
        with TemporaryDirectory() as directory:
            work = Path(directory)
            kit = work/'kit'
            pdk.install_inputs(kit, release.Projection(selected=(6, 0)))
            pdk.install_netgen_setups(kit, kit/'tech')
            layouts = {count: work/f'bank-{count}.gds' for count in (150, 149)}
            for count, path in layouts.items():
                write_bank(path, count)
            env = dict(os.environ, PDK_ROOT=str(work), PDK=kit.name)
            scenarios = ((150, (50, 50, 50), 0, 'LVS: match'),
                         (149, (50, 50, 50), 1, 'LVS: mismatch'),
                         (150, (101,), 2, 'OUT_OF_RANGE: M'),
                         (150, (0,), 2, 'OUT_OF_RANGE: M'))
            for mode in ('netlist', 'reference', 'mixed-netlist', 'routed-netlist'):
                for islands, counts, status, message in scenarios:
                    with self.subTest(mode=mode, islands=islands, counts=counts):
                        if (mode == 'routed-netlist' and os.environ.get('ZPDK45_TEST_MODE') == 'fast'
                                and not Path(executable('netgen')).is_file()):
                            self.skipTest('Routed LVS requires the pinned Netgen application')
                        spec = reference(counts)
                        source = work/'reference'
                        if mode == 'reference':
                            source.write_text(json.dumps(spec))
                        else:
                            devices = [f"{row['name']} VSS VDD VSS VSS nfet_core W=1000n L=100n NF=1 M={m}"
                                       for row, m in zip(spec['devices'], counts)]
                            source.write_text('\n'.join(['.subckt TOP VDD VSS', *devices, '.ends TOP', '']))
                        report = work/'report'
                        report.unlink(missing_ok=True)
                        result = subprocess.run(
                            [sys.executable, str(lvs.ROOT/'tools/zpdk45_lvs.py'),
                             '--layout', str(layouts[islands]), '--'+mode, str(source),
                             '--report', str(report), '--cell', 'TOP'],
                            cwd=lvs.ROOT, env=env, capture_output=True, text=True, timeout=60,
                        )
                        output = result.stdout + result.stderr
                        self.assertEqual(result.returncode, status, output)
                        self.assertIn(message, output)
                        self.assertEqual(report.is_file(), status != 2)
