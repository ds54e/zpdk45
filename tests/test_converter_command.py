# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the converter command line without running any tools."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks.mixed import converter
from examples.mixed.converter import simulate


class ConverterCommandTests(unittest.TestCase):
    def test_default_and_explicit_voltage(self):
        def convert(vin, work):
            return {'code': 5, 'done_edge': 6}, work/'spice/converter.dat'

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)/'results'
            with patch.object(simulate, 'DEFAULT_OUT', output), patch.object(
                    simulate, 'convert', side_effect=convert) as run:
                cases = [((), simulate.DEFAULT_VIN),
                         (('--vin', str(converter.LO)), converter.LO),
                         (('--vin', str(converter.HI)), converter.HI),
                         (('--vin', '7.75e-1'), 0.775)]
                self.assertTrue(converter.LO < simulate.DEFAULT_VIN < converter.HI)
                for options, expected in cases:
                    with self.subTest(options=options), redirect_stdout(StringIO()) as stdout:
                        args = [*options, '--out', str(output)] if options else []
                        self.assertEqual(simulate.main(args), 0)
                        vin, work = run.call_args.args
                        self.assertEqual(vin, expected)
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
