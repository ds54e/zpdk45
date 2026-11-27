# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the filled inverter checks with a recording Python stand-in."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from checks.guide.pages import OWN_LAYOUT, blocks


GUIDE = Path(__file__).resolve().parents[1] / 'docs/guide' / OWN_LAYOUT
DRC = 'tools/zpdk45_drc.py'
LVS = 'tools/zpdk45_lvs.py'
DRC_CALL = [DRC, '--layout', 'build/own-layout/inverter-filled.gds',
            '--report', 'build/own-layout/inverter-filled.lyrdb']
LVS_CALL = [LVS, '--layout', 'build/own-layout/inverter-filled.gds', '--cell', 'MY_INV',
            '--netlist', 'build/own-layout/inverter.spice',
            '--report', 'build/own-layout/inverter-filled.lvsdb']


class FilledLayoutChecksGuideTests(unittest.TestCase):
    def setUp(self):
        self.script = dict(blocks(GUIDE.read_text(encoding='utf-8'), OWN_LAYOUT))[
            'own-layout-check-fill']
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        python = self.work / 'python'
        python.write_text(
            '#!/bin/sh\n'
            '{ printf "%s\\0" "$@"; printf "\\n"; } >> "$CALL_LOG"\n'
            'case "$1" in\n'
            f'  {DRC}) exit "$DRC_STATUS" ;;\n'
            f'  {LVS}) exit "$LVS_STATUS" ;;\n'
            '  *) exit 127 ;;\n'
            'esac\n',
            encoding='utf-8',
        )
        python.chmod(0o755)

    def assert_replay(self, *, drc, lvs, calls, status):
        log = self.work / 'calls'
        log.write_bytes(b'')
        result = subprocess.run(
            ['/bin/bash', '--noprofile', '--norc', '+e', '-c', self.script],
            cwd=self.work, env={'PATH': str(self.work), 'CALL_LOG': str(log),
                                'DRC_STATUS': str(drc), 'LVS_STATUS': str(lvs)},
            capture_output=True, encoding='utf-8', timeout=10,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        recorded = [line.removesuffix('\0').split('\0')
                    for line in log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(recorded, calls)

    def test_drc_failure_stops_before_lvs_and_preserves_status(self):
        for drc in (1, 2):
            with self.subTest(drc=drc):
                self.assert_replay(drc=drc, lvs=0, calls=[DRC_CALL], status=drc)

    def test_drc_success_runs_lvs_and_preserves_its_status(self):
        for lvs in (0, 1, 2):
            with self.subTest(lvs=lvs):
                self.assert_replay(drc=0, lvs=lvs, calls=[DRC_CALL, LVS_CALL], status=lvs)
