# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Shared process limits, refusal controls and scheduler accounting."""
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
import io
from itertools import chain, repeat
import json
from multiprocessing.util import Finalize
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import ANY, Mock, patch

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


@contextmanager
def private_runner(root, mode, *argv, **replacements):
    """Aim the runner's entry point at a private root, restore its temporary directory and capture its output."""
    with (patch.object(tempfile, 'tempdir', tempfile.tempdir), patch.multiple(run_tests, ROOT=root, **replacements),
          patch('sys.argv', ['run_tests.py', '--mode', mode, *argv]), redirect_stdout(io.StringIO()) as output):
        yield output


def run_stand_in(root, execute_group, *argv):
    """Run one job through the entry point, without a process pool."""
    with patch.dict(os.environ, ZPDK45_JOBS='1'), private_runner(
            root, 'fast', *argv, plan=Mock(return_value=[('job', 0, 1)]), execute_group=execute_group,
            ProcessPoolExecutor=StandInExecutor):
        return run_tests.run()


def sleeping_job(group, mode):
    def hang():
        subprocess.run(detached_sleeping_tree(root/'tree'), check=True)

    (name, index, _), = group
    root = Path(os.environ['FIXTURE_JOB_DIRECTORY'])
    if name == 'crash-job':
        child = subprocess.Popen(['sleep', '60'])
        (root/'child-pid').write_text(str(child.pid))
        os._exit(1)
    if name in ('orphan-job', 'zombie-job'):
        pid = os.fork()
        if pid == 0:
            if name == 'orphan-job':
                os.execlp('sleep', 'sleep', '60')
            os._exit(0)
        (root/name).write_text(str(pid))
    if name in ('last-job', 'shutdown-job'):
        (root/'child-pid').write_text(str(os.getpid()))
        if name == 'last-job':
            hang()
        else:
            Finalize(None, hang, exitpriority=0)
    return [dict(test=name, shard=index, status='pass', wall_seconds=0)]


def runner_fixture_job(group, mode):
    (name, index, _), = group
    root = Path(os.environ['FIXTURE_JOB_DIRECTORY'])
    start = monotonic()
    if name == 'last-job':
        return sleeping_job(group, mode)
    if name.startswith('peer_fixture.'):
        return [run_tests.execute(group[0], mode)]
    if name.startswith('gate-'):
        while not (root/'release').exists():
            if monotonic() - start > 10:
                raise TimeoutError('Test fixture did not receive its release')
            sleep(0.01)
        (root/name).touch()
    elif name.startswith('quick-'):
        sleep(0.05)
    elif name.startswith('serial-'):
        sleep(0.25)
    return [dict(test=name, shard=index, status='fail' if name == 'bad' else 'pass',
                 output='deliberate failure' if name == 'bad' else '', wall_seconds=monotonic()-start)]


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

    def test_invalid_budget_is_refused_with_checkout_locked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (patch.object(run_all, 'ROOT', root), run_all.checkout_lock(root/'build'),
                  patch.dict(os.environ, {'ZPDK45_JOBS': 'invalid'}, clear=True)):
                with self.assertRaisesRegex(ValueError, 'ZPDK45_JOBS'):
                    run_all.run([])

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
        timing = 'sram/timing'
        elastic = {f"{name.replace('/', '-')}-slots.json": name for name in run_all.ELASTIC_CHECKS}

        class TrackingExecutor(StandInExecutor):
            def __init__(self, *, max_workers):
                super().__init__(max_workers=max_workers)
                self.active = {}
                self.peak = 0
                self.peak_checks = 0
                self.mixed_shares = False
                self.elastic = {}
                self.futures = {}

            def submit(self, function, name, share, store):
                available = budget - sum(self.active.values())
                submitted = {submitted_name for submitted_name, _ in self.calls}
                pending = {waiting: slots for waiting, slots in shares.items() if waiting not in submitted}
                longest = next(waiting for waiting, slots in pending.items() if slots <= available)
                testcase.assertEqual(name, longest)
                testcase.assertEqual(share, shares[name])
                result = self.futures[name] = Future()
                if name in elastic.values():
                    self.elastic[name] = result
                self.active[result] = share
                self.calls.append((name, share))
                self.peak_checks = max(self.peak_checks, len(self.active))
                self.mixed_shares |= len(set(self.active.values())) > 1
                return result

        def grant_slots(path, granted, capacity):
            self.assertEqual(capacity, budget)
            future = executor.elastic.get(elastic[path.name])
            if future in executor.active:
                executor.active[future] = granted

        def complete_one(active, *, return_when):
            self.assertEqual(active, executor.active)
            executor.peak = max(executor.peak, sum(active.values()))
            result = next(iter(executor.active))
            executor.active.pop(result)
            name = next(name for name, future in executor.futures.items() if future is result)
            result.set_result(shares[name])
            return {result}, set(executor.active)

        light = [f'light-{index}' for index in range(64)]
        names = (timing, 'full-tests', 'liberty', 'pcells', 'pex/complete', *light)
        for budget, legacy, relaxed in (
                (1, (1, 1, 1, 1, 1), (1, 1, 1, 1, 1)), (2, (1, 1, 1, 1, 1), (1, 1, 1, 1, 1)),
                (4, (2, 2, 1, 2, 2), (2, 2, 2, 2, 2)), (8, (3, 2, 1, 2, 2), (3, 4, 2, 2, 2)),
                (12, (5, 4, 2, 2, 6), (5, 6, 4, 3, 6)), (16, (8, 6, 3, 2, 6), (8, 8, 6, 4, 6)),
                (20, (8, 6, 3, 2, 6), (8, 10, 6, 4, 6)), (64, (8, 6, 3, 2, 6), (8, 12, 6, 4, 6))):
            expected = legacy if os.environ.get('ZPDK45_LEGACY_SLOT_CAPS') == '1' else relaxed
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory:
                executor = TrackingExecutor(max_workers=budget)
                shares = dict(zip(names, (*expected, *([1] * len(light))), strict=True))
                with (patch.object(run_all, 'BUILD', Path(directory)),
                      patch.object(run_all, 'check_order', return_value=names),
                      patch.object(run_all, 'ThreadPoolExecutor', return_value=executor),
                      patch.object(run_all, '_write_slot_grant', side_effect=grant_slots),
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
                        headroom = max((shares[name] for name in pending), default=0)
                        actual = active[running[timing]]
                        # At budget 1 the initial share already uses the only slot.
                        self.assertEqual(actual, max(shares[timing], budget - max(others, headroom)))
                        self.assertGreaterEqual(actual, previous)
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

    def test_elastic_checks(self):
        self.assertEqual(run_all.ELASTIC_CHECKS, ('full-tests', 'sram/timing'))

    def test_elastic_checks_allowlist_and_env_strip(self):
        with (tempfile.TemporaryDirectory() as directory,
              patch.dict(os.environ, {common.ELASTIC_SLOTS_ENV: 'inherited'}),
              patch.object(run_all, 'BUILD', Path(directory)), redirect_stdout(io.StringIO())):
            root = Path(directory)
            grant = root/'grant.json'

            def launch(argv, *, name, env, **kwargs):
                self.assertEqual(env.get(common.ELASTIC_SLOTS_ENV), expected)
                common.write_json(Path(argv[-1]), dict(name=name, status='pass', counts={},
                                                       tool_versions={}, wall_seconds=0))
                return 0

            with patch.object(run_all, 'launch_check', side_effect=launch):
                for name in ('drc', 'liberty', 'cells', 'sram/timing', 'full-tests'):
                    for supplied in (None, grant):
                        expected = str(grant) if supplied and name in run_all.ELASTIC_CHECKS else None
                        self.assertEqual(run_all.run_one(name, 2, elastic_slots=supplied)['status'], 'pass')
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
                  patch.dict(os.environ, ZPDK45_JOBS=str(budget)),
                  patch.object(run_tests.time, 'monotonic', side_effect=chain([0], repeat(400)))):
                root = Path(directory)
                scratch = root/'build/tmp'
                scratch.mkdir(parents=True)
                scratch.chmod(0o775)
                executor = StandInExecutor(max_workers=budget)
                factory, collect = Mock(return_value=executor), Mock(wraps=run_tests.collect_jobs)
                with private_runner(root, mode, plan=Mock(return_value=jobs), collect_jobs=collect,
                                    execute_group=Mock(side_effect=execute_group), ProcessPoolExecutor=factory):
                    self.assertEqual(run_tests.run(), 0)
                self.assertEqual(scratch.stat().st_mode & 0o777, 0o700)
                self.assertEqual(os.environ['TMPDIR'], str(scratch))
                factory.assert_called_once_with(max_workers=budget,
                                                mp_context=run_tests.multiprocessing.get_context('fork'),
                                                initializer=run_tests.initialize_worker)
                collect.assert_called_once_with(mode, jobs, budget, run_tests.progress_timeout(mode, budget),
                                                ceiling=budget, slot_budget=ANY, class_fixtures=set(),
                                                partial_out=root/f'build/tests-{mode}.json.partial', stats=ANY)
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

            with (patch.dict(os.environ),
                  patch.object(unittest.defaultTestLoader, 'loadTestsFromName',
                               return_value=unittest.TestSuite([Verdict()]))):
                row = run_tests.execute(job, 'fast')
            self.assertEqual(row['status'], status)
            for elapsed in (299, 301):
                with (self.subTest(status=status, elapsed=elapsed), tempfile.TemporaryDirectory() as directory,
                      patch.dict(os.environ, ZPDK45_JOBS='2'),
                      private_runner(Path(directory), 'fast', ProcessPoolExecutor=StandInExecutor,
                                     plan=Mock(return_value=[job]), execute_group=Mock(return_value=[row])) as output,
                      patch.object(run_tests, 'time') as clock):
                    clock.monotonic.side_effect = chain([0], repeat(elapsed))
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
                      private_runner(Path(directory), mode, execute_group=sleeping_job,
                                     plan=Mock(return_value=[('first-job', 0, 1), (job, 0, 1)])) as output,
                      patch.dict(run_tests.LONGEST_GROUP_SECONDS, {mode: 0.5}),
                      patch.object(run_tests, 'collect_jobs', wraps=run_tests.collect_jobs) as collect):
                    self.assertEqual(run_tests.run(), 1)
                    root = Path(directory)
                    collect.assert_called_once_with(mode, [('first-job', 0, 1), (job, 0, 1)], 2, 1.5,
                                                    ceiling=2, slot_budget=ANY, class_fixtures=set(),
                                                    partial_out=root/f'build/tests-{mode}.json.partial', stats=ANY)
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

    def test_full_tests_elastic_admission_grows_without_overcommit(self):
        jobs = [(f'gate-{index}', 0, 1) for index in range(6)]
        poll = 0.2
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            grant = root/'grant.json'
            pool_factory = run_tests.ProcessPoolExecutor
            submissions = []
            published = {}
            run_all._write_slot_grant(grant, 2, 6)
            with patch.dict(os.environ, {'FIXTURE_JOB_DIRECTORY': directory, common.ELASTIC_SLOTS_ENV: str(grant)}):
                reader = common.elastic_slot_reader(2, 6)

                def reserve():
                    allowed = reader()
                    self.assertLessEqual(len(submissions), allowed)
                    if len(submissions) == allowed:
                        if allowed < 6:
                            run_all._write_slot_grant(grant, allowed + 2, 6)
                            published[allowed + 2] = monotonic()
                        else:
                            (root/'release').touch()
                    return allowed

                def factory(**kwargs):
                    pool = pool_factory(**kwargs)
                    submit = pool.submit

                    def observe(*args):
                        allowed = reader()
                        future = submit(*args)
                        submissions.append((allowed, monotonic(), len(pool._processes)))
                        self.assertLessEqual(len(pool._processes), allowed)
                        return future

                    pool.submit = observe
                    return pool

                stats = {}
                with (patch.object(run_tests, 'ProcessPoolExecutor', side_effect=factory),
                      patch.object(run_tests, 'execute_group', runner_fixture_job), redirect_stdout(io.StringIO())):
                    rows, error = run_tests.collect_jobs('full', jobs, 2, 10, ceiling=6, slot_budget=reserve,
                                                         poll_interval=poll, stats=stats)
            self.assertEqual(error, '')
            self.assertEqual(len(rows), len(jobs))
            self.assertEqual([share for share, _, _ in submissions], [2, 2, 4, 4, 6, 6])
            self.assertEqual([count for _, _, count in submissions], list(range(1, 7)))
            for index, share in ((3, 4), (5, 6)):
                self.assertLessEqual(submissions[index][1] - published[share], 2 * poll)
            self.assertEqual(stats, dict(peak_processes=6))

    def test_elastic_growth_drains_delayed_idle_credit(self):
        jobs = [('first', 0, 1), *((f'gate-{index}', 0, 1) for index in range(4))]
        replacement_submitted = Event()
        credit_released = Event()
        worker_counts = []
        submissions = []
        spawned_at = []
        pool_factory = run_tests.ProcessPoolExecutor
        with tempfile.TemporaryDirectory() as directory:
            release_workers = Path(directory)/'release'

            def factory(**kwargs):
                pool = pool_factory(**kwargs)
                submit = pool.submit
                spawn = pool._spawn_process
                release_credit = pool._idle_worker_semaphore.release

                def delay_credit():
                    # Publish the first completion's credit after the runner
                    # has submitted a replacement group.
                    if replacement_submitted.wait(5):
                        release_credit()
                        credit_released.set()

                def observe(*args):
                    submissions.append(args[1])
                    future = submit(*args)
                    worker_counts.append(len(pool._processes))
                    if len(worker_counts) == 3:
                        replacement_submitted.set()
                    return future

                def observe_spawn():
                    spawn()
                    spawned_at.append(len(submissions))
                    if len(pool._processes) == 4:
                        release_workers.touch()

                pool._idle_worker_semaphore.release = delay_credit
                pool.submit = observe
                pool._spawn_process = observe_spawn
                return pool

            def reserve():
                if len(worker_counts) < 3:
                    return 2
                self.assertTrue(credit_released.wait(5))
                return 4

            with (patch.dict(os.environ, FIXTURE_JOB_DIRECTORY=directory),
                  patch.object(run_tests, 'ProcessPoolExecutor', side_effect=factory),
                  patch.object(run_tests, 'execute_group', runner_fixture_job), redirect_stdout(io.StringIO())):
                rows, error = run_tests.collect_jobs('full', jobs, 2, 10, ceiling=4, slot_budget=reserve,
                                                     group_timeout=7, poll_interval=0.05)
            self.assertEqual(error, '')
            self.assertEqual(worker_counts[:3], [1, 2, 2])
            self.assertEqual(spawned_at, [1, 2, 4, 5])
            self.assertEqual([row['status'] for row in rows], ['pass'] * len(jobs))

    def test_elastic_growth_spawns_when_credit_arrives_during_submit(self):
        names = ('first', 'parallel-one', 'parallel-two')
        jobs = [(name, 0, 1) for name in names]
        allow_credit = Event()
        credit_released = Event()
        submitted = []
        events = []
        pool_factory = run_tests.ProcessPoolExecutor

        def factory(**kwargs):
            pool = pool_factory(**kwargs)
            submit = pool.submit
            release_credit = pool._idle_worker_semaphore.release
            spawn = pool._spawn_process
            wakeup = pool._executor_manager_thread_wakeup.wakeup

            def observed_spawn():
                spawn()
                events.append('spawn')

            def observed_wakeup():
                events.append('wakeup')
                wakeup()

            def release():
                if allow_credit.wait(5):
                    release_credit()
                    credit_released.set()

            def submit_with_credit(function, group, mode):
                name = group[0][0]
                if name == names[-1]:
                    self.assertEqual(len(pool._processes), 1)
                    allow_credit.set()
                    self.assertTrue(credit_released.wait(5))
                future = submit(function, group, mode)
                submitted.append(name)
                if name == names[-1]:
                    events.append('submit')
                    add_callback = future.add_done_callback

                    def observe_callback(callback):
                        events.append('callback')
                        add_callback(callback)

                    future.add_done_callback = observe_callback
                return future

            pool._idle_worker_semaphore.release = release
            pool._spawn_process = observed_spawn
            pool._executor_manager_thread_wakeup.wakeup = observed_wakeup
            pool.submit = submit_with_credit
            return pool

        with tempfile.TemporaryDirectory() as directory, patch.object(sys, 'path', [directory, *sys.path]):
            root = Path(directory)
            (root/'credit_fixture.py').write_text(dedent("""\
                import os
                from pathlib import Path
                from time import monotonic, sleep

                def execute(group, mode):
                    (name, index, _), = group
                    start = monotonic()
                    if name != 'first':
                        sleep(0.8)
                        report = Path(os.environ['FIXTURE_JOB_DIRECTORY']) / name
                        report.write_text(f'{os.getpid()} {start} {monotonic()}')
                    return [dict(test=name, shard=index, status='pass', wall_seconds=monotonic()-start)]
                """))
            from credit_fixture import execute
            self.addCleanup(sys.modules.pop, 'credit_fixture', None)
            with (patch.dict(os.environ, FIXTURE_JOB_DIRECTORY=directory),
                  patch.object(run_tests, 'ProcessPoolExecutor', side_effect=factory),
                  patch.object(run_tests, 'initialize_worker', None),
                  patch.object(run_tests, 'execute_group', execute), redirect_stdout(io.StringIO())):
                rows, error = run_tests.collect_jobs('full', jobs, 1, 10, ceiling=2,
                                                     slot_budget=lambda: 1 if len(submitted) < 2 else 2,
                                                     group_timeout=2, poll_interval=0.05)
            self.assertEqual(error, '')
            self.assertEqual(events[events.index('submit') + 1:events.index('callback')], ['spawn', 'wakeup'])
            self.assertEqual({row['test']: row['status'] for row in rows}, dict.fromkeys(names, 'pass'))
            reports = [(root/name).read_text().split() for name in names[1:]]
            pids, starts, ends = zip(*reports, strict=True)
            self.assertEqual(len(set(pids)), 2)
            self.assertLess(max(map(float, starts)), min(map(float, ends)))
            assert_reaped(self, *map(int, pids))

    def test_full_tests_workers_default_to_fork(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory)/'worker_start_method.py').write_text(dedent("""\
                import multiprocessing
                import unittest

                class StartMethod(unittest.TestCase):
                    def test_default(self):
                        self.assertEqual(multiprocessing.get_start_method(), 'fork')
                """))
            jobs = [('worker_start_method.StartMethod.test_default', 0, 1)]
            with patch.object(sys, 'path', [directory, *sys.path]), redirect_stdout(io.StringIO()):
                for mode, ceiling in (('fast', 1), ('full', 2)):
                    with self.subTest(mode=mode):
                        (row,), error = run_tests.collect_jobs(mode, jobs, 1, 10, ceiling=ceiling)
                        self.assertEqual(error, '')
                        self.assertEqual(row['status'], 'pass', row['output'])

    def test_full_tests_elastic_refuses_revoked_or_corrupt_grant(self):
        with (tempfile.TemporaryDirectory() as directory,
              patch.dict(os.environ, {common.ELASTIC_SLOTS_ENV: directory, 'ZPDK45_JOBS': '2'}),
              patch.object(run_tests, 'ROOT', Path(directory)), patch.object(run_tests, 'plan') as plan,
              patch('sys.argv', ['run_tests.py', '--mode', 'full'])):
            with self.assertRaisesRegex(ValueError, common.ELASTIC_SLOTS_ENV):
                run_tests.run()
            plan.assert_not_called()
            self.assertEqual(list(Path(directory).iterdir()), [])

        for fault in ('reduced', 'ceiling', 'symlink', 'malformed'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                grant = root/'grant.json'
                run_all._write_slot_grant(grant, 4, 6)
                with patch.dict(os.environ, {'FIXTURE_JOB_DIRECTORY': directory, common.ELASTIC_SLOTS_ENV: str(grant)}):
                    reader = common.elastic_slot_reader(2, 6)

                    def reserve():
                        slots = reader()
                        if (root/'tree').exists():
                            if fault == 'reduced':
                                run_all._write_slot_grant(grant, 2, 6)
                            elif fault == 'ceiling':
                                run_all._write_slot_grant(grant, 4, 7)
                            elif fault == 'symlink':
                                target = grant.rename(root/'target')
                                grant.symlink_to(target)
                            else:
                                grant.write_text('{')
                        return slots

                    partial = root/'full.json.partial'
                    with (patch.object(run_tests, 'execute_group', sleeping_job), redirect_stdout(io.StringIO()),
                          self.assertRaisesRegex(ValueError, common.ELASTIC_SLOTS_ENV)):
                        run_tests.collect_jobs('full', [('last-job', 0, 1)], 2, 10, ceiling=6, slot_budget=reserve,
                                               poll_interval=0.05, partial_out=partial)
                report = json.loads(partial.read_text())
                self.assertEqual(report['status'], 'failing')
                self.assertEqual(report['failures'][0]['test'], 'last-job')
                assert_reaped(self, int((root/'child-pid').read_text()))
                assert_detached_tree_reaped(self, root/'tree')

    def test_partial_failure_flushed_immediately_and_cleaned_on_finish(self):
        jobs = [('bad', 0, 1), ('gate-slow', 0, 1)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out = root/'result.json'
            partial = root/'result.json.partial'
            partial.write_text('stale failure')
            write_result = run_tests.write_result
            publications = []

            def observe(path, record):
                write_result(path, record)
                publications.append(path)
                if path == partial:
                    self.assertFalse((root/'gate-slow').exists())
                    self.assertFalse(out.exists())
                    snapshot = json.loads(partial.read_text())
                    self.assertEqual(snapshot['status'], 'failing')
                    self.assertEqual((snapshot['completed_jobs'], snapshot['total_jobs'], snapshot['failed_jobs']),
                                     (1, 2, 1))
                    self.assertEqual(snapshot['failures'][0]['test'], 'bad')
                    self.assertEqual(snapshot['failures'][0]['output'], 'deliberate failure')
                    (root/'release').touch()
                else:
                    self.assertTrue(partial.is_file())
                    self.assertTrue((root/'gate-slow').is_file())

            collect_jobs = run_tests.collect_jobs

            def collect(*args, **kwargs):
                self.assertFalse(partial.exists())
                return collect_jobs(*args, **kwargs)

            with (patch.dict(os.environ, ZPDK45_JOBS='2', FIXTURE_JOB_DIRECTORY=directory),
                  private_runner(root, 'full', '--out', str(out), plan=Mock(return_value=jobs),
                                 execute_group=runner_fixture_job, write_result=Mock(side_effect=observe),
                                 collect_jobs=Mock(side_effect=collect)) as output):
                self.assertEqual(run_tests.run(), 1)
                self.assertIn('partial-failure: 1 failed (1/2 done); see result.json.partial', output.getvalue())
            self.assertEqual(publications, [partial, out])
            self.assertFalse(partial.exists())
            self.assertEqual(json.loads(out.read_text())['counts']['failed_jobs'], 1)
            self.assertEqual(list(root.glob('*.tmp')), [])

    def test_partial_failure_retained_on_hang_abort(self):
        jobs = [('last-job', 0, 1), ('unstarted', 0, 1)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out = root/'result.json'
            partial = root/'result.json.partial'
            shutdown = run_tests.shutdown_pool

            def observe(*args, abort):
                self.assertTrue(abort)
                self.assertIn('last-job [0]', json.loads(partial.read_text())['error'])
                return shutdown(*args, abort=abort)

            with (patch.dict(os.environ, ZPDK45_JOBS='1', FIXTURE_JOB_DIRECTORY=directory),
                  private_runner(root, 'full', '--out', str(out), plan=Mock(return_value=jobs),
                                 execute_group=sleeping_job, default_group_timeout=Mock(return_value=0.75),
                                 shutdown_pool=Mock(side_effect=observe))):
                self.assertEqual(run_tests.run(), 1)
            snapshot = json.loads(partial.read_text())
            result = json.loads(out.read_text())
            self.assertEqual(snapshot['error'], result['error'])
            self.assertEqual(snapshot['completed_jobs'], 0)
            self.assertIn('test group hung', result['error'])
            self.assertEqual(result['counts']['failed_jobs'], 2)
            self.assertEqual({row['status'] for row in result['tests']}, {'fail'})
            self.assertIn('not started', result['tests'][1]['output'])
            assert_reaped(self, int((root/'child-pid').read_text()))
            assert_detached_tree_reaped(self, root/'tree')

    def test_hang_abort_preserves_completed_peer_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out = root/'result.json'
            partial = root/'result.json.partial'
            pool_factory = run_tests.ProcessPoolExecutor
            (root/'peer_fixture.py').write_text(dedent("""\
                import unittest

                class Peer(unittest.TestCase):
                    def test_failure(self):
                        self.fail('deliberate peer assertion')
                """))
            peer = 'peer_fixture.Peer.test_failure'
            jobs = [(peer, 0, 1), ('last-job', 0, 1)]
            guard = 0.75

            def factory(**kwargs):
                pool = pool_factory(**kwargs)
                submit = pool.submit
                submitted = []

                def submit_before_timeout(*args):
                    future = submit(*args)
                    if submitted:
                        submitted[0].result(timeout=5)
                        sleep(guard)
                    submitted.append(future)
                    return future

                pool.submit = submit_before_timeout
                return pool

            with (patch.dict(os.environ, ZPDK45_JOBS='2', FIXTURE_JOB_DIRECTORY=directory),
                  patch.object(sys, 'path', [directory, *sys.path]),
                  private_runner(root, 'full', '--out', str(out), plan=Mock(return_value=jobs),
                                 execute_group=runner_fixture_job, ProcessPoolExecutor=Mock(side_effect=factory),
                                 default_group_timeout=Mock(return_value=guard))):
                self.assertEqual(run_tests.run(), 1)
            snapshot = json.loads(partial.read_text())
            result = json.loads(out.read_text())
            self.assertEqual(snapshot['completed_jobs'], 1)
            self.assertEqual(snapshot['failed_jobs'], 2)
            self.assertEqual(snapshot['failures'], [run_tests.failure_details(row) for row in result['tests']])
            failures = {row['test']: row['output'] for row in snapshot['failures']}
            self.assertIn('AssertionError: deliberate peer assertion', failures[peer])
            self.assertIn('test group hung', failures['last-job'])
            assert_reaped(self, int((root/'child-pid').read_text()))
            assert_detached_tree_reaped(self, root/'tree')

    def test_worker_crash_reaps_child_after_last_job(self):
        jobs = [('crash-job', 0, 1)]
        with (tempfile.TemporaryDirectory() as directory,
              patch.dict(os.environ, FIXTURE_JOB_DIRECTORY=directory),
              patch.object(run_tests, 'execute_group', sleeping_job), redirect_stdout(io.StringIO())):
            marker = Path(directory)/'child-pid'
            partial = Path(directory)/'result.json.partial'
            try:
                (row,), error = run_tests.collect_jobs('full', jobs, 1, 10, poll_interval=0.05, partial_out=partial)
                self.assertIn('test process pool interrupted', error)
                self.assertEqual(row['status'], 'fail')
                self.assertIn('BrokenProcessPool', row['output'])
                report = json.loads(partial.read_text())
                self.assertEqual(report['error'], error)
                self.assertEqual(report['failures'], [run_tests.failure_details(row)])
                assert_reaped(self, int(marker.read_text()))
            finally:
                if marker.exists():
                    children = run_all.process_children(os.getpid())
                    run_all.stop_process_trees(children & {int(marker.read_text())}, reap_roots=True)

    def test_normal_worker_shutdown_reaps_adopted_children(self):
        names = ('orphan-job', 'zombie-job')
        jobs = [(name, 0, 1) for name in names]
        with (tempfile.TemporaryDirectory() as directory,
              patch.dict(os.environ, FIXTURE_JOB_DIRECTORY=directory),
              patch.object(run_tests, 'execute_group', sleeping_job), redirect_stdout(io.StringIO())):
            markers = [Path(directory)/name for name in names]
            try:
                rows, error = run_tests.collect_jobs('full', jobs, 1, 10, poll_interval=0.05)
                self.assertEqual(error, '')
                self.assertEqual([row['status'] for row in rows], ['pass', 'pass'])
                assert_reaped(self, *(int(marker.read_text()) for marker in markers))
            finally:
                children = run_all.process_children(os.getpid())
                pids = {int(marker.read_text()) for marker in markers if marker.exists()}
                run_all.stop_process_trees(children & pids, reap_roots=True)

    def test_normal_shutdown_reaps_a_grandchild_adopted_after_the_snapshot(self):
        run_all.enable_child_reaping()
        scan = run_all.process_children
        prior = scan(os.getpid())
        script = dedent('''\
            import os
            import sys

            grandchild = os.fork()
            if grandchild == 0:
                os._exit(0)
            os.waitid(os.P_PID, grandchild, os.WEXITED | os.WNOWAIT)
            print(grandchild, flush=True)
            sys.stdin.read(1)
            ''')
        with subprocess.Popen([sys.executable, '-c', script], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as child:
            grandchild = None

            def reparent_after_snapshot(pid):
                nonlocal grandchild
                snapshot = scan(pid)
                if pid == os.getpid() and grandchild is None:
                    self.assertIn(child.pid, snapshot)
                    child.stdin.write(b'x')
                    child.stdin.flush()
                    deadline = monotonic() + 5
                    while os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
                        self.assertLess(monotonic(), deadline, 'Fixture child did not exit')
                        sleep(0.01)
                    grandchild = int(child.stdout.readline())
                    self.assertIn(grandchild, scan(pid))
                return snapshot

            pool = StandInExecutor(max_workers=1)
            pool._executor_manager_thread = Mock()
            pool._executor_manager_thread.is_alive.return_value = False
            try:
                with patch.object(run_all, 'process_children', side_effect=reparent_after_snapshot):
                    self.assertEqual(run_tests.shutdown_pool(pool, 5, prior, abort=False), '')
                with self.assertRaises(ChildProcessError):
                    os.waitpid(grandchild, os.WNOHANG)
                assert_reaped(self, child.pid, grandchild)
            finally:
                if grandchild is not None:
                    run_all.stop_process_trees(scan(os.getpid()) & {grandchild}, reap_roots=True)
                if child.pid in scan(os.getpid()):
                    child.kill()
                    child.wait(timeout=5)

    def test_broken_pool_during_submit_preserves_results_and_records_pending_jobs(self):
        jobs = [(name, 0, 1) for name in ('complete', 'interrupted', 'pending')]

        class BrokenExecutor(StandInExecutor):
            def submit(self, function, group, mode):
                if self.calls:
                    raise BrokenProcessPool('deliberate process exit')
                return super().submit(function, group, mode)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out = root/'result.json'
            completed = dict(test='complete', shard=0, status='pass', wall_seconds=0)
            with (patch.dict(os.environ, ZPDK45_JOBS='2'),
                  private_runner(root, 'full', '--out', str(out), plan=Mock(return_value=jobs),
                                 execute_group=Mock(return_value=[completed]), ProcessPoolExecutor=BrokenExecutor)):
                self.assertEqual(run_tests.run(), 1)
            result = json.loads(out.read_text())
            partial = json.loads(out.with_suffix('.json.partial').read_text())
            self.assertEqual(result['tests'][0], completed)
            self.assertEqual(partial['completed_jobs'], 1)
            self.assertEqual(partial['failures'], [run_tests.failure_details(row) for row in result['tests'][1:]])
            for row in result['tests'][1:]:
                self.assertEqual(row['status'], 'fail')
                self.assertIn('deliberate process exit', row['output'])
                self.assertIn(f"{row['test']} [0] not started", row['output'])

    def test_per_group_hang_detected_while_peers_keep_completing(self):
        jobs = [('last-job', 0, 1), *((f'quick-{index}', 0, 1) for index in range(20))]
        with (tempfile.TemporaryDirectory() as directory,
              patch.dict(os.environ, FIXTURE_JOB_DIRECTORY=directory),
              patch.object(run_tests, 'execute_group', runner_fixture_job), redirect_stdout(io.StringIO())):
            start = monotonic()
            rows, error = run_tests.collect_jobs('full', jobs, 2, 60, group_timeout=0.4, poll_interval=0.05)
            self.assertLess(monotonic()-start, 2)
            self.assertIn('full test group hung after 0.4 seconds: last-job [0]', error)
            self.assertEqual(len(rows), len(jobs))
            passed = sum(row['status'] == 'pass' for row in rows)
            self.assertGreater(passed, 0)
            self.assertLess(passed, 20)
            self.assertTrue(any('not started' in row['output'] for row in rows))
            root = Path(directory)
            assert_reaped(self, int((root/'child-pid').read_text()))
            assert_detached_tree_reaped(self, root/'tree')

    def test_queue_wait_does_not_false_trigger_per_group_timeout(self):
        jobs = [(f'serial-{index}', 0, 1) for index in range(4)]
        with (tempfile.TemporaryDirectory() as directory,
              patch.dict(os.environ, FIXTURE_JOB_DIRECTORY=directory),
              patch.object(run_tests, 'execute_group', runner_fixture_job), redirect_stdout(io.StringIO())):
            rows, error = run_tests.collect_jobs('full', jobs, 1, 5, group_timeout=0.5, poll_interval=0.05)
        self.assertEqual(error, '')
        self.assertEqual([row['status'] for row in rows], ['pass'] * 4)
        self.assertGreater(sum(row['wall_seconds'] for row in rows), 0.5)

    def test_auto_setup_class_discovery_direct_inherited_and_opt_out(self):
        calls = []

        class Fixture(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                calls.append((cls, 'setup'))

            def test_first(self):
                calls.append((type(self), 'first'))

            def test_second(self):
                calls.append((type(self), 'second'))

        class Inherited(Fixture):
            pass

        class OptOut(Fixture):
            pass

        class Teardown(unittest.TestCase):
            @classmethod
            def tearDownClass(cls):
                raise RuntimeError('deliberate teardown failure')

            def test_first(self):
                pass

            def test_second(self):
                pass

        class Plain(unittest.TestCase):
            def test_first(self):
                pass

        classes = (Fixture, Inherited, OptOut, Teardown, Plain)
        tests = [test for cls in classes for test in (cls('test_first'),)] + [
            cls('test_second') for cls in classes[:-1]]
        names = {type(test): test.id().rpartition('.')[0] for test in tests}
        by_name = {test.id(): test for test in tests}
        sharded = Fixture('test_first').id()
        jobs = [(test.id(), 0, 1) for test in reversed(tests)] + [(sharded, index, 2) for index in range(2)]
        with patch.object(run_tests, 'UNGROUPED_CLASSES', frozenset({names[OptOut]})):
            fixtures = run_tests.discover_class_fixtures(tests)
            self.assertEqual(fixtures, {names[Fixture], names[Inherited], names[Teardown]})
            groups = run_tests.group_jobs(jobs, class_fixtures=fixtures)
        self.assertCountEqual([job for group in groups for job in group], jobs)
        self.assertEqual([group for group in groups if group[0][2] == 2],
                         [[(sharded, index, 2)] for index in range(2)])
        with (patch.object(unittest.defaultTestLoader, 'loadTestsFromNames',
                           side_effect=lambda names: unittest.TestSuite(by_name[name] for name in names)),
              patch.dict(os.environ)):
            for group in groups:
                if len(group) == 1:
                    continue
                cls = type(by_name[group[0][0]])
                self.assertIn(cls, (Fixture, Inherited, Teardown))
                rows = run_tests.execute_group(group, 'full')
                self.assertEqual([row['status'] for row in rows], ['fail' if cls is Teardown else 'pass'] * 2)
                if cls is Teardown:
                    self.assertTrue(all('deliberate teardown failure' in row['output'] for row in rows))
        for cls in (Fixture, Inherited):
            self.assertEqual([event for owner, event in calls if owner is cls], ['setup', 'first', 'second'])

    def test_class_setup_skip_preserves_reason_without_retry(self):
        calls = []

        class Fixture(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                calls.append('setup')
                if len(calls) == 1:
                    raise unittest.SkipTest('missing tool')

            def test_first(self):
                calls.append('first')

            def test_second(self):
                calls.append('second')

        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Fixture)
        methods = {test.id(): test._testMethodName for test in suite}
        jobs = [(name, 0, 1) for name in methods]
        with (patch.object(unittest.defaultTestLoader, 'loadTestsFromNames', return_value=suite),
              patch.object(unittest.defaultTestLoader, 'loadTestsFromName',
                           side_effect=lambda name: unittest.TestSuite([Fixture(methods[name])])),
              patch.dict(os.environ)):
            rows = run_tests.execute_group(jobs, 'full')

        self.assertEqual(calls, ['setup'])
        self.assertEqual([row['status'] for row in rows], ['pass', 'pass'])
        for row in rows:
            self.assertIn('missing tool', row['output'])

    def test_stopped_class_group_runs_remaining_method(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'stopped_fixture.py').write_text(dedent("""\
                import os
                from pathlib import Path
                import unittest

                class Stopped(unittest.TestCase):
                    @classmethod
                    def setUpClass(cls):
                        cls.root = Path(os.environ['FIXTURE_JOB_DIRECTORY'])

                    def test_first(self):
                        self._outcome.result.stop()

                    def test_second(self):
                        (self.root/'second-ran').touch()
                        if os.environ['FIXTURE_FAIL_SECOND'] == '1':
                            self.fail('deliberate failure after stop')
                """))
            names = [f'stopped_fixture.Stopped.test_{method}' for method in ('first', 'second')]
            jobs = [(name, 0, 1) for name in names]
            out = root/'result.json'
            marker = root/'second-ran'

            def plan(mode, *, class_fixtures):
                tests = run_tests.flatten(unittest.defaultTestLoader.loadTestsFromNames(names))
                class_fixtures.update(run_tests.discover_class_fixtures(tests))
                self.assertEqual(run_tests.group_jobs(jobs, class_fixtures=class_fixtures), [jobs])
                return jobs

            with (patch.dict(os.environ, ZPDK45_JOBS='1', FIXTURE_JOB_DIRECTORY=directory),
                  patch.object(sys, 'path', [directory, *sys.path]), patch.dict(sys.modules),
                  private_runner(root, 'full', '--out', str(out), plan=Mock(side_effect=plan))):
                for fail in (1, 0):
                    with self.subTest(fail=fail), patch.dict(os.environ, FIXTURE_FAIL_SECOND=str(fail)):
                        self.assertEqual(run_tests.run(), fail)
                        first, second = json.loads(out.read_text())['tests']
                        self.assertEqual(first['status'], 'pass')
                        self.assertEqual(second['status'], 'fail' if fail else 'pass')
                        if fail:
                            self.assertIn('deliberate failure after stop', second['output'])
                        self.assertTrue(marker.is_file())
                        marker.unlink()

    def test_lpt_priority_places_heavy_classes_and_methods_first(self):
        grouped = 'fixture.Grouped'
        single = 'fixture.Single'
        ungrouped = 'fixture.Ungrouped'
        longest, next_longest = run_tests.LONG_RUNNING_TESTS[:2]
        first = (f'{grouped}.test_a', 0, 1)
        second = (f'{grouped}.test_z', 0, 1)
        jobs = [(name, 0, 1) for name in
                ('short.Case.test_a', f'{ungrouped}.test_z', f'{single}.test_a', longest,
                 f'{ungrouped}.test_a', next_longest)]
        priorities = {grouped: run_tests.GROUP_PRIORITY[longest] - 1,
                      single: run_tests.GROUP_PRIORITY[next_longest] + 1,
                      ungrouped: run_tests.GROUP_PRIORITY[next_longest] + 2}
        with patch.dict(run_tests.GROUP_PRIORITY, priorities):
            groups = run_tests.group_jobs([second, *jobs, first], class_fixtures={grouped, single})
        self.assertEqual(groups, [[first, second], [jobs[3]], [jobs[5]], [jobs[2]], [jobs[1]], [jobs[4]], [jobs[0]]])

    def test_umask_permissions_and_repo_clean(self):
        for mask in (0o022, 0o002):
            with self.subTest(mask=mask), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                out = root/'result.json'
                partial = root/'result.json.partial'
                original_umask = os.umask(mask)
                try:
                    run_tests.write_result(partial, {'z': 1, 'a': 2})
                    run_tests.write_result(out, {'a': 2, 'z': 1})
                    with patch.object(run_tests.os, 'replace', side_effect=OSError('deliberate write failure')):
                        with self.assertRaisesRegex(OSError, 'deliberate write failure'):
                            run_tests.write_result(out, {'a': 3})
                finally:
                    observed_umask = os.umask(original_umask)
                self.assertEqual(observed_umask, mask)
                self.assertEqual({path.name for path in root.iterdir()}, {out.name, partial.name})
                for path in (out, partial):
                    self.assertEqual(path.stat().st_mode & 0o777, 0o644 & ~mask)
                    self.assertEqual(path.read_text(), '{\n  "a": 2,\n  "z": 1\n}\n')
                partial.unlink()
                self.assertEqual(list(root.iterdir()), [out])

    def test_shared_record_stays_guarded_when_its_parent_becomes_a_link(self):
        for status in ('pass', 'fail'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                parent, elsewhere, path = root/'out', root/'elsewhere', str(root/'out/result.json')
                parent.mkdir(mode=0o700)
                elsewhere.mkdir()
                (elsewhere/'result.json.partial').write_text('unrelated')
                row = dict(test='job', shard=0, status=status, wall_seconds=0, output='')
                swap = lambda *_: (parent.rename(root/'moved'), parent.symlink_to(elsewhere)) and [row]
                with (patch.object(run_tests, 'write_result', wraps=run_tests.write_result) as ordinary,
                      self.assertRaisesRegex(ValueError, 'Unsafe path')):
                    run_stand_in(root, swap, '--out', path, '--timing-json', path)
                ordinary.assert_not_called()
                self.assertEqual([(item.name, item.read_text()) for item in elsewhere.iterdir()],
                                 [('result.json.partial', 'unrelated')])

    def test_timing_path_equal_to_the_partial_snapshot_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root/'link').symlink_to(root)
            (partial := root/'result.json.partial').write_text('earlier failure')
            name = str(partial)
            for argv, variables in ((('--timing-json', name), {}), ((), {'ZPDK45_TEST_TIMING_JSON': name})):
                job = Mock(return_value=[])
                with self.subTest(argv=argv), patch.dict(os.environ, variables), redirect_stderr(io.StringIO()) as log:
                    with self.assertRaisesRegex(SystemExit, '^2$'):
                        run_stand_in(root, job, '--out', str(root/'link/result.json'), *argv)
                    self.assertIn('reserved partial result file', log.getvalue())
                    self.assertEqual((job.call_count, partial.read_text()), (0, 'earlier failure'))

    def test_timing_lists_only_recorded_completions(self):
        (crash := Future()).set_exception(BrokenProcessPool('deliberate crash'))
        submit = StandInExecutor.submit  # A group of more than one method crashes; a single one runs.
        crashing = lambda pool, run, group, mode: crash if len(group) > 1 else submit(pool, run, group, mode)
        done = type('Done', (unittest.TestCase,), {'test_run': lambda self: None})
        # A one-method job whose class setup fails, so the method never runs.
        broken = type('Broken', (done,), {'setUpClass': Mock(side_effect=RuntimeError('deliberate setup failure'))})
        singles = {'Done.test_c': done, 'Broken.test_d': broken}
        jobs = [(name, 0, 1) for name in ('Crashed.test_a', 'Crashed.test_b', *singles)]
        stats = {'finished': {}, 'repeated': set()}
        with (patch.object(run_tests, 'ProcessPoolExecutor', StandInExecutor), patch.dict(os.environ),
              patch.object(StandInExecutor, 'submit', crashing), redirect_stdout(io.StringIO()),
              patch.object(unittest.defaultTestLoader, 'loadTestsFromName',
                           lambda name: unittest.TestSuite([singles[name]('test_run')]))):
            rows, _ = run_tests.collect_jobs('fast', jobs, 3, 10, class_fixtures={'Crashed'}, stats=stats)
        failed = {row['test'] for row in rows if row['status'] == 'fail' and 'deliberate crash' in row['output']}
        self.assertEqual((len(rows), failed), (4, {'Crashed.test_a', 'Crashed.test_b'}))
        row, = (row for row in rows if row['test'] == 'Broken.test_d')
        self.assertEqual((row['status'], row['wall_seconds'] >= 0), ('fail', True))
        self.assertIn('deliberate setup failure', row['output'])
        listed = run_tests.timing_summary(rows, stats, 0)['last_15_finished']
        self.assertEqual([item['test_id'] for item in listed], ['Done.test_c'])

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
