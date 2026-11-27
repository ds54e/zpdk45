# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the published shift-register refusal block with controlled flow outcomes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from checks.guide import pages


ROOT = Path(__file__).resolve().parents[1]
DIAGNOSTIC = (
    r"ERROR: Module `\missing_register' referenced in module `\shift_register' "
    r"in cell `\u_register' is not part of the design."
)


class ShiftRegisterRefusalTests(unittest.TestCase):
    def setUp(self):
        page = (ROOT/'docs/guide'/pages.OWN_DESIGN).read_text(encoding='utf-8')
        self.block = dict(pages.blocks(page, pages.OWN_DESIGN))['shift-register-refusal']
        self.checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.example = self.checkout/'build/shift-register'
        self.example.mkdir(parents=True)
        (self.example/'shift_register.sdc').touch()
        self.out = self.example/'refused'
        self.log = self.out/'synthesis.log'
        self.call = self.checkout/'flow-call.json'
        self.flow = self.checkout/'tools/zpdk45_flow.py'
        self.flow.parent.mkdir()
        self.bin = self.checkout/'bin'
        self.bin.mkdir()
        (self.bin/'python').symlink_to(sys.executable)

    def run_block(self, *, status=2, log=DIAGNOSTIC):
        self.flow.write_text(
            "import json\n"
            "from pathlib import Path\n"
            "import sys\n"
            "args = sys.argv[1:]\n"
            "Path('flow-call.json').write_text(json.dumps(args))\n"
            "out = Path(args[args.index('--out') + 1])\n"
            "out.mkdir(parents=True, exist_ok=True)\n"
            f"log = {log!r}\n"
            "if log is not None:\n"
            "    (out / 'synthesis.log').write_text('Running Yosys\\n' + log + '\\n')\n"
            f"sys.exit({status})\n",
            encoding='utf-8',
        )
        env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                   PDK_ROOT='installed kits', PDK='selected')
        return subprocess.run(['sh', '+e', '-c', self.block], cwd=self.checkout, env=env,
                              capture_output=True, text=True, timeout=10)

    def assert_fresh_refusal_passes(self):
        result = self.run_block()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.call.read_text()), [
            '--pdk', 'installed kits/selected', '--top', 'shift_register',
            '--verilog', 'build/shift-register/missing_cell.v',
            '--sdc', 'build/shift-register/shift_register.sdc',
            '--out', 'build/shift-register/refused',
        ])
        self.assertIn('missing_register u_register', (self.example/'missing_cell.v').read_text())

    def test_fresh_refusal_passes_when_output_directory_is_absent(self):
        self.assert_fresh_refusal_passes()

    def test_fresh_refusal_passes_when_output_directory_is_empty(self):
        self.out.mkdir()
        self.assert_fresh_refusal_passes()

    def test_occupied_directory_preserves_old_log_and_prevents_flow_launch(self):
        self.out.mkdir()
        old_log = f'Previous run\n{DIAGNOSTIC}\n'.encode()
        self.log.write_bytes(old_log)
        result = self.run_block(log=None)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.log.read_bytes(), old_log)
        self.assertFalse(self.call.exists())

    def test_rtl_write_failure_prevents_flow_launch(self):
        (self.example/'missing_cell.v').mkdir()
        result = self.run_block()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.call.exists())

    def test_exit_two_without_log_fails(self):
        result = self.run_block(log=None)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.call.is_file())

    def test_exit_two_with_different_error_fails(self):
        result = self.run_block(log=DIAGNOSTIC.replace('u_register', 'u_other'))
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.call.is_file())

    def test_exit_zero_with_matching_log_fails(self):
        result = self.run_block(status=0)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.call.is_file())

    def test_exit_one_with_matching_log_fails(self):
        result = self.run_block(status=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.call.is_file())
