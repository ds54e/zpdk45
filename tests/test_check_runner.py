# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Result collection fails closed on absent, malformed and contradictory output."""
from copy import deepcopy
from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
from shutil import copytree, ignore_patterns
from subprocess import run as run_process
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from checks import run_all as runner
from checks import common


def run_with_cpu_limit(argv, **kwargs):
    # Passive PCells used the most CPU after the Liberty fix (about 6 s).
    # Give each child 20 CPU seconds so waiting to be scheduled costs nothing.
    launcher = (
        'import os, resource, sys\n'
        'resource.setrlimit(resource.RLIMIT_CPU, (20, 20))\n'
        'os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n'
    )
    return run_process([argv[0], '-B', '-S', '-c', launcher, *argv[1:]], **kwargs)


class ResultTests(unittest.TestCase):
    def test_status_page_matches_rendered_lock_timing_and_directory_labels(self):
        root = Path(__file__).resolve().parents[1]
        digest = sha256((root/'env/tools.lock.json').read_bytes()).hexdigest()
        titles = {'counter': 'Counter', 'divider': 'Divider', 'fracn': 'Fractional-N controller'}
        rows = [dict(name=f'digital/{name}', status='pass', wall_seconds=29.965,
                     counts=dict(home_directory_empty_after_run=True,
                                 temporary_directory_empty_after_run=True))
                for name in titles]
        tracked = (root/'docs/status.md').read_text().splitlines()
        rendered = runner.render(rows, 30, 2).splitlines()
        lock_line = f'Tool lock SHA-256 ([env/tools.lock.json](../env/tools.lock.json)) is `{digest}`.'
        self.assertIn(lock_line, rendered)
        self.assertEqual(tracked[:tracked.index('# Check results')+1], rendered[:rendered.index('# Check results')+1])
        self.assertIn(lock_line, tracked)
        self.assertIn('| Covers | Result | Wall seconds | Key numbers |', tracked)
        counts = 'home directory empty after run: True; temporary directory empty after run: True'
        for title in titles.values():
            with self.subTest(title=title):
                prefix = f'| {title}: RTL to routed GDS, DRC, LVS and timing |'
                self.assertIn(f'{prefix} pass | 30.0 | {counts} |', rendered)
                published = next(line for line in tracked if line.startswith(prefix))
                if published.split(' | ')[1].startswith('pass'):
                    self.assertIn(counts, published)
                else:
                    self.assertIn(published.split(' | ')[1], ('not run', 'fail', 'could not run'))
        for line in tracked:
            if line.startswith('| ') and line.split(' | ')[1].startswith('pass'):
                self.assertRegex(line.split(' | ')[2], r'^\d+\.\d$')

    def test_typical_seconds_cover_exactly_the_registered_checks(self):
        self.assertEqual(runner.TYPICAL_SECONDS.keys(), runner.CHECKS.keys())

    def test_checks_start_longest_first_with_unknown_checks_at_the_front(self):
        checks = dict.fromkeys(('short', 'tie-b', 'new-b', 'long', 'tie-a', 'new-a'))
        seconds = {'short': 1, 'tie-b': 5, 'long': 10, 'tie-a': 5}
        with patch.object(runner, 'CHECKS', checks), patch.object(runner, 'TYPICAL_SECONDS', seconds):
            self.assertEqual(runner.check_order(), ['new-a', 'new-b', 'long', 'tie-a', 'tie-b', 'short'])

    def test_cli_help_and_unknown_arguments_do_not_start_work(self):
        for arguments, code in ((['--help'], 0), (['--unknown'], 2), (['drc'], 2)):
            output, errors = io.StringIO(), io.StringIO()
            from contextlib import redirect_stderr
            with self.subTest(arguments=arguments), patch.object(runner, 'job_budget') as budget, \
                    patch.object(runner, 'run_one') as check, redirect_stdout(output), redirect_stderr(errors):
                with self.assertRaises(SystemExit) as caught:
                    runner.run(arguments)
            self.assertEqual(caught.exception.code, code)
            self.assertIn('usage:', output.getvalue() + errors.getvalue())
            budget.assert_not_called()
            check.assert_not_called()
            result = run_with_cpu_limit([sys.executable, str(runner.ROOT/'checks/run_all.py'), *arguments],
                                        capture_output=True, text=True)
            self.assertEqual(result.returncode, code)
            self.assertIn('usage:', result.stdout + result.stderr)
            self.assertNotIn('Running ', result.stdout)

    def test_every_registered_native_check_without_tools_is_could_not_run(self):
        # full-tests is the pure Python suite, not a native-tool check.
        for name in runner.CHECKS:
            if name in ('full-tests', 'kit/inventory'):
                continue
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = runner.ROOT
                if name == 'sram/timing/samples':
                    # The child resolves the installed kit from its own checkout.
                    root = copytree(root, Path(directory)/'checkout', ignore=ignore_patterns(
                        '.*', 'build', 'logs', 'reviews', '__pycache__', '*.pyc'))
                    self.assertFalse((root/'build').exists())
                output = io.StringIO()
                environment = {**os.environ, 'PATH': '', 'ZPDK45_JOBS': '1',
                               'TOOLS_PREFIX': str(Path(directory)/'missing-tools')}
                codes = []

                def invoke(argv, **kwargs):
                    # Disable installed EDA Python extensions as well as binaries.
                    result = run_with_cpu_limit([argv[0], '-B', '-E', '-S', *argv[1:]], **kwargs)
                    codes.append(result.returncode)
                    return result

                with patch.dict(os.environ, environment, clear=True), \
                        patch.object(runner, 'ROOT', root), \
                        patch.object(runner, 'BUILD', Path(directory)), \
                        patch.object(runner.subprocess, 'run', side_effect=invoke), \
                        redirect_stdout(output):
                    row = runner.run_one(name, 1)
                self.assertEqual(codes, [2], output.getvalue())
                self.assertEqual(row['status'], 'could not run')
                self.assertIn(name+': could not run', output.getvalue())
                self.assertNotIn(name+': fail', output.getvalue())
                raw = json.loads((Path(directory)/(name+'.json')).read_text())
                self.assertEqual(runner.validate_result(raw, name, 2)['status'], 'could not run')
                self.assertIn('error', raw)
                if name == 'sram/timing/samples':
                    self.assertIn('build/pdk: missing installed kit', raw['error'])

    def test_liberty_requires_all_tools_before_reading_the_release(self):
        from checks.liberty import check

        tools = ('sta', 'ngspice')
        for missing in tools:
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                bin_dir = root/'bin'
                bin_dir.mkdir()
                for tool in tools:
                    if tool != missing:
                        (bin_dir/tool).touch(mode=0o700)
                work = root/'work'
                with patch.dict(os.environ, TOOLS_PREFIX=directory), \
                        patch.object(check, 'validate_release') as validate_release:
                    with self.assertRaisesRegex(FileNotFoundError, f'^missing prefix program: {missing}$'):
                        check.validate(work)
                    validate_release.assert_not_called()
                    (bin_dir/missing).touch(mode=0o700)
                    self.assertIs(check.validate(work), validate_release.return_value)
                    validate_release.assert_called_once_with(work, check.ROOT/'liberty', False)

    def test_schema_and_exit_controls(self):
        row=dict(name='drc',status='pass',counts={'rules':158},tool_versions={'klayout':'0.30.7'},wall_seconds=1.2)
        self.assertEqual(runner.validate_result(row,'drc',0),row)
        for key,value in [('name','wrong'),('status','unknown'),('counts',[]),('tool_versions',None),('wall_seconds',-1),('wall_seconds',float('nan')),('wall_seconds',float('inf')),('wall_seconds',True)]:
            bad=dict(row,**{key:value})
            with self.subTest(key=key),self.assertRaises(ValueError):runner.validate_result(bad,'drc',0)
        with self.assertRaises(ValueError):runner.validate_result(row,'drc',1)
        with self.assertRaises(ValueError):runner.validate_result(dict(row,status='fail'),'drc',0)

    def test_stale_result_cannot_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            out=Path(directory)
            (out/'drc.json').write_text(json.dumps(dict(name='drc',status='pass')))
            output = io.StringIO()
            with patch.object(runner,'BUILD',out),patch.object(runner.subprocess,'run',return_value=SimpleNamespace(returncode=1,stdout='',stderr='')), redirect_stdout(output):
                self.assertEqual(runner.run_one('drc')['status'],'could not run')
                self.assertFalse((out/'drc.json').exists())
            self.assertIn('drc: could not run', output.getvalue())

    def test_all_exit_statuses_and_result_errors(self):
        good=dict(name='drc',status='pass',counts={'rules':158},tool_versions={},wall_seconds=1.2)
        reason='simulator timeout in named-case'
        cases=[(0, good, 'pass'), (1, dict(good,status='fail'), 'fail'),
               (2, dict(good,status='fail',error=reason), 'could not run'),
               (2, dict(good,status='could not run',error=reason), 'could not run'),
               (3, good, 'could not run'), (-9, good, 'could not run'),
               (0, None, 'could not run'), (1, None, 'could not run'),
               (2, None, 'could not run'), (0, '{bad json', 'could not run'),
               (0, dict(good,status='fail'), 'could not run'),
               (1, good, 'could not run'), (2, good, 'could not run'),
               (0, dict(good,counts=[]), 'could not run')]
        for code,payload,status in cases:
            with self.subTest(code=code,payload=payload), tempfile.TemporaryDirectory() as directory:
                out=Path(directory)
                def process(argv, **kwargs):
                    if payload is not None:
                        (out/'drc.json').write_text(payload if isinstance(payload,str) else json.dumps(payload))
                    return SimpleNamespace(returncode=code,stdout='',stderr='')
                output=io.StringIO()
                with patch.object(runner,'BUILD',out), \
                     patch.object(runner.subprocess,'run',side_effect=process), redirect_stdout(output):
                    row=runner.run_one('drc')
                self.assertEqual(row['status'],status)
                self.assertEqual(runner.exit_code([row]),int(status!='pass'))
                self.assertIn('drc: '+status,output.getvalue())
                table=runner.render([row],1,1)
                self.assertIn('| '+status+' |',table)
                if code==2 and payload and payload.get('error'):
                    self.assertIn(reason,output.getvalue())
                    self.assertIn(reason,table)
                if code not in (0,1,2):
                    self.assertIn('exit status '+str(code),row['error'])

    def test_missing_script_is_could_not_run(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(runner,'ROOT',Path(directory)), \
             patch.object(runner,'BUILD',Path(directory)), \
             patch.object(runner.subprocess,'run') as process, redirect_stdout(output):
            row=runner.run_one('drc')
        self.assertEqual(row['status'],'could not run')
        self.assertIn('script is missing',row['error'])
        process.assert_not_called()
        self.assertIn('drc: could not run', output.getvalue())

    def test_unstarted_checks_are_not_run_and_fail_aggregate(self):
        for unregistered, missing, reason in (
            (['checks/new/check.py'], [], 'Check script is unregistered'),
            ([], ['checks/models/tt_targets.py'], 'Registered child script is missing'),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'docs').mkdir()
                output = io.StringIO()
                with patch.object(runner, 'ROOT', root), \
                     patch.object(runner, 'BUILD', root / 'build/checks'), \
                     patch.object(runner, 'CHECKS', {}), \
                     patch.object(runner, 'unregistered', return_value=unregistered), \
                     patch.object(runner, 'missing_children', return_value=missing), \
                     patch.object(runner.os, 'environ', dict(runner.os.environ)), \
                     patch.object(runner, 'run_one') as process, redirect_stdout(output):
                    self.assertEqual(runner.run([]), 1)
                process.assert_not_called()
                row, = json.loads((root / 'build/checks/results.json').read_text())['results']
                self.assertEqual(row['status'], 'not run')
                self.assertEqual(row['error'], reason)
                self.assertIn(row['name'] + ': not run: ' + reason, output.getvalue())
                table = (root / 'docs/status.md').read_text()
                self.assertIn('| not run |', table)
                self.assertIn(reason, table)

    def test_many_errors_have_short_reason_and_complete_log(self):
        errors = [f'failure {index}: deliberate library | defect' for index in range(400)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out = root / 'drc.json'
            def check(work):
                raise common.CheckFailure(errors, {'completed': 400}, {})
            with patch.object(common, 'BUILD', root), \
                 patch('sys.argv', ['check', '--out', str(out)]), redirect_stdout(io.StringIO()):
                self.assertEqual(common.main('drc', check), 1)
            row = json.loads(out.read_text())
            reason = errors[0] + '; 399 further errors; see build/checks/drc/error.log'
            self.assertEqual(row['error'], reason)
            log = (root / 'drc/error.log').read_text()
            for error in errors:
                self.assertIn(error, log)
            table = runner.render([row], 1, 1)
            self.assertIn(reason.replace('|', '\\|'), table)
            self.assertNotIn(errors[1], table)
            self.assertLess(len(table), 1000)

    def test_multiline_child_reason_is_shortened_in_table(self):
        errors = ['first | fault', '', 'second fault', 'third fault']
        row = dict(name='models/grid', status='could not run', counts={}, error='\n'.join(errors))
        table = runner.render([row], 1, 1)
        self.assertIn('first \\| fault; 2 further errors; see build/checks/models/grid.log', table)
        self.assertNotIn('second fault', table)
        self.assertNotIn('third fault', table)
        self.assertEqual(runner.summary(row), 'models/grid: could not run: first | fault; 2 further errors')

    def test_single_error_summary_has_no_further_errors(self):
        self.assertEqual(common.error_summary('  one\t fault \n\n'), 'one fault')
        self.assertEqual(common.error_summary(' \n'), '')

    def test_every_check_uses_runner_interpreter(self):
        for name in runner.CHECKS:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                def process(argv, **kwargs):
                    common.write_json(argv[-1],dict(name=name,status='pass',counts={},
                        tool_versions={},wall_seconds=0))
                    return SimpleNamespace(returncode=0,stdout='',stderr='')
                with patch.object(runner,'BUILD',Path(directory)), \
                     patch.object(runner.subprocess,'run',side_effect=process) as run, \
                     redirect_stdout(output := io.StringIO()):
                    self.assertEqual(runner.run_one(name)['status'],'pass')
                self.assertEqual(run.call_args.args[0][0],runner.sys.executable)
                self.assertIn(name+': pass', output.getvalue())

    def test_common_check_outcomes_preserve_reason_and_counts(self):
        cases=[(None,0,'pass'), (AssertionError('kit defect'),1,'fail'),
               (common.CheckFailure(['matrix defect'], {'completed': 2}, {'tool': 'pinned'},
                                    measurements={'peak_process_rss_kib': 3}), 1, 'fail'),
               (FileNotFoundError('missing tool'),2,'could not run'),
               (TimeoutError('time limit'),2,'could not run'),
               (ValueError('checker defect'),2,'could not run')]
        for error,code,status in cases:
            with self.subTest(error=error), tempfile.TemporaryDirectory() as directory:
                out=Path(directory)/'out.json'
                def check(work):
                    if error is not None: raise error
                    return dict(counts={'completed':2},tool_versions={'tool':'pinned'})
                with patch.object(common,'BUILD',Path(directory)), \
                     patch('sys.argv',['check','--out',str(out)]), redirect_stdout(io.StringIO()):
                    self.assertEqual(common.main('fixture',check),code)
                row=json.loads(out.read_text())
                self.assertEqual(row['status'],status)
                runner.validate_result(row,'fixture',code)
                if error is not None: self.assertIn(str(error),row['error'])
                if error is None or isinstance(error,common.CheckFailure):
                    self.assertEqual(row['counts'],{'completed':2})
                if isinstance(error, common.CheckFailure):
                    self.assertEqual(row['measurements'], {'peak_process_rss_kib': 3})

    def test_table_key_numbers_ignore_digital_check_measurements(self):
        for name in ('digital/counter', 'digital/divider', 'digital/fracn'):
            row = dict(name=name, status='pass', counts={'routing_violations': 0})
            first = dict(row, measurements={'check_stage_wall_seconds': {'lvs': 70},
                                            'peak_process_rss_kib': 577332})
            second = dict(row, measurements={'check_stage_wall_seconds': {'lvs': 73},
                                             'peak_process_rss_kib': 578122})
            self.assertEqual(runner.render([first], 100, 2), runner.render([second], 100, 2))
            self.assertEqual(runner.display_counts(first), {'routing violations': 0})

    def test_table_labels_passes_with_nonzero_known_counts(self):
        cases = (
            ('target misses', 'pass', {'targets_met': 52, 'known_target_misses': 4},
             'pass (known failures listed)', 'targets met: 52; known target misses: 4'),
            ('known failures', 'pass', {'known_failures': 11},
             'pass (known failures listed)', 'known failures: 11'),
            ('zero count', 'pass', {'known_failures': 0}, 'pass', 'known failures: 0'),
            ('other count', 'pass', {'unknown_failures': 2}, 'pass', 'unknown failures: 2'),
            ('failed check', 'fail', {'known_failures': 11}, 'fail', 'known failures: 11'),
        )
        rows = [dict(name=name, status=status, counts=counts, wall_seconds=1.2)
                for name, status, counts, _, _ in cases]
        table = runner.render(rows, 10, 6)
        for name, _, _, result, numbers in cases:
            with self.subTest(name=name):
                self.assertIn(f'| {name} | {result} | 1.2 | {numbers} |', table.splitlines())
        self.assertIn('10.0 seconds', table)
