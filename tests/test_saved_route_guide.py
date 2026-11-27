# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the guide's saved-route command with recording stand-ins."""
from contextlib import chdir, redirect_stderr
from io import StringIO
from pathlib import Path
import shlex
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.digital.paths import compare, hold
from checks.guide.pages import SHELL


GUIDE = Path(__file__).resolve().parents[1] / 'checks/digital/paths/README.md'
FLOW_ROOT = Path('build/path-comparison/flow')
HOLD_OUT = Path('build/counter-hold-reuse')
SENTINEL = b'saved counter route\n'


class SavedRouteGuideTests(unittest.TestCase):
    def setUp(self):
        guide = GUIDE.read_text(encoding='utf-8')
        _, heading, following = guide.partition('\n## Hold measurements\n')
        self.assertTrue(heading, 'Missing Hold measurements section')
        self.section = following.split('\n## ', 1)[0]
        recipes = [block for block in SHELL.findall(self.section) if str(HOLD_OUT) in block]
        self.assertEqual(len(recipes), 1, 'Expected one saved counter hold command')
        command = shlex.split(recipes[0].replace('\\\n', ''))
        self.assertEqual(command[:2], ['sh', 'checks/digital/paths/compare.sh'])
        self.argv = command[2:]

        self.scratch = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.database = self.scratch / FLOW_ROOT / 'counter4/routed.odb'
        self.database.parent.mkdir(parents=True)
        self.database.write_bytes(SENTINEL)
        self.routes = []
        self.measurements = []

    def record_native(self, command, cwd, log, *, timeout):
        if Path(command[0]).name == 'ngspice' and command[1:] == ['--version']:
            log.write_text('ngspice-44.2\n', encoding='utf-8')
        elif self.scratch / 'tools/zpdk45_flow.py' in command:
            self.routes.append(Path(command[command.index('--out') + 1]))
        else:
            self.fail(f'Unexpected native command: {command}')

    def record_hold(self, top, flow, out, pdk, native, corner, *, jobs):
        database = flow / 'routed.odb'
        self.measurements.append((top, corner, database, out, pdk))
        self.assertEqual(database.read_bytes(), SENTINEL)
        return True

    def replay(self, argv):
        stderr = StringIO()
        with (
            chdir(self.scratch),
            patch.object(compare, 'ROOT', self.scratch),
            patch.object(compare, 'NativeCommands', return_value=self.record_native),
            patch.object(hold, 'compare_hold', self.record_hold),
            redirect_stderr(stderr),
        ):
            status = compare.main(argv)
        return status, stderr.getvalue()

    def test_guide_reuses_counter_route_at_both_corners(self):
        status, stderr = self.replay(self.argv)
        self.assertEqual(self.routes, [], 'The saved-route recipe requested routing')
        self.assertEqual(status, 0, stderr)
        expected = []
        for corner in ('tt', 'ff'):
            report = Path('counter4') / corner / 'hold.md'
            self.assertIn(f'`{report.as_posix()}`', self.section)
            expected.append(('counter4', corner, self.database,
                             self.scratch / HOLD_OUT / report.parent,
                             self.scratch / 'build/pdk'))
        self.assertEqual(self.measurements, expected)

    def test_omitting_flow_root_requests_new_route(self):
        argv = self.argv.copy()
        root_option = argv.index('--flow-root')
        del argv[root_option:root_option + 2]

        status, stderr = self.replay(argv)
        fresh_flow = self.scratch / HOLD_OUT / 'flow/counter4'
        self.assertEqual(self.routes, [fresh_flow])
        self.assertEqual(status, 2)
        self.assertIn(str(fresh_flow / 'routed.odb'), stderr)

    def test_using_design_directory_doubles_design_path(self):
        argv = self.argv.copy()
        argv[argv.index('--flow-root') + 1] = str(FLOW_ROOT / 'counter4')

        status, stderr = self.replay(argv)
        self.assertEqual(self.routes, [])
        self.assertEqual(status, 2)
        self.assertIn(str(self.database.parent / 'counter4/routed.odb'), stderr)
