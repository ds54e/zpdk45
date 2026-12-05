# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the ramp timing receipt and exercise the pinned STA fault controls."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from checks.mixed import ramp_ctrl_sta as sta
from checks.run_all import unregistered


def load_tests(loader, tests, pattern):
    # Discovery feeds the repository's Python-only suite. The named module
    # invocation in the task runs the native OpenROAD fixture and controls too.
    return loader.loadTestsFromTestCase(StaUnitTests) if pattern is not None else tests


def sync_report(launch, start, end, slack):
    return f'''SYNC_PATH_BEGIN {launch}
SYNC_PINS {start}/Q {end}/D
Startpoint: {start} (rising edge-triggered flip-flop clocked by clk)
Endpoint: {end} (rising edge-triggered flip-flop clocked by clk)
Path Type: min
    0.010  0.110 ^ {start}/Q (DFF_X1)
    0.010  0.120 ^ {end}/D (DFF_X1)
                  {slack} slack (MET)
SYNC_PATH_END {launch}
'''


RESET_REPORT = sync_report('reset_sample', '_121_', '_125_', '0.04')
CMP_REPORT = sync_report('cmp_sample', '_129_', '_119_', '0.06')


class StaUnitTests(unittest.TestCase):
    def test_boundary_sdc_uses_distinct_input_domains_and_output_units(self):
        boundary = sta.Boundary(period_ns=2.7, io_down_ps=65, comparator_ps=175, output_load_ff=12)
        sdc = sta.signoff_sdc(boundary)
        self.assertIn('create_clock -name clk -period 2.7 [get_ports clk]', sdc)
        self.assertIn('set_input_transition 0.065 [get_ports {clk rst_n start}]', sdc)
        self.assertIn('set_input_transition 0.175 [get_ports cmp]', sdc)
        self.assertIn('set_load 0.012 [get_ports {ramp_en done data[0] data[1] data[2] data[3]}]', sdc)
        self.assertIn('set_false_path -from [get_ports {rst_n cmp}]', sdc)
        self.assertEqual(sdc.splitlines().count(sta.PROPAGATE_CLOCK), 1)

    def test_missing_path_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'path type'):
            sta.path_slack('PATH_BEGIN\nNo paths found.\nPATH_END\n', 'PATH_BEGIN', 'PATH_END', 'min')

    def test_adjacent_synchronizer_queries_keep_distinct_slacks(self):
        self.assertEqual(sta.sync_hold_slacks(RESET_REPORT + CMP_REPORT), {
            'reset_sample->running': 0.04, 'cmp_sample->cmp_sync': 0.06,
        })

    def test_synchronizer_queries_require_one_ordered_marker_pair_each(self):
        for report in (RESET_REPORT.replace('SYNC_PATH_END reset_sample\n', '') + CMP_REPORT,
                       RESET_REPORT + CMP_REPORT + CMP_REPORT,
                       CMP_REPORT + RESET_REPORT):
            with self.subTest(report=report), self.assertRaisesRegex(ValueError, 'ordered begin/end marker pair'):
                sta.sync_hold_slacks(report)

    def test_synchronizer_diagnostics_reject_even_a_numeric_path(self):
        for diagnostic in ('No paths found.', 'Warning: unconstrained path'):
            with self.subTest(diagnostic=diagnostic):
                bad_cmp = CMP_REPORT.replace('SYNC_PATH_END', f'{diagnostic}\nSYNC_PATH_END')
                with self.assertRaisesRegex(ValueError, 'No constrained OpenSTA synchronizer path for cmp_sample'):
                    sta.sync_hold_slacks(RESET_REPORT + bad_cmp)

    def test_synchronizer_requires_expected_startpoint_endpoint_and_pins(self):
        for original, wrong in (('Startpoint: _121_', 'Startpoint: _129_'),
                                ('Endpoint: _125_', 'Endpoint: _119_'),
                                ('^ _121_/Q', '^ _129_/Q'),
                                ('^ _125_/D', '^ _119_/D')):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, 'reset_sample->running'):
                sta.sync_hold_slacks(RESET_REPORT.replace(original, wrong) + CMP_REPORT)

    def test_liberty_pulse_width_audit(self):
        library = Mock()
        library.read_text.return_value = '/* timing_type : min_pulse_width; */'
        self.assertFalse(sta.audit_liberty(library))
        for definition in ('timing_type : min_pulse_width;', 'min_pulse_width_high : 0.1;',
                           'min_pulse_width () { }'):
            with self.subTest(definition=definition):
                library.read_text.return_value = definition
                self.assertTrue(sta.audit_liberty(library))

    def test_strict_slack_and_clock_period_boundaries(self):
        nominal = dict(setup_slack_ns=0.1, hold_slack_ns=0.1, setup_tns_ns=0, hold_tns_ns=0,
                       sync_hold_slack_ns={'reset_sample->running': 0.1, 'cmp_sample->cmp_sync': 0.1},
                       slew_violations=0, capacitance_violations=0, min_period_ns=0.5,
                       min_pulse_width_violations=0)
        self.assertTrue(sta.meets_requirements(nominal, 2.5))
        for key, value in (('setup_slack_ns', 0), ('hold_slack_ns', 0), ('min_period_ns', 2.5),
                           ('sync_hold_slack_ns', {'reset_sample->running': 0, 'cmp_sample->cmp_sync': 0.1})):
            with self.subTest(key=key):
                self.assertFalse(sta.meets_requirements({**nominal, key: value}, 2.5))


class StaOpenRoadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(tempfile.mkdtemp(prefix='ramp-ctrl-sta-tests-', dir=sta.BUILD))
        cls.pdk = sta.BUILD/'pdk'
        cls.flow = sta.route_controller(cls.work, cls.pdk)

    def measure(self, name, *options, edit_sdc=None, expected_exit=1):
        out = self.work/f'{name}.json'
        render = sta.signoff_sdc

        def render_control(boundary):
            sdc = render(boundary)
            return edit_sdc(sdc) if edit_sdc else sdc

        output = io.StringIO()
        with patch.object(sta, 'signoff_sdc', side_effect=render_control), redirect_stdout(output):
            code = sta.main(['--out', str(out), '--flow-dir', str(self.flow), *options])
        self.assertEqual(code, expected_exit, output.getvalue())
        receipt = json.loads(out.read_text())
        self.assertEqual(receipt['status'], 'pass' if expected_exit == 0 else 'fail')
        self.assertEqual(set(receipt['corners']), {'tt', 'ss', 'ff'})
        return receipt

    def test_nominal_receipt_is_deterministic(self):
        receipt = self.measure('nominal', expected_exit=0)
        self.measure('repeat', expected_exit=0)
        self.assertEqual((self.work/'nominal.json').read_bytes(), (self.work/'repeat.json').read_bytes())
        for name in ('routed.v', 'nominal.spef'):
            self.assertEqual(receipt['sha256'][name], hashlib.sha256((self.flow/name).read_bytes()).hexdigest())
        digests = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in (self.pdk/sta.LIBERTY_PATH).glob('*.lib')}
        self.assertEqual(len(digests), 6)
        self.assertEqual(receipt['liberty_sha256'], digests)
        self.assertEqual(receipt['boundary'], dict(period_ns=2.5, io_down_ps=80,
                                                   comparator_ps=150, output_load_ff=8))

        for corner, metrics in receipt['corners'].items():
            with self.subTest(corner=corner):
                self.assertEqual(metrics['status'], 'pass')
                self.assertTrue(metrics['propagated_clock'])
                self.assertTrue(sta.meets_requirements(metrics, 2.5))
                self.assertEqual(set(metrics['sync_hold_slack_ns']), {'reset_sample->running', 'cmp_sample->cmp_sync'})
                self.assertTrue(math.isfinite(metrics['setup_skew_ns']))
                self.assertTrue(math.isfinite(metrics['hold_skew_ns']))
                self.assertGreater(metrics['max_slew_ps'], 0)
                self.assertGreater(metrics['max_capacitance_ff'], 0)
                self.assertEqual(metrics['min_pulse_width_status'], 'absent_in_liberty')

    def test_aggregate_registration_stays_clean(self):
        self.assertEqual(unregistered(), [])

    def test_tight_period_fails_setup(self):
        receipt = self.measure('tight-period', '--period-ns', '0.35')
        self.assertEqual(receipt['boundary']['period_ns'], 0.35)
        slow = receipt['corners']['ss']
        self.assertEqual(slow['status'], 'fail')
        self.assertLess(slow['setup_slack_ns'], 0)
        self.assertLess(slow['setup_tns_ns'], 0)

    def test_output_load_violates_electrical_limits(self):
        receipt = self.measure('excessive-load',
                               edit_sdc=lambda sdc: sdc + 'set_load 0.5 [get_ports {data[0]}]\n')
        for corner, metrics in receipt['corners'].items():
            with self.subTest(corner=corner):
                self.assertEqual(metrics['status'], 'fail')
                self.assertGreater(metrics['capacitance_violations'], 0)
                self.assertGreater(metrics['slew_violations'], 0)

    def test_ideal_clock_is_rejected(self):
        receipt = self.measure('ideal-clock', edit_sdc=lambda sdc: sdc.replace(sta.PROPAGATE_CLOCK + '\n', ''))
        for corner, metrics in receipt['corners'].items():
            self.assertEqual(metrics, dict(status='fail', propagated_clock=False,
                                           error='Clock clk is not propagated'), corner)

    def assert_coverage_rejected(self, name, original, replacement, diagnostic):
        sdc = sta.signoff_sdc(sta.Boundary())
        self.assertEqual(sdc.count(original), 1)
        out = self.work/f'{name}.json'
        errors = io.StringIO()
        with patch.object(sta, 'signoff_sdc', return_value=sdc.replace(original, replacement)), redirect_stderr(errors):
            code = sta.main(['--out', str(out), '--flow-dir', str(self.flow)])
        self.assertEqual(code, 2, errors.getvalue())
        self.assertIn(diagnostic, errors.getvalue())
        self.assertFalse(out.exists())

    def test_missing_done_output_delay_is_rejected(self):
        timed_ports = 'ramp_en data[0] data[1] data[2] data[3]'
        self.assert_coverage_rejected('missing-done-delay',
                                      'set_output_delay 0 -clock clk [all_outputs]',
                                      f'set_output_delay 0 -clock clk [get_ports {{{timed_ports}}}]',
                                      'Missing constrained max path for done')

    def test_missing_async_false_path_is_rejected(self):
        self.assert_coverage_rejected('missing-cmp-false-path',
                                      'set_false_path -from [get_ports {rst_n cmp}]',
                                      'set_false_path -from [get_ports rst_n]',
                                      'Expected a false path from asynchronous input cmp')

    def test_hold_uncertainty_fails_hold(self):
        receipt = self.measure('hold-uncertainty',
                               edit_sdc=lambda sdc: sdc + 'set_clock_uncertainty -hold 0.5 [get_clocks clk]\n')
        for corner, metrics in receipt['corners'].items():
            with self.subTest(corner=corner):
                self.assertEqual(metrics['status'], 'fail')
                self.assertLess(metrics['hold_slack_ns'], 0)
                self.assertLess(metrics['hold_tns_ns'], 0)
                self.assertTrue(all(slack < 0 for slack in metrics['sync_hold_slack_ns'].values()))
