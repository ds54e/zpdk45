# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the guide's divider layout and marker command without KLayout."""
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from tests.hvt_fit_fixture import guarded_run


GUIDE = Path(__file__).resolve().parents[1] / 'docs/guide/librelane.md'
RUN = Path('build/librelane-divider')
LAYOUT = RUN / 'final/gds/divider.gds'


# The marker command and its controls took up to 0.018 s. Allow a 2 s startup floor.
REPLAY_SECONDS = 2

class LibreLaneDRCViewGuideTests(unittest.TestCase):
    def setUp(self):
        guide = GUIDE.read_text(encoding='utf-8')
        _, heading, following = guide.partition('\n## Read the results\n')
        self.assertTrue(heading, 'Missing Read the results section')
        section = following.partition('\n## ')[0]
        commands = re.findall(r'(?m)^`(klayout [^`\r\n]+)`', section)
        self.assertEqual(len(commands), 1, 'Expected one inline KLayout command')
        self.command = commands[0]

    def make_fixture(self, step):
        work = Path(self.enterContext(TemporaryDirectory()))
        step_report = Path(f'{step}-zpdk45-drc/routed.lyrdb')
        report = RUN / step_report
        decoy = Path('build/other-divider-run') / step_report
        for path in (LAYOUT, report, decoy):
            (work / path).parent.mkdir(parents=True)
            (work / path).touch()

        viewer = work / 'bin/klayout'
        viewer.parent.mkdir()
        viewer.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding='utf-8')
        viewer.chmod(0o755)
        return work, report, decoy

    def record_args(self, command, work):
        result = guarded_run(
            ['/bin/sh', '-c', command], cwd=work, env={'PATH': str(work / 'bin')},
            capture_output=True, text=True, timeout=REPLAY_SECONDS, operation='LibreLane marker recipe',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def assert_viewer_args(self, args, report):
        self.assertEqual(args, [str(LAYOUT), '-m', str(report)],
                         'Expected the divider layout followed by its same-run DRC report')

    def test_opens_markers_from_the_same_run_at_either_step_number(self):
        for step in (7, 42):
            with self.subTest(step=step):
                work, report, _ = self.make_fixture(step)
                self.assert_viewer_args(self.record_args(self.command, work), report)

    def test_rejects_report_from_another_run(self):
        work, report, decoy = self.make_fixture(42)
        prefix, _ = self.command.rsplit(maxsplit=1)
        args = self.record_args(f'{prefix} {decoy}', work)
        self.assertEqual(args, [str(LAYOUT), '-m', str(decoy)])
        with self.assertRaisesRegex(AssertionError, 'same-run DRC report'):
            self.assert_viewer_args(args, report)
