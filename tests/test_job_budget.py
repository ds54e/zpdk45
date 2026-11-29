# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Shared process limits, refusal controls and scheduler accounting."""
from concurrent.futures import Future
from contextlib import ExitStack, redirect_stdout
import io
import json
from multiprocessing.util import Finalize
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from checks import common, run_all
from tests import run_tests
from tests.hvt_fit_fixture import assert_detached_tree_reaped, assert_reaped, detached_sleeping_tree
from tests.job_budget_guard import fixed_limits


BUDGETS = {1: (1, 1), 2: (1, 2), 3: (1, 3), 4: (2, 2),
           5: (2, 2), 6: (3, 2), 7: (3, 2), 8: (4, 2),
           9: (4, 2), 10: (4, 2), 11: (4, 2), 12: (4, 3),
           64: (4, 16)}
INVALID = ('', '0', '-1', 'abc', '1.5', '65', ' 2', '2 ', '+2',
           '1e1', '٢', '9' * 5000)


class StandInExecutor:
    """Execute synchronously while recording reserved process capacity."""
    def __init__(self, *, max_workers, **options):
        self.capacity = max_workers
        self.calls = []
        self._processes = {}
        self._executor_manager_thread = None
        self.shutdown_options = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def map(self, function, *iterables):
        for args in zip(*iterables):
            self.calls.append(args)
            yield function(*args)

    def submit(self, function, *args):
        self.calls.append(args)
        result = Future()
        result.set_result(function(*args))
        return result

    def shutdown(self, *, wait, cancel_futures):
        self.shutdown_options = wait, cancel_futures


def sleeping_job(group, mode):
    def hang():
        subprocess.run(detached_sleeping_tree(root/'tree'), check=True)

    (name, index, _), = group
    root = Path(os.environ['FIXTURE_JOB_DIRECTORY'])
    if name in ('last-job', 'shutdown-job'):
        (root/'child-pid').write_text(str(os.getpid()))
        if name == 'last-job':
            hang()
        else:
            Finalize(None, hang, exitpriority=0)
    return [dict(test=name, shard=index, status='pass', wall_seconds=0)]


class JobBudgetTests(unittest.TestCase):
    def test_explicit_and_division(self):
        for budget, expected in BUDGETS.items():
            with self.subTest(budget=budget), patch.dict(os.environ, ZPDK45_JOBS=str(budget)):
                self.assertEqual(common.job_budget(), budget)
                self.assertEqual(run_all.division(budget), expected)
                self.assertLessEqual(expected[0] * expected[1], budget)
        with patch.dict(os.environ, ZPDK45_JOBS='007'):
            self.assertEqual(common.job_budget(), 7)

    def test_available_processors_and_fallback(self):
        with patch.dict(os.environ):
            os.environ.pop('ZPDK45_JOBS', None)
            for available in (1, 2, 6, 12, 64):
                with patch.object(common.os, 'sched_getaffinity', return_value=set(range(available)), create=True):
                    self.assertEqual(common.job_budget(), min(12, available))
            for error in (AttributeError, OSError):
                with patch.object(common.os, 'sched_getaffinity', side_effect=error, create=True):
                    for available, expected in ((None, 1), (2, 2), (64, 12)):
                        with patch.object(common.os, 'cpu_count', return_value=available):
                            self.assertEqual(common.job_budget(), expected)

    def test_invalid_before_work(self):
        for value in INVALID:
            with self.subTest(value=value[:20]), patch.dict(os.environ, ZPDK45_JOBS=value), \
                 patch.object(run_all, 'ThreadPoolExecutor') as native, \
                 patch.object(run_tests, 'ProcessPoolExecutor') as pure, \
                 patch.object(run_tests, 'plan') as plan, \
                 patch('sys.argv', ['run_tests.py', '--mode', 'fast']):
                for entry in (common.job_budget, lambda: run_all.run([]), run_tests.run):
                    with self.assertRaisesRegex(ValueError, 'ZPDK45_JOBS'):
                        entry()
                native.assert_not_called()
                pure.assert_not_called()
                plan.assert_not_called()
                with patch('sys.argv', ['check.py', '--out', 'unused.json']):
                    callback = unittest.mock.Mock()
                    with self.assertRaisesRegex(ValueError, 'ZPDK45_JOBS'):
                        common.main('unused', callback)
                    callback.assert_not_called()

    def test_aggregate_capacity_and_report(self):
        for budget, expected in BUDGETS.items():
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
                root = Path(directory)
                (root/'docs').mkdir()
                executor = StandInExecutor(max_workers=expected[0])
                stack.enter_context(patch.dict(os.environ, ZPDK45_JOBS=str(budget)))
                stack.enter_context(patch.object(run_all, 'ROOT', root))
                stack.enter_context(patch.object(run_all, 'BUILD', root/'results'))
                factory = stack.enter_context(patch.object(run_all, 'ThreadPoolExecutor', return_value=executor))
                stack.enter_context(patch.object(run_all, 'unregistered', return_value=[]))
                stack.enter_context(patch.object(run_all, 'missing_children', return_value=[]))
                stack.enter_context(patch.object(run_all, 'run_one', side_effect=lambda name, jobs, store:
                    dict(name=name, status='pass', counts={})))
                seconds = 3600 if budget == 1 else 3601
                stack.enter_context(patch.object(run_all.time, 'monotonic', side_effect=[0, seconds]))
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(run_all.run([]), 0)  # Elapsed time does not decide the verdict.
                factory.assert_called_once_with(max_workers=expected[0])
                self.assertEqual([name for name, _, _ in executor.calls], run_all.check_order())
                self.assertEqual({jobs for _, jobs, _ in executor.calls}, {expected[1]})
                self.assertLessEqual(executor.capacity * max(jobs for _, jobs, _ in executor.calls), budget)
                page = (root/'results/status.md').read_text()
                self.assertIn(f'{seconds:.1f} seconds; process budget: {budget}', page)
                self.assertNotIn('Run time budget', page)
                record = json.loads((root/'results/results.json').read_text())
                self.assertEqual(record['process_budget'], budget)
                self.assertEqual(record['wall_seconds'], seconds)
                self.assertEqual(record['schema_version'], run_all.RESULTS_SCHEMA_VERSION)
                self.assertEqual(record['exit_code'], 0)
                self.assertNotIn('budget_seconds', record)
                self.assertNotIn('over_budget', record)
                self.assertIn(f'Wall time: {seconds:.1f} seconds', output.getvalue())
                self.assertNotIn('exceeded', output.getvalue())

    def test_child_environment_uses_share(self):
        for budget, (_, share) in BUDGETS.items():
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory:
                out = Path(directory)
                def child(argv, **kwargs):
                    self.assertEqual(kwargs['env']['ZPDK45_JOBS'], str(share))
                    self.assertEqual(kwargs['timeout'], run_all.section_timeout('drc', share))
                    common.write_json(out/'drc.json', dict(name='drc', status='pass', counts={},
                        tool_versions={}, wall_seconds=0))
                    return 0
                with patch.dict(os.environ, ZPDK45_JOBS=str(budget)), \
                     patch.object(run_all, 'BUILD', out), patch.object(run_all, 'launch_check', side_effect=child), \
                     redirect_stdout(io.StringIO()):
                    self.assertEqual(run_all.run_one('drc', share)['status'], 'pass')

    def test_pure_capacity(self):
        release = 'test_sram_liberty_release.SramLibertyRelease'
        evidence = 'test_sram_liberty_release.SramMeasuredEvidence'
        release_jobs = [(f'{release}.test_{name}', 0, 1) for name in ('first', 'second')]
        evidence_jobs = [(f'{evidence}.test_{name}', 0, 1) for name in ('first', 'second')]
        sharded, = run_tests.SHARDED
        shards = [(sharded, index, 4) for index in range(4)]
        other = ('example', 0, 1)
        jobs = [release_jobs[0], shards[0], evidence_jobs[0], release_jobs[1],
                *shards[1:], evidence_jobs[1], other]
        groups = [release_jobs, [shards[0]], evidence_jobs, *[[job] for job in shards[1:]], [other]]

        def execute_group(group, mode):
            return [dict(test=name, shard=index, status='pass', wall_seconds=0)
                    for name, index, _ in group]

        for budget in BUDGETS:
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
                root = Path(directory)
                executor = StandInExecutor(max_workers=min(4, budget))
                stack.enter_context(patch.dict(os.environ, ZPDK45_JOBS=str(budget)))
                stack.enter_context(patch.object(run_tests, 'ROOT', root))
                stack.enter_context(patch('sys.argv', ['run_tests.py', '--mode', 'fast']))
                stack.enter_context(patch.object(run_tests, 'plan', return_value=jobs))
                stack.enter_context(patch.object(run_tests, 'execute_group', side_effect=execute_group))
                factory = stack.enter_context(patch.object(run_tests, 'ProcessPoolExecutor', return_value=executor))
                collect = stack.enter_context(patch.object(run_tests, 'collect_jobs', wraps=run_tests.collect_jobs))
                stack.enter_context(patch.object(run_tests.time, 'monotonic', side_effect=[0, 400]))
                stack.enter_context(patch.object(run_tests.tempfile, 'tempdir', run_tests.tempfile.tempdir))
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(run_tests.run(), 0)
                factory.assert_called_once_with(max_workers=min(4, budget),
                                                mp_context=run_tests.multiprocessing.get_context('fork'),
                                                initializer=run_tests.enable_child_reaping)
                collect.assert_called_once_with('fast', jobs, min(4, budget),
                                                run_tests.progress_timeout('fast', min(4, budget)))
                self.assertEqual(executor.shutdown_options, (False, False))
                self.assertLessEqual(executor.capacity, budget)
                self.assertEqual(executor.calls, [(group, 'fast') for group in groups])
                record = json.loads((root/'build/tests-fast.json').read_text())
                self.assertEqual(record['counts'], dict(tests=6, processes=min(4, budget), failed_jobs=0))
                self.assertCountEqual([(row['test'], row['shard']) for row in record['tests']],
                                      [(name, index) for name, index, _ in jobs])

    def test_completed_fast_verdicts_across_old_boundary(self):
        job = ('fixture', 0, 1)
        for status in ('pass', 'fail'):
            class Verdict(unittest.TestCase):
                def runTest(self):
                    self.assertEqual(status, 'pass', 'deliberate measured failure')

            with patch.object(unittest.defaultTestLoader, 'loadTestsFromName',
                              return_value=unittest.TestSuite([Verdict()])):
                row = run_tests.execute(job, 'fast')
            self.assertEqual(row['status'], status)
            for elapsed in (299, 301):
                with (self.subTest(status=status, elapsed=elapsed), tempfile.TemporaryDirectory() as directory,
                      patch.dict(os.environ, ZPDK45_JOBS='2'),
                      patch.object(run_tests, 'ROOT', Path(directory)),
                      patch('sys.argv', ['run_tests.py', '--mode', 'fast']),
                      patch.object(run_tests, 'plan', return_value=[job]),
                      patch.object(run_tests, 'execute_group', return_value=[row]),
                      patch.object(run_tests, 'ProcessPoolExecutor', StandInExecutor),
                      patch.object(run_tests.tempfile, 'tempdir', run_tests.tempfile.tempdir),
                      patch.object(run_tests, 'time') as clock,
                      redirect_stdout(io.StringIO()) as output):
                    clock.monotonic.side_effect = [0, elapsed]
                    self.assertEqual(run_tests.run(), int(status == 'fail'))
                    record = json.loads((Path(directory)/'build/tests-fast.json').read_bytes())
                    self.assertEqual(record['wall_seconds'], elapsed)
                    self.assertEqual(record['tests'], [row])
                    self.assertIn(f'fast: {status}; {elapsed:.3f} seconds', output.getvalue())
                    self.assertNotIn('exceeded', output.getvalue())

    def test_live_workers_stop_for_last_job_and_shutdown_in_both_modes(self):
        for mode in ('fast', 'full'):
            self.assertGreaterEqual(run_tests.progress_timeout(mode, 2), 1800)
            for job in ('last-job', 'shutdown-job'):
                with (self.subTest(mode=mode, job=job), tempfile.TemporaryDirectory() as directory,
                      patch.dict(os.environ, ZPDK45_JOBS='2', FIXTURE_JOB_DIRECTORY=directory),
                      patch.object(run_tests, 'ROOT', Path(directory)),
                      patch('sys.argv', ['run_tests.py', '--mode', mode]),
                      patch.object(run_tests, 'plan', return_value=[('first-job', 0, 1), (job, 0, 1)]),
                      patch.object(run_tests, 'execute_group', sleeping_job),
                      patch.dict(run_tests.LONGEST_GROUP_SECONDS, {mode: 0.5}),
                      patch.object(run_tests.tempfile, 'tempdir', run_tests.tempfile.tempdir),
                      patch.object(run_tests, 'collect_jobs', wraps=run_tests.collect_jobs) as collect,
                      redirect_stdout(io.StringIO()) as output):
                    self.assertEqual(run_tests.run(), 1)
                    collect.assert_called_once_with(mode, [('first-job', 0, 1), (job, 0, 1)], 2, 1.5)
                    root = Path(directory)
                    result = json.loads((root/f'build/tests-{mode}.json').read_bytes())
                    self.assertEqual(result['status'], 'fail')
                    rows = {row['test']: row for row in result['tests']}
                    self.assertEqual(rows['first-job']['status'], 'pass')
                    self.assertIn('hung', result['error'])
                    if job == 'last-job':
                        self.assertEqual(rows[job]['status'], 'fail')
                        self.assertIn('Outstanding jobs: last-job [0]', output.getvalue())
                    else:
                        self.assertEqual(rows[job]['status'], 'pass')
                        self.assertIn('hung during shutdown', output.getvalue())
                    assert_reaped(self, int((root/'child-pid').read_text()))
                    assert_detached_tree_reaped(self, root/'tree')

    def test_no_fixed_sizes_in_checks(self):
        for path in (common.ROOT/'checks').rglob('*.py'):
            filename = path.relative_to(common.ROOT).as_posix()
            with self.subTest(path=filename):
                self.assertEqual(fixed_limits(path.read_text(), filename), [])

    def test_fixed_size_negative_controls(self):
        controls = [
            'ThreadPoolExecutor(max_workers=4)', 'ProcessPoolExecutor(4)',
            'multiprocessing.Pool(processes=4)', 'ThreadPool(4)',
            'from concurrent.futures import ThreadPoolExecutor as TPE\nTPE(4)',
            'import concurrent.futures as cf\ncf.ThreadPoolExecutor(4)',
            'from multiprocessing.pool import ThreadPool as TP\nTP(4)',
            'from multiprocessing import Pool as P\nP(processes=4)',
            'n = 4\nPool(n)', 'n: int = 4\nPool(n)',
            'n, other = 4, value\nPool(n)', 'Pool(n := 4)',
            'n = (size := 4)\nPool(size)',
            'n = mystery()\nPool(n)', 'Pool()',
            'runner.batch(cases, 4)', 'batch(cases, jobs=4)',
            "ThreadPoolExecutor(max_workers=int(os.environ.get('SAMPLE_LIMIT','4')))",
            "parser.add_argument('--jobs', default=4)",
            "command(['tool', '--jobs', '4'])", "command(['tool', '--jobs=4'])",
            "command(['tool', f'--jobs=4'])", "command(['tool', '--jobs', str(4)])",
            "command(['tool', '-j4'])", "command(['make', '-j', '4'])",
            "command(['make', '-j'])", "subprocess.run('make -j4', shell=True)",
            "command(['tool', f'-j{4}'])", "command(['tool', f'--jobs={4}'])",
            'def f(jobs=4): pass', 'def f(*, processes=4): pass',
            'def f(n=4):\n    Pool(n)',
            'from threading import Thread as T\nfor item in items: T(target=f).start()',
            'import threading as th\n[th.Thread(target=f).start() for item in items]',
            'for item in items: threading.Thread(target=f).start()',
            'for item in items: subprocess.Popen(command)',
            '[subprocess.Popen(command) for item in items]',
            'from subprocess import Popen as P\nwhile pending: P(command)',
            'def f(jobs):\n    jobs = 4\n    Pool(jobs)',
            'def f(jobs):\n    for jobs in values: Pool(jobs)',
            'n = job_budget()\nfor n in values: Pool(n)',
            'command(["sh", "-c", "make -j4"])',
            # A same-named binding in another scope cannot approve a limit.
            'def f():\n    n = job_budget()\ndef g():\n    Pool(n)',
        ]
        controls += [f'ThreadPoolExecutor(max_workers={expression})' for expression in (
            'min(4, n)', 'max(1, 4)', '2+2', 'os.cpu_count() or 4',
            '4 if x else 2', '4.0', 'min(4, job_budget())')]
        controls += [f'n = {expression}\nPool(n)' for expression in (
            'min(4, job_budget())', 'max(1, 4)', '2+2', 'os.cpu_count() or 4',
            '4 if x else 2', '4.0')]
        for source in controls:
            with self.subTest(source=source):
                self.assertTrue(fixed_limits('from checks.common import job_budget\n' + source))

    def test_budget_source_positive_controls(self):
        imports = 'from checks.common import job_budget\n'
        controls = [
            'ThreadPoolExecutor(max_workers=job_budget())',
            'from checks.common import job_budget as budget\nThreadPool(budget())',
            'import checks.common as common\nPool(common.job_budget())',
            'import checks.common\nPool(checks.common.job_budget())',
            'from concurrent.futures import ThreadPoolExecutor as TPE\nTPE(job_budget())',
            'def f(jobs):\n    ThreadPoolExecutor(max_workers=jobs)',
            'def f(processes):\n    ProcessPoolExecutor(processes)',
            'def f(jobs):\n    runner.batch(cases, jobs)',
            'def f(jobs):\n    batch(cases, jobs=jobs)',
            'def f(*, jobs=job_budget()):\n    Pool(jobs)',
            'processes = job_budget()\nThreadPoolExecutor(max_workers=processes)',
            'n: int = job_budget()\nPool(n)',
            'n, other = job_budget(), value\nPool(n)',
            'Pool(n := job_budget())',
            'n = job_budget()\nshare = n\nPool(share)',
            'budget = job_budget()\nparser.add_argument("--jobs", default=budget)',
            'budget = job_budget()\nparser.add_argument("--jobs", default=budget)\n'
            'args = parser.parse_args()\nargs.jobs = min(args.jobs, budget)\n'
            'runner.batch(cases, args.jobs)',
            'budget = job_budget()\nconcurrent, per_check = division(budget)\n'
            'ThreadPoolExecutor(max_workers=concurrent)',
            "command(['tool', '--jobs', str(job_budget())])",
            "command(['tool', f'--jobs={job_budget()}'])",
            "command(['make', '-j', str(job_budget())])",
            "command(['make', f'-j{job_budget()}'])",
            'def f(jobs):\n    command(["tool", "--jobs", str(jobs)])',
            # The existing CPU measurement launches once, then polls that child.
            'with subprocess.Popen(command) as child:\n    while pending: poll(child)',
        ]
        for source in controls:
            with self.subTest(source=source):
                self.assertEqual(fixed_limits(imports + source, 'checks/run_all.py'), [])
