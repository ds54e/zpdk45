# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""History-one screen references and interior-row timing diagnostics."""
from contextlib import redirect_stdout
from io import StringIO
from itertools import product
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks import run_all
from checks.sram.pilot import interior_spot, screen
from generators.sram.contract import resolve_member
from generators.sram.timing import sweep
from tests.test_sram_pilot_family import INPUTS, observations


MASTER = 'ZPDK45_SRAM_8X2'
GROUP = ('ss', 160, 4, 'DOUT[0]', 1, 'delay_ps')
KINDS = ('setup', 'hold')
EDGES = ('rise', 'fall')
CLI = 'from checks.sram.pilot.interior_spot import main; raise SystemExit(main())'


def delay_sample(row, path, phase, history, value):
    return dict(source_row=row, history=path, phase=phase, data_history=history, value=value)


def deeper_delays():
    return [
        delay_sample(row, path, phase, 0, 200.)
        for row, path, phase in product(range(8), ('adjacent-mixed', 'bank-walking'), ('target', 'neighbor'))
    ] + [
        delay_sample(row, 'adjacent-mixed', 'target', 1, 200.021161) for row in (0, 7)
    ]


class HistoryOneScreen(unittest.TestCase):
    def test_timing_reference_includes_endpoint_target_and_keeps_interior_escape(self):
        contract = resolve_member(MASTER)
        samples = deeper_delays()
        bank = delay_sample(0, 'bank-walking', 'target', 1, 200.021215)
        old_limit = next(sample for sample in samples
                         if (sample['source_row'], sample['history'], sample['phase'], sample['data_history'])
                         == (0, 'bank-walking', 'target', 0))
        self.assertAlmostEqual(bank['value'] - old_limit['value'], .021215)
        escapes, uncompared = screen.two_row_escapes(contract, {GROUP: [*samples, bank]})
        self.assertEqual(uncompared, [])
        escape, = escapes
        self.assertEqual(escape['endpoint'], samples[-2])
        self.assertAlmostEqual(escape['distance'], .000054)

        interior = delay_sample(3, 'bank-walking', 'target', 1, 200.030861)
        escapes, uncompared = screen.two_row_escapes(contract, {GROUP: [*samples, bank, interior]})
        self.assertEqual(uncompared, [])
        escape, = escapes
        self.assertEqual(escape['source_row'], 3)
        self.assertAlmostEqual(escape['distance'], .009700)

    def test_missing_endpoint_history_one_leaves_group_uncompared(self):
        contract = resolve_member(MASTER)
        samples = deeper_delays()
        del samples[-2]
        self.assertEqual(screen.two_row_escapes(contract, {GROUP: samples}), ([], [GROUP]))

    def test_legacy_reference_still_uses_only_history_zero_targets(self):
        contract = resolve_member('ZPDK45_SRAM_4X2')
        samples = [delay_sample(row, 'adjacent-mixed', 'target', 0, 200.) for row in (0, 3)]
        self.assertEqual(screen.two_row_escapes(contract, {GROUP: samples}), ([], []))
        samples.append(delay_sample(0, 'adjacent-mixed', 'target', 1, 200.000054))
        escapes, uncompared = screen.two_row_escapes(contract, {GROUP: samples})
        self.assertEqual(uncompared, [])
        escape, = escapes
        self.assertEqual(escape['endpoint']['data_history'], 0)
        self.assertAlmostEqual(escape['distance'], .000054)

    def test_full_screen_refuses_incomplete_reference_without_report(self):
        contract = resolve_member(MASTER)
        rows = observations(contract)
        by_label = {row['label']: row for row in rows}
        endpoint = next(row for row in rows if row['stimulus']['address'] == 0
                        and row['history'] == 'adjacent-mixed' and row['label'].endswith('-h1'))
        endpoint['phases']['target']['lanes']['DOUT[0]']['transition_ps'] = None
        with (TemporaryDirectory() as scratch, redirect_stdout(StringIO()),
              patch.object(screen, 'screen_trial', side_effect=lambda *args, **kwargs: by_label[args[-1].label])):
            work = Path(scratch)/'screen'
            with self.assertRaisesRegex(ValueError, '^Incomplete characterized read reference$'):
                screen.run_screen(work, contract, INPUTS, {})
            self.assertFalse((work/'screening.json').exists())

    def test_full_screen_refusal_with_python_optimization(self):
        method = ('tests.test_sram_screen_h1_spot.HistoryOneScreen.'
                  'test_full_screen_refuses_incomplete_reference_without_report')
        result = subprocess.run([sys.executable, '-B', '-O', '-m', 'unittest', method],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class InteriorSpot(unittest.TestCase):
    def test_default_plan_for_each_member(self):
        for master in (MASTER, 'ZPDK45_SRAM_8X4'):
            contract = resolve_member(master)
            with self.subTest(master=master):
                cases = interior_spot.plan_spot_cases(contract, (2, 5), 'ss', 160)
                expected = [sweep.Case(kind, 'ss', row, 0, 'DIN[0]', 'write', edge, 160, 160, 4)
                            for row, kind, edge in product((2, 5), KINDS, EDGES)]
                self.assertEqual(list(cases), expected)
                self.assertEqual(len(set(cases)), 8)
                for case in cases:
                    self.assertEqual(sweep.plan_for(contract, case, 0).address, case.row)

    def test_dry_run_cli_writes_atomic_plan_without_simulating(self):
        for master in (MASTER, 'ZPDK45_SRAM_8X4'):
            for compare in (False, True):
                with self.subTest(master=master, compare=compare), TemporaryDirectory() as scratch:
                    root = Path(scratch)
                    out = root/'report'
                    cmd = [sys.executable, '-B', '-c', CLI, '--master', master, '--out', str(out),
                           '--dry-run', '--core', str(root/'core'), '--qualification', str(root/'qual.json')]
                    if compare:
                        cmd.append('--compare-endpoints')
                    result = subprocess.run(cmd, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    path, = out.iterdir()
                    self.assertEqual(path.name, 'spot-plan.json')
                    report = sweep.read_json(path)
                    self.assertEqual(report['master'], master)
                    self.assertEqual(report['contract_sha256'], resolve_member(master).sha256)
                    self.assertEqual(report['interior_cases'], 8)
                    self.assertEqual(report['endpoint_cases'], 8 if compare else 0)
                    cases = [sweep.Case(**row) for row in report['cases']]
                    rows = (2, 5, 0, 7) if compare else (2, 5)
                    self.assertEqual([(c.row, c.kind, c.direction) for c in cases],
                                     list(product(rows, KINDS, EDGES)))
                    self.assertEqual(report['cases_sha256'], sweep.digest(sweep.canonical(report['cases'])))

    def test_diagnostic_is_excluded_from_native_check_discovery(self):
        self.assertNotIn('checks/sram/pilot/interior_spot.py', run_all.unregistered())

    def test_invalid_plans_are_refused(self):
        for master, extra, error in (
            ('ZPDK45_SRAM_4X2', [], 'Interior spots require'),
            ('UNKNOWN', [], 'Unknown SRAM master'),
            (MASTER, ['--rows', '0,5'], 'Choose distinct interior SRAM rows'),
            (MASTER, ['--rows', '2,2'], 'Choose distinct interior SRAM rows'),
            (MASTER, ['--corner', 'unknown'], 'Unknown SRAM corner'),
            (MASTER, ['--slew-ps', '99'], 'outside the SRAM characterization grid'),
        ):
            with self.subTest(master=master, extra=extra), TemporaryDirectory() as scratch:
                out = Path(scratch)/'report'
                with self.assertRaisesRegex(ValueError, error):
                    interior_spot.main(['--master', master, '--out', str(out), '--dry-run', *extra])
                self.assertFalse(out.exists())

    def test_output_overlap_is_refused_before_writing(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            core, reports = root/'core', root/'reports'
            core.mkdir()
            reports.mkdir()
            qualification = reports/'spot-plan.json'
            qualified = b'{"status":"pass"}\n'
            qualification.write_bytes(qualified)
            alias = root/'alias'
            alias.symlink_to(reports, target_is_directory=True)
            out_with_link = root/'out'
            out_with_link.mkdir()
            qualification_link = out_with_link/'spot-plan.json'
            qualification_link.symlink_to(qualification)
            before = sorted(root.rglob('*'))
            for out, core_input, qual_input, option in (
                (core, core, qualification, '--core'),
                (core/'new'/'report', core, qualification, '--core'),
                (root/'new', root/'new'/'core', qualification, '--core'),
                (qualification, core, qualification, '--qualification'),
                (qualification/'report', core, qualification, '--qualification'),
                (reports, core, qualification, '--qualification'),
                (alias, core, qualification, '--qualification'),
                (reports, core, qualification_link, '--qualification'),
                (out_with_link, core, qualification_link, '--qualification'),
            ):
                for mode in ([], ['--dry-run']):
                    with self.subTest(out=out, option=option, qualification=qual_input, mode=mode):
                        cmd = [sys.executable, '-B', '-c', CLI, '--master', MASTER, '--out', str(out),
                               '--core', str(core_input), '--qualification', str(qual_input), *mode]
                        result = subprocess.run(cmd, capture_output=True, text=True)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(f'--out must be disjoint from {option}', result.stderr)
                        self.assertEqual(qualification.read_bytes(), qualified)
                        self.assertEqual(qualification_link.readlink(), qualification)
                        self.assertEqual(sorted(root.rglob('*')), before)

    def test_qualification_alias_through_output_is_refused_before_writing(self):
        for report, mode in (('spot-plan.json', ['--dry-run']), ('spot-result.json', [])):
            for through_report in (True, False):
                with (
                    self.subTest(report=report, through_report=through_report),
                    TemporaryDirectory() as scratch,
                    patch.object(interior_spot, 'write_report',
                                 side_effect=AssertionError('Reached report writer')) as writer,
                ):
                    root = Path(scratch)
                    out = root/'reports'/'spot'
                    out.mkdir(parents=True)
                    reports_alias = root/'reports-alias'
                    reports_alias.symlink_to('reports', target_is_directory=True)
                    out_arg = reports_alias/'spot'
                    qualification = root/'qual.json'
                    qualified = b'{"status":"pass"}\n'
                    qualification.write_bytes(qualified)
                    if through_report:
                        entry, link_target = out/report, qualification
                        alias_target = out_arg/report
                    else:
                        entry, link_target = out/'inputs', root
                        alias_target = out_arg/'inputs'/qualification.name
                    entry.symlink_to(link_target, target_is_directory=not through_report)
                    alias = root/'qualification-alias.json'
                    alias.symlink_to(alias_target.relative_to(root))
                    self.assertEqual(alias.resolve(), qualification)
                    before = sorted(root.rglob('*'))

                    with self.assertRaisesRegex(ValueError, '--out must be disjoint from --qualification'):
                        interior_spot.main(['--master', MASTER, '--out', str(out_arg), '--core', str(root/'core'),
                                            '--qualification', str(alias), *mode])
                    writer.assert_not_called()
                    self.assertEqual(alias.read_bytes(), qualified)
                    self.assertEqual(entry.readlink(), link_target)
                    self.assertEqual(sorted(root.rglob('*')), before)

    def test_live_report_uses_sweep_brackets_and_same_edge_endpoint_bounds(self):
        def trial(store, case, offset, *, prior_trials):
            bound = [-12, -8, -13, -11][case.row//2] if case.kind == 'hold' else case.row
            bound += 5 if case.direction == 'fall' else 0
            return dict(id=str(offset), passed=offset >= bound)

        with (TemporaryDirectory() as scratch, patch.object(sweep, 'handoff', return_value={}) as handoff,
              patch.object(sweep.Store, 'trial', autospec=True, side_effect=trial),
              patch.object(interior_spot, 'executable', return_value=__file__),
              patch.dict('os.environ', {'ZPDK45_JOBS': '2'})):
            root = Path(scratch)
            core, out = root/'core', root/'report'
            core.mkdir()
            qualification = root/'qual.json'
            sweep.atomic_json(qualification, {'status': 'pass'})
            out.mkdir()
            (out/'spot-result.json').symlink_to(qualification)
            directory_alias = root/'workspace-alias'
            directory_alias.symlink_to('.', target_is_directory=True)
            qualification_alias = root/'qualification-alias.json'
            qualification_alias.symlink_to(directory_alias.relative_to(root)/qualification.name)
            self.assertEqual(interior_spot.main(['--master', MASTER, '--out', str(directory_alias/out.name),
                                                '--core', str(core), '--qualification', str(qualification_alias),
                                                '--compare-endpoints']), 0)
            report = sweep.read_json(out/'spot-result.json')
            self.assertEqual(sweep.read_json(qualification_alias), {'status': 'pass'})
            self.assertEqual(handoff.call_args.args[:2], (core, {'status': 'pass'}))
            self.assertEqual(report['status'], 'pass')
            self.assertEqual(len(report['brackets']), 16)
            self.assertTrue(all(row['pass_ps'] - row['fail_ps'] == 1 for row in report['brackets']))
            self.assertEqual([row['excess_ps'] for row in report['comparisons']], [-5, -5, 3, 3, -2, -2, -2, -2])
            self.assertEqual(report['max_interior_excess_ps'], 3)
            self.assertEqual(report['cases'], [row['case'] for row in report['brackets']])

    def test_invalid_live_bracket_publishes_failure(self):
        for fail, passing in ((4, 4), (5, 4), (2, 4)):
            with (self.subTest(fail=fail, passing=passing), TemporaryDirectory() as scratch,
                  patch.object(sweep, 'handoff', return_value={}),
                  patch.object(sweep, 'run_case', return_value={'fail_ps': fail, 'pass_ps': passing}),
                  patch.object(interior_spot, 'executable', return_value=__file__)):
                root = Path(scratch)
                core, out = root/'core', root/'report'
                qualification = root/'qual.json'
                sweep.atomic_json(qualification, {'status': 'pass'})
                with self.assertRaisesRegex(ValueError, 'Invalid constraint bracket'):
                    interior_spot.main(['--master', MASTER, '--out', str(out), '--core', str(core),
                                        '--qualification', str(qualification), '--rows', '2'])
                report = sweep.read_json(out/'spot-result.json')
                self.assertEqual(report['status'], 'fail')
                self.assertEqual(report['case'], report['cases'][0])
                self.assertIn('Invalid constraint bracket', report['error'])
                self.assertNotIn('brackets', report)

    def test_refused_live_retry_replaces_passing_report(self):
        def passing_trial(store, case, offset, *, prior_trials):
            return dict(id=str(offset), passed=offset >= 4)

        def refused_trial(store, case, offset, *, prior_trials):
            raise sweep.CaseRefusal('Refused probe', refused_piece='synthetic-probe')

        with (TemporaryDirectory() as scratch, patch.object(sweep, 'handoff', return_value={}),
              patch.object(interior_spot, 'executable', return_value=__file__)):
            root = Path(scratch)
            core, out = root/'core', root/'report'
            qualification = root/'qual.json'
            sweep.atomic_json(qualification, {'status': 'pass'})
            args = ['--master', MASTER, '--out', str(out), '--core', str(core),
                    '--qualification', str(qualification), '--rows', '2']
            path = out/'spot-result.json'
            with patch.object(sweep.Store, 'trial', autospec=True, side_effect=passing_trial):
                self.assertEqual(interior_spot.main(args), 0)
            passing = sweep.read_json(path)
            self.assertEqual(passing['status'], 'pass')
            with (patch.object(sweep.Store, 'trial', autospec=True, side_effect=refused_trial),
                  self.assertRaisesRegex(sweep.CaseRefusal, 'Refused probe')):
                interior_spot.main(args)
            failed = sweep.read_json(path)
            self.assertEqual(failed['status'], 'fail')
            self.assertEqual(failed['case'], passing['cases'][0])
            self.assertEqual(failed['error'], 'Refused probe')
            self.assertEqual(failed['refused_piece'], 'synthetic-probe')
            self.assertEqual(failed['trials'], [])
            self.assertNotIn('brackets', failed)
