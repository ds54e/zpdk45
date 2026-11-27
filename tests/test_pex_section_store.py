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
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from generators.pex import coefficients as coeff, field_solver, section_store as store
from generators.pex.solve_layout import calculate_many


def sample():
    env = coeff.Environment(1, 2, None, ((0, 3, 2.5),))
    return coeff.section_mesh(env, [1], resolution=10, extent=4)


def contender(path, key, mesh, ready, results, calls):
    code = store.solve_matrix.__code__
    def count_solves(frame, event, _):
        if event == 'call' and frame.f_code is code:
            with calls.get_lock():
                calls.value += 1
    ready.wait(10)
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
    move = Path.replace
    def pause(source, target):
        staged.set()
        if release.wait(10):
            return move(source, target)
        raise TimeoutError('Publisher was not released')
    with patch.object(Path, 'replace', pause):
        store.obtain(path, (key, mesh))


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
            staged, release = ctx.Event(), ctx.Event()
            writer = ctx.Process(target=interrupted_publish, args=(path,key,mesh,staged,release))
            writer.start()
            try:
                self.assertTrue(staged.wait(10))
                self.assertTrue(entry.with_suffix('.partial').exists())
                self.assertIsNone(store.read_entry(entry, key))
            finally:
                writer.kill()
                writer.join(10)
            self.assertLess(writer.exitcode, 0)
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
            ready, results, calls = ctx.Event(), ctx.Queue(), ctx.Value('i', 0)
            processes = [ctx.Process(target=contender,args=(Path(directory),key,mesh,ready,results,calls))
                       for _ in range(2)]
            try:
                for process in processes:
                    process.start()
                ready.set()
                first, second = (results.get(timeout=10) for _ in processes)
                self.assertEqual(first[0], second[0])
                self.assertEqual(first[1] + second[1], 1)
                self.assertEqual(calls.value, 1)
            finally:
                for process in processes:
                    process.join(10)
                    if process.is_alive():
                        process.kill()
                        process.join()
                results.close()
            self.assertEqual([process.exitcode for process in processes], [0,0])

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
