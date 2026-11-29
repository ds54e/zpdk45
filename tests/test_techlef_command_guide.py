# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the standalone technology LEF command printed in the README."""
from pathlib import Path
import re
import sys
import tempfile
import unittest

from checks.guide.pages import SHELL
from generators.digital.techlef.generate import generate
from tests.hvt_fit_fixture import guarded_run


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / 'generators/digital/techlef/README.md'
HEADING = '## Write a standalone technology LEF'
OUTPUT = Path('build/views/routing.lef')
# Under load, the published command and redirected-output control took up to 0.577 s.
# Use the 2 s floor.
REPLAY_SECONDS = 2


class TechLEFCommandGuideTests(unittest.TestCase):
    def setUp(self):
        page = GUIDE.read_text(encoding='utf-8')
        heading = re.search(rf'^{re.escape(HEADING)}$', page, flags=re.M)
        self.assertIsNotNone(heading, f'Missing heading {HEADING}')
        section = re.split(r'^#{1,6}[ \t]+', page[heading.end():], maxsplit=1, flags=re.M)[0]
        blocks = SHELL.findall(section)
        self.assertEqual(len(blocks), 1, f'Expected one shell block under {HEADING}')
        self.script, = blocks

        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bin_dir = scratch / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'python').symlink_to(sys.executable)
        self.work = scratch / 'work'
        self.work.mkdir()
        self.env = {'PATH': str(bin_dir), 'PYTHONPATH': str(ROOT), 'PYTHONDONTWRITEBYTECODE': '1'}

    def run_command(self, script):
        result = guarded_run(
            ['/bin/sh', '-e', '-c', script], cwd=self.work, env=self.env,
            capture_output=True, text=True, timeout=REPLAY_SECONDS, operation='technology LEF recipe',
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def assert_guide_output(self):
        self.assertEqual((self.work / OUTPUT).read_bytes(), generate().encode('utf-8'))

    def test_writes_documented_technology_lef(self):
        self.run_command(self.script)
        self.assert_guide_output()

    def test_redirected_output_is_rejected_as_missing(self):
        redirected = OUTPUT.with_name('other-routing.lef')
        argument = f'--output {OUTPUT}'
        self.assertEqual(self.script.count(argument), 1)
        script = self.script.replace(argument, f'--output {redirected}', 1)
        self.run_command(script)
        self.assertTrue((self.work / redirected).is_file())

        with self.assertRaises(FileNotFoundError) as missing:
            self.assert_guide_output()
        self.assertEqual(missing.exception.filename, str(self.work / OUTPUT))
