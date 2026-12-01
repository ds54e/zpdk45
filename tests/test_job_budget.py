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
from textwrap import dedent
import unittest
from unittest.mock import patch

from checks import common, run_all
from tests import run_tests
from tests.hvt_fit_fixture import assert_detached_tree_reaped, assert_reaped, detached_sleeping_tree
from tests.job_budget_guard import fixed_limits


BUDGETS = (*range(1, 13), 16, 20, 64)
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
        for budget in BUDGETS:
            with self.subTest(budget=budget), patch.dict(os.environ, ZPDK45_JOBS=str(budget)):
                self.assertEqual(common.job_budget(), budget)
                self.assertEqual(run_all.division(budget), min(12, budget))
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

    def test_elastic_file_validation(self):
        def to_json(granted, maximum):
            return json.dumps(dict(granted=granted, max=maximum))

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, ZPDK45_JOBS='2'):
            path = Path(directory)/'grant.json'
            os.environ.pop(common.ELASTIC_SLOTS_ENV, None)
            self.assertEqual(common.elastic_job_ceiling(), 2)
            self.assertEqual(common.elastic_slot_reader(2, 2)(), 2)
            os.environ[common.ELASTIC_SLOTS_ENV] = str(path)
            reader = common.elastic_slot_reader(2, 12)
            invalid = ('{', '[]', '{"granted": 2}', '{"max": 12}', to_json(True, 12), to_json(2, True),
                       to_json(2.0, 12), to_json(2, '12'), to_json(1, 12), to_json(13, 12),
                       to_json(2, 65), to_json(2, 1))
            for raw in invalid:
                with self.subTest(raw=raw):
                    path.write_text(raw)
                    for read in (common.elastic_job_ceiling, reader):
                        with self.assertRaisesRegex(ValueError, common.ELASTIC_SLOTS_ENV):
                            read()
            path.write_bytes(b'\xff')
            with self.assertRaises(ValueError):
                reader()

            path.write_text(to_json(6, 12))
            self.assertEqual(common.elastic_job_ceiling(), 12)
            self.assertEqual(reader(), 6)
            path.write_text(to_json(12, 12))
            self.assertEqual(reader(), 12)
            for slots, maximum in ((11, 12), (12, 13)):
                path.write_text(to_json(slots, maximum))
                with self.assertRaises(ValueError):
                    reader()
            target = path.rename(path.with_name('target.json'))
            for destination in (target, target.with_name('missing.json')):
                path.symlink_to(destination)
                for read in (common.elastic_job_ceiling, reader):
                    with self.assertRaises(ValueError):
                        read()
                path.unlink()
            with self.assertRaises(ValueError):
                reader()

    def test_directory_grant_refusals_close_the_descriptor(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {'ZPDK45_JOBS': '2', common.ELASTIC_SLOTS_ENV: directory}):
            for read in (common.elastic_job_ceiling, common.elastic_slot_reader(2, 12)):
                with self.subTest(api=read.__name__):
                    before = len(os.listdir('/proc/self/fd'))
                    for _ in range(8):
                        with self.assertRaisesRegex(ValueError, common.ELASTIC_SLOTS_ENV):
                            read()
                    self.assertEqual(len(os.listdir('/proc/self/fd')), before)

    def test_aggregate_capacity_and_report(self):
        for budget in BUDGETS:
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
                root = Path(directory)
                (root/'docs').mkdir()
                executor = StandInExecutor(max_workers=min(12, budget))
                stack.enter_context(patch.dict(os.environ, ZPDK45_JOBS=str(budget)))
                stack.enter_context(patch.object(run_all, 'ROOT', root))
                stack.enter_context(patch.object(run_all, 'BUILD', root/'results'))
                factory = stack.enter_context(patch.object(run_all, 'ThreadPoolExecutor', return_value=executor))
                stack.enter_context(patch.object(run_all, 'unregistered', return_value=[]))
                stack.enter_context(patch.object(run_all, 'missing_children', return_value=[]))
                stack.enter_context(patch.object(run_all, 'run_one', side_effect=lambda name, jobs, store, **kwargs:
                    dict(name=name, status='pass', counts={})))
                seconds = 3600 if budget == 1 else 3601
                stack.enter_context(patch.object(run_all.time, 'monotonic', side_effect=[0, seconds]))
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(run_all.run([]), 0)  # Elapsed time does not decide the verdict.
                factory.assert_called_once_with(max_workers=min(12, budget))
                self.assertCountEqual([name for name, _, _ in executor.calls], list(run_all.CHECKS))
                self.assertEqual({name: jobs for name, jobs, _ in executor.calls},
                                 {name: run_all.check_share(name, budget) for name in run_all.CHECKS})
                page = (root/'results/status.md').read_text()
                self.assertIn(f'{seconds:.1f} seconds; process budget: {budget}', page)
                self.assertNotIn('Run time budget', page)
                record = json.loads((root/'results/results.json').read_text())
                self.assertEqual([row['name'] for row in record['results']], run_all.check_order())
                self.assertEqual(record['process_budget'], budget)
                self.assertEqual(record['wall_seconds'], seconds)
                self.assertEqual(record['schema_version'], run_all.RESULTS_SCHEMA_VERSION)
                self.assertEqual(record['exit_code'], 0)
                self.assertNotIn('budget_seconds', record)
                self.assertNotIn('over_budget', record)
                self.assertIn(f'Wall time: {seconds:.1f} seconds', output.getvalue())
                self.assertNotIn('exceeded', output.getvalue())

    def test_reserves_slots_until_each_check_completes(self):
        testcase = self

        class TrackingExecutor(StandInExecutor):
            def __init__(self, *, max_workers):
                super().__init__(max_workers=max_workers)
                self.active = {}
                self.peak = 0
                self.peak_checks = 0
                self.mixed_shares = False

            def submit(self, function, name, share, store):
                available = budget - sum(self.active.values())
                submitted = {submitted_name for submitted_name, _ in self.calls}
                longest = next((waiting for waiting, slots in shares.items()
                                if waiting not in submitted and slots <= available), None)
                testcase.assertEqual(name, longest)
                testcase.assertEqual(share, shares[name])
                result = Future()
                self.active[result] = share
                self.calls.append((name, share))
                self.peak = max(self.peak, sum(self.active.values()))
                self.peak_checks = max(self.peak_checks, len(self.active))
                self.mixed_shares |= len(set(self.active.values())) > 1
                return result

        def complete_one(active, *, return_when):
            self.assertEqual(active, executor.active)
            result = next(iter(executor.active))
            result.set_result(executor.active.pop(result))
            return {result}, set(executor.active)

        light = [f'light-{index}' for index in range(64)]
        names = ('sram/timing', 'full-tests', 'liberty', 'pcells', 'pex/complete', *light)
        for budget, expected in (
                (1, (1, 1, 1, 1, 1)), (2, (1, 1, 1, 1, 1)), (4, (2, 2, 1, 2, 2)),
                (8, (3, 2, 1, 2, 2)), (12, (4, 4, 2, 2, 6)),
                (16, (5, 6, 3, 2, 6)), (20, (5, 6, 3, 2, 6)), (64, (5, 6, 3, 2, 6))):
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory:
                executor = TrackingExecutor(max_workers=budget)
                shares = dict(zip(names, (*expected, *([1] * len(light))), strict=True))
                with (patch.object(run_all, 'BUILD', Path(directory)),
                      patch.object(run_all, 'check_order', return_value=names),
                      patch.object(run_all, 'ThreadPoolExecutor', return_value=executor),
                      patch.object(run_all, 'wait', side_effect=complete_one)):
                    self.assertEqual(run_all.run_checks(budget), list(shares.values()))
                self.assertLessEqual(executor.peak, budget)
                if budget <= 12:
                    self.assertEqual(executor.peak, budget)
                self.assertEqual(executor.peak_checks, min(12, budget))
                self.assertCountEqual(executor.calls, shares.items())
                if budget >= 8:
                    self.assertTrue(executor.mixed_shares)

    def test_elastic_grants_reserve_slots_for_the_pending_core_dependency(self):
        timing, core, functional = 'sram/timing', 'sram/core', 'sram/functional'
        names = (timing, core, *(f'light-{index}' for index in range(10)), functional)
        for budget in (1, 2, 4, 8, 12, 16, 20, 64):
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory:
                shares = {name: run_all.check_share(name, budget) for name in names}
                scheduled = {}
                completed = set()
                observed = []
                previous = shares[timing]
                sole_pending = []

                def submit(check, name, share, store):
                    self.assertEqual(share, shares[name])
                    if name == timing:
                        path = check.keywords['elastic_slots']
                        self.assertEqual(path.parent, Path(store))
                        self.assertEqual(json.loads(path.read_text()), dict(granted=share, max=budget))
                    future = Future()
                    scheduled[name] = future, check, (name, share, store)
                    return future

                def complete_one(active, *, return_when):
                    nonlocal previous
                    pending = shares.keys() - scheduled.keys()
                    running = {name: future for name, (future, _, _) in scheduled.items() if future in active}
                    self.assertLessEqual(sum(active.values()), budget)
                    if timing in running:
                        others = sum(shares[name] for name in running if name != timing)
                        expected = max(previous, budget - others - sum(shares[name] for name in pending))
                        actual = active[running[timing]]
                        self.assertEqual(actual, expected)
                        if actual > previous:
                            self.assertGreaterEqual(budget - sum(active.values()),
                                                    sum(shares[name] for name in pending))
                        if pending == {functional}:
                            sole_pending.append(actual)
                        previous = actual
                        observed.append(actual)
                        _, check, _ = scheduled[timing]
                        self.assertEqual(json.loads(check.keywords['elastic_slots'].read_text()),
                                         dict(granted=actual, max=budget))
                    # Finish the other checks first when they fit, with the
                    # core export before its dependent consumes it.
                    name = next((name for name in running if name != timing), timing)
                    future, check, args = scheduled[name]
                    future.set_result(check(*args))
                    completed.add(name)
                    return {future}, active.keys() - {future}

                def run_one(name, share, store, **kwargs):
                    if name == functional:
                        self.assertIn(core, completed)
                    return name

                with (patch.object(run_all, 'BUILD', Path(directory)),
                      patch.object(run_all, 'CHECKS', dict.fromkeys(names)),
                      patch.object(run_all, 'check_order', return_value=names),
                      patch.object(run_all, 'ThreadPoolExecutor') as factory,
                      patch.object(run_all, 'wait', side_effect=complete_one),
                      patch.object(run_all, 'run_core_with_export', side_effect=run_one),
                      patch.object(run_all, 'run_one', side_effect=run_one)):
                    factory.return_value.__enter__.return_value.submit.side_effect = submit
                    self.assertEqual(run_all.run_checks(budget), list(names))
                self.assertEqual(observed[-1], budget)
                if budget >= 16:
                    self.assertTrue(sole_pending)

    def test_uniform_shares_disable_elastic_grants(self):
        names = ('sram/timing', 'drc', 'liberty')
        executor = StandInExecutor(max_workers=2)
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(run_all, 'BUILD', Path(directory)),
              patch.object(run_all, 'check_order', return_value=names),
              patch.object(run_all, 'ThreadPoolExecutor', return_value=executor) as factory,
              patch.object(run_all, '_write_slot_grant') as grant,
              patch.object(run_all, 'run_one', side_effect=lambda name, share, store: name)):
            self.assertEqual(run_all.run_checks(2, per_check=3), list(names))
        factory.assert_called_once_with(max_workers=2)
        self.assertEqual([(name, share) for name, share, _ in executor.calls], [(name, 3) for name in names])
        grant.assert_not_called()

    def test_child_environment_uses_share(self):
        name = 'sram/timing'
        for budget in BUDGETS:
            share = run_all.check_share(name, budget)
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory:
                out = Path(directory)
                def child(argv, **kwargs):
                    self.assertEqual(kwargs['env']['ZPDK45_JOBS'], str(share))
                    self.assertEqual(kwargs['timeout'], run_all.section_timeout(name, share))
                    common.write_json(out/(name+'.json'), dict(name=name, status='pass',
                        counts={}, tool_versions={}, wall_seconds=0))
                    return 0
                with patch.dict(os.environ, ZPDK45_JOBS=str(budget)), \
                     patch.object(run_all, 'BUILD', out), patch.object(run_all, 'launch_check', side_effect=child), \
                     redirect_stdout(io.StringIO()):
                    self.assertEqual(run_all.run_one(name, share)['status'], 'pass')

    def test_only_sram_timing_receives_an_explicit_slot_grant(self):
        with (tempfile.TemporaryDirectory() as directory,
              patch.dict(os.environ, {common.ELASTIC_SLOTS_ENV: 'inherited'}),
              patch.object(run_all, 'BUILD', Path(directory)), redirect_stdout(io.StringIO())):
            root = Path(directory)
            grant = root/'grant.json'

            def launch(argv, *, name, env, **kwargs):
                expected = str(grant) if name == 'sram/timing' else None
                self.assertEqual(env.get(common.ELASTIC_SLOTS_ENV), expected)
                common.write_json(Path(argv[-1]), dict(name=name, status='pass', counts={},
                                                       tool_versions={}, wall_seconds=0))
                return 0

            with patch.object(run_all, 'launch_check', side_effect=launch):
                for name in ('drc', 'liberty', 'sram/timing'):
                    self.assertEqual(run_all.run_one(name, 2, elastic_slots=grant)['status'], 'pass')
            self.assertEqual(os.environ[common.ELASTIC_SLOTS_ENV], 'inherited')

    def test_pure_capacity(self):
        release = 'test_sram_liberty_release.SramLibertyRelease'
        evidence = 'test_sram_liberty_release.SramMeasuredEvidence'
        release_jobs = [(f'{release}.test_{name}', 0, 1) for name in ('first', 'second')]
        evidence_jobs = [(f'{evidence}.test_{name}', 0, 1) for name in ('first', 'second')]
        sharded, = run_tests.SHARDED
        shards = [(sharded, index, 4) for index in range(4)]
        other = ('example', 0, 1)
        long_test = (run_tests.LONG_RUNNING_TESTS[0], 0, 1)
        jobs = [release_jobs[0], shards[0], evidence_jobs[0], release_jobs[1],
                *shards[1:], evidence_jobs[1], other, long_test]
        groups = [[long_test], release_jobs, [shards[0]], evidence_jobs,
                  *[[job] for job in shards[1:]], [other]]

        def execute_group(group, mode):
            return [dict(test=name, shard=index, status='pass', wall_seconds=0)
                    for name, index, _ in group]

        for mode, budget in ([('fast', budget) for budget in BUDGETS] + [('full', 8), ('full', 12)]):
            with (self.subTest(mode=mode, budget=budget), tempfile.TemporaryDirectory() as directory,
                  ExitStack() as stack):
                root = Path(directory)
                executor = StandInExecutor(max_workers=budget)
                stack.enter_context(patch.dict(os.environ, ZPDK45_JOBS=str(budget)))
                stack.enter_context(patch.object(run_tests, 'ROOT', root))
                stack.enter_context(patch('sys.argv', ['run_tests.py', '--mode', mode]))
                stack.enter_context(patch.object(run_tests, 'plan', return_value=jobs))
                stack.enter_context(patch.object(run_tests, 'execute_group', side_effect=execute_group))
                factory = stack.enter_context(patch.object(run_tests, 'ProcessPoolExecutor', return_value=executor))
                collect = stack.enter_context(patch.object(run_tests, 'collect_jobs', wraps=run_tests.collect_jobs))
                stack.enter_context(patch.object(run_tests.time, 'monotonic', side_effect=[0, 400]))
                stack.enter_context(patch.object(run_tests.tempfile, 'tempdir', run_tests.tempfile.tempdir))
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(run_tests.run(), 0)
                factory.assert_called_once_with(max_workers=budget,
                                                mp_context=run_tests.multiprocessing.get_context('fork'),
                                                initializer=run_tests.enable_child_reaping)
                collect.assert_called_once_with(mode, jobs, budget, run_tests.progress_timeout(mode, budget))
                self.assertEqual(executor.shutdown_options, (False, False))
                self.assertLessEqual(executor.capacity, budget)
                self.assertEqual(executor.calls, [(group, mode) for group in groups])
                record = json.loads((root/f'build/tests-{mode}.json').read_text())
                self.assertEqual(record['counts'], dict(tests=7, processes=budget, failed_jobs=0))
                self.assertCountEqual([(row['test'], row['shard']) for row in record['tests']],
                                      [(name, index) for name, index, _ in jobs])

    def test_priority_names_exist_in_test_plan(self):
        for mode in ('fast', 'full'):
            with self.subTest(mode=mode):
                discovered = {name for name, _, _ in run_tests.plan(mode)}
                self.assertEqual(set(run_tests.START_PRIORITY) - discovered, set())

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

    def test_no_fixed_sizes_in_checks_or_test_runner(self):
        for path in [*(common.ROOT/'checks').rglob('*.py'), common.ROOT/'tests/run_tests.py']:
            filename = path.relative_to(common.ROOT).as_posix()
            with self.subTest(path=filename):
                self.assertEqual(fixed_limits(path.read_text(), filename), [])

    def test_budget_guard_rejects_legacy_cap_at_collect_jobs(self):
        filename = 'tests/run_tests.py'
        source = (common.ROOT/filename).read_text()
        capped = source.replace('processes = job_budget()', 'processes = min(4, job_budget())', 1)
        boundary, = (line for line, text in enumerate(source.splitlines(), 1)
                     if 'rows, error = collect_jobs(' in text)
        self.assertEqual(fixed_limits(capped, filename), [boundary])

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
            'collect_jobs(mode, cases, processes=4, timeout=timeout)',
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
            'min(4, n)', 'max(1, 4)', '2+2', 'os.cpu_count() or 4', 'min(20, elastic_job_ceiling())',
            'elastic_job_ceiling() + 1', 'elastic_job_ceiling(job_budget())', 'elastic_job_ceiling(base=job_budget())',
            '4 if x else 2', '4.0', 'min(4, job_budget())')]
        controls += [f'n = {expression}\nPool(n)' for expression in (
            'min(4, job_budget())', 'max(1, 4)', '2+2', 'os.cpu_count() or 4',
            '4 if x else 2', '4.0')]
        for source in controls:
            with self.subTest(source=source):
                self.assertTrue(fixed_limits('from checks.common import job_budget, elastic_job_ceiling\n' + source))

    def test_elastic_budget_helper_rejects_arguments_and_rebindings(self):
        import_helper = 'from checks.common import elastic_job_ceiling\n'
        controls = (
            (import_helper + 'elastic_job_ceiling(20)', 2),
            ('from checks.common import elastic_job_ceiling as limit\nlimit(base=20)', 2),
            ('import checks.common as common\ncommon.elastic_job_ceiling(20)', 2),
            (import_helper + 'elastic_job_ceiling = lambda: 20\nPool(elastic_job_ceiling())', 3),
            (import_helper + 'def f(elastic_job_ceiling):\n    Pool(elastic_job_ceiling())', 3),
            (import_helper + 'def elastic_job_ceiling(): return 20\nPool(elastic_job_ceiling())', 3),
            (import_helper + 'from elsewhere import elastic_job_ceiling\nPool(elastic_job_ceiling())', 3),
            ('import checks.common as common\ncommon.elastic_job_ceiling = lambda: 20\n'
             'Pool(common.elastic_job_ceiling())', 3),
            ('import checks.common as first\nfrom checks import common as second\n'
             'first.elastic_job_ceiling = lambda: 20\nPool(second.elastic_job_ceiling())', 4),
            (import_helper + 'def rebind():\n    global elastic_job_ceiling\n'
             '    elastic_job_ceiling = lambda: 20\nrebind()\nPool(elastic_job_ceiling())', 6),
            (import_helper + 'read_ceiling = elastic_job_ceiling\nread_ceiling(20)', 3),
            (import_helper + 'read_ceiling = elastic_job_ceiling\nclass Runner:\n'
             '    read_ceiling = lambda: 20\n    def run(self, pool=Pool(read_ceiling())): pass', 5),
            ('Pool(checks.common.elastic_job_ceiling())', 1),
        )
        for source, line in controls:
            with self.subTest(source=source):
                self.assertEqual(fixed_limits(source), [line])

    def test_callable_alias_respects_nonlocal_writes(self):
        source = dedent('''\
            from checks.common import elastic_job_ceiling

            def run():
                read_ceiling = elastic_job_ceiling
                def configure():
                    nonlocal read_ceiling
                    read_ceiling = lambda: 20
                configure()
                Pool(read_ceiling())
            run()
            ''')
        self.assertEqual(fixed_limits(source), [9])

    def test_module_attribute_write_through_nonlocal_alias(self):
        source = dedent('''\
            import checks.common as first
            def run():
                module = None
                def configure():
                    nonlocal module
                    module = first
                    module.elastic_job_ceiling = lambda: 20
                configure()
                Pool(first.elastic_job_ceiling())
            run()
            ''')
        self.assertEqual(fixed_limits(source), [9])

    def test_direct_import_into_nonlocal_binding(self):
        source = dedent('''\
            def run():
                read_ceiling = None
                def configure():
                    nonlocal read_ceiling
                    from checks.common import elastic_job_ceiling as read_ceiling
                    read_ceiling(20)
                configure()
            run()
            ''')
        self.assertEqual(fixed_limits(source), [6])
        self.assertEqual(fixed_limits(source.replace('read_ceiling(20)', 'Pool(read_ceiling())')), [6])

    def test_direct_import_into_nonlocal_binding_then_reassigned(self):
        source = dedent('''\
            def run():
                read_ceiling = None
                def configure():
                    nonlocal read_ceiling
                    from checks.common import elastic_job_ceiling as read_ceiling
                    read_ceiling = lambda n: n
                    return read_ceiling(20)
                return configure()
            result = run()
            ''')
        self.assertEqual(fixed_limits(source), [])

    def test_nonlocal_call_before_import_uses_enclosing_binding(self):
        source = dedent('''\
            def run():
                from checks.common import elastic_job_ceiling as read
                def configure():
                    nonlocal read
                    result = read(20)
                    from checks.common import job_budget as read
                    return result
                return configure()
            result = run()
            ''')
        self.assertEqual(fixed_limits(source), [5])
        replacement = source.replace('from checks.common import elastic_job_ceiling as read', 'read = lambda n: n')
        self.assertEqual(fixed_limits(replacement), [])

    def test_nonlocal_reassignment_to_module_helper_checks_arity(self):
        source = dedent('''\
            import checks.common as common
            def run():
                read = None
                def configure():
                    nonlocal read
                    from checks.common import elastic_job_ceiling as read
                    read = common.job_budget
                    return read(20)
                return configure()
            result = run()
            ''')
        self.assertEqual(fixed_limits(source), [8])
        self.assertEqual(fixed_limits(source.replace('read = common.job_budget', 'read = lambda n: n')), [])
        patched = source.replace('def run():', 'common.job_budget = lambda n: n\ndef run():')
        self.assertEqual(fixed_limits(patched), [])

    def test_nonlocal_call_uses_enclosing_reassignment_before_invocation(self):
        source = dedent('''\
            def run():
                from checks.common import elastic_job_ceiling as read
                read = lambda n: n
                def configure():
                    nonlocal read
                    result = read(20)
                    from checks.common import job_budget as read
                    return result
                return configure()
            result = run()
            ''')
        with self.subTest(binding='replacement'):
            self.assertEqual(fixed_limits(source), [])
        with self.subTest(binding='original import'):
            self.assertEqual(fixed_limits(source.replace('    read = lambda n: n\n', '')), [5])
        with self.subTest(binding='replacement after definition'):
            moved = source.replace('    read = lambda n: n\n', '').replace(
                '    return configure()', '    read = lambda n: n\n    return configure()')
            self.assertEqual(fixed_limits(moved), [])
        with self.subTest(binding='retained import'):
            self.assertEqual(fixed_limits(source.replace('read = lambda n: n', 'read = read')), [6])

    def test_nonlocal_import_persists_across_calls(self):
        source = dedent('''\
            def run():
                from checks.common import elastic_job_ceiling as read
                read = lambda n: n
                def configure():
                    nonlocal read
                    result = read(20)
                    from checks.common import job_budget as read
                    return result
                configure()
                return configure()
            result = run()
            ''')
        calls = '    configure()\n    return configure()'
        cases = (
            ('two direct calls', calls, [6]),
            ('one direct call', '    return configure()', []),
            ('enclosing reassignment', '    configure()\n    read = lambda n: n\n    return configure()', []),
            ('loop calls', '    for _ in range(2):\n        configure()', [6]),
            ('alias calls', '    invoke = configure\n    invoke()\n    return invoke()', [6]),
            ('one conditional call', '    return enabled and configure()', []),
            ('conditional then direct call', '    if enabled:\n        configure()\n    return configure()', [6]),
            ('short-circuited then direct call', '    enabled and configure()\n    return configure()', [6]),
            ('indirect call', '    def invoke():\n        configure()\n    invoke()\n    return configure()', [6]),
            ('sibling write', '    def install():\n        nonlocal read\n'
             '        from checks.common import job_budget as read\n    install()\n    return configure()', [6]),
        )
        for kind, invocation, expected in cases:
            with self.subTest(kind=kind):
                self.assertEqual(fixed_limits(source.replace(calls, invocation)), expected)
        with self.subTest(binding='enclosing import at a conditional call'):
            conditional = source.replace(calls, '    return enabled and configure()')
            self.assertEqual(fixed_limits(conditional.replace('    read = lambda n: n\n', '')), [5])
        with self.subTest(binding='final callee assignment'):
            overwritten = source.replace('        return result', '        read = lambda n: n\n        return result')
            self.assertEqual(fixed_limits(overwritten), [])
        with self.subTest(binding='callee assignment after a possible return'):
            early_return = overwritten.replace('        read = lambda n: n', '        if enabled:\n'
                                               '            return result\n        read = lambda n: n')
            self.assertEqual(fixed_limits(early_return), [6])

    def test_method_callable_alias_skips_class_namespace(self):
        source = dedent('''\
            from checks.common import elastic_job_ceiling

            read_ceiling = lambda: 20
            class Runner:
                read_ceiling = elastic_job_ceiling
                def run(self):
                    Pool(read_ceiling())
            Runner().run()
            ''')
        self.assertEqual(fixed_limits(source), [7])

    def test_direct_import_arity_checks_follow_module_rebinding_order(self):
        cases = (
            ('''\
                import checks.common as first
                from checks.common import elastic_job_ceiling
                first.elastic_job_ceiling = lambda: 20
                elastic_job_ceiling(20)
                ''', [4]),
            ('''\
                import checks.common as first
                first.elastic_job_ceiling = lambda n: n
                from checks.common import elastic_job_ceiling
                result = elastic_job_ceiling(20)
                ''', []),
            ('''\
                import checks.common as first
                original = first.elastic_job_ceiling
                first.elastic_job_ceiling = lambda n: n
                first.elastic_job_ceiling = original
                from checks.common import elastic_job_ceiling
                result = elastic_job_ceiling(20)
                ''', [6]),
        )
        for source, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(fixed_limits(dedent(source)), expected)

    def test_direct_import_arity_checks_follow_assignment_expression(self):
        source = dedent('''\
            import checks.common as first
            original = first.elastic_job_ceiling
            replacement = (original := lambda n: n)
            first.elastic_job_ceiling = original
            from checks.common import elastic_job_ceiling
            result = elastic_job_ceiling(20)
            ''')
        self.assertEqual(fixed_limits(source), [])
        restored = source.replace('original = first.elastic_job_ceiling', 'original = lambda n: n').replace(
            '(original := lambda n: n)', '(original := first.job_budget)')
        self.assertEqual(fixed_limits(restored), [6])
        conditional = source.replace('replacement = (original', 'replacement = False and (original')
        self.assertEqual(fixed_limits(conditional), [6])

    def test_direct_import_arity_checks_follow_nested_assignment_expressions(self):
        source = dedent('''\
            import checks.common as first
            original = first.elastic_job_ceiling
            replacement = (original := (saved := first.job_budget))
            first.elastic_job_ceiling = original
            from checks.common import elastic_job_ceiling
            result = elastic_job_ceiling(20)
            ''')
        with self.subTest(binding='budget helper'):
            self.assertEqual(fixed_limits(source), [6])
        with self.subTest(binding='replacement'):
            self.assertEqual(fixed_limits(source.replace('saved := first.job_budget', 'saved := lambda n: n')), [])
        with self.subTest(binding='assigned directly to the module'):
            direct = source.replace(
                'replacement = (original := (saved := first.job_budget))\nfirst.elastic_job_ceiling = original',
                'first.elastic_job_ceiling = (original := (saved := first.job_budget))')
            self.assertEqual(fixed_limits(direct), [5])

    def test_assignment_evaluates_rhs_before_subscript_target(self):
        source = dedent('''\
            import checks.common as first
            original = first.elastic_job_ceiling
            table = {}
            table[original := first.job_budget] = (original := lambda n: n)
            first.elastic_job_ceiling = original
            from checks.common import elastic_job_ceiling
            result = elastic_job_ceiling(20)
            ''')
        assignment = 'table[original := first.job_budget] = (original := lambda n: n)'
        cases = (
            (assignment, [7]),
            ('table[original := lambda n: n] = (original := first.job_budget)', []),
            ('table[original := first.job_budget]: object = (original := lambda n: n)', [7]),
            ('table[original := first.job_budget] += (original := lambda n: n)', []),
            ('original = table[original := first.job_budget] = (original := lambda n: n)', [7]),
            ('table[original := first.job_budget] = original = (original := lambda n: n)', []),
        )
        for statement, expected in cases:
            with self.subTest(statement=statement):
                self.assertEqual(fixed_limits(source.replace(assignment, statement)), expected)

    def test_budget_source_positive_controls(self):
        imports = 'from checks.common import job_budget\n'
        controls = [
            'ThreadPoolExecutor(max_workers=job_budget())',
            'from checks.common import elastic_job_ceiling\nn = elastic_job_ceiling()\nThreadPool(n)',
            'from checks.common import elastic_job_ceiling as limit\nThreadPool(limit())',
            'from checks.common import elastic_job_ceiling\nread_ceiling = elastic_job_ceiling\nPool(read_ceiling())',
            'read_ceiling = job_budget\nclass Runner:\n    read_ceiling = lambda: 20\n'
            '    def run(self):\n        Pool(read_ceiling())',
            'def run():\n    read_ceiling = job_budget\n    def make_pool():\n'
            '        nonlocal read_ceiling\n        Pool(read_ceiling())',
            'import checks.common as common\ncommon.elastic_job_ceiling = lambda n: n\n'
            'read_ceiling = common.elastic_job_ceiling\nread_ceiling(20)',
            'import checks.common\nPool(checks.common.elastic_job_ceiling())',
            'from checks.common import job_budget as budget\nThreadPool(budget())',
            'import checks.common as common\nPool(common.job_budget())',
            'import checks.common\nPool(checks.common.job_budget())',
            'from concurrent.futures import ThreadPoolExecutor as TPE\nTPE(job_budget())',
            'def f(jobs):\n    ThreadPoolExecutor(max_workers=jobs)',
            'def f(processes):\n    ProcessPoolExecutor(processes)',
            'def f(jobs):\n    runner.batch(cases, jobs)',
            'def f(jobs):\n    batch(cases, jobs=jobs)',
            'collect_jobs(mode, cases, processes=job_budget(), timeout=timeout)',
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
            'budget = job_budget()\nconcurrent = division(budget)\n'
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
