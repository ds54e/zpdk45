#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run unittest methods and selected class suites within the process budget.

Full mode discovers every test and retains all original assertions and samples.
Fast mode omits the explicit exhaustive sweeps and native tests below. Shared
range tests retain every corner and three seeded points per categorical option.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
import ast
from collections import deque
from concurrent.futures import CancelledError, Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from functools import cache
from importlib import reload
import io
from itertools import chain
import json
import multiprocessing
import os
from threading import Event
import time
import tempfile
import traceback
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
EXTRA_TESTS = ROOT/'dev/tests'
EXTRA_JOBS = EXTRA_TESTS.parent/'jobs'
sys.path[:0] = [str(ROOT/'tests'), str(ROOT)]
from checks.common import ELASTIC_SLOTS_ENV, elastic_job_ceiling, elastic_slot_reader, job_budget
from checks.run_all import (enable_child_reaping, prepend_tools_bin, process_children, stop_adopted_children,
                            stop_process_trees)
from generators.klayout.release import includes, kit_version
from tools.openrcx_rules import SWEEP_STORE_ENV
from tools.strict_io import atomic_write_file, canonical_json, safe_path
FULL_ONLY = {
    'test_stdcell_gds.StdcellGDS.test_ranges_and_fail_closed',
    'test_stdcell_gds.C6StdcellGDS.test_c6_geometry_over_template_envelope',
}
SHARDED = {'test_pcell_mos.MOSLayoutTests.test_drawn_m_range_and_dummies'}
CLASS_FIXTURES = {
    'test_sram_liberty_release.SramLibertyRelease',
    'test_sram_liberty_release.SramMeasuredEvidence',
}
UNGROUPED_CLASSES = frozenset()

# Start the longest measured groups first. Naming the only method of a class schedules that class.
LONG_RUNNING_GROUPS = (
    'test_routed_closure_euler_liberty.RoutedClosureLibertyTests.test_live_sram_ctrl_default_and_explicit_liberty',
    'test_v22_openrcx_diagmodel.DiagSweepShardTests', 'test_v22_openrcx_diagmodel.LiveTests',
    'test_release_selection.ReleaseCommandCacheTests', 'test_release_selection.ReleaseCommandTests',
    'test_release_selection.ReleaseCommandDigestTests', 'test_release_selection.ReleaseSramCacheCommandTests',
    'test_kit_release.KitReleaseTests.test_clean_make_pdk_at_both_versions_and_installed_sram_at_1_1',
    'test_release_selection.ReleaseSwitchSignalCommandTests',
    'test_release_selection.ReleaseRoundTripCommandTests.'
    'test_complete_saved_passes_survive_a_fresh_build_and_release_round_trip',
    'test_lctime_functions.LctimeFunctionsTest', 'test_v40_passives_and_pdn_synth.Contracts',
    'test_v40_m1_lib_builder.LibraryBuilder', 'test_v40_m1_physics_closure.PhysicsClosure',
    'test_env.VersionTests', 'test_release_names.ReleaseNameTests', 'test_v40_m2_rtl_pnr_proof.ProofTests',
    'test_env.CacheTests', 'test_v40_reseal_liberty_and_sta_gates.ReSealTests',
    'test_view_audit_card.ViewAuditSuppliedViewsTest', 'test_view_audit_card.ViewAuditOneCellFaultsViewsTest',
    'test_view_audit_card.ViewAuditOneCellFaultsSealedTest',
    'test_corners_kib_and_dnwell_sub.CompiledMemoryTests', 'test_corners_kib_and_dnwell_sub.BenchEntryPointTests',
    'test_sram_reduce_path_all_rows_and_dout.LiveReadbackTests',
    'test_set_version_archive_preserve.ArchivePreservationTests',
    'test_mutation_matrix_and_fuzzer.MutationCatalogTests',
)
# Keep the legacy method-only names available to callers.
LONG_RUNNING_TESTS = tuple(name for name in LONG_RUNNING_GROUPS if name.count('.') == 2)
START_PRIORITY = {name: index for index, name in enumerate(LONG_RUNNING_GROUPS) if name in LONG_RUNNING_TESTS}
GROUP_PRIORITY = {name: index for index, name in enumerate(LONG_RUNNING_GROUPS)}

# Loaded measurements include class setup and teardown.
LONGEST_GROUP_SECONDS = {'fast': 600, 'full': 1200}


def flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


@cache
def may_have_mode_decorator(path):
    source = path.read_text(encoding='utf-8')
    if not any(token in source for token in ('ZPDK45_TEST_MODE', 'skipIf', 'skipUnless')):
        return False
    # A conditional skip may read the mode through an imported helper.
    return any(
        'ZPDK45_TEST_MODE' in ast.unparse(decorator)
        or (isinstance(decorator, ast.Call)
            and ast.unparse(decorator.func).rsplit('.', 1)[-1] in {'skipIf', 'skipUnless'})
        for node in ast.walk(ast.parse(source))
        for decorator in getattr(node, 'decorator_list', ())
    )


def discovered_modules():
    prefixes = (str(ROOT/'tests') + os.sep, str(EXTRA_TESTS) + os.sep)
    return {name for name, module in sys.modules.copy().items()
            if (getattr(module, '__file__', None) or '').startswith(prefixes)}


@contextmanager
def test_imports(mode, names=None):
    # Forked processes inherit the discovered modules. Refresh mode-sensitive
    # decorators only when an in-process caller needs a different import mode.
    loaded = discovered_modules() if names is None else names & sys.modules.keys()
    for name in loaded:
        module = sys.modules[name]
        if module is None or getattr(module, '_zpdk45_import_mode', None) == mode:
            continue
        path = Path(getattr(module, '__file__', None) or '')
        if path.suffix == '.py' and path.is_file() and may_have_mode_decorator(path):
            reload(module)
        module._zpdk45_import_mode = mode
    yield
    imported = discovered_modules() if names is None else names & sys.modules.keys()
    for name in imported - loaded:
        if sys.modules[name] is not None:
            sys.modules[name]._zpdk45_import_mode = mode


def has_custom_class_fixture(test_cls):
    for name in ('setUpClass', 'tearDownClass'):
        fixture = getattr(test_cls, name)
        default = getattr(unittest.TestCase, name)
        if getattr(fixture, '__func__', fixture) is not getattr(default, '__func__', default):
            return True
    return False


def discover_class_fixtures(tests):
    return {test.id().rpartition('.')[0] for test in tests
            if has_custom_class_fixture(type(test))} - UNGROUPED_CLASSES


def plan(mode, *, class_fixtures=None, failed_tests=None):
    previous = os.environ.get('ZPDK45_TEST_MODE')
    os.environ['ZPDK45_TEST_MODE'] = mode
    try:
        with test_imports(mode):
            tests = list(flatten(unittest.defaultTestLoader.discover(str(ROOT/'tests'))))
            selected = kit_version()
            tests = [test for test in tests if includes('tests/'+test.id().split('.')[0]+'.py', selected)]
            if EXTRA_TESTS.is_dir():
                extra = unittest.TestLoader().discover(str(EXTRA_TESTS))
                tests.extend(flatten(extra))
            if class_fixtures is not None:
                class_fixtures.update(discover_class_fixtures(tests))
            ids = [test.id() for test in tests]
        failures = {identity: test for identity, test in zip(ids, tests)
                    if identity.startswith('unittest.loader._FailedTest.')}
        if failed_tests is not None:
            failed_tests.update(failures)
        # Only another kit version, the public export or a failed import (which fails its own job) excuses an entry.
        excused = {identity.rpartition('.')[2] for identity in failures}
        excused |= set() if EXTRA_TESTS.is_dir() else {'test_lctime_functions', 'test_release_names'}
        named = {name for name in LONG_RUNNING_GROUPS if ROOT == Path(__file__).resolve().parents[1]
                 and (module := name.partition('.')[0]) not in excused and includes(f'tests/{module}.py', selected)}
        expected_ids = {name for name in FULL_ONLY | SHARDED
                        if (module := name.partition('.')[0]) not in excused and includes(f'tests/{module}.py', selected)}
        missing = (expected_ids | (named - {i.rpartition('.')[0] for i in ids})) - set(ids)
        if missing:
            raise ValueError('Test partition refers to missing tests: '+str(sorted(missing)))
        return [(identity, index, 4 if identity in SHARDED else 1)
                for identity in ids if mode == 'full' or identity not in FULL_ONLY
                for index in range(4 if identity in SHARDED else 1)]
    finally:
        if previous is None:
            os.environ.pop('ZPDK45_TEST_MODE', None)
        else:
            os.environ['ZPDK45_TEST_MODE'] = previous


def group_jobs(jobs, *, class_fixtures=None):
    """Keep shared fixtures together and submit long jobs before the short ones."""
    groups = []
    classes = {}
    fixtures = (CLASS_FIXTURES | set(class_fixtures or ())) - UNGROUPED_CLASSES
    for job in jobs:
        class_name = job[0].rpartition('.')[0]
        if class_name in fixtures and job[1:] == (0, 1):
            if class_name not in classes:
                classes[class_name] = []
                groups.append(classes[class_name])
            classes[class_name].append(job)
        else:
            groups.append([job])
    for group in classes.values():
        group.sort()

    def priority(group):
        name = group[0][0]
        fallback = len(GROUP_PRIORITY)
        measured = min(GROUP_PRIORITY.get(name.rpartition('.')[0], fallback),
                       *(GROUP_PRIORITY.get(identity, fallback) for identity, _, _ in group))
        if measured < fallback:
            return measured
        if name in FULL_ONLY or name in SHARDED or len(group) > 1:
            return fallback
        return fallback + 1

    return sorted(groups, key=priority)


def set_test_environment(mode, index, count):
    os.environ.update(ZPDK45_TEST_MODE=mode, ZPDK45_TEST_SHARD=str(index), ZPDK45_TEST_SHARDS=str(count))


def execute(job, mode, *, failed_test=None):
    identity, index, count = job
    output = io.StringIO()
    start = time.monotonic()
    if failed_test is None:
        set_test_environment(mode, index, count)
        with test_imports(mode, {identity.rsplit('.', 2)[0]}):
            tests = unittest.defaultTestLoader.loadTestsFromName(identity)
    else:
        tests = unittest.TestSuite([failed_test])
    result = unittest.TextTestRunner(stream=output).run(tests)
    end = time.monotonic()  # A failed class or module setup runs no method, so there is no completion to record.
    return dict(test=identity, shard=index, status='pass' if result.wasSuccessful() else 'fail',
                wall_seconds=round(end-start,3), output=output.getvalue(),
                **({'finished_at': end} if result.testsRun else {}))


class ClassResult(unittest.TestResult):
    """Keep the outcomes that unittest records inside and outside each method."""
    events = (
        ('errors', 'ERROR', True),
        ('failures', 'FAIL', True),
        ('unexpectedSuccesses', 'UNEXPECTED SUCCESS', True),
        ('skipped', 'SKIP', False),
        ('expectedFailures', 'EXPECTED FAILURE', False),
    )

    def __init__(self, start):
        super().__init__()
        self.last_stop = start
        self.methods = {}
        self.fixture_failed = False
        self.fixture_output = ''
        self.offsets = dict.fromkeys((field for field, _, _ in self.events), 0)

    def take_report(self):
        failed = False
        output = []
        for field, label, is_failure in self.events:
            entries = getattr(self, field)
            for entry in entries[self.offsets[field]:]:
                failed |= is_failure
                if field == 'unexpectedSuccesses':
                    output.append(f'{label}: {entry}\n')
                else:
                    test, detail = entry
                    output.append(f'{label}: {test}\n{detail.rstrip()}\n')
            self.offsets[field] = len(entries)
        return failed, ''.join(output)

    def record_fixtures(self):
        failed, output = self.take_report()
        self.fixture_failed |= failed
        self.fixture_output += output

    def startTest(self, test):
        self.record_fixtures()
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        now = time.monotonic()
        failed, output = self.take_report()
        self.methods[id(test)] = now - self.last_stop, failed, output, now
        self.last_stop = now


def execute_group(jobs, mode):
    if len(jobs) == 1:
        return [execute(jobs[0], mode)]

    _, index, count = jobs[0]
    set_test_environment(mode, index, count)
    start = time.monotonic()
    names = [identity for identity, _, _ in jobs]
    with test_imports(mode, {name.rsplit('.', 2)[0] for name in names}):
        tests = list(flatten(unittest.defaultTestLoader.loadTestsFromNames(names)))
    if [test.id() for test in tests] != names or len({type(test) for test in tests}) != 1:
        # Keep the original unittest reports when a name cannot be loaded.
        return [execute(job, mode) for job in jobs]

    result = ClassResult(start)
    unittest.TestSuite(tests).run(result)
    tail = time.monotonic() - result.last_stop
    result.record_fixtures()
    test_class = type(tests[0])
    setup_fixtures = {
        f'setUpClass ({test_class.__module__}.{test_class.__qualname__})',
        f'setUpModule ({test_class.__module__})',
    }
    setup_skipped = any(test.id() in setup_fixtures for test, _ in result.skipped)
    # The first method includes setup. Charge teardown to the last method,
    # or put all fixture time on the first row if setup prevented execution.
    tail_test = next(reversed(result.methods), id(tests[0]))
    rows = []
    for job, test in zip(jobs, tests, strict=True):
        test_id = id(test)
        method = result.methods.get(test_id)
        if method is None and result.shouldStop and not (result.fixture_failed or setup_skipped):
            row = execute(job, mode)
            seconds = row['wall_seconds']
        else:
            if method is None:
                seconds = 0
                failed = not (result.fixture_failed or setup_skipped)
                output = 'ERROR: Test did not run\n' if failed else ''
            else:
                seconds, failed, output, _ = method
            status = 'fail' if failed or result.fixture_failed else 'pass'
            row = dict(test=job[0], shard=index, status=status,
                       output=f'{status.upper()}: {job[0]}\n{output}{result.fixture_output}')
        teardown = tail if test_id == tail_test else 0
        row['wall_seconds'] = round(seconds + teardown, 3)
        rows.append(row | ({'finished_at': method[3] + teardown} if method else {}))
    return rows


def progress_timeout(mode, processes):
    # Keep the two-process allowance at higher allocations. With one process
    # allow twice as long until there is a measurement at that allocation.
    return 3 * LONGEST_GROUP_SECONDS[mode] * max(1, 2 / processes)


def group_timeout(mode, processes):
    """Bound the time an individual group can occupy a process slot."""
    multiplier = 3 if mode == 'fast' else 2
    return multiplier * LONGEST_GROUP_SECONDS[mode] * max(1, 2 / processes)


default_group_timeout = group_timeout


def shutdown_pool(pool, timeout, prior_children, *, abort):
    # Python 3.12 has no public API to terminate the pool processes. Retain
    # them and the manager before shutdown clears the executor's references.
    children = tuple(pool._processes.values())
    manager = pool._executor_manager_thread
    pool.shutdown(wait=False, cancel_futures=abort)
    if manager is None:
        stop_adopted_children(prior_children)
        return ''
    if not abort:
        manager.join(timeout)
        if not manager.is_alive():
            stop_adopted_children(prior_children)
            return ''
    child_pids = {child.pid for child in children}
    stop_process_trees({child.pid for child in children if child.exitcode is None})
    # A pool process can exit while a forked child still holds its sentinel open.
    stop_adopted_children(child_pids | prior_children)
    manager.join(5)
    if manager.is_alive():
        raise TimeoutError('Test runner could not reap its stopped processes')
    stop_adopted_children(prior_children)
    return '' if abort else f'Test processes hung during shutdown after {timeout:g} seconds'


def write_result(path, record):
    temporary = path.with_name(f'.{path.name}-{uuid4().hex}.tmp')
    # Exclusive creation applies the process umask without changing it.
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(record, stream, indent=2, allow_nan=False, sort_keys=True)
            stream.write('\n')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def row_identity(row):
    return row['test'], row['shard']


def failure_details(row):
    return {key: row[key] for key in ('test', 'shard', 'wall_seconds', 'output')}


def initialize_worker():
    # Tests and product code keep the same default for their own pools.
    multiprocessing.set_start_method('fork', force=True)
    enable_child_reaping()
    # Keep this runner's grant out of checks launched by tests.
    os.environ.pop(ELASTIC_SLOTS_ENV, None)


def timing_summary(rows, stats, start):
    """Serial seconds by class and the last jobs to finish. A group without method times counts once."""
    finished, classes = stats['finished'], {}
    for row in rows:
        seconds = 0 if row_identity(row) in stats['repeated'] else row['wall_seconds']
        classes.setdefault(row['test'].rpartition('.')[0], []).append((seconds, row['test']))
    totals = [{'class': name, 'seconds': round(sum(s for s, _ in v), 3), 'tests': len({t for _, t in v}),
               'max_test_seconds': max(v)[0]} for name, v in classes.items()]
    last = sorted((finished[key], key, row['wall_seconds']) for row in rows if (key := row_identity(row)) in finished)
    return dict(total_tests=len({row['test'] for row in rows}),
                top_20_classes=sorted(totals, key=lambda item: (-item['seconds'], item['class']))[:20],
                last_15_finished=[dict(test_id=key[0], seconds=took, finish_offset_s=round(at-start, 3))
                                  for at, key, took in last[-15:]])


def collect_jobs(mode, jobs, processes, timeout, *, ceiling=None, slot_budget=None, group_timeout=None,
                 class_fixtures=None, failed_tests=None, partial_out=None, poll_interval=1.0, stats=None):
    if poll_interval <= 0:
        raise ValueError('Test runner poll interval must be positive')
    if ceiling is None:
        ceiling = processes
    if slot_budget is None:
        slot_budget = lambda: processes
    per_group_limit = default_group_timeout(mode, processes) if group_timeout is None else group_timeout
    completed = Event()
    queue = deque(group_jobs(jobs, class_fixtures=class_fixtures))
    failed_tests = failed_tests or {}
    total_jobs = sum(map(len, queue))
    in_flight = {}
    rows = []
    finished, repeated = (stats or {}).get('finished', {}), (stats or {}).get('repeated', set())
    failures = []
    error = ''
    worker_failed = False
    start = last_progress = time.monotonic()
    peak_processes = processes

    def report_failure(message, completed_jobs):
        if partial_out is None:
            return
        publish = (stats or {}).get('publish', write_result)
        publish(partial_out, dict(name=f'{mode}-tests', status='failing', completed_jobs=completed_jobs,
                total_jobs=total_jobs, failed_jobs=len(failures), wall_seconds=round(time.monotonic()-start, 3),
                error=message, failures=sorted(failures, key=row_identity)))
        print(f'partial-failure: {len(failures)} failed ({completed_jobs}/{total_jobs} done); '
              f'see {partial_out.name}', flush=True)

    def drain_completed():
        nonlocal error, last_progress, worker_failed
        group_failed = False
        for future in tuple(in_flight):
            if not future.done():
                continue
            group, started_at = in_flight.pop(future)
            exception = CancelledError('Test group was cancelled') if future.cancelled() else future.exception()
            if exception is None:
                group_rows = future.result()
            else:
                worker_failed = True
                if isinstance(exception, BrokenProcessPool) and not error:
                    error = f'{mode} test process pool interrupted: {exception}'
                detail = ''.join(traceback.format_exception(exception))
                elapsed = round(time.monotonic()-started_at, 3)
                group_rows = [dict(test=name, shard=index, status='fail', output=detail, wall_seconds=elapsed)
                              for name, index, _ in group]
                repeated.update((name, index) for name, index, _ in group[1:])
            last_progress = time.monotonic()
            rows.extend(group_rows)
            finished.update((row_identity(row), row.pop('finished_at')) for row in group_rows if 'finished_at' in row)
            for row in group_rows:
                print(f"{row['status']}: {row['test']} [{row['shard']}] {row['wall_seconds']:.3f}s", flush=True)
                if row['status'] != 'pass':
                    print(row['output'], flush=True)
                    failures.append(failure_details(row))
                    group_failed = True
        if group_failed:
            report_failure(error, len(rows))

    def record_abort(message):
        drain_completed()
        # Reporting one result can give other futures time to finish.
        while any(future.done() for future in in_flight):
            drain_completed()
        completed_jobs = len(rows)
        outstanding = []
        now = time.monotonic()
        for group, started_at in chain(in_flight.values(), ((group, None) for group in queue)):
            elapsed = 0 if started_at is None else round(now-started_at, 3)
            repeated.update((name, index) for name, index, _ in group[1:])
            for name, index, _ in group:
                job = f'{name} [{index}]'
                detail = f'{message}: {job}' if started_at is not None else f'{message}: {job} not started'
                row = dict(test=name, shard=index, status='fail', output=detail, wall_seconds=elapsed)
                rows.append(row)
                failures.append(failure_details(row))
                outstanding.append(job)
        print(f'{message}. Outstanding jobs: {", ".join(outstanding)}', flush=True)
        report_failure(message, completed_jobs)

    enable_child_reaping()
    elastic = ceiling > processes
    # Fork starts every process on the first submit in CPython 3.12. Spawn
    # lets the pool grow as the grant increases.
    context = multiprocessing.get_context('spawn' if elastic else 'fork')
    pool = ProcessPoolExecutor(max_workers=ceiling, mp_context=context,
                               initializer=initialize_worker)
    # The spawn context may start a shared resource tracker during pool setup.
    prior_children = process_children(os.getpid())
    abort = True
    try:
        while queue or in_flight:
            try:
                allowed = min(ceiling, slot_budget())
            except ValueError as exc:
                record_abort(str(exc))
                raise
            peak_processes = max(peak_processes, allowed)
            while queue and len(in_flight) < allowed:
                group = queue[0]
                if (failed_test := failed_tests.get(group[0][0])) is not None:
                    # Discovery's synthetic tests hold the original traceback and cannot be loaded by ID.
                    future = Future()
                    started_at = time.monotonic()
                    future.set_result([execute(group[0], mode, failed_test=failed_test)])
                    in_flight[future] = (queue.popleft(), started_at)
                    drain_completed()
                    continue
                if elastic:
                    pool._max_workers = len(in_flight) + 1
                started_at = time.monotonic()
                try:
                    future = pool.submit(execute_group, group, mode)
                except BrokenProcessPool as exc:
                    error = f'{mode} test process pool interrupted: {exc}'
                    break
                queue.popleft()
                in_flight[future] = (group, started_at)
                if elastic:
                    # The manager can publish an idle credit during submit.
                    # Fill the requested capacity even if submit reused it.
                    with pool._shutdown_lock:
                        while not pool._shutdown_thread and len(pool._processes) < len(in_flight):
                            pool._spawn_process()
                            pool._executor_manager_thread_wakeup.wakeup()
                future.add_done_callback(lambda _: completed.set())

            completed.clear()
            drain_completed()
            if error:
                record_abort(error)
                break
            now = time.monotonic()
            running = [(group, now-started_at) for future, (group, started_at) in in_flight.items()
                       if not future.done()]
            hung = [f'{name} [{index}] ({elapsed:.1f}s)' for group, elapsed in running
                    if elapsed >= per_group_limit for name, index, _ in group]
            remaining_progress = timeout - (now - last_progress)
            if hung:
                error = f'{mode} test group hung after {per_group_limit:g} seconds: {", ".join(hung)}'
            elif remaining_progress <= 0 and len(running) == len(in_flight):
                error = f'{mode} test runner hung after {timeout:g} seconds without a completed job'
            if error:
                record_abort(error)
                break

            if not in_flight or (queue and len(in_flight) < allowed):
                continue
            remaining_group = min((per_group_limit-elapsed for _, elapsed in running), default=poll_interval)
            wait_s = min(poll_interval, max(0.05, min(remaining_progress, remaining_group)))
            completed.wait(wait_s)
        abort = bool(error) or worker_failed
    finally:
        shutdown_error = shutdown_pool(pool, timeout, prior_children, abort=abort)
    if shutdown_error:
        print(shutdown_error, flush=True)
        report_failure(shutdown_error, len(rows))
    if stats is not None:
        stats['peak_processes'] = peak_processes
    return rows, error or shutdown_error


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode', choices=('fast','full'), required=True)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--timing-json', default=os.environ.pop('ZPDK45_TEST_TIMING_JSON', None))  # Hide from tests.
    args = parser.parse_args()
    timing = safe_path(args.timing_json, allow_missing=True) if args.timing_json else None  # Refuses links.
    out = args.out or ROOT/f'build/tests-{args.mode}.json'
    partial_path = out.with_name(out.name + '.partial')
    # Use the startup paths: a parent replaced during the run must not move a record around the timing guard.
    parent = Path(os.path.realpath(out.parent))
    shared = timing == parent/out.name
    if timing == parent/partial_path.name:
        parser.error('the timing path is the reserved partial result file')
    processes = job_budget()
    ceiling = elastic_job_ceiling()
    current_budget = elastic_slot_reader(processes, ceiling)
    current_budget()
    start = time.monotonic()
    prepend_tools_bin(os.environ)
    incoming = os.environ.get('TMPDIR')
    if incoming and not Path(incoming).resolve().is_relative_to(ROOT/'build/checks'):
        tempfile.tempdir = None
        scratch = Path(tempfile.gettempdir()).resolve()
    else:
        scratch = ROOT/'build/tmp'
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(scratch, 0o700)
    os.environ['TMPDIR'] = str(scratch)
    tempfile.tempdir = str(scratch)
    os.environ['ZPDK45_TEST_MODE'] = args.mode
    class_fixtures, failed_tests = set(), {}
    jobs = plan(args.mode, class_fixtures=class_fixtures, failed_tests=failed_tests)
    out.parent.mkdir(parents=True, exist_ok=True)
    partial_path.unlink(missing_ok=True)
    stats = {'finished': {}, 'repeated': set()} if timing else {}
    if shared:  # The live snapshot uses the shared record's checked writer and its startup destination.
        partial_path = timing.with_name(partial_path.name)
        stats['publish'] = lambda path, record: atomic_write_file(path, canonical_json(record))
    with tempfile.TemporaryDirectory(prefix='openrcx-sweep-', dir=scratch) as sweep_store:
        os.chmod(sweep_store, 0o700)
        previous = os.environ.get(SWEEP_STORE_ENV)
        os.environ[SWEEP_STORE_ENV] = sweep_store
        try:
            rows, error = collect_jobs(args.mode, jobs, processes, progress_timeout(args.mode, processes),
                                       ceiling=ceiling, slot_budget=current_budget, class_fixtures=class_fixtures,
                                       failed_tests=failed_tests, partial_out=partial_path, stats=stats)
        finally:
            if previous is None:
                os.environ.pop(SWEEP_STORE_ENV, None)
            else:
                os.environ[SWEEP_STORE_ENV] = previous
    seconds = time.monotonic()-start
    passed = not error and all(r['status']=='pass' for r in rows)
    result = dict(name='full-tests' if args.mode=='full' else 'fast-tests',
        status='pass' if passed else 'fail', wall_seconds=round(seconds,3),
        tool_versions={'python':sys.version.split()[0]},
        counts={'tests':len({r['test'] for r in rows}), 'processes':processes,
                'failed_jobs':sum(r['status']!='pass' for r in rows)},
        tests=sorted(rows, key=row_identity))
    if stats['peak_processes'] > processes:
        result['counts']['peak_processes'] = stats['peak_processes']
    if error:
        result['error'] = error
    if not shared:
        write_result(out, result)
    if timing:  # This writer refuses a link made during the run. A shared file keeps every test row.
        timed = timing_summary(rows, stats, start) | dict(mode=args.mode, jobs=processes, wall_seconds=round(seconds,3))
        safe_path(timing, allow_missing=True).parent.mkdir(parents=True, exist_ok=True)
        atomic_write_file(timing, canonical_json(result | timed if shared else timed))
    if not error:  # After publication, so that a refused write keeps the failure snapshot.
        partial_path.unlink(missing_ok=True)
    print(f"{args.mode}: {'pass' if passed else 'fail'}; {seconds:.3f} seconds", flush=True)
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(run())
