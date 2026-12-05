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
from concurrent.futures import ProcessPoolExecutor
import io
import json
import multiprocessing
import os
from queue import Empty, SimpleQueue
import time
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
EXTRA_TESTS = ROOT/'dev/tests'
EXTRA_JOBS = EXTRA_TESTS.parent/'jobs'
sys.path[:0] = [str(ROOT/'tests'), str(ROOT)]
from checks.common import job_budget
from checks.run_all import enable_child_reaping, process_children, stop_adopted_children, stop_process_trees
from generators.klayout.release import includes, kit_version
FULL_ONLY = {
    'test_stdcell_spacing.SpacingTests.test_lower_band_spacing_and_enclosures_over_template_range',
    'test_stdcell_spacing.SpacingTests.test_c0_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c1_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c2_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c3_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c4_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c5_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c6_spacing_template_sweep',
    'test_stdcells.StdCells.test_template_full_range',
    'test_stdcells.C1Cells.test_c1_full_template_envelope',
    'test_stdcells.C2Cells.test_c2_full_template_envelope',
    'test_stdcells.C3Cells.test_c3_full_template_envelope',
    'test_stdcells.C4Cells.test_c4_full_template_envelope',
    'test_stdcells.C5Cells.test_c5_full_template_envelope',
    'test_stdcells.C6Cells.test_c6_full_template_envelope',
    'test_cell_lef.CellLef.test_full_template_envelope',
    'test_stdcell_gds.StdcellGDS.test_ranges_and_fail_closed',
    'test_stdcell_gds.C6StdcellGDS.test_c6_geometry_over_template_envelope',

    'test_pcell_tapvia.TapViaGeometryTest.test_regular_interior_grid',
    'test_pcell_tapvia.TapViaGeometryTest.test_exhaustive_finite_via_domain',
    'test_pcell_tapvia.TapViaGeometryTest.test_every_tap_dimension_on_each_axis',

    'test_sram_family_replay.SramFamilyReplay.test_relocated_single_and_mixed_designs_at_rated_load',
    'test_sram_family_replay.SramFamilyReplay.test_relocated_single_and_mixed_designs_between_grid_points',
    'test_sram_family_replay.SramFamilyReplay.test_reversed_corner_sides_in_opensta',
    'test_sram_family_replay.SramFamilyReplay.test_opensta_numeric_oracle_refuses_wrong_arrival',
    'test_sram_family_replay.SramFamilyReplay.test_opensta_refuses_control_slew_outside_grid',
}
SHARDED = {'test_pcell_mos.MOSLayoutTests.test_drawn_m_range_and_dummies'}
CLASS_FIXTURES = {
    'test_sram_liberty_release.SramLibertyRelease',
    'test_sram_liberty_release.SramMeasuredEvidence',
    'test_sram_family_replay.SramFamilyReplay',
}

# These jobs have taken more than a minute in recent runs. Start them before
# the short tests so the remaining queue can finish in parallel.
LONG_RUNNING_TESTS = (
    'test_release_selection.ReleaseCommandTests.test_complete_command_checks_its_publication_and_preserves_runner_failure',
    'test_cell_junction.CellJunctionTests.test_width_corners_grid_and_seeded_joint_points',
    'test_release_selection.ReleaseCommandTests.test_pages_and_installed_caches_across_version_changes',
    'test_release_selection.ReleaseCommandTests.test_complete_saved_passes_survive_a_fresh_build_and_release_round_trip',
    'test_release_selection.ReleaseCommandTests.test_saved_rows_follow_their_check_inputs',
    'test_kit_release.KitReleaseTests.test_clean_make_pdk_at_both_versions_and_installed_sram_at_1_1',
    'test_installed_liberty.InstalledLiberty.test_all_readers_accept_both_complete_final_releases',
    'test_release_selection.ReleaseCommandTests.test_selectable_kits_build_round_trip_and_refuse_other_versions',
    'test_io_cells.IOCells.test_supply_pad_resistance_mesh_converges',
)
START_PRIORITY = {name: index for index, name in enumerate(LONG_RUNNING_TESTS)}

# Bound the longest submitted group, including shared setup and teardown.
# With two processes, the publication fixture took up to 277.6 s in
# normal runs and 590 s under load. Round the loaded basis up to 600 s.
LONGEST_GROUP_SECONDS = {'fast': 600, 'full': 600}


def flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


def plan(mode):
    ids = [t.id() for t in flatten(unittest.defaultTestLoader.discover(str(ROOT/'tests')))]
    selected = kit_version()
    ids = [name for name in ids if includes('tests/'+name.split('.')[0]+'.py', selected)]
    if EXTRA_TESTS.is_dir():
        extra = unittest.TestLoader().discover(str(EXTRA_TESTS))
        ids.extend(t.id() for t in flatten(extra))
    missing = (FULL_ONLY | SHARDED) - set(ids)
    if missing:
        raise ValueError('Test partition refers to missing tests: '+str(sorted(missing)))
    return [(identity, index, 4 if identity in SHARDED else 1)
            for identity in ids if mode == 'full' or identity not in FULL_ONLY
            for index in range(4 if identity in SHARDED else 1)]


def group_jobs(jobs):
    """Keep shared fixtures together and submit long jobs before the short ones."""
    groups = []
    classes = {}
    for job in jobs:
        class_name = job[0].rpartition('.')[0]
        if class_name in CLASS_FIXTURES and job[1:] == (0, 1):
            if class_name not in classes:
                classes[class_name] = []
                groups.append(classes[class_name])
            classes[class_name].append(job)
        else:
            groups.append([job])

    def priority(group):
        name = group[0][0]
        if name in FULL_ONLY or name in SHARDED or len(group) > 1:
            return len(START_PRIORITY)
        return START_PRIORITY.get(name, len(START_PRIORITY) + 1)

    return sorted(groups, key=priority)


def set_test_environment(mode, index, count):
    os.environ.update(ZPDK45_TEST_MODE=mode, ZPDK45_TEST_SHARD=str(index), ZPDK45_TEST_SHARDS=str(count))


def execute(job, mode):
    identity, index, count = job
    set_test_environment(mode, index, count)
    output = io.StringIO()
    start = time.monotonic()
    result = unittest.TextTestRunner(stream=output).run(unittest.defaultTestLoader.loadTestsFromName(identity))
    return dict(test=identity, shard=index, status='pass' if result.wasSuccessful() else 'fail',
                wall_seconds=round(time.monotonic()-start,3), output=output.getvalue())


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
        self.methods[id(test)] = now - self.last_stop, failed, output
        self.last_stop = now


def execute_group(jobs, mode):
    if len(jobs) == 1:
        return [execute(jobs[0], mode)]

    _, index, count = jobs[0]
    set_test_environment(mode, index, count)
    start = time.monotonic()
    names = [identity for identity, _, _ in jobs]
    tests = list(flatten(unittest.defaultTestLoader.loadTestsFromNames(names)))
    if [test.id() for test in tests] != names or len({type(test) for test in tests}) != 1:
        # Keep the original unittest reports when a name cannot be loaded.
        return [execute(job, mode) for job in jobs]

    result = ClassResult(start)
    unittest.TestSuite(tests).run(result)
    tail = time.monotonic() - result.last_stop
    result.record_fixtures()
    # The first method includes setup. Charge teardown to the last method,
    # or put all fixture time on the first row if setup prevented execution.
    tail_row = len(tests) - 1 if result.methods else 0
    rows = []
    for position, (identity, test) in enumerate(zip(names, tests, strict=True)):
        seconds, failed, output = result.methods.get(id(test), (0, False, ''))
        if position == tail_row:
            seconds += tail
        status = 'fail' if failed or result.fixture_failed else 'pass'
        rows.append(dict(test=identity, shard=index, status=status, wall_seconds=round(seconds, 3),
                         output=f'{status.upper()}: {identity}\n{output}{result.fixture_output}'))
    return rows


def progress_timeout(mode, processes):
    # Keep the two-process allowance at higher allocations. With one process
    # allow twice as long until there is a measurement at that allocation.
    return 3 * LONGEST_GROUP_SECONDS[mode] * max(1, 2 / processes)


def shutdown_pool(pool, timeout, prior_children, *, abort):
    # Python 3.12 has no public API to terminate the pool processes. Retain
    # them and the manager before shutdown clears the executor's references.
    children = tuple(pool._processes.values())
    manager = pool._executor_manager_thread
    pool.shutdown(wait=False, cancel_futures=abort)
    if manager is None:
        return ''
    if not abort:
        manager.join(timeout)
        if not manager.is_alive():
            return ''
    child_pids = {child.pid for child in children}
    stop_process_trees({child.pid for child in children if child.exitcode is None})
    # A pool process can exit while a forked child still holds its sentinel open.
    stop_adopted_children(child_pids | prior_children)
    manager.join(5)
    if manager.is_alive():
        raise TimeoutError('Test runner could not reap its stopped processes')
    return '' if abort else f'Test processes hung during shutdown after {timeout:g} seconds'


def collect_jobs(mode, jobs, processes, timeout):
    completed = SimpleQueue()
    pending = {}
    rows = []
    error = ''
    prior_children = process_children(os.getpid())
    pool = ProcessPoolExecutor(max_workers=processes, mp_context=multiprocessing.get_context('fork'),
                               initializer=enable_child_reaping)
    try:
        for group in group_jobs(jobs):
            future = pool.submit(execute_group, group, mode)
            pending[future] = group
            future.add_done_callback(completed.put)
        while pending:
            try:
                future = completed.get(timeout=timeout)
            except Empty:
                # The future can finish just before its manager invokes the
                # callback. Take that result before declaring a hang.
                future = next((job for job in pending if job.done()), None)
                if future is None:
                    outstanding = [f'{name} [{index}]' for group in pending.values()
                                   for name, index, _ in group]
                    error = f'{mode} test runner hung after {timeout:g} seconds without a completed job'
                    print(f'{error}. Outstanding jobs: {", ".join(outstanding)}', flush=True)
                    break
            if future not in pending:
                continue
            del pending[future]
            for row in future.result():
                rows.append(row)
                print(f"{row['status']}: {row['test']} [{row['shard']}] {row['wall_seconds']:.3f}s", flush=True)
                if row['status'] != 'pass':
                    print(row['output'], flush=True)
    except BaseException:
        shutdown_pool(pool, timeout, prior_children, abort=True)
        raise
    shutdown_error = shutdown_pool(pool, timeout, prior_children, abort=bool(error))
    for group in pending.values():
        rows.extend(dict(test=name, shard=index, status='fail', output=f'{error}: {name} [{index}]')
                    for name, index, _ in group)
    if shutdown_error:
        print(shutdown_error, flush=True)
    return rows, error or shutdown_error


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode', choices=('fast','full'), required=True)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    processes = job_budget()
    enable_child_reaping()
    start = time.monotonic()
    scratch = ROOT/'build/tmp'
    scratch.mkdir(parents=True, exist_ok=True)
    os.environ['TMPDIR'] = str(scratch)
    tempfile.tempdir = str(scratch)
    jobs = plan(args.mode)
    rows, error = collect_jobs(args.mode, jobs, processes, progress_timeout(args.mode, processes))
    seconds = time.monotonic()-start
    passed = not error and all(r['status']=='pass' for r in rows)
    out = args.out or ROOT/f'build/tests-{args.mode}.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    result = dict(name='full-tests' if args.mode=='full' else 'fast-tests',
        status='pass' if passed else 'fail', wall_seconds=round(seconds,3), tool_versions={'python':sys.version.split()[0]},
        counts={'tests':len({r['test'] for r in rows}), 'processes':processes, 'failed_jobs':sum(r['status']!='pass' for r in rows)},
        tests=rows)
    if error:
        result['error'] = error
    out.write_text(json.dumps(result, indent=2, allow_nan=False)+'\n')
    print(f"{args.mode}: {'pass' if passed else 'fail'}; {seconds:.3f} seconds", flush=True)
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(run())
