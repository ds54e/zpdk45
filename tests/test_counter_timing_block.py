# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the counter timing recipe with recording tool stand-ins."""
from pathlib import Path
import shutil
import tempfile
import unittest

from checks.guide.pages import BLOCK
from tests.hvt_fit_fixture import guarded_run


GUIDE = Path(__file__).resolve().parents[1] / 'examples/digital/counter4/README.md'
TCL = 'build/counter4/read-liberty.tcl'
STA = f'sta -exit {TCL}'
OPENROAD = f'openroad -threads 1 -exit {TCL}'


# Loaded timing recipes and failure stubs took up to 0.566 s. Use the 2 s floor.
REPLAY_SECONDS = 2

class CounterTimingBlockTests(unittest.TestCase):
    def setUp(self):
        blocks = BLOCK.findall(GUIDE.read_text(encoding='utf-8'))
        timing = [script for label, script in blocks if label == 'counter-timing-libraries']
        self.assertEqual(len(timing), 1, 'Expected one counter-timing-libraries block')
        self.script, = timing
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tcl = self.work / TCL
        self.tcl.parent.mkdir(parents=True)
        self.bin = self.work / 'bin'
        self.bin.mkdir()
        (self.bin / 'cat').symlink_to(shutil.which('cat'))
        for tool in ('sta', 'openroad'):
            stub = self.bin / tool
            stub.write_text(
                '#!/bin/bash\n'
                f'printf "%s" "{tool}"\n'
                'printf " %q" "$@"\n'
                'printf "\\n"\n'
                f'exit "${tool}_status"\n',
                encoding='utf-8',
            )
            stub.chmod(0o755)

    def replay(self, script, *, sta_status=0, openroad_status=0):
        return guarded_run(
            ['/bin/bash', '--noprofile', '--norc', '+e', '-c', script], cwd=self.work,
            env={'PATH': str(self.bin), 'sta_status': str(sta_status),
                 'openroad_status': str(openroad_status)},
            capture_output=True, text=True, timeout=REPLAY_SECONDS, operation='counter timing recipe',
        )

    def assert_replay(self, result, calls, status):
        self.assertEqual(result.stdout.splitlines(), calls, 'Unexpected tool calls')
        self.assertEqual(result.returncode, status, result.stderr)

    def test_success_writes_tcl_and_runs_both_tools_in_order(self):
        self.assert_replay(self.replay(self.script), [STA, OPENROAD], 0)
        self.assertTrue(self.tcl.read_bytes(), 'Expected a nonempty Tcl file')

    def test_write_failure_stops_before_either_tool(self):
        self.tcl.parent.rmdir()
        result = self.replay(self.script)
        self.assertEqual(result.stdout, '', 'Unexpected tool calls')
        self.assertNotEqual(result.returncode, 0, result.stderr)

    def test_opensta_failure_stops_before_openroad(self):
        self.assert_replay(self.replay(self.script, sta_status=17), [STA], 17)

    def test_openroad_failure_is_returned(self):
        self.assert_replay(self.replay(self.script, openroad_status=23), [STA, OPENROAD], 23)

    def test_opensta_failure_check_detects_unguarded_openroad(self):
        condition = f'{STA} &&\n'
        self.assertEqual(self.script.count(condition), 1)
        broken = self.script.replace(condition, f'{STA}\n', 1)
        result = self.replay(broken, sta_status=17)
        self.assert_replay(result, [STA, OPENROAD], 0)
        with self.assertRaisesRegex(AssertionError, 'Unexpected tool calls'):
            self.assert_replay(result, [STA], 17)
