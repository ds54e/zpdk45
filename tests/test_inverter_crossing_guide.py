# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the printed inverter sweeps against controlled batch logs."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from checks.guide.pages import INVERTER_VARIATION, blocks


GUIDE = Path(__file__).resolve().parents[1] / 'docs/guide' / INVERTER_VARIATION
OUT = Path('build/inverter-variation')
TRIP = '3.528284e-01'
CORNERS_HEADER = 'corner\ttemperature_c\ttrip_v'
NGSPICE_STUB = r'''#!/bin/bash
set -eu
if [[ "${3##*/}" == "$BAD_RUN-driver.cir" ]]; then
  printf '%s' "$BAD_LOG"
else
  printf '%s\n' 'Note: starting DC sweep' "  trip_v      =     $GOOD_TRIP   " \
    'ngspice done'
fi
'''


class InverterCrossingGuideTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stub = self.root / 'ngspice'
        stub.write_text(NGSPICE_STUB, encoding='utf-8')
        stub.chmod(0o755)
        self.env = dict(
            PATH=os.pathsep.join((str(self.root), str(Path(sys.executable).parent), os.defpath)),
            PDK_ROOT=str(self.root / 'installed'), PDK='zpdk45', GOOD_TRIP=TRIP,
        )
        guide = dict(blocks(GUIDE.read_text(encoding='utf-8'), GUIDE.name))
        self.corners = guide['inverter-corners']
        self.mismatch = guide['inverter-mismatch']

    def run_shell(self, root, script, *, bad_run='', bad_log=''):
        return subprocess.run(
            ['bash', '--noprofile', '--norc', '-c', script],
            cwd=root, env=dict(self.env, BAD_RUN=bad_run, BAD_LOG=bad_log),
            capture_output=True, text=True, timeout=10,
        )

    def assert_rejected(self, result, root, run, bad_log):
        self.assertEqual(result.returncode, 1, result.stderr)
        log = OUT / f'{run}.log'
        self.assertIn(f'for {run} (see {log})', result.stderr)
        self.assertEqual((root / log).read_text(encoding='utf-8'), bad_log)

    def test_corner_sweep_preserves_scientific_notation(self):
        result = self.run_shell(self.root, self.corners)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [CORNERS_HEADER] + [
            f'{corner}\t{temperature}\t{TRIP}'
            for corner in ('tt', 'ss', 'ff', 'fs', 'sf')
            for temperature in (-40, 27, 125)
        ])

    def test_corner_sweep_stops_at_bad_crossing(self):
        bad_logs = {
            'missing': 'Note: no data saved\n',
            'empty': 'trip_v = \n',
            'text': 'trip_v = failed\n',
            'nan': 'trip_v = NaN\n',
            'infinity': 'trip_v = inf\n',
            'overflow': 'trip_v = 1e999\n',
            'zero': 'trip_v = 0\n',
            'one': 'trip_v = 1.000000e+00\n',
            'below-sweep': 'trip_v = -0.1\n',
            'above-sweep': 'trip_v = 1.001\n',
            'extra-token': 'trip_v = 0.35 V\n',
            'numeric-prefix': 'trip_v = 0.35oops\n',
            'duplicate': 'trip_v = 0.35\ntrip_v = 0.36\n',
            'malformed-duplicate': 'trip_v = 0.35\ntrip_v = failed\n',
        }
        for case, bad_log in bad_logs.items():
            with self.subTest(case=case):
                root = self.root / case
                root.mkdir()
                run = 'tt-27'
                result = self.run_shell(root, self.corners, bad_run=run, bad_log=bad_log)
                self.assert_rejected(result, root, run, bad_log)
                self.assertEqual(result.stdout.splitlines(),
                                 [CORNERS_HEADER, f'tt\t-40\t{TRIP}'])
                self.assertFalse((root / OUT / 'tt-125.log').exists())

                helper = f'bash {OUT}/measure.sh zpdk45_mc.lib tt 27 {run} 1'
                result = self.run_shell(root, helper, bad_run=run, bad_log=bad_log)
                self.assert_rejected(result, root, run, bad_log)
                self.assertEqual(result.stdout, '')

    def test_mismatch_sweep_stops_before_printing_statistics(self):
        result = self.run_shell(self.root, self.corners)
        self.assertEqual(result.returncode, 0, result.stderr)
        bad_log = 'trip_v = failed\n'
        result = self.run_shell(self.root, self.mismatch, bad_run='mc-3', bad_log=bad_log)
        self.assert_rejected(result, self.root, 'mc-3', bad_log)
        self.assertEqual(result.stdout, '')
        out = self.root / OUT
        self.assertEqual((out / 'mismatch.tsv').read_text(encoding='utf-8').splitlines(),
                         ['seed\ttrip_v', f'1\t{TRIP}', f'2\t{TRIP}'])
        self.assertFalse((out / 'mc-4.log').exists())
