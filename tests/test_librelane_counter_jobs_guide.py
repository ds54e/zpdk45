# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the LibreLane counter recipe with recording Python stand-ins."""
from pathlib import Path
import tempfile
import unittest

from checks.guide.pages import SHELL
from tests.hvt_fit_fixture import guarded_run


GUIDE = Path(__file__).resolve().parents[1]/'generators/digital/librelane/README.md'
FLOW_PYTHON = 'build/librelane-venv/bin/python'
COUNTER_ARGS = ['-m', 'generators.digital.librelane.flow', 'examples/digital/counter4/librelane.yaml']


# Loaded counter recipes and job-setting cases took up to 0.545 s. Use the 2 s floor.
REPLAY_SECONDS = 2

class LibreLaneCounterJobsGuideTests(unittest.TestCase):
    def setUp(self):
        blocks = SHELL.findall(GUIDE.read_text(encoding='utf-8'))
        self.assertTrue(blocks, 'Missing the opening shell block')
        self.script = blocks[0]
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.prefix = self.work/'tool prefix'
        for python in (self.prefix/'bin/python', self.work/FLOW_PYTHON):
            python.parent.mkdir(parents=True)
            python.write_text(
                '#!/bin/sh\n'
                'printf "%s\\0" "$0" "${ZPDK45_JOBS+x}" "${ZPDK45_JOBS-}" "$@"\n'
                'printf "\\n"\n',
                encoding='utf-8',
            )
            python.chmod(0o755)

    def assert_counter_budget(self, script, caller_jobs, expected):
        env = {'PATH': str(self.prefix/'bin'), 'TOOLS_PREFIX': str(self.prefix)}
        if caller_jobs is not None:
            env['ZPDK45_JOBS'] = caller_jobs
        result = guarded_run(['/bin/sh', '-c', script], cwd=self.work, env=env,
                                capture_output=True, text=True, timeout=REPLAY_SECONDS, operation='LibreLane counter recipe')
        self.assertEqual(result.returncode, 0, result.stderr)

        calls = [line.split('\0') for line in result.stdout.splitlines()]
        counter_calls = [call for call in calls if call[3:6] == COUNTER_ARGS]
        self.assertEqual(len(counter_calls), 1, f'Expected one LibreLane counter call, got {calls!r}')
        executable, is_set, value, *_ = counter_calls[0]
        self.assertEqual(executable, FLOW_PYTHON)
        observed = value if is_set else None
        self.assertEqual(observed, expected, f'ZPDK45_JOBS expected {expected!r}, observed {observed!r}')

    def test_counter_receives_the_callers_budget_or_the_default(self):
        for caller_jobs, expected in ((None, '4'), ('1', '1'), ('2', '2'), ('', '')):
            with self.subTest(caller_jobs=caller_jobs):
                self.assert_counter_budget(self.script, caller_jobs, expected)

    def test_fixed_assignment_is_detected_with_a_caller_budget(self):
        assignment = 'ZPDK45_JOBS="${ZPDK45_JOBS-4}"'
        self.assertEqual(self.script.count(assignment), 1)
        fixed = self.script.replace(assignment, 'ZPDK45_JOBS=4', 1)
        self.assert_counter_budget(fixed, None, '4')
        with self.assertRaisesRegex(AssertionError, "ZPDK45_JOBS expected '2', observed '4'$"):
            self.assert_counter_budget(fixed, '2', '2')
