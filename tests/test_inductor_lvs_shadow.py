# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise spiral definition capture before either analog LVS comparison."""
import contextlib
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


SPIRAL_SELECTED = kit_version() >= (1, 2)
if SPIRAL_SELECTED:
    from examples.analog.layout.build import Layout
    from generators.digital.stdcells.gds import write_gds
    from generators.klayout import lvs, netlist_ref
    from generators.pcells.inductor import ind_spiral
    from generators.pcells.tapvia import Inputs
    from tools import zpdk45_lvs as cli


BUILD = Path(__file__).resolve().parents[1] / 'build'
MODES = ('--netlist', '--mixed-netlist')
DIMENSIONS = dict(DOUT=80000, W=1600, S=1500, N=4)
DRAWN = ' DOUT=80000 W=1600 S=1500 N=4'
LEGAL = '.subckt TOP P Q\nXcoil P Q ind_spiral' + DRAWN + '\n.ends TOP\n'
MISSING = LEGAL.replace(DRAWN, '')
SHADOWED = MISSING + '.subckt IND_Spiral A B\n.ends IND_Spiral\n'
USER_CHILD = (MISSING.replace('ind_spiral', 'USER_COIL')
              + '.subckt USER_COIL A B\nXcoil A B ind_spiral' + DRAWN + '\n.ends USER_COIL\n')


@unittest.skipUnless(SPIRAL_SELECTED, 'Spiral inductor is absent in this release')
class SpiralDefinitionTests(unittest.TestCase):
    def setUp(self):
        BUILD.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=BUILD)))
        self.layout = self.work/'coil.gds'
        inputs = Inputs()
        coil = ind_spiral(**DIMENSIONS)
        labels = []
        for terminal, metal, net in (('A', 'metal10', 'P'), ('B', 'metal9', 'Q')):
            pin, = coil.terminals[terminal]
            labels.append((pin.layer, inputs.layers[metal]['purposes']['label'], net,
                           (pin.x1 + pin.x2) // 2, (pin.y1 + pin.y2) // 2))
        write_gds(Layout('TOP', coil.rectangles, tuple(labels), (), (), ()), self.layout)

    def cli_reference(self, mode, reference, diagnostic=None):
        source = self.work/'reference.cdl'
        report = self.work/'compare.lvsdb'
        source.write_text(reference)
        self.assertFalse(report.exists())
        self.assertTrue(self.layout.is_file())
        self.assertTrue(os.access(sys.executable, os.X_OK))
        args = ['--layout', str(self.layout), mode, str(source), '--cell', 'TOP',
                '--report', str(report), '--klayout', sys.executable]
        errors = io.StringIO()
        records = []

        def compare(layout, reference, report, application, **kwargs):
            records.append(json.loads(reference.read_text(), parse_float=Decimal))
            return 0

        # Intercept native work after the CLI has prepared the schema reference.
        with (patch.object(cli, 'run', side_effect=compare) as run,
              patch.object(cli, 'lvs_invoke') as invoke,
              contextlib.redirect_stderr(errors)):
            code = cli.main(args)
        if diagnostic is None:
            self.assertEqual(code, 0, errors.getvalue())
            self.assertEqual(run.call_count, 1)
            self.assertEqual(invoke.call_count, int(mode == '--mixed-netlist'))
            return records[0]
        self.assertEqual(code, 2, f'{diagnostic}: accepted reference {records}; {errors.getvalue()}')
        self.assertEqual(errors.getvalue(), f'Error: {diagnostic}\n')
        run.assert_not_called()
        invoke.assert_not_called()
        self.assertFalse(report.exists())

    def assert_device(self, spec, kind, dimensions):
        self.assertEqual(spec['expected_nets'], [['P'], ['Q']])
        self.assertEqual(len(spec['devices']), 1)
        device, = spec['devices']
        self.assertEqual(device['device'], kind)
        self.assertEqual(list(device['terminals'].items()), [('A', 'P'), ('B', 'Q')])
        self.assertEqual(device['parameters'], dimensions)

    def test_flat_and_user_child_keep_the_coil(self):
        for mode in MODES:
            for reference in (LEGAL, USER_CHILD):
                with self.subTest(mode=mode, reference=reference):
                    self.assert_device(self.cli_reference(mode, reference), 'ind_spiral', DIMENSIONS)

    def test_missing_and_duplicate_parameters(self):
        duplicate = LEGAL.replace('N=4', 'N=4 N=4')
        for mode in MODES:
            for reference, reason in ((MISSING, 'MISSING_PARAMETER'),
                                      (duplicate, 'DUPLICATE_PARAMETER: N')):
                with self.subTest(mode=mode, reason=reason):
                    self.cli_reference(mode, reference, reason)

    def test_local_definition_cannot_capture_the_coil(self):
        original_open = Path.open

        def open_non_library(path, *args, **kwargs):
            self.assertNotEqual(path.suffix.lower(), '.lib', 'LVS opened an electrical library')
            return original_open(path, *args, **kwargs)

        for mode in MODES:
            with self.subTest(mode=mode), patch.object(Path, 'open', open_non_library):
                self.cli_reference(mode, SHADOWED, 'LIBRARY_DEFINITION_NOT_SUPPORTED')

    def test_name_available_when_inventory_omits_spiral(self):
        # The earlier release's helper selects the passive inventory for this fixture.
        helper = lvs.reference_helper(lvs.load_tech(selected=(1, 1)))
        reference = SHADOWED.replace('.ends IND_Spiral', 'Xres A B res_poly W=1000 L=2000\n.ends IND_Spiral')
        with patch.object(lvs, 'REFERENCE_HELPER', helper):
            self.assertNotIn('ind_spiral', netlist_ref.namespace()['MOS_SPEC']['devices'])
            for mode in MODES:
                with self.subTest(mode=mode):
                    self.assert_device(self.cli_reference(mode, reference), 'res_poly', dict(W=1000, L=2000))
