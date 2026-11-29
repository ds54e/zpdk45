# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Matrix identity, publication, single-flight solves and layout admission."""
from copy import deepcopy
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from functools import cache, partial
import json
import multiprocessing
import os
from pathlib import Path
from queue import Empty
import signal
import subprocess
import sys
import tempfile
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import numpy as np

from generators.pex import coefficients as coeff, field_solver, section_store as store
from generators.pex.solve_layout import calculate_many
from tests.hvt_fit_fixture import (
    FixtureHang, REAP_SECONDS, assert_reaped, assert_stopped, fixture_processes, fixture_timing, wait_for_event,
)

# Retain the limits from the 0.059 s publication and 0.076 s contention tests.
STORE_WAIT_SECONDS = 10


def sample():
    env = coeff.Environment(1, 2, None, ((0, 3, 2.5),))
    return coeff.section_mesh(env, [1], resolution=10, extent=4)


def contender(path, key, mesh, start, results, calls):
    code = store.solve_matrix.__code__
    def count_solves(frame, event, _):
        if event == 'call' and frame.f_code is code:
            with calls.get_lock():
                calls.value += 1
    wait_for_marker(start, 'PEX cache contender waiting for start')
    previous = sys.getprofile()
    sys.setprofile(count_solves)
    try:
        matrix, count, _ = store.obtain(path, (key, mesh))
    finally:
        sys.setprofile(previous)
    results.put((matrix.matrix_F_per_m.tolist(), count))


def doubled(*args):
    solution = ORIGINAL_SOLVE(*args)
    return replace(solution, matrix_F_per_m=2*solution.matrix_F_per_m)


ORIGINAL_SOLVE = field_solver.solve


def install_worker_fault():
    field_solver.solve = doubled


class DoubledFlux:
    def __getattr__(self, name):
        return getattr(np, name)

    class add:
        @staticmethod
        def at(target, indices, flux):
            np.add.at(target, indices, 2*flux)


def interrupted_publish(path, key, mesh, staged, release):
    # Pause after the full staging write, immediately before publication.
    # An atomic marker stays readable if the writer dies while notifying.
    move = Path.replace
    def pause(source, target):
        staged.touch(exist_ok=False)
        wait_for_event(release, 'staged PEX publisher waiting for release', STORE_WAIT_SECONDS)
        return move(source, target)
    with patch.object(Path, 'replace', pause):
        store.obtain(path, (key, mesh))


def worker_status(process, operation):
    status = process.exitcode
    if status:
        raise subprocess.CalledProcessError(status, f'{operation} ({process.name})')
    return status


def wait_for_marker(marker, operation, process=None):
    with fixture_timing(operation):
        deadline = monotonic() + STORE_WAIT_SECONDS
        while True:
            status = worker_status(process, operation) if process is not None else None
            if marker.exists():
                return
            if status is not None:
                raise AssertionError(f'{operation}: writer exited without a staging marker')
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise FixtureHang(operation, STORE_WAIT_SECONDS)
            sleep(min(.02, remaining))


def wait_for_stage(staged, writer):
    wait_for_marker(staged, 'PEX writer staging the record', writer)


def receive_contender(results, children):
    operation = 'PEX contender result queue'
    with fixture_timing(operation):
        deadline = monotonic() + STORE_WAIT_SECONDS
        while True:
            statuses = [worker_status(process, operation) for process in children]
            all_exited = None not in statuses
            remaining = max(0, deadline - monotonic())
            try:
                return results.get(timeout=0 if all_exited else min(.02, remaining))
            except Empty as error:
                if all_exited:
                    raise AssertionError(f'{operation}: missing results after all senders exited') from None
                if remaining == 0:
                    raise FixtureHang(operation, STORE_WAIT_SECONDS) from error


def join_worker(process, operation, timeout):
    with fixture_timing(operation):
        process.join(timeout)
        if process.exitcode is None:
            raise FixtureHang(operation, timeout)


class SectionStoreTests(unittest.TestCase):
    def test_key_covers_actual_inputs_and_solver_identity(self):
        mesh = sample()
        x, y, rects, bands, boundary = mesh
        x = np.asarray(x)
        identity = store.solver_identity(coeff.identities())
        key = store.matrix_key(identity, mesh)
        for index, changed in enumerate((x * 1.01, y + .01,
                                          [replace(rects[0], right=rects[0].right + .01)],
                                          [(a,b,e*1.01) for a,b,e in bands], {'top':'lower'})):
            inputs = list(mesh)
            inputs[index] = changed
            with self.subTest(index=index):
                self.assertNotEqual(key, store.matrix_key(identity, inputs))
        for label, rect in (('terminal', replace(rects[0], terminal='other')),
                            ('bottom', replace(rects[0], bottom=1.99))):
            with self.subTest(label=label):
                self.assertNotEqual(key, store.matrix_key(identity, (x,y,[rect],bands,boundary)))
        for field in identity:
            if isinstance(identity[field], dict):
                for name in identity[field]:
                    altered = deepcopy(identity)
                    altered[field][name] = 'different'
                    self.assertNotEqual(key, store.matrix_key(altered, mesh))
            else:
                self.assertNotEqual(key, store.matrix_key({**identity,field:'different'}, mesh))
        equivalent = x.tolist(), y.copy(), tuple(rects), [tuple(map(float,b)) for b in bands], dict(boundary)
        self.assertEqual(key, store.matrix_key(identity, equivalent))

    def test_publish_is_atomic_and_killed_writer_releases_key(self):
        ctx = multiprocessing.get_context('fork')
        mesh = sample()
        key = store.matrix_key({}, mesh)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            entry = path/(key+'.json')
            staged, release = path/'staged', ctx.Event()
            writer = ctx.Process(target=interrupted_publish, args=(path,key,mesh,staged,release))
            with fixture_processes('stopped PEX process exit') as children:
                children.append(writer)
                writer.start()
                wait_for_stage(staged, writer)
                partial = entry.with_suffix('.partial').exists()
                published = store.read_entry(entry, key)
            if writer.exitcode != -signal.SIGKILL:
                worker_status(writer, 'PEX writer exit after staging')
            self.assertEqual(writer.exitcode, -signal.SIGKILL)
            self.assertTrue(partial)
            self.assertIsNone(published)
            self.assertFalse(entry.exists())
            matrix, count, _ = store.obtain(path, (key, mesh))
            self.assertEqual(count, 1)
            self.assertFalse(entry.with_suffix('.partial').exists())
            self.assertEqual(matrix.terminals, ('lower', 'wire0'))
            self.assertFalse(matrix.matrix_F_per_m.flags.writeable)
            before = entry.stat()
            cached, count, _ = store.obtain(path, (key, mesh))
            self.assertEqual(count, 0)
            self.assertEqual(before.st_ino, entry.stat().st_ino)
            self.assertEqual(before.st_mtime_ns, entry.stat().st_mtime_ns)
            np.testing.assert_array_equal(matrix.matrix_F_per_m, cached.matrix_F_per_m)

    def test_writer_exit_before_staging_preserves_the_status(self):
        def fail_before_staging(*_args):
            sys.exit(7)

        with (patch(__name__ + '.interrupted_publish', new=fail_before_staging),
              self.assertRaises(subprocess.CalledProcessError) as seen):
            self.test_publish_is_atomic_and_killed_writer_releases_key()
        self.assertEqual(seen.exception.returncode, 7)
        self.assertIn('PEX writer staging the record', str(seen.exception))
        self.assertNotIn('hung', str(seen.exception))

    def test_writer_exit_during_staging_notification_preserves_the_status(self):
        publish = interrupted_publish
        self.assertEqual(STORE_WAIT_SECONDS, 10)
        with tempfile.TemporaryDirectory() as scratch:
            evidence = Path(scratch)/'notification-pid'

            def fail_during_notification(path, key, mesh, staged, release):
                def fail_at_marker(marker, *, exist_ok):
                    assert marker == staged and not exist_ok
                    assert (path/(key+'.partial')).exists()
                    evidence.write_text(str(os.getpid()))
                    sys.exit(7)

                with patch.object(Path, 'touch', fail_at_marker):
                    publish(path, key, mesh, staged, release)

            with (patch(__name__ + '.interrupted_publish', new=fail_during_notification),
                  patch(__name__ + '.STORE_WAIT_SECONDS', .45),
                  self.assertRaises(subprocess.CalledProcessError) as seen):
                self.test_publish_is_atomic_and_killed_writer_releases_key()
            self.assertEqual(seen.exception.returncode, 7)
            self.assertIn('PEX writer staging the record', str(seen.exception))
            self.assertNotIn('hung', str(seen.exception))
            assert_reaped(self, int(evidence.read_text()))

    def assert_writer_failure_after_staging(self, status):
        publish, touch, stage = interrupted_publish, Path.touch, wait_for_stage
        self.assertEqual(STORE_WAIT_SECONDS, 10)

        def seen_marker(staged):
            return staged.with_name('parent-saw-staging')

        def fail_after_notification(path, key, mesh, staged, release):
            def publish_then_fail(marker, *, exist_ok):
                touch(marker, exist_ok=exist_ok)
                wait_for_marker(seen_marker(marker), 'PEX writer waiting for the parent to see staging')
                if status < 0:
                    signal.signal(-status, signal.SIG_DFL)
                    signal.pthread_sigmask(signal.SIG_UNBLOCK, {-status})
                    signal.raise_signal(-status)
                sys.exit(status)

            with patch.object(Path, 'touch', publish_then_fail):
                publish(path, key, mesh, staged, release)

        def allow_the_writer_to_exit(staged, writer):
            # Exercise the exit after the parent has already accepted the marker.
            stage(staged, writer)
            touch(seen_marker(staged), exist_ok=False)
            join_worker(writer, 'PEX writer exit after staging', STORE_WAIT_SECONDS)

        with (patch(__name__ + '.interrupted_publish', new=fail_after_notification),
              patch(__name__ + '.wait_for_stage', new=allow_the_writer_to_exit),
              patch(__name__ + '.STORE_WAIT_SECONDS', .45),
              self.assertRaises(subprocess.CalledProcessError) as seen):
            self.test_publish_is_atomic_and_killed_writer_releases_key()
        self.assertEqual(seen.exception.returncode, status)
        self.assertIn('PEX writer exit after staging', str(seen.exception))
        self.assertNotIn('hung', str(seen.exception))

    def test_writer_exit_after_staging_preserves_the_status(self):
        self.assert_writer_failure_after_staging(7)

    def test_writer_signal_after_staging_is_not_the_expected_kill(self):
        self.assert_writer_failure_after_staging(-signal.SIGTERM)

    def test_all_malformed_entries_raise_one_error_naming_the_file(self):
        mesh = sample()
        key = store.matrix_key({}, mesh)
        data = store.solve_matrix(mesh)

        def entry(matrix):
            return store.encoded(dict(key=key, matrix=matrix,
                                      sha256=store.digest(store.encoded([key, matrix]))))

        original = entry(data)
        damaged = json.loads(original)
        damaged['matrix'][1][0][0] *= 2  # Change a value without updating the checksum.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/(key+'.json')
            for payload in (b'', original[:-2], b'{}', b'\xff', store.encoded(damaged),
                            entry([data[0], [[1.]], *data[2:]]),
                            entry([data[0], [[1., 2.], [3., '4.']], *data[2:]]),
                            entry([data[0], data[1], -1, data[3]])):
                with self.subTest(payload=payload):
                    path.write_bytes(payload)
                    with self.assertRaises(ValueError) as seen:
                        store.obtain(path.parent, (key, mesh))
                    self.assertEqual(str(seen.exception), f'Invalid solved section entry {path}')
                    self.assertEqual(path.read_bytes(), payload)

    def test_failed_flush_cannot_publish(self):
        mesh = sample()
        key = store.matrix_key({}, mesh)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            with patch.object(os, 'fsync', side_effect=OSError('flush failed')), \
                    self.assertRaisesRegex(OSError, 'flush failed'):
                store.obtain(path, (key, mesh))
            self.assertFalse((path/(key+'.json')).exists())
            self.assertFalse((path/(key+'.partial')).exists())
            self.assertEqual(store.obtain(path, (key, mesh))[1], 1)

    def test_concurrent_identical_requests_solve_once(self):
        ctx = multiprocessing.get_context('fork')
        mesh = sample()
        key = store.matrix_key({}, mesh)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            start, results, calls = path/'start', ctx.Queue(), ctx.Value('i', 0)
            processes = [ctx.Process(target=contender,args=(path,key,mesh,start,results,calls))
                       for _ in range(2)]
            try:
                with fixture_processes('stopped PEX process exit') as children:
                    children.extend(processes)
                    for process in processes:
                        process.start()
                    start.touch(exist_ok=False)
                    first, second = (receive_contender(results, children) for _ in processes)
                    self.assertEqual(first[0], second[0])
                    self.assertEqual(first[1] + second[1], 1)
                    self.assertEqual(calls.value, 1)
                    for process in processes:
                        join_worker(process, 'PEX cache contender exit', STORE_WAIT_SECONDS)
            finally:
                results.close()
            self.assertEqual([process.exitcode for process in processes], [0,0])

    def test_killed_contender_cannot_block_start_or_hide_its_exit(self):
        self.assertEqual(STORE_WAIT_SECONDS, 10)
        ctx = multiprocessing.get_context('fork')
        results, calls = ctx.Queue(), ctx.Value('i', 0)
        mesh = sample()
        key = store.matrix_key({}, mesh)
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch)
            start = path/'start'
            waiting = [path/f'waiting-{index}' for index in range(2)]
            sleep_for_poll = sleep

            def record_wait(marker):
                def pause(seconds):
                    marker.touch()
                    sleep_for_poll(seconds)

                with patch(__name__ + '.sleep', new=pause):
                    contender(path, key, mesh, start, results, calls)

            try:
                with (patch(__name__ + '.STORE_WAIT_SECONDS', .45),
                      fixture_processes('stopped PEX process exit') as children):
                    children.extend(ctx.Process(target=record_wait, args=(marker,)) for marker in waiting)
                    for process in children:
                        process.start()
                    for marker in waiting:
                        wait_for_marker(marker, 'PEX contender entering the start wait')
                    for process in children:
                        self.assertIsNone(worker_status(process, 'PEX contender entering the start wait'))
                    self.assertEqual(calls.value, 0)
                    children[0].kill()
                    join_worker(children[0], 'PEX cache contender exit', STORE_WAIT_SECONDS)
                    start.touch(exist_ok=False)
                    with self.assertRaises(subprocess.CalledProcessError) as seen:
                        receive_contender(results, children)
                    self.assertEqual(seen.exception.returncode, -signal.SIGKILL)
                    self.assertNotIn('hung', str(seen.exception))
                assert_reaped(self, *(process.pid for process in children))
            finally:
                results.close()

    def test_contenders_exiting_without_results_report_the_original_status(self):
        ctx = multiprocessing.get_context('fork')
        results = ctx.Queue()
        try:
            with fixture_processes('stopped PEX process exit') as children:
                children.extend(ctx.Process(target=sys.exit, args=(7,)) for _ in range(2))
                for process in children:
                    process.start()
                with self.assertRaises(subprocess.CalledProcessError) as seen:
                    receive_contender(results, children)
                self.assertEqual(seen.exception.returncode, 7)
                self.assertNotIn('hung', str(seen.exception))
                for process in children:
                    join_worker(process, 'PEX cache contender exit', STORE_WAIT_SECONDS)
                self.assertEqual([process.exitcode for process in children], [7, 7])
        finally:
            results.close()

    def test_contenders_exiting_zero_without_results_report_missing_results(self):
        ctx = multiprocessing.get_context('fork')
        results = ctx.Queue()
        try:
            with fixture_processes('stopped PEX process exit') as children:
                children.extend(ctx.Process(target=sys.exit, args=(0,)) for _ in range(2))
                for process in children:
                    process.start()
                with self.assertRaisesRegex(AssertionError, 'PEX contender result queue.*missing results') as seen:
                    receive_contender(results, children)
                self.assertNotIn('hung', str(seen.exception))
                self.assertEqual([process.exitcode for process in children], [0, 0])
        finally:
            results.close()

    def test_both_contenders_refuse_to_touch_store_without_start(self):
        self.assertEqual(STORE_WAIT_SECONDS, 10)
        ctx = multiprocessing.get_context('fork')
        errors, calls = ctx.Queue(), ctx.Value('i', 0)
        mesh = sample()
        key = store.matrix_key({}, mesh)

        def before_start(index):
            with patch(__name__ + '.STORE_WAIT_SECONDS', .05):
                try:
                    contender(directory, key, mesh, directory/'start', errors, calls)
                except FixtureHang as error:
                    errors.put((index, str(error)))

        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(scratch)
            processes = [ctx.Process(target=before_start, args=(index,)) for index in range(2)]
            try:
                with fixture_processes('stopped PEX process exit') as children:
                    children.extend(processes)
                    for process in processes:
                        process.start()
                    messages = [receive_contender(errors, children) for _ in processes]
                    self.assertEqual(sorted(messages), [(i, 'PEX cache contender waiting for start hung '
                                                           '(timed out after 0.05 seconds)') for i in range(2)])
                    for process in processes:
                        join_worker(process, 'PEX cache contender exit', STORE_WAIT_SECONDS)
                    self.assertEqual([process.exitcode for process in processes], [0, 0])
                    self.assertEqual(calls.value, 0)
                    self.assertEqual(list(directory.iterdir()), [])
            finally:
                errors.close()

    def test_publisher_with_no_release_cannot_publish_its_staged_record(self):
        self.assertEqual(STORE_WAIT_SECONDS, 10)
        ctx = multiprocessing.get_context('fork')
        release, errors = ctx.Event(), ctx.Queue()
        mesh = sample()
        key = store.matrix_key({}, mesh)

        def withhold_release():
            with patch(__name__ + '.STORE_WAIT_SECONDS', .5):
                try:
                    interrupted_publish(directory, key, mesh, staged, release)
                except FixtureHang as error:
                    errors.put(str(error))

        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(scratch)
            staged = directory/'staged'
            writer = ctx.Process(target=withhold_release)
            try:
                with fixture_processes('stopped PEX process exit') as children:
                    children.append(writer)
                    writer.start()
                    wait_for_stage(staged, writer)
                    self.assertIn('staged PEX publisher waiting for release hung', receive_contender(errors, children))
                    join_worker(writer, 'PEX publisher exit', STORE_WAIT_SECONDS)
                    self.assertEqual(writer.exitcode, 0)
                    self.assertFalse((directory/(key+'.partial')).exists())
                    self.assertIsNone(store.read_entry(directory/(key+'.json'), key))
            finally:
                errors.close()

    def test_hung_publisher_reaps_its_same_group_child(self):
        self.assertEqual(STORE_WAIT_SECONDS, 10)
        with tempfile.TemporaryDirectory() as scratch:
            marker = Path(scratch)/'writer-pids'

            def publish_with_child(*_args):
                pid = os.fork()
                if pid == 0:
                    sleep(30)
                    os._exit(0)
                marker.write_text(f'{os.getpid()} {pid} {os.getpgrp()} {os.getpgid(pid)}')
                sleep(30)

            with (patch(__name__ + '.interrupted_publish', new=publish_with_child),
                  patch(__name__ + '.STORE_WAIT_SECONDS', .45),
                  self.assertRaisesRegex(FixtureHang, 'PEX writer staging the record hung')):
                self.test_publish_is_atomic_and_killed_writer_releases_key()
            writer, child, writer_group, child_group = map(int, marker.read_text().split())
            self.assertEqual(writer_group, child_group)
            assert_reaped(self, writer, child)

    def test_staging_queue_and_join_guards_stop_a_blocked_worker(self):
        self.assertEqual(STORE_WAIT_SECONDS, 10)
        self.assertEqual(REAP_SECONDS, 10)
        ctx = multiprocessing.get_context('fork')
        release, results = ctx.Event(), ctx.Queue()
        process = ctx.Process(target=release.wait)
        try:
            with (tempfile.TemporaryDirectory() as scratch,
                  fixture_processes('stopped PEX process exit') as children,
                  patch(__name__ + '.STORE_WAIT_SECONDS', .05)):
                children.append(process)
                process.start()
                with self.assertRaisesRegex(FixtureHang, 'PEX writer staging the record hung'):
                    wait_for_stage(Path(scratch)/'staged', process)
                with self.assertRaisesRegex(FixtureHang, 'PEX contender result queue hung'):
                    receive_contender(results, children)
                with self.assertRaisesRegex(FixtureHang, 'PEX cache contender exit hung'):
                    join_worker(process, 'PEX cache contender exit', STORE_WAIT_SECONDS)
        finally:
            results.close()
        assert_stopped(self, process.pid)
        self.assertLess(process.exitcode, 0)

    def test_faults_neither_mask_a_changed_answer_nor_publish_one(self):
        from checks.pex import qualification

        # The controls change the live identities while the qualification
        # record on disk stays fixed.
        self.enterContext(patch.object(qualification, 'load_record', cache(qualification.load_record)))
        request = dict(shapes=[dict(net='A',layer='metal1',rect=[0,0,65,650])],
                       substrate='body',order=['metal1'],section_limit=1)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, ZPDK45_JOBS='1'):
            path = Path(directory)
            good, = calculate_many([request], path)
            warm, = calculate_many([request], path)
            self.assertEqual(warm['report']['section_solves'], 0)
            self.assertEqual(good['caps'], warm['caps'])
            files = {p.name:p.read_bytes() for p in path.iterdir()}
            with patch.object(field_solver, 'solve', doubled), \
                    patch.object(store, 'read_entry', side_effect=AssertionError('Read shared fault data')):
                changed, = calculate_many([request], path)
                unseen = deepcopy(request)
                unseen['shapes'][0]['rect'][2] += 5
                calculate_many([unseen], path)
            self.assertNotEqual(changed['caps'], good['caps'])
            self.assertEqual(changed['report']['section_solves'], 1)
            self.assertEqual(changed['report']['section_store'], dict(status='bypassed', reason='solver replaced'))
            self.assertEqual(warm['report']['section_store'], dict(status='used'))
            plain, = calculate_many([request])
            self.assertEqual(set(plain['report']), set(good['report'])-{'section_store'})
            self.assertEqual(files, {p.name:p.read_bytes() for p in path.iterdir()})
            # A deliberately altered source tree also gets no shared directory.
            sources = coeff.identities()
            for name in sources:
                with self.subTest(source=name), \
                        patch.object(coeff, 'identities', return_value={**sources,name:'altered'}):
                    self.assertIsNone(store.SectionStore(path/'other').directory)
                    stale, = calculate_many([request], path/'other')
                    self.assertEqual(stale['report']['section_store']['status'], 'bypassed')
                    self.assertIn('sources differ', stale['report']['section_store']['reason'])
            self.assertFalse((path/'other').exists())

    def test_pool_worker_replacement_bypasses_warm_and_cold_entries(self):
        env = coeff.Environment(1, 2, None, ((0, 3, 2.5),))
        requests = [(env, (1,), None), (env, (2,), None)]
        pool = partial(ProcessPoolExecutor, mp_context=multiprocessing.get_context('fork'),
                       initializer=install_worker_fault)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            shared = store.SectionStore(path)
            values, _, _, _ = shared.sections(requests[:1], 1)
            files = {entry.name:entry.read_bytes() for entry in path.iterdir()}
            with patch.object(store, 'ProcessPoolExecutor', pool):
                changed, count, _, reason = shared.sections(requests, 2)
                store.SectionStore(path/'unused').sections(requests, 2)
            self.assertIs(field_solver.solve, ORIGINAL_SOLVE)
            self.assertNotEqual(changed[0], values[0])
            self.assertEqual(count, 2)
            self.assertEqual(reason, 'solver replaced')
            self.assertEqual(files, {entry.name:entry.read_bytes() for entry in path.iterdir()})

    def test_numpy_proxy_bypasses_warm_and_cold_entries(self):
        mesh = sample()
        key = store.matrix_key({}, mesh)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            good, _, _ = store.obtain(path, (key, mesh))
            files = {entry.name:entry.read_bytes() for entry in path.iterdir()}
            with patch.object(field_solver, 'np', DoubledFlux()), \
                    patch.object(store, 'read_entry', side_effect=AssertionError('Read shared fault data')):
                for entry_key in (key, 'unseen'):
                    changed, count, reason = store.obtain(path, (entry_key, mesh))
                    self.assertEqual(count, 1)
                    self.assertEqual(reason, 'solver replaced')
                    np.testing.assert_array_equal(changed.matrix_F_per_m, 2*good.matrix_F_per_m)
            self.assertEqual(files, {entry.name:entry.read_bytes() for entry in path.iterdir()})

    def test_each_matched_control_has_its_own_matrix(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            for expected in (3, 1, 0):
                provider = coeff.Coefficients(section_limit=1)
                provider.collect()
                provider.pair('metal1',65,130,65,'poly')
                provider.finish(1, store.SectionStore(path))
                self.assertEqual(provider.report()['section_solves'], expected)
                self.assertEqual(len(provider.section_keys), 3)
                self.assertEqual(provider.report()['distinct_sections'], 1)
                value = provider.pair('metal1',65,130,65,'poly')
                if expected == 3:
                    baseline = value
                    control = path / (provider.section_keys[-1] + '.json')
                    self.assertEqual(store.read_entry(control, control.stem).terminals, ('lower','wire1'))
                    control.unlink()
                else:
                    self.assertEqual(value, baseline)

    def test_stored_matrices_count_towards_each_layouts_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            shared = store.SectionStore(directory)
            for limit in (2, 2, 1):
                provider = coeff.Coefficients(section_limit=limit)
                provider.collect()
                for width in (65,130):
                    provider.isolated('metal1', width)
                if limit == 1:
                    with patch.object(shared, 'sections', side_effect=AssertionError('Lookup before limit')), \
                            self.assertRaisesRegex(ValueError, '2 distinct cross sections'):
                        provider.finish(1, shared)
                else:
                    existing = len(list(Path(directory).glob('*.json')))
                    provider.finish(1, shared)
                    self.assertEqual(provider.report()['distinct_sections'], 2)
                    self.assertEqual(provider.report()['section_solves'], 2-existing)

    def test_check_store_is_fresh_and_removed_after_each_run(self):
        from checks import run_all
        observed = []
        def check(name, jobs, directory):
            self.assertTrue(Path(directory).is_dir())
            observed.append((name, jobs, directory))
            return name
        names = ['pex', 'pex/field', 'guide']
        with tempfile.TemporaryDirectory() as parent, patch.object(run_all, 'BUILD', Path(parent)), \
                patch.object(run_all, 'check_order', return_value=names), patch.object(run_all, 'run_one', check):
            for _ in range(2):
                self.assertEqual(run_all.run_checks(3,2), names)
                self.assertFalse(Path(observed[-1][2]).exists())
            paths = [row[2] for row in observed]
            self.assertEqual(len(set(paths[:3])), 1)
            self.assertEqual(len(set(paths[3:])), 1)
            self.assertNotEqual(paths[0],paths[3])

    def test_clean_guide_shell_accepts_only_the_named_store(self):
        import time
        from checks.guide.check import shell_blocks
        with tempfile.TemporaryDirectory() as parent, patch.dict(os.environ,
                ZPDK45_PEX_SECTION_STORE='ambient', ZPDK45_CHECK_SECTION_STORE='private',
                PYTHONPATH='ambient'):
            root = Path(parent)
            for directory, expected in ((None, ''), (root/'named store',str(root/'named store'))):
                script = 'test -z "${PYTHONPATH-}${ZPDK45_CHECK_SECTION_STORE-}"\n'
                script += 'echo "${ZPDK45_PEX_SECTION_STORE-}"\n'
                logs = root/('named' if directory else 'clean')
                shell_blocks([('extraction',script)],root,logs,root,time.monotonic()+10,section_store=directory)
                self.assertEqual((logs/'extraction.log').read_text().rstrip('\n'),expected)
