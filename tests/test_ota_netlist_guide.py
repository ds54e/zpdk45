# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the OTA guide's netlisting block without an EDA tool."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from checks.guide.pages import blocks


GUIDE = Path(__file__).resolve().parents[1] / 'docs/guide/analog-flow.md'
XSCHEM_STUB = '''#!/bin/bash
mkdir -p "$HOME/.xschem" || {
  printf 'Cannot create Xschem user directory %s\\n' "$HOME/.xschem" >&2
  exit 2
}
printf '%s\\n' "$HOME" "$@" > "$HOME/.xschem/recent_files"
'''


class OTANetlistGuideTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.caller_home = self.root / 'caller-home'
        self.caller_home.touch()  # A child cannot be created here, even by root.
        self.xschem_home = self.root / 'build/ota-flow/home'
        self.recent_files = self.xschem_home / '.xschem/recent_files'

        stub = self.root / 'xschem'
        stub.write_text(XSCHEM_STUB, encoding='utf-8')
        stub.chmod(0o755)
        self.env = dict(HOME=str(self.caller_home), PATH=f'{self.root}{os.pathsep}{os.defpath}',
                        PDK_ROOT=str(self.root / 'installed'), PDK='renamed-kit')
        self.block = dict(blocks(GUIDE.read_text(encoding='utf-8'), GUIDE.name))['netlist']

    def run_block(self, block):
        return subprocess.run(
            ['bash', '--noprofile', '--norc', '-e', '-c', block + 'printf "%s\\n" "$HOME"\n'],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=10,
        )

    def test_netlisting_block_gives_only_xschem_a_writable_home(self):
        result = self.run_block(self.block)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [str(self.caller_home)])
        schematic_dir = self.root / 'installed/renamed-kit/examples/analog/schematic'
        self.assertEqual(self.recent_files.read_text(encoding='utf-8').splitlines(), [
            str(self.xschem_home),
            '--rcfile', str(schematic_dir / 'xschemrc'),
            '--tcl', 'set XSCHEM_TMP_DIR [file normalize build/ota-flow]',
            '-r', '-n', '-s', '-q', '-x', '-o', 'build/ota-flow', str(schematic_dir / 'OTA5T.sch'),
        ])

    def test_control_fails_to_create_xschem_user_directory(self):
        control, count = re.subn(r'^HOME="[^"\n]*" (?=xschem )', '', self.block, flags=re.M)
        self.assertEqual(count, 1)
        result = self.run_block(control)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(f'Cannot create Xschem user directory {self.caller_home / ".xschem"}',
                      result.stderr.splitlines())
        self.assertFalse(self.recent_files.exists())
