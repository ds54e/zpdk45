# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the guide's divider recipe with recording installer and router stand-ins."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from checks.guide.pages import BLOCK


GUIDE = Path(__file__).resolve().parents[1]/'docs/guide/librelane.md'
INSTALL_CALL = ['install', '-m', 'generators.digital.librelane.install', 'build/librelane-venv']


class DividerGuideInstallTests(unittest.TestCase):
    def setUp(self):
        blocks = BLOCK.findall(GUIDE.read_text(encoding='utf-8'))
        self.assertEqual([label for label, _ in blocks], ['librelane-divider'])
        self.script = blocks[0][1]
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.prefix = self.work/'tool prefix'
        self.kit = self.work/'installed kits'/'renamed-kit'
        self.venv_python = self.work/'build/librelane-venv/bin/python'
        self.route_stub = self.work/'route-python'
        self.write_executable(self.prefix/'bin/python',
                              'printf "%s\\n" install "$@"\n'
                              '[ "$INSTALL_STATUS" -eq 0 ] || exit "$INSTALL_STATUS"\n'
                              'mkdir -p "$3/bin" && cp ./route-python "$3/bin/python"\n')
        self.write_executable(self.route_stub, 'printf "%s\\n" route "$ZPDK45_JOBS" "$@"\n')

    def write_executable(self, path, commands):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\n' + commands, encoding='utf-8')
        path.chmod(0o755)

    def run_block(self, script, *, install_status):
        if install_status:
            self.venv_python.parent.mkdir(parents=True)
            self.venv_python.symlink_to(self.route_stub)
        return subprocess.run(
            ['bash', '--noprofile', '--norc', '+e', '-c', script],
            cwd=self.work, capture_output=True, text=True, timeout=10,
            env={'PATH': os.defpath, 'TOOLS_PREFIX': str(self.prefix),
                 'PDK_ROOT': str(self.kit.parent), 'PDK': self.kit.name,
                 'ZPDK45_JOBS': '2', 'INSTALL_STATUS': str(install_status)},
        )

    def assert_install_refused(self, result):
        calls = result.stdout.splitlines()
        self.assertNotIn('route', calls, 'Routing ran after the installer failed')
        self.assertEqual(calls, INSTALL_CALL)
        self.assertNotEqual(result.returncode, 0)

    def test_routes_with_selected_kit_after_successful_install(self):
        result = self.run_block(self.script, install_status=0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), INSTALL_CALL + [
            'route', '2', '-m', 'generators.digital.librelane.flow',
            'examples/digital/divider/librelane.yaml', '--pdk', str(self.kit),
            '--out', 'build/librelane-divider',
        ])

    def test_failed_install_never_routes_with_existing_environment(self):
        self.assert_install_refused(self.run_block(self.script, install_status=7))

    def test_refusal_detects_routing_without_success_condition(self):
        self.assertEqual(self.script.count(' &&\n'), 1)
        unguarded = self.script.replace(' &&\n', '\n', 1)
        result = self.run_block(unguarded, install_status=7)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('route', result.stdout.splitlines())
        with self.assertRaisesRegex(AssertionError, 'Routing ran after the installer failed'):
            self.assert_install_refused(result)
