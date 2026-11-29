# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reset timing controls for the programmable divider check."""
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from checks import common
from checks.common import CheckFailure
from checks.digital import routed
from checks.digital.divider import check as divider
from checks.digital.divider.check import reset_paths, reset_timing_met


ROUTED_HOLD_FAILURE = (
    'SUMMARY max\nworst slack max 1.787120223\ntns max 0.0\n'
    'SUMMARY min\nworst slack min -0.027056145\ntns min -0.12923792\n'
    'LIMIT_SLEW_BEGIN\nLIMIT_SLEW_END\n'
    'LIMIT_CAPACITANCE_BEGIN\nLIMIT_CAPACITANCE_END\nTIMING_COMPLETE\n'
)


def section(check, mode, slack):
    return (f'RESET_{check}_BEGIN\n'
            'Startpoint: rst_n (input port clocked by clk)\n'
            f'Endpoint: ff ({check} check against rising-edge clock clk)\n'
            f'Path Group: asynchronous\nPath Type: {mode}\n'
            f'{slack} slack (MET)\n'
            f'RESET_{check}_END\n')


class DividerResetTests(unittest.TestCase):
    def test_reset_acceptance_requires_both_path_types_at_every_endpoint(self):
        recovery = section('recovery', 'max', '2.0')
        removal = section('removal', 'min', '0.005')
        good = reset_paths(recovery + removal)
        self.assertEqual(good, {'recovery': {'ff': 2.0}, 'removal': {'ff': 0.005}})
        self.assertTrue(reset_timing_met(good, {'ff'}))
        self.assertFalse(reset_timing_met(good, {'ff', 'other_ff'}))
        self.assertFalse(reset_timing_met({}, {'ff'}))
        missing = ''.join(f'RESET_{kind}_BEGIN\nNo paths found.\nRESET_{kind}_END\n'
                          for kind in ('recovery', 'removal'))
        self.assertFalse(reset_timing_met(reset_paths(missing), {'ff'}))

    def test_nonnegative_violated_reset_slack_is_rejected(self):
        report = section('recovery', 'max', '2.0') + section('removal', 'min', '0.005')
        for check, original in (('recovery', '2.0'), ('removal', '0.005')):
            for slack, reason in (('0.005000000', 'contradictory positive slack'),
                                  ('0.000000000', 'insufficient precision to record the violation'),
                                  ('-0.000000000', 'insufficient precision to record the violation')):
                message = rf'Reset {check} endpoint ff reports VIOLATED .*{reason}'
                with self.subTest(check=check, slack=slack), self.assertRaisesRegex(ValueError, message):
                    changed = report.replace(f'{original} slack (MET)', f'{slack} slack (VIOLATED)')
                    reset_paths(changed)

    def test_zero_met_and_negative_violated_slack_reach_timing_verdict(self):
        report = section('recovery', 'max', '2.0') + section('removal', 'min', '0.005')
        for check, original in (('recovery', '2.0'), ('removal', '0.005')):
            for slack, verdict, met in (('0.000000000', 'MET', True),
                                        ('-0.000000000', 'MET', True),
                                        ('-0.005000000', 'VIOLATED', False)):
                with self.subTest(check=check, slack=slack, verdict=verdict):
                    changed = report.replace(f'{original} slack (MET)', f'{slack} slack ({verdict})')
                    paths = reset_paths(changed)
                    self.assertEqual(paths[check], {'ff': float(slack)})
                    self.assertEqual(reset_timing_met(paths, {'ff'}), met)

    def test_malformed_reset_reports_are_rejected(self):
        recovery = section('recovery', 'max', '2.0')
        removal = section('removal', 'min', '0.005')
        for bad in (removal.replace('rst_n', 'other_input'), removal.replace('removal check', 'hold check'),
                    removal.replace('Path Type: min', 'Path Type: max'), removal.replace('0.005', '1e999'),
                    removal.replace('RESET_removal_END', ''), removal.replace('0.005 slack (MET)\n', '')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                reset_paths(recovery + bad)

    def test_duplicate_reset_report_names_endpoint_and_path_type(self):
        recovery = section('recovery', 'max', '2.0')
        removal = section('removal', 'min', '0.005')
        path = removal.split('BEGIN\n', 1)[1].split('RESET_removal_END', 1)[0]
        duplicate = removal.replace('RESET_removal_END', path+'RESET_removal_END')
        with self.assertRaisesRegex(ValueError, r'Reset removal endpoint ff appears more than once.*rising and falling'):
            reset_paths(recovery + duplicate)

    def test_typical_reset_failure_reports_recovery_and_removal_slack(self):
        cells = {f'ff{i}': {'type': 'DFFR_X1'} for i in range(5)}
        paths = {check: dict.fromkeys(cells, slack)
                 for check, slack in (('recovery', -0.01), ('removal', -0.02))}
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            runner = SimpleNamespace(out=work)
            (work/'synth.json').write_text(json.dumps({'modules': {'custom': {'cells': cells}}}))
            with (patch.object(divider, 'verify', return_value=({}, {})),
                  patch.object(divider, 'report_reset', return_value=paths),
                  self.assertRaisesRegex(AssertionError, r'recovery slack -0.01 ns, removal slack -0.02 ns')):
                divider.check_controls(work, runner, None, 'custom', work/'design.v', work/'constraints.sdc', {}, {})

    def test_hold_control_uses_the_example_top_and_source(self):
        cells = {f'ff{i}': {'type': 'DFFR_X1'} for i in range(5)}
        clean = {check: dict.fromkeys(cells, 0.01) for check in ('recovery', 'removal')}
        untimed = {'recovery': {}, 'removal': {}}

        def run_flow(top, verilog, sdc, output, pdk, jobs, *, repair_hold):
            self.assertEqual((top, verilog, sdc, repair_hold), ('custom', [source], constraints, False))
            output.mkdir()
            (output/'timing-tt.log').write_text(ROUTED_HOLD_FAILURE)
            (output/'physical.json').write_text('{}')

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            runner = SimpleNamespace(out=work)
            source, constraints = work/'design.v', work/'constraints.sdc'
            (work/'synth.json').write_text(json.dumps({'modules': {'custom': {'cells': cells}}}))
            counts = {}
            mapped = ({'mapped_verilog_cycles': 40}, {'mapped_wrong_edge_detected': 'sample 0'})
            with (patch.object(divider, 'verify', return_value=mapped) as simulate,
                  patch.object(divider, 'report_reset', side_effect=[clean, clean, clean, untimed]),
                  patch.object(divider, 'run_flow', side_effect=run_flow) as flow):
                controls = divider.check_controls(work, runner, None, 'custom', source, constraints, counts, {})
            flow.assert_called_once()
            library = divider.ROOT/'build/pdk/libs.ref/zpdk45_std'/divider.VERILOG_VIEW
            simulate.assert_called_once_with(work, 'custom', source, work/'synth.v', library, divider.job_budget())
            self.assertEqual(counts['mapped_verilog_cycles'], 40)
            self.assertEqual(controls['mapped_wrong_edge_detected'], 'sample 0')
            self.assertLess(controls['hold_disabled']['hold_slack_ns'], 0)

    def test_unbuilt_check_reports_could_not_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = root/'result.json'
            with (patch.object(common, 'BUILD', root/'checks'),
                  patch.object(routed, 'ROOT', root),
                  patch('sys.argv', ['check.py', '--out', str(report)]),
                  patch('sys.stdout', new_callable=io.StringIO)):
                self.assertEqual(common.main('digital/divider', divider.run), 2)
            result = json.loads(report.read_text())
            self.assertEqual(result['status'], 'could not run')
            self.assertIn('Missing installed platform RC', result['error'])

    def test_failed_routed_checks_keep_independent_results(self):
        clean = ROUTED_HOLD_FAILURE.replace('-0.027056145', '0.03').replace('-0.12923792', '0.0')

        def command(argv, work, name, environment=None):
            if name == 'flow':
                flow = work/'flow'
                flow.mkdir()
                (flow/'physical.json').write_text('{"unwired_nets": 0}')
                (flow/'tool-versions.json').write_text('{}')
                (flow/'detailed-route.log').write_text('ROUTE_DRVS 0\nTotal wire length = 100 um.\n')
                (flow/'power-grid.log').write_text(''.join(
                    f'POWER_GRID_OK {net}\n[INFO PSM-0040] All shapes on net {net} are connected.\n'
                    for net in ('VDD', 'VSS')))
                for corner in ('tt', 'ss', 'ff'):
                    report = ROUTED_HOLD_FAILURE if corner == 'tt' and not lvs_fails else clean
                    (flow/f'timing-{corner}.log').write_text(report)
                spef = flow/'nominal.spef'
                spef.write_text('nominal')
                (flow/'flow.json').write_text(json.dumps({'stages': [
                    {'name': f'timing-{corner}', 'wall_seconds': 1.5,
                     'inputs': {str(spef): routed.sha(spef)}}
                    for corner in ('tt', 'ss', 'ff')]}))
            if name == 'lvs':
                (work/'lvs.rpt').write_text('')
            return subprocess.CompletedProcess(argv, 2 if name == 'lvs' and lvs_fails else 0)

        for lvs_fails in (False, True):
            with self.subTest(lvs_fails=lvs_fails), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                rc = root/'build/pdk/libs.tech/openroad/rc.tcl'
                rc.parent.mkdir(parents=True)
                rc.touch()
                from generators.digital.library import LIBERTY_PATH
                from tests.library_fixture import file_inventory
                file_inventory(root/'build/pdk'/LIBERTY_PATH)
                deck = root/'build/pdk/libs.tech/klayout/drc/zpdk45.drc'
                deck.parent.mkdir(parents=True)
                rules = {'PRJ.WELL.TAP.1': 0, 'PRJ.WELL.TAP.2': 0}
                deck.write_text(''.join(f'layer.output("{rule}")\n' for rule in rules))
                controls = Mock(return_value={'fixture': True})
                with patch.multiple(routed, ROOT=root, command=command,
                                    executable=lambda name: '/bin/sh',
                                    load_tech=lambda: {},
                                    report_counts=lambda *_: (rules, set()),
                                    output_rules=lambda _: [{'id': rule} for rule in rules],
                                    read_netgen_report=lambda *_: {'matches': True}):
                    with self.assertRaises(CheckFailure) as caught:
                        routed.run_example(root, 'divider', controls, [])
                counts = caught.exception.counts
                self.assertIs(counts['home_directory_empty_after_run'], True)
                self.assertIs(counts['temporary_directory_empty_after_run'], True)
                self.assertNotIn('check_stage_wall_seconds', counts)
                seconds = caught.exception.measurements['check_stage_wall_seconds']
                self.assertTrue({'user_flow', 'drc', 'lvs'} <= seconds.keys())
                self.assertEqual(counts['timing_tt']['setup_slack_ns'], 1.787120223)
                self.assertEqual(counts['timing_ff']['hold_slack_ns'], 0.03)
                self.assertEqual(counts['drc_markers_by_rule'], rules)
                if lvs_fails:
                    self.assertIn('Routed LVS could not run', str(caught.exception))
                    self.assertEqual(counts['controls'], {'fixture': True})
                    controls.assert_called_once()
                else:
                    self.assertEqual(str(caught.exception),
                                     'Typical routed timing failed (hold slack -0.027056145 ns, '
                                     'hold total negative slack -0.12923792 ns). See timing-tt.log')
                    self.assertTrue(counts['lvs']['matches'])
                    controls.assert_not_called()

    def test_routed_drc_and_lvs_use_the_shared_timeout(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(routed, 'guarded_run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, '', '')
            for stage in ('drc', 'lvs', 'fault-lvs'):
                with self.subTest(stage=stage):
                    routed.command(['fixture'], Path(directory), stage)
                    self.assertEqual(run.call_args.kwargs['timeout'], routed.DEFAULT_CHECK_TIMEOUT_SECONDS)
                    self.assertGreaterEqual(run.call_args.kwargs['timeout'], 3 * 116.7)

    def test_whole_flow_keeps_its_own_hang_guard(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(routed, 'guarded_run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, '', '')
            routed.command(['fixture'], Path(directory), 'flow')
            self.assertEqual(run.call_args.kwargs['timeout'], routed.FLOW_CHECK_TIMEOUT_SECONDS)
            self.assertGreaterEqual(routed.FLOW_CHECK_TIMEOUT_SECONDS, 3 * 285.968)
