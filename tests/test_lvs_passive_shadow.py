# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check release-selected passive names on both public analog LVS paths."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from generators.klayout import netlist_ref
from tools import zpdk45_lvs as cli


BUILD = Path(__file__).resolve().parents[1] / 'build'
MODES = ('--netlist', '--mixed-netlist')
PARAMETERS = {
    'cap_mom': 'bottom=1 top=3 fingers=8 L=2000',
    'dio_np': 'W=1000 L=2000',
    'dio_pn': 'W=1000 L=2000',
    'ind_spiral': 'DOUT=80000 W=1600 S=1500 N=4',
    'res_poly': 'W=1000 L=2000',
    'var_nmos': 'W=1000 L=1000 NF=2',
}


def reference(target, parameters=''):
    return f'.subckt TOP P Q\nXdevice P Q {target} {parameters}\n.ends TOP\n'


class PassiveShadowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        devices = netlist_ref.namespace()['MOS_SPEC']['devices']
        mos_names = {contract['name'] for contract in netlist_ref.contracts()}
        cls.passives = {name: spec for name, spec in devices.items() if name not in mos_names}

    def setUp(self):
        self.assertTrue(self.passives, 'The selected passive inventory is empty')
        BUILD.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=BUILD)))
        self.layout = self.work/'layout.gds'
        # The CLI requires a layout path. The native stages are mocked below.
        self.layout.touch()

    def cli_reference(self, mode, text, diagnostic=None):
        source = self.work/'reference.cdl'
        report = self.work/'comparison.lvsdb'
        source.write_text(text)
        args = ['--layout', str(self.layout), mode, str(source), '--cell', 'TOP',
                '--report', str(report), '--klayout', sys.executable]
        errors = io.StringIO()
        records = []

        def compare(layout, schema, report, application, **kwargs):
            records.append(json.loads(schema.read_text()))
            return 0

        with (patch.object(cli, 'run', side_effect=compare) as run,
              patch.object(cli, 'lvs_invoke') as invoke,
              patch.object(tempfile, 'tempdir', str(self.work)),
              contextlib.redirect_stderr(errors)):
            code = cli.main(args)
        if diagnostic is not None:
            self.assertEqual(code, 2, f'Expected {diagnostic}, got {records}; {errors.getvalue()}')
            self.assertEqual(errors.getvalue(), f'Error: {diagnostic}\n')
            run.assert_not_called()
            invoke.assert_not_called()
            self.assertFalse(report.exists())
            return
        self.assertEqual(code, 0, errors.getvalue())
        self.assertEqual(run.call_count, 1)
        self.assertEqual(invoke.call_count, int(mode == '--mixed-netlist'))
        return records[0]

    def assert_device(self, spec, kind):
        self.assertEqual(spec['expected_nets'], [['P'], ['Q']])
        self.assertEqual(len(spec['devices']), 1)
        device, = spec['devices']
        self.assertEqual(device['device'], kind)
        expected = list(zip(self.passives[kind]['terminals'], ('P', 'Q'), strict=True))
        self.assertEqual(list(device['terminals'].items()), expected)

    def test_called_local_definition_is_refused(self):
        for kind, spec in sorted(self.passives.items()):
            pins = ' '.join(spec['terminals'])
            definition = f'.subckt {kind.upper()} {pins}\n.ends {kind.upper()}\n'
            for mode in MODES:
                for parameters in ('', PARAMETERS[kind]):
                    with self.subTest(kind=kind, mode=mode, parameters=bool(parameters)):
                        self.cli_reference(mode, reference(kind, parameters) + definition,
                                           'LIBRARY_DEFINITION_NOT_SUPPORTED')

    def test_clean_call_preserves_the_device(self):
        for kind in sorted(self.passives):
            for mode in MODES:
                with self.subTest(kind=kind, mode=mode):
                    self.assert_device(self.cli_reference(mode, reference(kind, PARAMETERS[kind])), kind)

    def test_clean_call_requires_parameters(self):
        for kind in sorted(self.passives):
            for mode in MODES:
                with self.subTest(kind=kind, mode=mode):
                    self.cli_reference(mode, reference(kind), 'MISSING_PARAMETER')

    def test_name_outside_inventory_expands_as_user_child(self):
        kind = 'res_poly'
        child = 'user_passive' if 'ind_spiral' in self.passives else 'ind_spiral'
        self.assertNotIn(child, self.passives)
        text = (reference(child) + f'.subckt {child} A B\n'
                f'Xdevice A B {kind} {PARAMETERS[kind]}\n.ends {child}\n')
        for mode in MODES:
            with self.subTest(mode=mode):
                self.assert_device(self.cli_reference(mode, text), kind)
