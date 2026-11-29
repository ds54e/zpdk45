# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check stage logs and receipts with real subprocess output."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

from generators.digital.flow.run import Runner, StageFailure


STDOUT = 'café\r\n'.encode('utf-8')
STDERR = 'tool detail — end\r'.encode('utf-8')
OUTPUT = b'probe output\n'


def probe_command(extra=b'', status=0):
    return [sys.executable, '-c',
            'import os\n'
            'from pathlib import Path\n'
            f'Path("probe.out").write_bytes({OUTPUT!r})\n'
            f'os.write(1, {STDOUT!r})\n'
            f'os.write(2, {STDERR + extra!r})\n'
            f'raise SystemExit({status})\n']


class StageLogDecodingTests(unittest.TestCase):
    def test_valid_utf8_is_returned_with_normalized_newlines(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            log = Runner(out, [], 1).stage('probe', probe_command(), outputs=['probe.out'])
            self.assertEqual(log, 'café\ntool detail — end\n')
            self.assertEqual((out/'probe.log').read_bytes(), log.encode('utf-8'))
            row, = json.loads((out/'flow.json').read_text())['stages']
            self.assertEqual(row['exit_status'], 0)
            self.assertNotIn('error', row)

    def test_invalid_utf8_fails_with_raw_log_and_finalized_receipt(self):
        invalid = b'\xff'
        for status in (0, 7):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                out = Path(directory)
                with self.assertRaisesRegex(StageFailure, 'Unreadable stage log.*UTF-8'):
                    Runner(out, [], 1).stage('probe', probe_command(invalid, status),
                                             outputs=['probe.out'])
                self.assertEqual((out/'probe.log').read_bytes(), STDOUT + STDERR + invalid)
                row, = json.loads((out/'flow.json').read_text())['stages']
                self.assertEqual(row['exit_status'], status)
                self.assertRegex(row['error'], 'Unreadable stage log.*UTF-8')
                self.assertGreaterEqual(row['wall_seconds'], 0)
                self.assertEqual(row['outputs'], {'probe.out': hashlib.sha256(OUTPUT).hexdigest()})
