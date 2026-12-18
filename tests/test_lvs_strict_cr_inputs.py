# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify that LVS file readers preserve SPICE line endings before validation."""

from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout import lvs, pdk, routed_io
from tools import zpdk45_lvs as cli


LINE_ERROR = 'INVALID_NETLIST_LINE_SEPARATOR'
DECK = ('.subckt TOP OUT IN VDD\n'
        '* pull-up removed\n'
        'MP OUT IN VDD VDD pfet_core W=2u L=50n NF=1 M=1\n'
        '.ends TOP\n')
NETGEN_MATCH = (
    'Subcircuit summary:\nCircuit 1: TOP |Circuit 2: TOP\n'
    'Number of devices: 1 |Number of devices: 1\nNetlists match uniquely.\n'
    'Cell pin lists are equivalent.\nDevice classes TOP and TOP are equivalent.\n'
    'Final result: Circuits match uniquely.\n.\n'
)


def netlist_cases():
    for ending in ('\n', '\r\n'):
        yield repr(ending), DECK.replace('\n', ending).encode('utf-8'), None
    for ending in ('\r\r\n', '\n\r', *'\f\r\v\x1c\x1d\x1e\u0085\u2028\u2029'):
        text = DECK.replace('removed\n', 'removed' + ending)
        yield repr(ending), text.encode('utf-8'), LINE_ERROR
    hidden_hvt = DECK.replace('removed\n', 'removed\r').replace('pfet_core', 'pfet_hvt')
    yield 'lone CR before HVT card', hidden_hvt.encode('utf-8'), LINE_ERROR
    yield 'invalid UTF-8', b'\xff\xfe', cli.INVALID_LVS_SOURCE


class StrictLVSInputs(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('PDK_ROOT', None)
        os.environ.pop('PDK', None)
        build = cli.ROOT / 'build'
        build.mkdir(exist_ok=True)
        directory = TemporaryDirectory(dir=build)
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.source = self.work / 'reference.cdl'
        self.layout = self.work / 'layout.gds'
        self.layout.touch()
        self.report = self.work / 'report'

    def args(self, mode):
        return ['--layout', str(self.layout), '--cell', 'TOP', '--report',
                str(self.report), mode, str(self.source)]

    def test_parse_netlist(self):
        self.source.write_bytes(DECK.encode('utf-8'))
        expected = cli.parse_netlist(self.source, 'TOP', None)
        for label, raw, error in netlist_cases():
            with self.subTest(input=label):
                self.source.write_bytes(raw)
                if error is None:
                    self.assertEqual(cli.parse_netlist(self.source, 'TOP', None), expected)
                else:
                    with self.assertRaisesRegex(cli.CLIError, f'^{error}$'):
                        cli.parse_netlist(self.source, 'TOP', None)

    def fake_netgen(self, command, **options):
        if command[1:] == ['-batch']:
            version = cli.validate_manifest()['tools']['netgen']['version']
            return subprocess.CompletedProcess(command, 0, f'Netgen {version} compiled fixture\n', '')
        (options['cwd'] / command[-1]).write_text(NETGEN_MATCH, encoding='utf-8')
        return subprocess.CompletedProcess(command, 0, '', '')

    def test_mixed_and_routed_cli(self):
        setup = self.work / 'setup.tcl'
        setup.write_text(pdk.netgen_setup(lvs.load_tech()), encoding='utf-8')
        for mode, extra, kit in (
            ('--mixed-netlist', [], None),
            ('--routed-netlist', ['--netgen-setup', str(setup)], None),
            ('--routed-netlist', ['--routed-io-prototype'], cli.ROOT),
        ):
            for label, raw, error in netlist_cases():
                with (self.subTest(mode=mode, extra=extra, input=label),
                      patch.object(cli, 'selected_kit', return_value=kit),
                      patch.object(cli, 'lvs_invoke') as normalize,
                      patch.object(cli, 'run', return_value=0) as compare,
                      patch.object(cli, 'run_tool', side_effect=self.fake_netgen) as netgen,
                      patch.object(cli, 'extracted_spice', return_value=DECK),
                      patch.object(cli, 'warn_polyres_schematic', wraps=cli.warn_polyres_schematic) as warning,
                      redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as stderr):
                    self.source.write_bytes(raw)
                    normalize.return_value.stdout = 'ZPDK45_ROUTED_IO_MARKED\n'
                    result = cli.main([*self.args(mode), *extra])
                    self.assertEqual(result, 0 if error is None else 2, stderr.getvalue())
                    self.assertEqual(stderr.getvalue(), '' if error is None else f'Error: {error}\n')
                    if '--routed-io-prototype' in extra and error != cli.INVALID_LVS_SOURCE:
                        warning.assert_called_once_with(raw.decode('utf-8'))
                    if error is None:
                        normalize.assert_called_once()
                        compare.assert_called_once()
                    else:
                        normalize.assert_not_called()
                        compare.assert_not_called()
                        netgen.assert_not_called()

    def test_routed_io_compare(self):
        for label, raw, error in netlist_cases():
            with (self.subTest(input=label), patch.object(cli, 'lvs_invoke') as normalize,
                  patch.object(cli, 'run', return_value=0) as compare):
                self.source.write_bytes(raw)
                normalize.return_value.stdout = 'ZPDK45_ROUTED_IO_MARKED\n'
                args = (self.layout, self.source, self.report, None, 'TOP')
                if error is None:
                    self.assertEqual(routed_io.compare(*args, kit=cli.ROOT), 0)
                    compare.assert_called_once()
                else:
                    if error == cli.INVALID_LVS_SOURCE:
                        error = 'Invalid routed IO reference'
                    with self.assertRaisesRegex(cli.CLIError, f'^{error}$'):
                        routed_io.compare(*args, kit=cli.ROOT)
                    normalize.assert_not_called()
                    compare.assert_not_called()

    def test_routed_cli_rejects_lone_cr_in_verilog(self):
        setup = self.work / 'setup.tcl'
        setup.touch()
        self.source = self.work / 'reference.v'
        self.source.write_bytes(b'module TOP (a, y);\n// comment\rassign y = a;\nendmodule\n')
        with patch.object(cli, 'run_tool') as netgen, redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(cli.main([*self.args('--routed-netlist'), '--netgen-setup', str(setup)]), 2)
            self.assertEqual(stderr.getvalue(), f'Error: {LINE_ERROR}\n')
            netgen.assert_not_called()

    def test_netlist_cli_subprocess(self):
        application = self.work / 'klayout'
        version = cli.validate_manifest()['tools']['klayout']['application']['version']
        application.write_text(
            f'#!{sys.executable}\n'
            'from pathlib import Path\n'
            'import sys\n'
            'if "-v" in sys.argv:\n'
            f'    print("KLayout {version}")\n'
            'else:\n'
            '    report, = (arg[7:] for arg in sys.argv if arg.startswith("report="))\n'
            '    Path(report).write_text("native report")\n'
            '    print("ZPDK45_LVS_COMPARE MATCH\\nZPDK45_LVS_PORTS COMPLETE\\nZPDK45_LVS_MATCH")\n',
            encoding='utf-8',
        )
        application.chmod(0o755)
        command = [sys.executable, '-B', str(cli.ROOT / 'tools/zpdk45_lvs.py'),
                   *self.args('--netlist'), '--klayout', str(application)]
        for label, raw, error in netlist_cases():
            with self.subTest(input=label):
                self.source.write_bytes(raw)
                self.report.unlink(missing_ok=True)
                result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
                if error is None:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('LVS: match', result.stdout)
                    self.assertTrue(self.report.is_file())
                else:
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stderr, f'Error: {error}\n')
                    self.assertFalse(self.report.exists())
