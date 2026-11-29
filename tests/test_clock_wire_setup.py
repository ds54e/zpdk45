# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that setup slack comes from its own OpenROAD report."""

import unittest

from checks.digital.paths.clock_wires import synchronous_setup


START = 'SYNCHRONOUS_SETUP\n'
END = 'END_SYNCHRONOUS_SETUP\n'
SETUP = '  0.031 slack (MET)\n'
PROBE = 'WIRE_PATH overall\n'
HOLD = '  -0.010 slack (VIOLATED)\n'
LOG = START + SETUP + END + PROBE + HOLD


class ClockWireSetupTests(unittest.TestCase):
    def test_reads_setup_slack_before_hold_probe(self):
        self.assertEqual(synchronous_setup(LOG), 31)

    def test_reads_negative_setup_slack(self):
        log = LOG.replace(SETUP, '  -0.031 slack (VIOLATED)\n')
        self.assertEqual(synchronous_setup(log), -31)

    def test_rejects_broken_framing(self):
        cases = {
            'missing opening marker': LOG.replace(START, '', 1),
            'missing closing marker': LOG.replace(END, '', 1),
            'repeated opening marker': START + LOG,
            'repeated closing marker': LOG + END,
            'reversed markers': END + SETUP + START + PROBE + HOLD,
            'closing marker inside hold probe': LOG.replace(END + PROBE, PROBE + END),
            'opening marker inside a line': 'puts ' + LOG,
            'closing marker inside a line': LOG.replace(END, 'puts ' + END),
        }
        for case, log in cases.items():
            with self.subTest(case=case):
                with self.assertRaisesRegex(ValueError, '^Invalid synchronous setup report framing$'):
                    synchronous_setup(log)

    def test_requires_one_finite_setup_slack(self):
        rows = {'missing': '', 'duplicate': SETUP + SETUP, 'nonfinite': '  1e999 slack (MET)\n'}
        for case, setup_rows in rows.items():
            with self.subTest(case=case):
                with self.assertRaisesRegex(ValueError, '^Expected one finite synchronous setup slack$'):
                    synchronous_setup(LOG.replace(SETUP, setup_rows))
