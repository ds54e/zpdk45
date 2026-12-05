# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the scan fault oracle, netlist mutations and timing result gates."""
from itertools import permutations
import unittest

from checks.digital import scan_liberty
from checks.digital.dft import fault_check as dft, timing
from checks.digital.scan_insertion import qualify as prototype


ORDER = [3, 1, 0, 2]


class ScanFaultCoverageTests(unittest.TestCase):
    def test_serial_oracle_samples_before_the_edge(self):
        stimuli = prototype.vectors(prototype.ASYMMETRIC_STREAM, 1)
        rows = dft.reference(ORDER, stimuli)
        self.assertEqual(rows[8:10], [('0', '1101'), ('1', '1110')])
        self.assertEqual(prototype.unload(rows), '1011')

    def test_q_fault_changes_feedback_and_scan_readback(self):
        stimuli = prototype.vectors('0010', 1)
        clean = dft.reference(ORDER, stimuli)
        faulty = dft.reference(ORDER, stimuli, dft.Fault('Q', 1, 0))
        self.assertEqual(clean[3:5], [('x', '0010'), ('0', '0011')])
        self.assertEqual(faulty[3:5], [('0', '0000'), ('0', '0001')])
        self.assertEqual((prototype.unload(clean), prototype.unload(faulty)), ('0110', '0100'))

    def test_every_chain_order_has_a_deterministic_suite_with_a_required_pattern(self):
        for order in permutations(ORDER):
            with self.subTest(order=order):
                faults = dft.declared_faults(order)
                patterns, omitted, planted = dft.pattern_suite(order, faults)
                self.assertEqual(dft.pattern_suite(order, faults), (patterns, omitted, planted))
                self.assertEqual(len(set(faults)), 8)
                self.assertGreater(len(patterns), 1)
                self.assertIn(omitted, patterns)
                trials = {fault: [] for fault in faults}
                for pattern in patterns:
                    stimuli = prototype.vectors(*pattern)
                    clean = prototype.unload(dft.reference(order, stimuli))
                    for fault in faults:
                        faulty = prototype.unload(dft.reference(order, stimuli, fault))
                        trials[fault].append(dict(pattern=pattern, clean_so=clean, faulty_so=faulty))
                dft.require_coverage(faults, trials)
                reduced = {fault: [row for row in rows if row['pattern'] != omitted]
                           for fault, rows in trials.items()}
                with self.assertRaisesRegex(ValueError, rf'Undetected stuck-at fault\(s\): .*{planted.name}'):
                    dft.require_coverage(faults, reduced)

    def test_detection_requires_a_defined_serial_difference(self):
        fault = dft.Fault('D', 0, 0)
        dft.require_coverage([fault], {fault: [dict(clean_so='1000', faulty_so='0000')]})
        for same in ([], [dict(clean_so='0000', faulty_so='0000')]):
            with self.assertRaisesRegex(ValueError, 'Undetected stuck-at fault.*D0-SA0'):
                dft.require_coverage([fault], {fault: same})
        for faulty in ('xxxx', '1'):
            with self.assertRaisesRegex(ValueError, 'D0-SA0: incomplete or undefined'):
                dft.require_coverage([fault], {fault: [dict(clean_so='1000', faulty_so=faulty)]})

    def test_serial_mismatch_is_reported_even_with_identical_parallel_state(self):
        trace = [('0', '0000')] * 4
        faulty = [('1', '0000'), *trace[1:]]
        with self.assertRaisesRegex(ValueError, 'SE tied low: serial scan-out differs.*0000.*1000'):
            dft.verify_trace('SE tied low', trace, faulty)

    def test_fault_injection_distinguishes_stems_from_input_branches(self):
        text = '''module fixture;
  NOR2_X1 gate0 (.Y(d[0]));
  SDFF_X1 ff0 (.D(d[0]), .Q(q[0]), .SI(scan_in));
  SDFF_X1 ff1 (.D(d[1]), .Q(q[1]), .SI(q[0]));
endmodule
'''
        cells = {
            'gate0': dict(type='NOR2_X1', port_directions={'Y': 'output'}, connections={'Y': [1]}),
            'ff0': dict(type='SDFF_X1', port_directions={'D': 'input', 'Q': 'output'},
                        connections={'D': [1], 'Q': [2]}),
        }
        for fault, driver, consumer, net in (
            (dft.Fault('D', 0, 0), 'Y', '.D(d[0])', 'd[0]'),
            (dft.Fault('Q', 0, 1), 'Q', '.SI(q[0])', 'q[0]'),
        ):
            changed = dft.inject_fault(text, dict(cells=cells), 'ff0', fault)
            self.assertIn(f'.{driver}(fault_disconnected_driver)', changed)
            self.assertIn(consumer, changed)
            self.assertIn(f"assign {net} = 1'b{fault.stuck};", changed)
        branch = dft.inject_fault(text, dict(cells=cells), 'ff1', dft.Fault('SI', 1, 0))
        self.assertEqual(branch, text.replace('.SI(q[0])', ".SI(1'b0)"))

    def test_role_control_alters_only_the_nested_scan_in_role(self):
        baseline = scan_liberty.add_test_cell('  cell (SDFF_X1) {\n  }\n')
        corrupt = dft.corrupt_role(baseline)
        self.assertEqual(scan_liberty.strip_test_cell(corrupt), scan_liberty.strip_test_cell(baseline))
        self.assertIn('pin (SI) { direction : input; signal_type : test_scan_out; }', corrupt)
        with self.assertRaisesRegex(ValueError, 'ss: expected one automatic scan chain, OpenROAD reported 0'):
            dft.require_chain(0, 'ss')


class StitchedTimingTests(unittest.TestCase):
    def test_queries_cover_both_transitions_and_require_the_shift_source(self):
        lines, expected = timing.timing_queries(('ff0', 'ff1', 'ff2', 'ff3'))
        self.assertEqual(len(expected), 64)
        self.assertEqual(sum(identity is not None for identity in expected.values()), 32)
        self.assertEqual(expected['shift setup ff1/SI rise'], ('ff1/SI', 'setup'))
        self.assertIsNone(expected['shift setup ff1/D rise'])
        self.assertEqual(expected['capture hold ff1/D fall'], ('ff1/D', 'hold'))
        self.assertIsNone(expected['capture hold ff1/SI fall'])
        second = next(line for line in lines if line.startswith('probe {shift setup ff1/SI rise}'))
        self.assertIn('-from [get_cells {ff0}] -through [get_pins {ff0/Q}]', second)
        first = next(line for line in lines if line.startswith('probe {shift setup ff0/SI rise}'))
        self.assertIn('-from [get_ports scan_in]', first)

    def test_reports_reject_inactive_missing_wrong_and_failing_paths(self):
        active = 'capture hold ff0/D rise'
        inactive = 'capture hold ff0/SI rise'
        expected = {active: ('ff0/D', 'hold'), inactive: None}
        path = f'PATH\t{active}\tff0/D\thold\t0.025\n'
        absent = f'PROBE\t{inactive}\t0\n'
        report = f'PROBE\t{active}\t1\n' + path + absent
        self.assertEqual(timing.timing_results(report, expected)['capture']['hold']['slack_ns'], 0.025)
        for bad in (
            report + path,
            report.replace(path, ''),
            report.replace(absent, ''),
            report.replace(absent, absent.replace('\t0', '\t1')),
            report.replace('ff0/D\thold', 'ff0/SI\thold'),
            report.replace('ff0/D\thold', 'ff0/D\tsetup'),
            report.replace('0.025', '-0.025'),
            report.replace('0.025', 'nan'),
        ):
            with self.subTest(report=bad), self.assertRaises(ValueError):
                timing.timing_results(bad, expected)
