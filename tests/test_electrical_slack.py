# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check timing summaries and electrical limit rows in complete OpenROAD reports."""

import unittest

from generators.digital.flow.validate import timing, timing_met


SETUP_REPORT = ('SUMMARY max\nworst slack max 1.2\ntns max 0.0\n'
                'Path Group: clk\nPath Type: max\n\n'
                '    0.26   data arrival time\n\n')
HOLD_REPORT = ('SUMMARY min\nworst slack min 0.03\ntns min 0.0\n'
               'Path Group: clk\nPath Type: min\n\n'
               '    0.12   data arrival time\n\n')


def report(*, slew='', capacitance=''):
    return (SETUP_REPORT + HOLD_REPORT +
            f'LIMIT_SLEW_BEGIN\n{slew}LIMIT_SLEW_END\n'
            f'LIMIT_CAPACITANCE_BEGIN\n{capacitance}LIMIT_CAPACITANCE_END\n'
            'Clock clk\nTIMING_COMPLETE\nOpenROAD finished.\n')


class ElectricalSlackTests(unittest.TestCase):
    def test_refuses_partial_duplicate_summaries_beside_complete_blocks(self):
        for mode in ('max', 'min'):
            marker = f'SUMMARY {mode}\n'
            partial = f'{marker}worst slack {mode} -0.8\n'
            bad = report().replace(marker, partial + marker, 1)
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, rf'Duplicate.*SUMMARY {mode}'):
                timing(bad)

    def test_refuses_exchanged_setup_and_hold_blocks(self):
        bad = report().replace(SETUP_REPORT + HOLD_REPORT, HOLD_REPORT + SETUP_REPORT, 1)
        with self.assertRaisesRegex(ValueError, r'Out-of-order.*SUMMARY min.*SUMMARY max'):
            timing(bad)

    def test_refuses_hold_block_after_electrical_limits_begin(self):
        for marker in ('LIMIT_SLEW_BEGIN\n', 'TIMING_COMPLETE\n'):
            bad = report().replace(HOLD_REPORT, '', 1).replace(marker, marker + HOLD_REPORT, 1)
            with self.subTest(marker=marker), self.assertRaisesRegex(ValueError, r'Out-of-order.*SUMMARY min'):
                timing(bad)

    def test_requires_two_immediate_finite_readings_for_the_matching_mode(self):
        for reading in ('', '\ntns min 0.0\n', 'tns max 0.0\n', 'tns min 1e999\n'):
            bad = report().replace('tns min 0.0\n', reading, 1)
            with self.subTest(reading=reading), self.assertRaisesRegex(ValueError, r'^Missing finite timing summary$'):
                timing(bad)

    def test_complete_report_keeps_setup_and_hold_readings(self):
        result = timing(report())
        self.assertEqual((result['setup_slack_ns'], result['setup_tns_ns']), (1.2, 0.0))
        self.assertEqual((result['hold_slack_ns'], result['hold_tns_ns']), (0.03, 0.0))
        self.assertTrue(timing_met(result))

        negative_hold = report().replace('worst slack min 0.03\ntns min 0.0',
                                         'worst slack min -0.8\ntns min -1.2', 1)
        result = timing(negative_hold)
        self.assertEqual((result['hold_slack_ns'], result['hold_tns_ns']), (-0.8, -1.2))
        self.assertFalse(timing_met(result))

    def test_refuses_damaged_verdicts_with_a_valid_neighbor(self):
        passing = {'slew': 'q[0] 0.200 0.182 0.018 (MET)\n',
                   'capacitance': 'q[0] 0.020 0.015 0.005 (MET)\n'}
        violated = {'slew': 'x/Y 0.160 0.175 -0.015',
                    'capacitance': 'x/Y 0.014 0.016 -0.002'}
        for section, row in violated.items():
            for suffix in ('', ' (VIOLATE)', ' (VIOLATED) (MET)', ' (VIOLATED) trailing text'):
                with self.subTest(section=section, suffix=suffix):
                    sections = {**passing, section: passing[section] + row + suffix + '\n'}
                    with self.assertRaisesRegex(ValueError, rf'{section}.*x/Y'):
                        timing(report(**sections))

    def test_passing_rows_keep_peaks_and_ignore_table_text(self):
        result = timing(report(
            slew=('max slew\nPin            Limit      Slew     Slack\n'
                  '--------------------------------------------\n'
                  '  q[0] 0.160 0.120 0.040 (MET)  \n'
                  '  x/Y  0.200 1.82e-1 +0.018 (MET)\n'
                  'End of slew report\n'),
            capacitance=('max capacitance\nPin            Limit       Cap     Slack\n'
                         '--------------------------------------------\n'
                         '  q[0] 0.020 0.004 0.016 (MET)\n'
                         '  x/Y  0.020 0.015 0.005 (MET)\n'
                         'End of capacitance report\n')))
        self.assertEqual(result['slew_violations'], 0)
        self.assertEqual(result['capacitance_violations'], 0)
        self.assertAlmostEqual(result['max_slew_ps'], 182)
        self.assertAlmostEqual(result['max_capacitance_ff'], 15)
        self.assertTrue(timing_met(result))

    def test_violated_rows_contribute_to_peaks_and_counts(self):
        result = timing(report(
            slew=('x/Y 0.160 0.175 -0.015 (VIOLATED)\n'
                  'q[0] 0.160 0.120 0.040 (MET)\n'),
            capacitance=('x/Y 0.014 0.016 -0.002 (VIOLATED)\n'
                         'q[0] 0.020 0.015 0.005 (MET)\n'
                         'q[1] 0.010 0.013 -0.003 (VIOLATED)\n')))
        self.assertEqual(result['slew_violations'], 1)
        self.assertEqual(result['capacitance_violations'], 2)
        self.assertAlmostEqual(result['max_slew_ps'], 175)
        self.assertAlmostEqual(result['max_capacitance_ff'], 16)
        self.assertFalse(timing_met(result))

    def test_empty_sections_have_no_peaks_or_violations(self):
        result = timing(report())
        self.assertEqual(result['slew_violations'], 0)
        self.assertEqual(result['capacitance_violations'], 0)
        self.assertIsNone(result['max_slew_ps'])
        self.assertIsNone(result['max_capacitance_ff'])
        self.assertTrue(timing_met(result))
