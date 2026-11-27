# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the Liberty regeneration recipe with recording stand-ins."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from checks.guide.pages import SHELL


GUIDE = Path(__file__).resolve().parents[1]/'generators/digital/liberty/README.md'
# The publication target uses the characterization CLI's default --out.
PIECE_DIRECTORY = 'build/liberty-regeneration'
MEASUREMENT = ['measure', '-m', 'generators.digital.liberty.characterize',
               '--grid', 'final', '--out', PIECE_DIRECTORY, '--pieces-only']
PUBLICATION = ['make', 'liberty']


class LibertyRegenerationGuideTests(unittest.TestCase):
    def setUp(self):
        opening = GUIDE.read_text(encoding='utf-8').split('\n## ', 1)[0]
        blocks = SHELL.findall(opening)
        self.assertEqual(len(blocks), 1, 'Expected one regeneration block under the opening heading')
        self.script, = blocks
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        measurement = 'printf "%s\\n" measure "$@"\nexit "$MEASUREMENT_STATUS"\n'
        self.write_stub('build/tools/bin/python', measurement)
        self.write_stub('selected python', measurement)
        self.write_stub('make', 'printf "%s\\n" make "$@"\n')

    def write_stub(self, name, body):
        path = self.work/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\n' + body, encoding='utf-8')
        path.chmod(0o755)

    def replay(self, script, *, measurement_status=0, **environment):
        return subprocess.run(
            ['/bin/sh', '+e', '-c', script], cwd=self.work,
            env={'PATH': str(self.work), 'MEASUREMENT_STATUS': str(measurement_status), **environment},
            capture_output=True, text=True, timeout=10,
        )

    def assert_published(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), MEASUREMENT + PUBLICATION,
                         'Expected all final pieces in the make liberty piece directory, then one publication')

    def assert_measurement_failed(self, result):
        calls = result.stdout.splitlines()
        self.assertNotIn('make', calls, 'Publication ran after failed measurement')
        self.assertEqual(calls, MEASUREMENT)
        self.assertNotEqual(result.returncode, 0)

    def test_success_measures_all_final_pieces_before_publication(self):
        self.assert_published(self.replay(self.script))

    def test_success_uses_selected_python(self):
        self.assert_published(self.replay(self.script, PYTHON='./selected python',
                                          TOOLS_PREFIX='selected tools'))

    def test_failed_measurement_prevents_publication(self):
        self.assert_measurement_failed(self.replay(self.script, measurement_status=7))

    def test_output_directory_control(self):
        self.assertEqual(self.script.count(PIECE_DIRECTORY), 1)
        broken = self.script.replace(PIECE_DIRECTORY, 'build/other-pieces', 1)
        result = self.replay(broken)
        with self.assertRaisesRegex(AssertionError, 'make liberty piece directory'):
            self.assert_published(result)

    def test_success_condition_control(self):
        self.assertEqual(self.script.count(' &&\n'), 1)
        broken = self.script.replace(' &&\n', '\n', 1)
        result = self.replay(broken, measurement_status=7)
        with self.assertRaisesRegex(AssertionError, 'Publication ran after failed measurement'):
            self.assert_measurement_failed(result)
