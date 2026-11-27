# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the converter command line without running any tools."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from checks.mixed import converter
from examples.mixed.converter import simulate


class ConverterCommandTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('PDK_ROOT', None)
        os.environ.pop('PDK', None)

    def liberty(self, kit):
        directory = kit/simulate.LIBERTY_PATH
        directory.mkdir(parents=True)
        shipped = simulate.ROOT/'liberty'
        shutil.copyfile(shipped/'record.json', directory/'record.json')
        for path in shipped.glob('*.lib'):
            (directory/path.name).touch()
        return simulate.read_libraries(directory).path(converter.CORNER)

    def test_default_and_explicit_voltage(self):
        def convert(vin, work, kit, liberty):
            return {'code': 5, 'done_edge': 6}, work/'spice/converter.dat'

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            kit = root/'build/pdk'
            liberty = self.liberty(kit)
            output = root/'results'
            with (patch.object(simulate, 'ROOT', root), patch.object(simulate, 'DEFAULT_OUT', output),
                  patch.object(simulate, 'convert', side_effect=convert) as run):
                cases = [((), simulate.DEFAULT_VIN),
                         (('--vin', str(converter.LO)), converter.LO),
                         (('--vin', str(converter.HI)), converter.HI),
                         (('--vin', '7.75e-1'), 0.775)]
                self.assertTrue(converter.LO < simulate.DEFAULT_VIN < converter.HI)
                for options, expected in cases:
                    with self.subTest(options=options), redirect_stdout(StringIO()) as stdout:
                        args = [*options, '--out', str(output)] if options else []
                        self.assertEqual(simulate.main(args), 0)
                        vin, work, resolved_kit, resolved_liberty = run.call_args.args
                        self.assertEqual(vin, expected)
                        self.assertEqual((resolved_kit, resolved_liberty), (kit, liberty))
                        self.assertEqual(work.parent, output)
                        self.assertTrue(work.is_dir())
                        self.assertEqual(stdout.getvalue().splitlines(), [
                            'Code: 5', 'Done edge: 6', f'Waveform: {work}/spice/converter.dat'])
                self.assertEqual(len(list(output.iterdir())), len(cases))

    def test_invalid_voltage_is_refused_before_creating_outputs(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(simulate, 'convert') as run:
            output = Path(temporary)/'unused'
            for voltage in ('0.54', '0.96', '0.95000000000000001', 'nan', 'inf', 'invalid'):
                with self.subTest(voltage=voltage), redirect_stderr(StringIO()) as stderr:
                    with self.assertRaises(SystemExit) as raised:
                        simulate.main(['--vin', voltage, '--out', str(output)])
                    self.assertEqual(raised.exception.code, 2)
                    self.assertIn(f'{converter.LO:g} to {converter.HI:g} V', stderr.getvalue())
            run.assert_not_called()
            self.assertFalse(output.exists())

    def test_unbuilt_kit_is_refused_before_creating_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            new_output = root/'new/results'
            existing_output = root/'existing'
            existing_output.mkdir()
            for output in (new_output, existing_output):
                with (self.subTest(output=output), patch.object(simulate, 'ROOT', root),
                      redirect_stderr(StringIO()) as stderr, redirect_stdout(StringIO()) as stdout):
                    self.assertEqual(simulate.main(['--out', str(output)]), 1)
                    self.assertIn(f'Conversion failed for kit {root/"build/pdk"}:', stderr.getvalue())
                    self.assertIn('Missing Liberty files', stderr.getvalue())
                    self.assertEqual(stdout.getvalue(), '')
            self.assertFalse(new_output.parent.exists())
            self.assertEqual(list(existing_output.iterdir()), [])

    def test_incomplete_kit_selection_refuses_before_reading_checkout_kit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            kit = root/'build/pdk'
            self.liberty(kit)
            output = root/'unused'
            for supplied, value, missing in (('PDK_ROOT', str(kit.parent), 'PDK'),
                                             ('PDK', kit.name, 'PDK_ROOT')):
                with (self.subTest(supplied=supplied), patch.dict(os.environ, {supplied: value}),
                      patch.object(simulate, 'ROOT', root),
                      patch.object(simulate, 'read_libraries', wraps=simulate.read_libraries) as read,
                      patch.object(simulate, 'convert', return_value=({'code': 5, 'done_edge': 6}, 'waveform')) as run,
                      redirect_stderr(StringIO()) as errors, redirect_stdout(StringIO()) as stdout):
                    with self.assertRaises(SystemExit) as raised:
                        simulate.main(['--out', str(output)])
                    self.assertEqual(raised.exception.code, 2)
                    self.assertIn(f'{supplied}={value!r}', errors.getvalue())
                    self.assertIn(f'Set {missing} too', errors.getvalue())
                    self.assertEqual(stdout.getvalue(), '')
                    read.assert_not_called()
                    run.assert_not_called()
                    self.assertFalse(output.exists())

    def test_selected_kit_is_used_and_missing_liberty_cannot_use_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            kit = root/'installations'/'renamed-kit'
            liberty = self.liberty(kit)
            os.environ.update(PDK_ROOT=str(kit.parent), PDK=kit.name)
            output = root/'results'

            with (patch.object(simulate, 'ROOT', root),
                  patch.object(simulate, 'convert', return_value=({'code': 5, 'done_edge': 6}, 'waveform')) as run,
                  redirect_stdout(StringIO()) as stdout):
                self.assertEqual(simulate.main(['--out', str(output)]), 0)
                self.assertFalse((root/'build/pdk').exists())
                self.assertEqual(run.call_args.args[2:], (kit, liberty))
                self.assertIn('Code: 5\n', stdout.getvalue())

            self.liberty(root/'build/pdk')
            liberty.unlink()
            output = root/'unused'
            with (patch.object(simulate, 'ROOT', root), patch.object(simulate, 'convert') as run,
                  redirect_stderr(StringIO()) as stderr, redirect_stdout(StringIO()) as stdout):
                self.assertEqual(simulate.main(['--out', str(output)]), 1)
                self.assertIn(str(kit), stderr.getvalue())
                self.assertIn('missing library file', stderr.getvalue())
                self.assertEqual(stdout.getvalue(), '')
                run.assert_not_called()
                self.assertFalse(output.exists())
