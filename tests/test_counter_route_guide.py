# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the counter routing recipe with recording command stand-ins."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from checks.guide.pages import BLOCK


GUIDE = Path(__file__).resolve().parents[1]/'examples/digital/counter4/README.md'
FLOW = 'tools/zpdk45_flow.py'
DRC = 'tools/zpdk45_drc.py'
LVS = 'tools/zpdk45_lvs.py'


class CounterRouteGuideTests(unittest.TestCase):
    def setUp(self):
        blocks = BLOCK.findall(GUIDE.read_text(encoding='utf-8'))
        routes = [script for label, script in blocks if label == 'counter-route']
        self.assertEqual(len(routes), 1, 'Expected one counter-route block')
        self.script, = routes
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        python = self.work/'python'
        python.write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$1"\n'
            'case "$1" in\n'
            f'  {FLOW}) exit "$FLOW_STATUS" ;;\n'
            f'  {DRC}) exit "$DRC_STATUS" ;;\n'
            f'  {LVS}) exit "$LVS_STATUS" ;;\n'
            '  *) exit 127 ;;\n'
            'esac\n',
            encoding='utf-8',
        )
        python.chmod(0o755)

    def replay(self, script, *, flow=0, drc=0, lvs=0):
        return subprocess.run(
            ['/bin/sh', '+e', '-c', script], cwd=self.work,
            env={'PATH': str(self.work), 'PDK_ROOT': str(self.work/'installed kits'),
                 'PDK': 'selected-kit', 'FLOW_STATUS': str(flow),
                 'DRC_STATUS': str(drc), 'LVS_STATUS': str(lvs)},
            capture_output=True, text=True, timeout=10,
        )

    def assert_replay(self, result, calls, status):
        self.assertEqual(result.stdout.splitlines(), calls, 'Unexpected command calls')
        self.assertEqual(result.returncode, status, result.stderr)

    def test_success_runs_all_commands_in_order(self):
        self.assert_replay(self.replay(self.script), [FLOW, DRC, LVS], 0)

    def test_routing_failure_stops_before_drc(self):
        self.assert_replay(self.replay(self.script, flow=2), [FLOW], 2)

    def test_drc_failure_stops_before_lvs(self):
        self.assert_replay(self.replay(self.script, drc=1), [FLOW, DRC], 1)

    def test_lvs_failure_is_returned(self):
        self.assert_replay(self.replay(self.script, lvs=2), [FLOW, DRC, LVS], 2)

    def test_failed_routing_replay_detects_an_unguarded_drc(self):
        condition = f' &&\npython {DRC}'
        self.assertEqual(self.script.count(condition), 1)
        broken = self.script.replace(condition, f'\npython {DRC}', 1)
        result = self.replay(broken, flow=2)
        self.assert_replay(result, [FLOW, DRC, LVS], 0)
        with self.assertRaisesRegex(AssertionError, 'Unexpected command calls'):
            self.assert_replay(result, [FLOW], 2)
