# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Window geometry, partition boundaries and pre-emission faults without EDA."""
from collections import defaultdict
from contextlib import chdir, contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
import gc
from functools import cached_property, partial
import gzip
from hashlib import sha256
import io
from itertools import chain
import json
import math
import os
from pathlib import Path
from runpy import run_path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import weakref

import numpy as np
from scipy.sparse import csc_matrix
from scipy.sparse.linalg._dsolve import _superlu

from checks import common, run_all
from checks.kit.inventory.check import scan_contents
from checks.pex import complete_corpus, complete_live, complete_native, complete_record as record
from checks.pex import netlist_oracle, post_layout
from checks.pex.complete_corpus import assess, input_case, shorted_observation, substrate_exempt
from checks.pex.complete_live import (
    check_owner_windows, sample_cases, single_process_stage, sparse_owner_sample, window_batches)
from checks.pex.complete_mesh_proof import verify_mesh
from checks.pex.complete_reference_order import reference_order, separator_order
from checks.pex.complete_truncation import verify_truncation
from checks.pex.qualification import canonical

from generators.pex import (coefficients, complete_layout, complete_memory, complete_mesh, complete_order,
                            field_solver, generate, section_store, solve_layout, spice_writer as writer)
from generators.pex.capacitance import Shape, extract
from generators.pex.complete_sections import (Flux, CONDUCTOR_LIMITS, unknown_limit, Ownership, Run,
                                              Stretch, assemble, outside, strips, windows)
from tests.test_pex_capacitance import FakeTables

patch_record = partial(patch.object, record)

@contextmanager
def temporary_path():
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)

class CompleteLayoutPathTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict('os.environ', ZPDK45_JOBS='1'))
        self.request = dict(order=['metal1'], substrate='ground', section_limit=20, audit_sections=True,
                            shapes=[dict(net='a', layer='metal1', rect=(-35, 0, 35, 100000))])
        env = coefficients.Coefficients().environment('metal1')[2]
        self.mesh = complete_mesh.chosen_grid([('metal1', -35, 35)], {'metal1': env}).mesh
        self.present_key = section_store.matrix_key(section_store.SectionStore().identity, self.mesh)

    def test_calculate_many_factors_the_complete_permuted_block(self):
        # Observe what splu passes to SuperLU without replacing either solver.
        with patch.object(_superlu, 'gstrf', wraps=_superlu.gstrf) as factor:
            solve_layout.calculate_many([dict(self.request, wire_model='present')])
            factor.assert_called_once()
            self.assertEqual(factor.call_args.kwargs['options']['ColPerm'], 'MMD_AT_PLUS_A')
            factor.reset_mock()
            complete, = solve_layout.calculate_many([dict(self.request, wire_model='complete')])
            factor.assert_called_once()
            self.assertEqual(factor.call_args.kwargs['options']['ColPerm'], 'NATURAL')
            size, _, *permuted_csc = factor.call_args.args
            permuted = csc_matrix(tuple(permuted_csc), shape=(size, size))
            factor.reset_mock()
            field_solver.solve(*self.mesh)
            factor.assert_called_once()
            size, _, *original_csc = factor.call_args.args
            block = csc_matrix(tuple(original_csc), shape=(size, size))
        indices = complete_order.separator_order(self.mesh)
        expected = block[indices, :][:, indices]
        self.assertGreater((expected != block).nnz, 0)
        self.assertEqual((permuted != expected).nnz, 0)
        self.assertEqual(complete['report']['complete_stretches'], 1)
        keys = complete['report']['section_keys']
        self.assertEqual(len(keys), 1)
        self.assertNotIn(self.present_key, keys)

    def test_calculate_many_keeps_present_and_complete_entries_separate(self):
        with temporary_path() as directory, patch.object(_superlu, 'gstrf', wraps=_superlu.gstrf) as factor:

            def entries():
                return {path.stem: path.read_bytes() for path in directory.glob('*.json')}
            present, complete = (dict(self.request, wire_model=model) for model in ('present', 'complete'))
            cold_present, = solve_layout.calculate_many([present], directory)
            self.assertEqual(cold_present['report']['section_solves'], 1)
            present_entries = entries()
            self.assertEqual(present_entries.keys(), set(cold_present['report']['section_keys']))
            # The two models normally draw different grids. Also publish a
            # minimum-degree entry on the exact grid the complete run will use.
            _, solved, _ = section_store.obtain(directory, (self.present_key, self.mesh))
            self.assertEqual(solved, 1)
            seeded_entries = entries()
            self.assertEqual(seeded_entries.keys() - present_entries.keys(), {self.present_key})
            self.assertEqual({key: seeded_entries[key] for key in present_entries}, present_entries)
            factor.reset_mock()
            cold_complete, = solve_layout.calculate_many([complete], directory)
            self.assertEqual(cold_complete['report']['section_solves'], 1)
            factor.assert_called_once()
            self.assertEqual(factor.call_args.kwargs['options']['ColPerm'], 'NATURAL')
            cold_entries = entries()
            self.assertEqual(cold_entries.keys() - seeded_entries.keys(), set(cold_complete['report']['section_keys']))
            self.assertEqual({key: cold_entries[key] for key in seeded_entries}, seeded_entries)
            factor.reset_mock()
            for request, cold in ((present, cold_present), (complete, cold_complete)):
                with self.subTest(model=request['wire_model']):
                    warm, = solve_layout.calculate_many([request], directory)
                    self.assertEqual(warm['report']['section_solves'], 0)
                    self.assertEqual(warm['caps'], cold['caps'])
                    self.assertEqual(warm['report']['section_keys'], cold['report']['section_keys'])
                    self.assertEqual(entries(), cold_entries)
            factor.assert_not_called()

class CompleteSectionsTests(unittest.TestCase):
    @cached_property
    def scratch(self):
        return self.enterContext(temporary_path())

    def test_registered_complete_check_uses_its_own_section_store(self):
        name = 'pex/complete'
        def invoke(argv, *, env, **kwargs):
            self.assertEqual(argv[1:3], ['-c', run_all.CHECK_WATCHDOG])
            self.assertNotIn('ZPDK45_PEX_SECTION_STORE', env)
            self.assertNotIn('ZPDK45_CHECK_SECTION_STORE', env)
            result = dict(name=name, status='pass', counts={}, tool_versions={}, wall_seconds=0)
            Path(argv[-1]).write_text(json.dumps(result))
            (report_fd,) = kwargs['pass_fds']
            os.write(report_fd, b'0\n{"returncode": 0}\n')
            return subprocess.CompletedProcess(argv, 0, '', '')
        (self.scratch/'pex').mkdir()
        with patch.object(run_all, 'BUILD', self.scratch), patch.dict(os.environ,
                ZPDK45_PEX_SECTION_STORE='ambient', ZPDK45_CHECK_SECTION_STORE='ambient'), \
                patch.object(run_all.subprocess, 'run', side_effect=invoke), redirect_stdout(io.StringIO()):
            self.assertEqual(run_all.run_one(name, 2, self.scratch/'shared')['status'], 'pass')

    def test_standalone_replays_allocate_the_reader_and_numerical_caller(self):
        from checks.pex import complete_proof
        for budget, expected in ((2,1), (6,3)):
            for stage, method in (('corpus','complete_corpus.replay'), ('regroupings','complete_corpus.regroupings'),
                                  ('preservation','complete_preservation.preservation')):
                with self.subTest(stage=stage, budget=budget), patch('checks.common.job_budget',
                    return_value=budget), patch('checks.pex.'+method) as replay, patch('sys.argv',
                    ['qualify','--stage',stage,'--work','unused']):
                    complete_proof.main()
                    self.assertEqual(replay.call_args.args[-1],budget-1 if stage=='preservation' else expected)

    def test_shared_layout_reader_restores_solve_order(self):
        from checks.pex.complete_native import solve_batches
        batches = []
        def solve(requests,root,section_store,*,work):
            self.assertEqual(section_store,'store')
            self.assertEqual(work, self.scratch)
            batches.append(requests)
            return [2*r for r in requests]
        with patch.object(writer,'solve_field_requests',side_effect=solve), \
                patch('checks.common.job_budget',return_value=1):
            self.assertEqual(solve_batches(list(range(9)),'store',5,work=self.scratch),list(range(0,18,2)))
            self.assertCountEqual(batches,[[0,5],[1,6],[2,7],[3,8],[4]])
            self.assertRaisesRegex(ValueError, 'allocation', solve_batches, [0], 'store', 6, work=self.scratch)

    def test_field_worker_uses_the_caller_work_directory(self):
        root, work = self.scratch/'source', self.scratch/'work'
        root.mkdir()
        def run(argv, *, cwd, **options):
            request = Path(argv[argv.index('--input')+1])
            output = Path(argv[argv.index('--output')+1])
            self.assertEqual(cwd, root)
            self.assertEqual(request.parent.parent, work)
            self.assertEqual(output.parent, request.parent)
            output.write_text(json.dumps({'layouts': [{'report': {}}]}))
            return subprocess.CompletedProcess(argv, 0)
        with patch('generators.klayout.manifest.executable', return_value=str(self.scratch/'klayout')), \
                patch('subprocess.run', side_effect=run):
            result, = writer.solve_field_requests([{'poly_count': 2}], root, work=work)
        self.assertEqual(result['report']['connected_poly_components'], 2)
        self.assertEqual(list(root.iterdir()), [])
        self.assertEqual(list(work.iterdir()), [])

    def test_relative_section_stores_fill_and_reuse_outside_the_source(self):
        from checks.pex import field, field_native

        source, root = writer.ROOT, self.scratch/'source'
        root.mkdir()
        for package in ('checks', 'env', 'generators'):
            (root/package).symlink_to(source/package, target_is_directory=True)
        original = set(root.iterdir())
        root.chmod(0o555)
        self.addCleanup(root.chmod, 0o755)
        request = dict(order=['metal1'], substrate='substrate', section_limit=5000, poly_count=0,
                       shapes=[dict(net='a', layer='metal1', rect=[0, 0, 65, 100000])])

        def verify_store(model, store, work):
            solved = []
            for count in (1, 0):
                row, = writer.solve_field_requests([dict(request, wire_model=model)], root,
                                                   section_store=store, work=work)
                self.assertEqual(row['report']['section_store'], {'status': 'used'})
                self.assertEqual(row['report']['section_solves'], count)
                solved.append(row['caps'])
            self.assertEqual(solved[0], solved[1])

        def command(argv, log, *, extra_env):
            with chdir(root), patch.object(sys, 'path', sys.path.copy()):
                run_path(str(argv[-1]))

        def native_run(folder, store):
            self.assertEqual(store, str(self.scratch/'results'/'field'))
            verify_store('present', store, folder)

        with chdir(self.scratch), patch.dict(os.environ, ZPDK45_JOBS='1',
                PYTHONDONTWRITEBYTECODE='1', ZPDK45_CHECK_SECTION_STORE='results/field'):
            for model in ('present', 'complete'):
                with self.subTest(model=model):
                    verify_store(model, Path('results')/model, 'results')
            with patch.object(field, 'ROOT', root), patch.object(field_native, 'run', side_effect=native_run), \
                    patch.object(common, 'command', side_effect=command):
                field._run_native(self.scratch/'results')

        for name in ('present', 'complete', 'field'):
            self.assertEqual(len(list((self.scratch/'results'/name).glob('*.json'))), 1)
        self.assertEqual(set(root.iterdir()), original)

    def test_inclusive_symmetric_gap_and_real_widths(self):
        runs = [Run('a',0,8,'n'),Run('b',3,100,'n'),Run('c',18,24,'m'),Run('d',19,30,'x')]
        neighbors = windows(runs,dict(a=10,b=12,c=50,d=50))
        self.assertEqual(neighbors[0],(0,1,2))
        for i,row in enumerate(neighbors):
            for j in row:
                self.assertIn(i,neighbors[j])
        self.assertIn(0,neighbors[1])
        self.assertNotEqual(runs[0],runs[1])

    def test_envelope_equality_and_first_outside(self):
        for levels,conductors in CONDUCTOR_LIMITS.items():
            wires = [(str(i % levels), 2*i, 2*i+1) for i in range(conductors)]
            for physical in (False, True):
                unknowns = unknown_limit(levels, physical)
                with self.subTest(levels=levels,physical=physical):
                    self.assertIsNone(outside(wires, unknowns, physical))
                    self.assertEqual(outside(wires, unknowns+1, physical), 'grid unknowns')
                    self.assertEqual(outside(wires+[wires[0]], 0, physical), 'conductors')
        self.assertEqual(outside([(str(i), 0, 1) for i in range(6)], 0), 'occupied layers')

    def test_unknown_cap_keeps_the_calibrated_rate_below_the_guard(self):
        from generators.pex.complete_memory import check_peak, GuardReached, PROCESS_LIMIT
        from generators.pex.complete_sections import BYTES_PER_UNKNOWN
        limit = unknown_limit(1, False)
        for layers in CONDUCTOR_LIMITS:
            for physical in (False, True):
                self.assertEqual(unknown_limit(layers, physical), limit)
        check_peak('bus', 'key', limit * BYTES_PER_UNKNOWN, PROCESS_LIMIT)
        with self.assertRaises(GuardReached):
            check_peak('bus', 'key', (limit+1) * BYTES_PER_UNKNOWN, PROCESS_LIMIT)

    def test_complete_cache_is_separate_and_reuses_the_qualified_ordering(self):
        edges = np.arange(13.)
        mesh = (edges, edges, [field_solver.Rectangle('wire', 3, 4, 7, 8)], [(0, 12, 4)], {'bottom': 'ground'})
        present_key = section_store.matrix_key({}, mesh)
        key = section_store.matrix_key(complete_order.identity({}), mesh)
        self.assertNotEqual(key, present_key)
        section_store.obtain(self.scratch, (present_key, mesh))
        matrix, cold, _ = complete_order.obtain(self.scratch, (key, mesh))
        cached, warm, _ = complete_order.obtain(self.scratch, (key, mesh))
        self.assertEqual((cold, warm), (1, 0))
        np.testing.assert_array_equal(matrix.matrix_F_per_m, cached.matrix_F_per_m)
        with patch.object(complete_order, 'solve', wraps=complete_order.solve) as changed:
            _, calls, reason = complete_order.obtain(self.scratch, (key, mesh))
            self.assertEqual((calls, reason), (1, 'solver replaced'))
            changed.assert_called_once()
        self.assertTrue(complete_order.unmodified())

    def test_memory_rate_uses_worst_trial_in_each_layer_and_grid_kind(self):
        from checks.pex.complete_envelope import rates
        wires = [('metal1',0,70),('metal2',0,70)]
        def trial(name, levels, physical, peak, completed):
            return dict(name=name,wires=wires[:levels],physical=physical,
                        unknowns=100,peak_bytes=peak,completed=completed)
        result = rates([trial('largest',2,False,10000,True),trial('clipped',2,False,120003,False),
                        trial('alternate',2,True,20111,True),trial('single',1,False,8003,True)])
        self.assertEqual(result[2,False],dict(name='clipped',bytes_per_unknown=1201, rounded_rate=1280,completed=False))
        self.assertEqual(result[2,True]['rounded_rate'],256)
        self.assertEqual(result[1,False]['name'],'single')

    def test_all_windows_choose_smaller_grid_original_on_ties(self):
        wires = [('metal1',-6000,6000),('metal2',0,70)]
        for a,b in ((100,50),(100,100),(50,100)):
            first,second = SimpleNamespace(cells=a),SimpleNamespace(cells=b)
            with patch.object(complete_mesh,'grid',side_effect=[first,second]) as grids:
                self.assertIs(complete_mesh.chosen_grid(wires,{}),first if a<=b else second)
                self.assertEqual(grids.call_args_list[0].args[-1],16)
                self.assertEqual(grids.call_args_list[1].kwargs,{'physical':True})

    def test_admitted_memory_error_names_section_and_cleans_worker_marker(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(complete_memory, 'PROCESS_LIMIT', 1), \
                patch.object(section_store, 'obtain') as solve:
            with self.assertRaisesRegex(ValueError, 'net/metal2.*limit 1 bytes'):
                complete_memory.obtain(None, directory, ('net/metal2', 'key', None))
            solve.assert_not_called()
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_worker_guard_uses_current_resident_memory_after_prior_peak(self):
        status = 'VmHWM:\t200 kB\nVmRSS:\t20 kB\n'
        with patch.object(Path, 'read_text', return_value=status), \
                patch.object(complete_memory, 'PROCESS_LIMIT', 100 * 1024), \
                patch.object(complete_order, 'obtain', return_value='solved') as solve:
            self.assertEqual(complete_memory.obtain(None, None, ('net/metal1', 'key', None)), 'solved')
        solve.assert_called_once_with(None, ('key', None))

    def test_supervisor_uses_current_resident_memory_after_prior_peak(self):
        active = self.scratch/'active'
        active.mkdir()
        (active/'123').write_text(json.dumps(['net/metal1', 'key']))
        read_text = Path.read_text
        def read(path):
            if path == Path('/proc/123/status'):
                return 'PPid:\t1\nVmHWM:\t200 kB\nVmRSS:\t20 kB\n'
            return read_text(path)
        with patch.object(Path, 'read_text', read), patch.object(complete_memory, 'PROCESS_LIMIT', 100 * 1024), \
                patch('subprocess.Popen') as popen, patch('os.killpg') as kill:
            process = popen.return_value.__enter__.return_value
            process.pid = 123
            process.poll.side_effect = [None, 0]
            process.returncode = 0
            result = complete_memory.monitored_run([], self.scratch, active, None, self.scratch)
        kill.assert_not_called()
        self.assertEqual(result.returncode, 0)

    def test_guard_replans_only_connected_group(self):
        request = dict(order=['metal1'], substrate='ground', section_limit=100, wire_model='complete',
            shapes=[dict(net='a',layer='metal1',rect=(0,0,65,100000)), dict(net='b',layer='metal1',
                    rect=(130,0,195,100000)), dict(net='c',layer='metal1',rect=(30000,0,30070,100000))])
        original = complete_memory.obtain
        stopped = set()
        def trip(directory,activity,item):
            section,key,_ = item
            if section.startswith('a/'):
                stopped.add(key)
                raise complete_memory.GuardReached(section,key,90,100)
            return original(directory,activity,item)
        with patch.dict('os.environ',ZPDK45_JOBS='1'), patch.object(complete_memory,'obtain',side_effect=trip):
            mixed, = solve_layout.calculate_many([request])
            left, = solve_layout.calculate_many([dict(request,shapes=request['shapes'][:2],wire_model='present')])
            right, = solve_layout.calculate_many([dict(request,shapes=request['shapes'][2:])])
        self.assertEqual(mixed['report']['memory_guard_count'],2)
        event, = mixed['report']['memory_guard_windows']
        self.assertEqual(stopped, {event['key']})
        self.assertEqual(mixed['report']['envelope_fallback_count'],0)
        self.assertEqual(mixed['report']['complete_stretches'],1)
        self.assertCountEqual(mixed['caps'],left['caps']+right['caps'])

    def test_complete_worker_count_reserves_live_callers(self):
        request = dict(shapes=[],order=[],substrate='ground',wire_model='complete')
        for budget,reader,expected in ((2,True,1),(6,True,4),(6,False,5)):
            with self.subTest(budget=budget,reader=reader), patch.object(solve_layout,'job_budget',
                return_value=budget), patch.object(complete_layout,'calculate') as solve:
                activity = Path('active') if reader else None
                solve_layout.calculate(request,provider=object(),store=object(),activity=activity)
                self.assertEqual(solve.call_args.args[3],expected)
                with self.assertRaisesRegex(ValueError,'process budget'):
                    solve_layout.calculate(request,provider=object(),jobs=expected+1,activity=activity)

    def test_pair_mean_flux_and_rebuilt_diagonal(self):
        a,b = [Run('m',i,i+2,n) for i,n in ((0,'a'),(5,'b'))]
        asec,bsec = (Stretch(0,2,12,r) for r in (a,b))
        rows = {asec:Flux(4.,2.,{b:2.}),bsec:Flux(6.1,4.,{a:2.1})}
        caps = defaultdict(float)
        def emit(a,b,v):
            caps[tuple(sorted((a,b)))] += v
        exempt,worst = assemble(rows,'ground',emit)
        self.assertEqual(exempt,0)
        self.assertAlmostEqual(worst['relative'],.1/2.05)
        self.assertAlmostEqual(caps['a','b']/1e-8,2.05)
        self.assertAlmostEqual(sum(v for k,v in caps.items() if 'a' in k)/1e-8,4.05)
        for sub,mutual,reason in ((-1,2,'negative'),(2,-1,'negative'),(2,1,'asymmetric')):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError,rf'a/m x.*{reason}'):
                assemble({**rows,asec:Flux(4.,sub,{b:mutual})},'ground',emit)

    def test_crossings_pads_device_mask_and_parallel_ends(self):
        wire = Shape('bus','m1',(0,0,100,4))
        for blocker,mask,poly,owner,lo,hi in ((Shape('cross','m2',(40,-10,45,14)),[],[],wire,40,45),
            (Shape('square','m2',(40,0,44,4)),[],[],wire,40,44), (None,[(40,1,45,2)],[],wire,40,45),
            (None,[],[(40,0,45,4)],Shape('gate','poly',wire.rect),40,45)):
            shapes = [owner]+([blocker] if blocker else [])
            order = ['poly','m1','m2']
            ledger = Ownership()
            retained = []
            for group in strips(shapes,order,mask,dict.fromkeys(order,32),poly,retained):
                for s,window in group:
                    ledger.add(s)
            self.assertEqual(sorted((s.lo,s.hi) for s in ledger.sections[owner.layer,owner.net]), [(0,lo),(hi,100)])
            if blocker:
                self.assertIn(f"bus/m1 x[{lo},{hi}] across[0,4]", retained)
            # Area and side ownership must not invent an internal end face.
            if not poly:
                tiles = []
                extract(shapes,FakeTables(),'ground',order,mask,area_tiles=tiles,ownership=ledger)
                for tile in tiles:
                    if tile['a']==owner.net:
                        self.assertLessEqual(tile['rect'][2],hi)
                        self.assertGreaterEqual(tile['rect'][0],lo)
        ledger = Ownership()
        stretch = Stretch(0,0,10,Run('m1',0,2,'bus'))
        ledger.add(stretch)
        self.assertRaisesRegex(ValueError, 'Duplicate stretch ownership: bus/m1', ledger.add, stretch)

    def test_staggered_start_and_stop_partition_each_wire_once(self):
        shapes = [Shape('a','m1',(0,0,100,4)),Shape('b','m2',(30,6,70,10))]
        owners = defaultdict(list)
        windows_by_layer = strips(shapes, ['m1', 'm2'], [], {'m1': 16, 'm2': 16})
        for stretch, window in chain.from_iterable(windows_by_layer):
            owners[stretch.owner.net].append((stretch.lo, stretch.hi, len(window)))
        self.assertEqual(owners['a'],[(0,30,1),(30,70,2),(70,100,1)])
        self.assertEqual(owners['b'],[(30,70,2)])

    def test_writer_byte_limit_is_exclusive_and_counts_encoded_bytes(self):
        from generators.pex.rules import NETLIST_BYTE_LIMIT
        from generators.pex.spice_writer import write_text
        with tempfile.TemporaryDirectory() as work:
            output = Path(work)/'coupon.spice'
            write_text(output,'a'*(NETLIST_BYTE_LIMIT-1),{})
            self.assertEqual(output.stat().st_size,NETLIST_BYTE_LIMIT-1)
            with self.assertRaisesRegex(ValueError,'size limit'):
                write_text(output,'µ'*(NETLIST_BYTE_LIMIT//2),{})
            self.assertEqual(output.read_bytes(),b'a'*(NETLIST_BYTE_LIMIT-1))

    def test_boundary_accuracy_lines_and_exemption(self):
        from checks.pex.complete_proof import boundary_failures
        for i,j,relative,refinement,exempt,detected in ((0,0,.031,0,False,True), (0,1,-.051,0,False,True),
                                                        (0,1,-.051,0,True,False), (0,1,0,.005,True,True)):
            obs = dict(i=i,j=j,relative=relative,refinement=refinement,exempt=exempt)
            result = boundary_failures([dict(case=dict(name='coupon'),observations=[obs])])
            self.assertEqual(bool(result),detected,obs)

    def test_mesh_checks_each_resolution_and_truncation_checks_membership(self):
        raw = dict(total=[1.],substrate=[1.],mutual=[[0.]])
        case = dict(case=dict(wires=[('metal1',0,70)]),extracted=raw,
                    refinements=[dict(raw,divisions=24,total=[.8]),dict(raw,divisions=32)])
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(ValueError,'Mesh refinement'):
            verify_mesh(Path(tmp),{'coupon':case})
        for pair in (dict(relative=.101,windows_differ=True),dict(relative=0.,windows_differ=False)):
            row = dict(case=dict(name='coupon'),errors=[],reciprocity=[dict(pair,exempt=False)])
            self.assertRaisesRegex(ValueError, 'coupon', verify_truncation, [row])

    def test_mesh_skip_needs_an_original_grid_and_a_measured_resident_limit(self):
        raw = dict(total=[1.],substrate=[1.],mutual=[[0.]])
        limit = 8_000_000_000
        refusal = dict(divisions=48,physical=False,single_process_limit_bytes=limit, peak_bytes=limit-64_000_000,
                       headroom_bytes=64_000_000, memory_error='resident memory guard reached',skipped='memory budget')
        table = dict(case=dict(wires=[('metal1',0,70)]),extracted=raw, refinements=[dict(raw,divisions=32),refusal])
        with tempfile.TemporaryDirectory() as tmp:
            verify_mesh(Path(tmp),{'bus':table})
            for change in (dict(physical=True),dict(peak_bytes=1_192_576),dict(memory_error='')):
                table['refinements'][-1] = dict(refusal,**change)
                self.assertRaisesRegex(ValueError, 'Mesh refinement', lambda: verify_mesh(Path(tmp),{'bus':table}))

    def test_truncation_requires_drawn_window_and_separate_memory_limits(self):
        names = [name for i in (1,2,3) for name in (f'densest-{i}',f'block-{i}-128')]
        template = dict(case=dict(wires=[0,1,2,3,4],central_index=1,central_members=[1,2]),
                        report=dict(fallback_count=0,directed=[dict(net='n1',mutual=[('n2',1.)])]),
                        errors=[],reciprocity=[],whole_reference=dict(divisions=24,peak_bytes=15_000_000_000),
                        product_resources=dict(per_process_hwm_bytes={'process':2_000_000_000}))
        rows = [deepcopy(template) for _ in names]
        for name,row in zip(names,rows):
            row['case']['name'] = name
        verify_truncation(rows)
        for path,field,value in (('case','central_members',[1,3]), ('whole_reference','divisions',16),
                                 ('whole_reference','peak_bytes',16_000_000_001),
                                 ('product_resources','per_process_hwm_bytes',{'process':2_000_000_001})):
            broken = deepcopy(rows)
            broken[0][path][field] = value
            self.assertRaisesRegex(ValueError, 'densest-1', verify_truncation, broken)

    def test_writer_rejects_unknown_model_before_collecting_geometry(self):
        self.assertRaisesRegex(ValueError, 'Unknown wire model', writer.write_many, [], wire_model='other')
        self.assertRaisesRegex(ValueError, 'Unknown wire model', writer.write, {}, None, None, wire_model='other')

    def test_corpus_translation_keeps_exact_fractional_requests(self):
        case = dict(name='fractional',wires=[('metal1',.25,2.25),('metal2',3.25,5.25)])
        result = input_case(case,.5)
        self.assertEqual(result['path'],'GDS')
        self.assertEqual(result['wires'],[('metal1',0,2),('metal2',3,5)])
        case['wires'][0] = ('metal1',0.,2.)
        result = input_case(case,.5)
        self.assertEqual(result['path'],'request path only')
        self.assertEqual(result['wires'],case['wires'])

    def test_corpus_coupon_length_is_an_exact_grid_multiple_at_least_1000_widths(self):
        dbu = .5
        narrow = input_case(dict(name='narrow', wires=[('metal1', 0, 70), ('metal2', 100, 170)]), dbu)
        self.assertEqual(narrow['length_nm'], 100000)
        plane = dict(name='plane', wires=[('metal10', 0, 31400.25*2), ('metal1', 100, 170)])
        wide = input_case(plane, dbu)
        widest = 31400.25*2
        self.assertGreaterEqual(wide['length_nm'], 1000*widest)
        self.assertEqual(wide['length_nm'], max(100000, math.ceil(1000*widest/dbu)*dbu))
        self.assertEqual(wide['length_nm']/dbu, int(wide['length_nm']/dbu))
        # The request-only path carries the same length.
        odd = input_case(dict(name='odd', wires=[('metal1', .25, 31400), ('metal2', .1, 70)]), dbu)
        self.assertEqual(odd['path'], 'request path only')
        self.assertGreaterEqual(odd['length_nm'], 1000*31399.75)

    def test_replay_and_live_samples_scale_by_the_layout_length(self):
        wires = [('metal1', 0, 31400), ('metal2', 100, 170)]
        case = dict(name='plane', family='bus+plane', group='two', wires=wires,
                    reference=dict(total=[1, 1], substrate=[1, 1], mutual=[[0, 0], [0, 0]]))
        layout = input_case(case, .5)
        self.assertGreater(layout['length_nm'], 100000)
        seen = []
        def record_emitted(item, result):
            seen.append(item)
            return dict(total=[1, 1], substrate=[1, 1], mutual=[[0, 0], [0, 0]])
        result = dict(report=dict(complete_stretches=1, fallback_sections=[], fallback_count=0), caps=[])
        with tempfile.TemporaryDirectory() as tmp, \
                patch('checks.pex.complete_mesh_proof.emitted', record_emitted), \
                patch('checks.pex.complete_proof.native', return_value=[result]), \
                patch.object(complete_live, 'native_batch', return_value=[result]):
            work = Path(tmp)
            (work/'live').mkdir()
            with patch('checks.pex.complete_corpus.saved_cases', return_value=[case]), \
                    patch('checks.pex.complete_corpus.assess', return_value=([], [], [])):
                with self.assertRaisesRegex(ValueError, 'Incomplete corpus path inventory'):
                    complete_corpus.replay(None, work, 1)
                complete_live.sample_batch([case], work/'live', work/'store', None)
        self.assertEqual(len(seen), 2)
        for item in seen:
            self.assertEqual(item['length_nm'], layout['length_nm'])
            self.assertIn('path', item)

    def test_floor_exempts_only_small_reference_substrates(self):
        reference = dict(total=[2,3],substrate=[1e-12,2e-12],mutual=[[0,.001],[.001,0]])
        case = dict(name='stack',wires=[('metal1',0,1),('metal2',0,1)],reference=reference)
        actual = dict(reference,total=[2.28,3],substrate=[1.6e-12,2e-12],mutual=[[0,0],[0,0]])
        rows,near,missed = assess(case,actual)
        self.assertEqual([obs['kind'] for obs in near],['total'])
        self.assertFalse(missed)
        self.assertTrue(next(obs['exempt'] for obs in rows if obs['kind']=='stacked'))
        self.assertFalse(substrate_exempt(.05,5.))
        self.assertTrue(substrate_exempt(.049,5.))
        self.assertTrue(next(obs['exempt'] for obs in rows if obs['kind']=='nearest'))
        # The same ordinary grid must still meet both lines for a significant substrate.
        case['reference'] = dict(reference,substrate=[.03,.03])
        actual.update(total=[2.32,3],substrate=[.045,.03])
        _,_,missed = assess(case,actual)
        self.assertEqual([obs['kind'] for obs in missed],['total','stacked'])

    def test_first_admissible_pitch_includes_unknown_and_count_gates(self):
        from checks.pex import complete_dense_proof as proof
        provider = SimpleNamespace(environment=lambda l:({'minimum_width':1,'minimum_spacing':1,
                                                          'cutoff':10},None,None))
        def grid(wires,env):
            return SimpleNamespace(unknowns=len(wires),physical=False)
        with patch.dict(proof.CONDUCTOR_LIMITS,{1:5}), patch.object(proof,"unknown_limit",return_value=3), \
             patch.object(proof,'chosen_grid',grid), patch.object(proof,'technology',return_value={'dbu_nm':.5}):
            case = proof.densest(provider,1)
        self.assertEqual(case['pitch_nm'],6)
        self.assertEqual(case['interior_counts'],[3])
        self.assertEqual(case['preceding']['unknowns_tried'],[5])
        self.assertEqual(len(case['wires']),2*len(case['central_members'])+1)

    def test_writer_memory_guard_keeps_failed_process_receipt(self):
        from checks.pex.complete_cost import measure
        with temporary_path() as work:
            with self.assertRaisesRegex(ValueError,'writer exited'):
                measure([sys.executable,'-c','import time; time.sleep(10)'], work,os.environ,process_limit=1_000_000)
            receipt = json.loads((work/'timing.json').read_bytes())
            self.assertLess(receipt['exit'],0)
            self.assertEqual(receipt['memory_stop']['process_limit_bytes'],1_000_000)
            self.assertEqual(len(receipt['start_load']),3)

    def test_separator_factor_and_permutation_are_released_at_return(self):
        from generators.pex.field_solver import Rectangle
        faces = np.arange(17.)
        mesh = (faces, faces, [Rectangle('a', 2, 2, 5, 5)], [(0, 16, 3)], {'bottom': 'ground'})
        raw_splu, raw_order = complete_order.splu, complete_order.separator_order
        references = {}

        class NativeFactor:
            def __init__(self, lu):
                self.solve = lu.solve

        def track_factor(*args, **kwargs):
            owner = NativeFactor(raw_splu(*args, **kwargs))
            references['factor'] = weakref.ref(owner)
            return owner

        def track_order(grid):
            indices = raw_order(grid)
            references['permutation'] = weakref.ref(indices)
            return indices
        enabled = gc.isenabled()
        gc.disable()
        try:
            for name, solve in (('solve_matrix', lambda: complete_order.solve_matrix(mesh)),
                                ('obtain', lambda: complete_memory.obtain(None, None, ('a', 'key', mesh)))):
                with self.subTest(path=name), patch.object(complete_order, 'splu', track_factor), \
                        patch.object(complete_order, 'separator_order', track_order):
                    references.clear()
                    solve()
                    self.assertEqual(references.keys(), {'factor', 'permutation'})
                    for component, ref in references.items():
                        self.assertIsNone(ref(), component)
        finally:
            if enabled:
                gc.enable()

    def test_complete_orderings_share_the_field_equations(self):
        x, y = np.arange(20.), np.arange(14.)
        wires = [field_solver.Rectangle('a', 2, 2, 4, 5), field_solver.Rectangle('b', 10, 6, 13, 9)]
        mesh = (x, y, wires, [(0, 5, 3), (5, 13, 2)], {'bottom': 'ground'})
        baseline = field_solver.solve(*mesh)
        with reference_order(mesh):
            reference = field_solver.solve(*mesh)
        with patch.object(complete_order, 'splu', wraps=complete_order.splu) as factor:
            present = complete_order.solve(mesh, nested_dissection=False)
            factor.assert_not_called()
            nested = complete_order.solve(mesh)
            self.assertEqual(factor.call_count, 1)
            self.assertEqual(factor.call_args.kwargs['permc_spec'], 'NATURAL')
        np.testing.assert_array_equal(present.matrix_F_per_m, baseline.matrix_F_per_m)
        np.testing.assert_array_equal(nested.matrix_F_per_m, reference.matrix_F_per_m)
        self.assertEqual(nested.terminals, baseline.terminals)
        self.assertEqual(nested.unknowns, baseline.unknowns)
        self.assertEqual(field_solver.implementation(), field_solver.ORIGINAL_IMPLEMENTATION)

    def test_whole_reference_permutation_preserves_every_terminal(self):
        edges = np.arange(17, dtype=float)
        conductors = [field_solver.Rectangle('a',2,2,5,5), field_solver.Rectangle('b',8,7,10,11)]
        mesh = (edges,edges,conductors,[(0,16,3)],{'bottom':'ground'})
        np.testing.assert_array_equal(sorted(separator_order(mesh)), np.arange(256-9-8))
        original = field_solver.solve(*mesh)
        with reference_order(mesh):
            changed = field_solver.solve(*mesh)
        self.assertEqual(original.terminals,changed.terminals)
        np.testing.assert_allclose(changed.matrix_F_per_m,original.matrix_F_per_m,rtol=1e-12,atol=0)
        self.assertEqual(field_solver.implementation(),field_solver.ORIGINAL_IMPLEMENTATION)

    def test_dense_reference_mesh_allowance_counts_against_same_limit(self):
        row = dict(case=dict(name='dense'),errors=[dict(kind='total',relative=.14,combined_error=.151)],
                   reciprocity=[],report=dict(fallback_count=0))
        self.assertRaisesRegex(ValueError, 'dense', verify_truncation, [row])

    def test_existing_qualification_compares_both_outer_wires_and_both_adjacent_pairs(self):
        from checks.pex.complete_preservation import compare, plane_coupon
        case = plane_coupon('row','metal2','metal1','open',[70]*3,[70]*2)
        unit = case['length_nm']*1e-9
        reference = dict(solver=dict(total=[2,3,4],mutual=[[0,1,0],[1,0,1],[0,1,0]]))
        actual = dict(report=dict(net_totals_F=dict(w0=2*unit,w1=3*unit,w2=5*unit), complete_stretches=4,
                fallback_count=0), caps=[dict(a='w0',b='w1',farads=unit),dict(a='w1',b='w2',farads=unit/2)])
        row = compare('flanked',case,reference,actual,None)
        missed = [(v['quantity'],v['port']) for v in row['readings'] if abs(v['relative'])>v['limit']]
        self.assertEqual(missed,[('total',2),('adjacent',1)])

    def test_preservation_counts_fallback_separately_from_solved_comparisons(self):
        from checks.pex import complete_preservation as proof
        names = ('solved','outside')
        rows = [dict(case=n,kind='isolated',complete=1-i,fallback=i,
                     readings=[dict(quantity='total',relative=float(i),limit=.01)]) for i,n in enumerate(names)]
        prior = dict(summary=dict(flanked_mutual_exceptions=[],flanked_total_failures=0), arrays=[],extrapolation=[])
        with temporary_path() as work, patch.object(
                proof,'inventory',return_value=[(None,{'name':n},None) for n in names]):
            batch = work/'batch-0'
            batch.mkdir()
            (batch/'comparisons.json').write_text(json.dumps(rows))
            proof.summarize(work,prior)
            result = json.loads((work/'preservation.json').read_bytes())
        self.assertEqual(result['complete_sections'],1)
        self.assertEqual(result['fallback_sections'],1)
        self.assertEqual(result['fallback_cases'],1)
        self.assertEqual(result['worst']['isolated/total']['case'],'solved')
        self.assertFalse(result['missed_cases'])

    def test_complete_record_rejects_changed_body_inputs_and_partial_inventory(self):
        body = canonical(['sample',{}])+b'\n'
        header = dict(schema=1,counts={'sample':1},passed=True,stage_failures={},inputs={'stack':'original'},
                      payload_sha256=sha256(body).hexdigest())
        with (tempfile.TemporaryDirectory() as tmp, patch_record('identities',return_value=header['inputs']),
              patch_record('expected_counts',return_value=header['counts'])):
            path = Path(tmp)/'complete_qualification.json.gz'
            def pack(meta,data):
                meta = dict(meta,header_sha256=sha256(canonical(meta)).hexdigest())
                path.write_bytes(gzip.compress(canonical(meta)+b'\n'+data))
            pack(header,body)
            self.assertEqual(record.load_record(path),header)
            with patch_record('RECORD',path):
                destination = generate.install(Path(tmp)/'pdk')/path.name
            self.assertEqual(destination.read_bytes(),path.read_bytes())
            partial = dict(header,passed=False,stage_failures={'truncation':'missing comparisons'})
            pack(partial,body)
            self.assertEqual(record.load_record(path,require_pass=False),partial)
            with patch_record('RECORD',path):
                generate.install(Path(tmp)/'pdk')
            self.assertFalse(destination.exists())
            self.assertRaisesRegex(ValueError, 'Regenerate', record.load_record, path)
            pack(partial,2*body)
            self.assertRaisesRegex(ValueError, 'Regenerate', record.load_record, path, require_pass=False)
            for metadata,data in ((dict(header,inputs={}),body),(dict(header,passed=False),body),
                                  (dict(header,counts={}),body),(header,body[:-1]),
                                  (dict(header,payload_sha256=sha256(2*body).hexdigest()),2*body)):
                pack(metadata,data)
                self.assertRaisesRegex(ValueError, 'Regenerate', record.load_record, path)

    def test_live_samples_include_two_drawings_when_family_has_them(self):
        saved = [dict(name=n,family='bus',wires=[('metal1',0,width)],reference={'total':[1]})
                 for n,width in (('a',1),('translated',1),('b',2),('c',3))]
        rows = [dict(case=saved[0],refinements=[dict(divisions=48,total=[2])])]
        saved.extend(dict(case, name=case['name'] + '-plane', family='bus+plane',
                          wires=[*case['wires'], ('metal2', -100, 100)]) for case in saved[:3])
        rows.append(dict(case=saved[4],refinements=[dict(divisions=48,total=[2,3])]))
        with patch('checks.pex.complete_corpus.saved_cases',return_value=saved):
            selected = sample_cases(rows)
        self.assertEqual([case['name'] for case in selected],['a','a-plane','b'])
        self.assertEqual(selected[0]['reference']['divisions'],48)

    def test_live_bus_keeps_its_finest_grid_and_records_secondary_in_corpus(self):
        cases = [dict(name=n,family='two-layer-bus',group='two',wires=[('metal1',0,w)])
                 for n,w in [('primary',70),('secondary',140)]]
        rows = [dict(case=cases[0],refinements=[dict(divisions=48,total=[1])])]
        with patch('checks.pex.complete_corpus.saved_cases',return_value=cases):
            self.assertEqual([r['name'] for r in sample_cases(rows)],['primary'])

    def test_live_comparison_reports_a_dropped_family(self):
        rows = [dict(case=dict(family=family)) for family in ('plane','bus')]
        with patch.object(complete_live,'sample_cases',return_value=[dict(family='bus')]), \
                self.assertRaisesRegex(AssertionError,'Missing live families: plane'):
            complete_live.run_samples(Path('unused'),rows,{})

    def test_live_inventory_rejects_a_missing_drawing_of_a_retained_family(self):
        case = dict(name='first',family='bus')
        with patch.object(complete_live,'sample_cases',return_value=[case]), self.assertRaisesRegex(
                AssertionError,'1 of 2'):
            complete_live.run_samples(None,[dict(case=case)],{},expected=['first','second'])

    def test_sparse_live_owners_keep_windows_for_reverse_values(self):
        wires = [('metal1',2*i,2*i+1) for i in range(7)]
        directed = [dict(net=f'n{i}',mutual=[(f'n{j}',1.) for j in (i-1,i+1) if 0<=j<7]) for i in range(7)]
        truth = dict(total=[2.]*7,substrate=[1.]*7,mutual=[[0.]*7 for _ in wires])
        sample = sparse_owner_sample(dict(case=dict(name='bus',wires=wires),whole_reference=truth,
                                          report=dict(directed=directed),reciprocity=[]))
        self.assertEqual(sample['original_ports'],[0,1,2,3])
        self.assertEqual(sample['owners'],[0,1])
        pair = sparse_owner_sample(dict(case=dict(name='bus',wires=wires),whole_reference=truth,
                                        report=dict(directed=directed),reciprocity=[]),pair_only=True)
        self.assertEqual(pair['original_ports'],[0,1,2])
        self.assertEqual(set(pair['expected_windows']),{0,1})
        check_owner_windows(pair,dict(directed=directed[:2]))
        expected = dict(directed=directed[:3])
        check_owner_windows(sample,expected)
        expected['directed'][2] = dict(net='n2',mutual=[('n1',1.)])
        with self.assertRaisesRegex(AssertionError,'bus-owners.*reverse window at terminal 2'):
            check_owner_windows(sample,expected)

    def test_live_batches_keep_every_drawn_case(self):
        cases = [dict(name=str(i),wires=[('metal1',0,width)]) for i,width in enumerate((70,140,280,560))]
        groups = window_batches(cases,2)
        self.assertEqual(len(groups),2)
        self.assertTrue(all(groups))
        self.assertCountEqual([c['name'] for group in groups for c in group],[c['name'] for c in cases])
        self.assertEqual(len(window_batches(cases,1)),1)
        self.assertRaisesRegex(ValueError, 'No live', window_batches, [], 2)

    def write_complete_record(self, path, inputs):
        body = canonical(['case',{}])+b'\n'
        header = dict(schema=1,counts={'case':1},passed=True,stage_failures={},
                      inputs=inputs,payload_sha256=sha256(body).hexdigest())
        header['header_sha256'] = sha256(canonical(header)).hexdigest()
        path.write_bytes(gzip.compress(canonical(header)+b'\n'+body))
        return header, body

    def select_version(self, root, version):
        marker = root/'tech/kit.json'
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_bytes(canonical(dict(version=version)))

    def qualification_root(self, version):
        self.select_version(self.scratch, version)
        for name in ('checks', 'generators', 'tech/stack.json', 'tech/layers.json', 'tech/rules.json'):
            (self.scratch/name).symlink_to(record.ROOT/name)
        return self.scratch

    def frozen_root(self):
        root = self.qualification_root('5.5')
        kit = root/'build/pdk'
        self.select_version(kit, '5.5')
        target = kit/'libs.tech/pex'
        target.mkdir(parents=True)
        (target/'rules.json').touch()
        generate.install_complete(target, selected=(5, 5))
        return root

    def test_complete_record_binds_the_effective_release(self):
        root = self.qualification_root('5.5')
        kit = root/'build/pdk'
        self.select_version(kit, '6.0')
        path = kit/'libs.tech/pex'/record.RECORD.name
        path.parent.mkdir(parents=True)
        header, _ = self.write_complete_record(path, record.identities(root))
        with patch_record('expected_counts', return_value=header['counts']):
            record.load_record(path, root)
            with self.assertRaisesRegex(ValueError, 'kit versions differ'):
                record.installed_record(root)
            self.select_version(root, '6.0')
            for check in (partial(record.load_record, path, root), partial(record.installed_record, root)):
                with self.assertRaisesRegex(ValueError, 'changed inputs: tech/kit.json'):
                    check()
            self.write_complete_record(path, record.identities(root))
            writer.validate_wire_model('complete', installed_root=root)

    def test_matching_legacy_kit_requires_the_frozen_record(self):
        root = self.frozen_root()
        kit = root/'build/pdk'
        target = kit/'libs.tech/pex'
        self.assertTrue(record.installed_record(root)['passed'])
        writer.validate_wire_model('complete', installed_root=root)
        path = target/record.RECORD.name
        data = bytearray(path.read_bytes())
        data[4] ^= 1  # Change only the gzip timestamp.
        path.write_bytes(data)
        with self.assertRaisesRegex(ValueError, 'frozen record digest differs'):
            record.installed_record(root)
        with self.assertRaisesRegex(ValueError, 'frozen record digest differs'):
            writer.validate_wire_model('complete', installed_root=root)
        (kit/'tech/kit.json').unlink()
        with self.assertRaisesRegex(ValueError, 'missing installed kit version'):
            writer.validate_wire_model('complete', installed_root=root)

    def test_writer_pins_frozen_release_for_single_and_batched_layouts(self):
        from generators.klayout.manifest import executable
        root = self.frozen_root()
        for name in ('devices', 'env', 'tools'):
            (root/name).symlink_to(record.ROOT/name)
        for path in (record.ROOT/'tech').glob('*.json'):
            if not (root/'tech'/path.name).exists():
                (root/'tech'/path.name).symlink_to(path)
        layouts = writer.layouts
        layouts.write_gds(layouts.build(layouts.load('inv'), root), root/'inv.gds', root)
        # Native resistance extraction is available only in the application.
        macro = root/'writer.py'
        macro.write_text("""
import sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path.cwd()))
from checks.pex import complete_record
from examples.analog.layout import build as layouts
from generators.pex import spice_writer

root = Path(__file__).parent
marker = root/'tech/kit.json'
legacy = marker.read_bytes()
validate = complete_record.installed_record
design = layouts.load('inv')
options = dict(root=root, wire_model='complete', section_store=root/'store')
original_open = Path.open

def observe(path, *args, **kwargs):
    if switched and path.name == 'kit.json':
        raise AssertionError('Reopened kit marker after qualification')
    return original_open(path, *args, **kwargs)

def switch(*args, **kwargs):
    global switched
    result = validate(*args, **kwargs)
    marker.write_text('{"version":"6.0"}')
    switched = True
    return result

def layout(name):
    return design, root/'inv.gds', root/(name+'.spice')

spice_writer.write(*layout('baseline'), **options)
for batch in (False, True):
    switched = False
    marker.write_bytes(legacy)
    with patch.object(Path, 'open', observe), patch.object(complete_record, 'installed_record', side_effect=switch) as checked:
        if batch:
            spice_writer.write_many([layout('first'), layout('second')], **options)
        else:
            spice_writer.write(*layout('single'), **options)
        checked.assert_called_once()
""")
        result = subprocess.run([executable('klayout'), '-b', '-r', str(macro)], cwd=record.ROOT,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        expected = (root/'baseline.spice').read_text()
        self.assertIn('landing-centre ports', expected)
        self.assertIn('using the present model: 0', expected)
        self.assertIn('\nR0 ', expected)
        self.assertIn('\nC0 ', expected)
        for name in ('single', 'first', 'second'):
            self.assertEqual((root/(name+'.spice')).read_text(), expected)

    def test_newer_checkout_rejects_a_valid_frozen_install(self):
        root = self.qualification_root('6.0')
        kit = root/'build/pdk'
        self.select_version(kit, '5.5')
        target = kit/'libs.tech/pex'
        target.mkdir(parents=True)
        (target/'rules.json').touch()
        generate.install_complete(target, selected=(5, 5))
        message = 'installed and selected kit versions differ; rebuild the kit'
        with self.assertRaisesRegex(ValueError, message):
            record.installed_record(root)
        with self.assertRaisesRegex(ValueError, message):
            writer.validate_wire_model('complete', installed_root=root)
        with patch('generators.pex.rules.ROOT', root), patch('subprocess.check_output', return_value='KLayout'), \
                patch.object(complete_live, 'run_samples') as samples:
            with self.assertRaisesRegex(AssertionError, message):
                complete_live.run(root)
            samples.assert_not_called()

    def test_live_replays_only_the_validated_snapshot(self):
        root = self.qualification_root('6.0')
        kit = root/'build/pdk'
        self.select_version(kit, '6.0')
        target = kit/'libs.tech/pex'
        target.mkdir(parents=True)
        (target/'rules.json').touch()
        path = target/record.RECORD.name
        counts = dict(mesh=1, truncation=1)
        body = canonical(['mesh', {'id':1}])+b'\n'+canonical(['truncation', {'id':2}])+b'\n'
        header = dict(schema=1, counts=counts, passed=True, stage_failures={}, live_drawings=['sample'],
                      inputs=record.identities(root), payload_sha256=sha256(body).hexdigest())
        header['header_sha256'] = sha256(canonical(header)).hexdigest()
        data = canonical(header)+b'\n'+body
        validate = record.load_record

        def replace_after_validation(*args, **kwargs):
            result = validate(*args, **kwargs)
            path.write_bytes(gzip.compress(data.replace(b'"id":', b'"changed":')))
            return result

        for source in (None, path):
            path.write_bytes(gzip.compress(data))
            with self.subTest(source=source), patch('generators.pex.rules.ROOT', root), \
                    patch('subprocess.check_output', return_value='KLayout'), \
                    patch_record('expected_counts', return_value=counts), \
                    patch_record('load_record', side_effect=replace_after_validation) as load, \
                    patch.object(complete_live, 'run_samples') as samples:
                complete_live.run(root, record=source)
                load.assert_called_once()
                samples.assert_called_once()
                self.assertEqual(samples.call_args.args[1], [{'id':1}])
                self.assertEqual(samples.call_args.args[3:], ([{'id':2}], ['sample']))
                self.assertEqual(samples.call_args.kwargs['kit_version'], (6, 0))

    def test_live_batch_keeps_validated_release_after_checkout_switch(self):
        root = self.frozen_root()
        validate = record.installed_record
        dbu = complete_native.extract.technology()['dbu_nm']
        saved = complete_corpus.saved_cases()
        cases = [next(c for c in saved if c['name'] == 'single'),
                 next(c for c in saved if input_case(c, dbu)['path'] == 'request path only')]

        def switch(*args, **kwargs):
            snapshot = validate(*args, **kwargs)
            self.select_version(root, '6.0')
            return snapshot

        def run_native(argv, *, env, **kwargs):
            if '--stage' in argv:
                # The two auxiliary stages launch their own nested native jobs.
                name = argv[argv.index('--stage')+1]
                folder = Path(argv[-1])
                with patch.dict(os.environ, env), patch.object(record.release, 'kit_version',
                        side_effect=AssertionError('second read')):
                    complete_native.run(dict(folder=folder/'native', cases=[input_case(cases[0], dbu)]))
                (folder/(name+'.json')).write_bytes(canonical(list(range(15 if name == 'controls' else 12))))
                return subprocess.CompletedProcess(argv, 0)
            job = record.read(Path(argv[-1].removeprefix('request=')))
            self.assertEqual(job['kit_version'], [5, 5])
            with patch.object(record.release, 'kit_version', side_effect=AssertionError('second read')):
                complete_native.run(job)

        def solve(requests, *args, **kwargs):
            return solve_layout.calculate_many(requests, root/'store')

        with patch('generators.pex.rules.ROOT', root), patch.object(complete_native, 'ROOT', root), \
                patch.dict(os.environ, ZPDK45_JOBS='1'), patch.object(complete_native, 'solve_batches', solve), \
                patch('subprocess.check_output', return_value='KLayout'), patch('subprocess.run', run_native), \
                patch.object(complete_live, 'window_batches', return_value=[cases]), \
                patch_record('installed_record', side_effect=switch) as checked:
            complete_native.run(dict(folder=root/'baseline', cases=[input_case(c, dbu) for c in cases]))
            complete_live.run(root)
            checked.assert_called_once()
        batch, = root.glob('live-*/samples-0')
        for stage in ('e', 'd'):
            self.assertEqual((batch.parent/stage/'native/single.spice').read_bytes(),
                             (root/'baseline/single.spice').read_bytes())
        for case in cases:
            path = case['name']+'.spice'
            expected = (root/'baseline'/path).read_bytes()
            self.assertIn(b'\nC0 ', expected)
            self.assertEqual((batch/path).read_bytes(), expected)

    def test_native_batch_uses_one_release_for_gds_and_request_only_cases(self):
        root = self.qualification_root('6.0')
        dbu = complete_native.extract.technology()['dbu_nm']
        layouts = [input_case(case, dbu) for case in complete_corpus.saved_cases()]
        cases = [case for case in layouts if case['path'] == 'request path only']
        self.assertEqual(len(cases), 36)
        cases.append(next(case for case in layouts if case['path'] == 'GDS'))
        for version, expected in (('6.0', (6, 0)), ('5.5', None)):
            self.select_version(root, version)
            with self.subTest(version=version), patch.object(complete_native, 'ROOT', root), \
                    patch.object(complete_native, 'solve_batches', return_value=[]) as solve:
                complete_native.run(dict(folder=str(root/'native'), cases=cases))
                requests = solve.call_args.args[0]
                self.assertEqual([r.get('kit_version') for r in requests], [expected]*len(cases))
                self.assertTrue((root/'native'/(cases[-1]['name']+'.gds')).is_file())

    def test_install_keeps_published_qualification_after_replacement(self):
        self.assertEqual(generate.FROZEN_COMPLETE_RECORD,
                         record.RECORD.with_name('v55_complete_qualification.json.gz'))
        source = self.scratch/record.RECORD.name
        header, _ = self.write_complete_record(source, {'grid':'replacement'})
        replacement = source.read_bytes()
        published = '3f969f97804bf4d1f1b41e71eb665fff8de456dc28d873672d291693f5c18cc0'
        self.assertNotEqual(sha256(replacement).hexdigest(), published)
        target = self.scratch/'kit'
        target.mkdir()
        with patch_record('RECORD', source), patch_record('identities', return_value=header['inputs']), \
                patch_record('expected_counts', return_value=header['counts']):
            for selected in ((4, 5), (5, 0), (5, 5), (6, 0)):
                with self.subTest(selected=selected):
                    generate.install_complete(target, selected=selected)
                    installed = (target/source.name).read_bytes()
                    if selected < (6, 0):
                        self.assertEqual(sha256(installed).hexdigest(), published)
                    else:
                        self.assertEqual(installed, replacement)
                    self.assertFalse((target/'complete-unavailable.txt').exists())

            with patch.object(generate.release, 'kit_version', return_value=(5, 5)):
                generate.install_complete(target)
            self.assertEqual(sha256((target/source.name).read_bytes()).hexdigest(), published)

            with patch.object(generate, 'FROZEN_COMPLETE_RECORD', source), redirect_stderr(io.StringIO()):
                generate.install_complete(target, selected=(5, 0))
                self.assertFalse((target/source.name).exists())
                self.assertIn('frozen record digest differs', (target/'complete-unavailable.txt').read_text())

    def test_inventory_checks_live_inputs_only_for_current_qualification(self):
        target = self.scratch/'libs.tech/pex'
        target.mkdir(parents=True)
        name = f'libs.tech/pex/{record.RECORD.name}'
        with patch_record('identities', return_value={'generators/pex/capacitance.py': 'changed'}):
            for selected in ((4, 5), (5, 0), (5, 5)):
                with self.subTest(selected=selected):
                    generate.install_complete(target, selected=selected)
                    self.assertEqual(scan_contents(self.scratch, selected), ([name], []))
            _, errors = scan_contents(self.scratch, (6, 0))
            self.assertEqual(len(errors), 1)
            self.assertIn('changed inputs:', errors[0])

    def test_inventory_checks_frozen_archive_bytes_and_measurement_counts(self):
        target = self.scratch/'libs.tech/pex'
        target.mkdir(parents=True)
        path = target/record.RECORD.name
        data = bytearray(generate.FROZEN_COMPLETE_RECORD.read_bytes())
        path.write_bytes(data)
        with patch_record('expected_counts', return_value={}):
            _, errors = scan_contents(self.scratch, (5, 0))
            self.assertEqual(len(errors), 1)
            self.assertIn('incomplete qualification', errors[0])

        # A gzip timestamp change leaves every manifest and measurement byte intact.
        data[4] ^= 1
        path.write_bytes(data)
        for selected in ((5, 0), (5, 5)):
            with self.subTest(selected=selected):
                _, errors = scan_contents(self.scratch, selected)
                self.assertEqual(len(errors), 1)
                self.assertIn('frozen record digest differs', errors[0])

    def test_shorted_checks_all_nets_and_subcircuit_terminals(self):
        deck = ('.subckt top a b c d e f\n'
                'xwide a b c d e_internal\n+ f cell params: k=1\n'
                'xpair a f cell\n'
                'r5 E_INTERNAL e 10\n.ends top\n')
        nets = iter(('a', 'b', 'c', 'd', 'e', 'f'))
        self.assertIn('xwide a b c d e f cell params: k=1\nxpair a f cell\n',
                      netlist_oracle.shorted(deck, nets))
        with self.assertRaisesRegex(ValueError, 'unresolved.*e_internal'):
            netlist_oracle.shorted(deck.replace('r5 E_INTERNAL e 10\n', ''), 'abcdef')
        with self.assertRaisesRegex(ValueError, 'missing.*unused'):
            netlist_oracle.shorted(deck, {*'abcdef', 'unused'})
        with self.assertRaisesRegex(ValueError, 'merge or lose'):
            netlist_oracle.shorted(deck.replace('r5 E_INTERNAL e 10', 'r5 a e 10'), 'abcdef')

    def test_shorted_counts_only_ports_and_surviving_device_terminals(self):
        deck = '.subckt top a b\nr1 mid px 10\nX1 a b cell\n.ends top\n'
        for text in (deck, deck.replace('r1', 'c1')):
            with self.assertRaisesRegex(ValueError, 'missing.*mid'):
                netlist_oracle.shorted(text, {'a', 'b', 'mid'})
        mos = deck.replace('X1 a b cell', 'M1 PX a b b model')
        self.assertIn('M1 mid a b b model', netlist_oracle.shorted(mos, {'a', 'b', 'mid'}))

    def test_shorted_checks_ground_on_device_terminals_and_ports(self):
        for card in ('X1 out in vss\n+ {node} cell', 'M1 out in vss {node} model'):
            for node in ('0', 'GND', 'gNd'):
                with self.subTest(card=card, node=node):
                    text = f'.subckt top out in vss\n{card.format(node=node)}\n.ends top\n'
                    with self.assertRaisesRegex(ValueError, 'ground'):
                        netlist_oracle.shorted(text, {'out', 'in', 'vss', node})

        ground_port = ('.subckt top out in GND params: k=1\n'
                       'X1 out in tap gNd cell\nRtap gnd tap 1\nC1 out GND 1e-12\n.ends top\n')
        self.assertIn('X1 out in GND GND cell',
                      netlist_oracle.shorted(ground_port, {'out', 'in', 'GND'}))
        with self.assertRaisesRegex(ValueError, 'merge or lose design nets'):
            netlist_oracle.shorted(ground_port.replace('Rtap gnd tap', 'Rtap gnd out'),
                                   {'out', 'in', 'GND'})
        with self.assertRaisesRegex(ValueError, 'ground'):
            netlist_oracle.shorted('.subckt top out 0\nX1 out 0 cell\n.ends top\n', {'out', '0'})

    def test_post_layout_rejects_ground_shunts_in_either_deck(self):
        design = post_layout.netlist.load('inv')
        good = post_layout.netlist.render(design).replace('XMN OUT IN ', 'XMN px IN ', 1).replace(
            '.ends INV', 'Rwire OUT px 1\n.ends INV')
        self.assertIn('XMN px IN ', good)
        paths = [self.scratch/('inv'+suffix) for suffix in ('.area-only.spice', '.spice')]
        with patch.object(post_layout.netlist, 'NAMES', ('inv',)):
            for path in paths:
                path.write_text(good)
            post_layout.check_connectivity(self.scratch)
            for path in paths:
                for node in ('0', 'GND', 'GnD'):
                    faults = (
                        good.replace('XMN px IN ', f'XMN {node} IN ').replace('OUT px 1', f'OUT {node} 1'),
                        good.replace('.ends INV', f'Rbranch OUT leaf 1\nRstub {node} leaf 1\n.ends INV'),
                        good.replace('.ends INV', f'Rstub ({node}) px 1\n.ends INV'),
                        good.replace('.ends INV', f'Cstub OUT,{node} 1e-12\n.ends INV'),
                    )
                    for bad in faults:
                        with self.subTest(deck=path.name, node=node, card=bad.splitlines()[-2]):
                            self.assertNotEqual(bad, good)
                            path.write_text(bad)
                            with self.assertRaisesRegex(ValueError, 'ground'):
                                post_layout.check_connectivity(self.scratch)
                path.write_text(good)

    def test_post_layout_rejects_grounded_drain_in_extracted_output_mesh(self):
        # Keep the extracted OUT mesh and contract the other nets in the fixture.
        good = post_layout.netlist.render(post_layout.netlist.load('inv')).replace(
            'XMN OUT IN ', 'XMN px0_0 IN ', 1).replace('XMP OUT IN ', 'XMP px0_1 IN ', 1).replace(
            '.ends INV', 'Rpull_down px0_0 px0_3 28.072508475628808\n'
            'Rpull_up px0_1 px0_3 124.14393704705739\nRout OUT px0_3 9.8892857142857142\n.ends INV')
        area = self.scratch/'inv.area-only.spice'
        full = self.scratch/'inv.spice'
        self.assertIn('XMN px0_0 IN ', good)
        area.write_text(good)
        full.write_text(good)
        with patch.object(post_layout.netlist, 'NAMES', ('inv',)):
            post_layout.check_connectivity(self.scratch)
            for path in (area, full):
                for node in ('0', 'GND'):
                    with self.subTest(deck=path.name, node=node):
                        path.write_text(good.replace(' px0_0 ', f' {node} '))
                        with self.assertRaisesRegex(ValueError, 'ground'):
                            post_layout.check_connectivity(self.scratch)
                path.write_text(good)

    def test_post_layout_rejects_parasitics_outside_subcircuit_and_delimited_shorts(self):
        design = post_layout.netlist.load('inv')
        unconnected = post_layout.netlist.render(design).replace('XMN OUT IN ', 'XMN px IN ', 1)
        self.assertIn('XMN px IN ', unconnected)
        wire = 'Rwire OUT px 1\n'
        good = unconnected.replace('.ends INV', wire+'Ctap OUT VSS 1e-12\n.ends INV')
        outside = 'outside the subcircuit'
        faults = (
            ('resistor before', unconnected.replace('.subckt INV', wire+'.subckt INV'), outside),
            ('resistor after', unconnected + wire, outside),
            ('capacitor before', good.replace('.subckt INV', 'Cextra OUT VSS 1e-12\n.subckt INV'), outside),
            ('capacitor after', good + 'Cextra OUT VSS 1e-12\n', outside),
            ('parentheses', good.replace('.ends INV', 'Rshort OUT (VSS) 1\n.ends INV'), 'merge or lose design nets'),
            ('comma', good.replace('.ends INV', 'Rshort OUT, VSS 1\n.ends INV'), 'merge or lose design nets'),
        )
        paths = [self.scratch/('inv'+suffix) for suffix in ('.area-only.spice', '.spice')]
        with patch.object(post_layout.netlist, 'NAMES', ('inv',)):
            for path in paths:
                path.write_text(good)
            post_layout.check_connectivity(self.scratch)
            for path in paths:
                for fault, bad, error in faults:
                    with self.subTest(deck=path.name, fault=fault):
                        path.write_text(bad)
                        with self.assertRaisesRegex(ValueError, error):
                            post_layout.check_connectivity(self.scratch)
                path.write_text(good)

    def test_shorted_accepts_bare_cards_and_validates_parasitic_values(self):
        device = 'X1 px in cell\n'
        wire = 'r1 out, px 1\n'
        self.assertEqual(netlist_oracle.shorted(device + wire + 'c1 out (in) 1e-12\n', {'out', 'in'}),
                         'X1 out in cell\n')
        for kind in ('r', 'c'):
            for body in ('out (in)', 'out (in) 1 extra', 'out (in) nan', 'out (in) inf',
                         'out (in) 0', 'out (in) -1'):
                with self.subTest(kind=kind, body=body):
                    with self.assertRaisesRegex(ValueError, '[Pp]arasitic element'):
                        netlist_oracle.shorted(device + wire + f'{kind}2 {body}\n', {'out', 'in'})

    def test_post_layout_rejects_missing_pins_case_shorts_and_stubbed_nets(self):
        render = post_layout.netlist.render
        inv = render(post_layout.netlist.load('inv'))
        ota = render(post_layout.netlist.load('ota5t'))
        cases = (
            ('inv', inv, inv.replace('.subckt INV VDD VSS IN OUT', '.subckt INV VDD VSS IN'),
             'ordered external pins changed'),
            ('inv', inv, inv.replace('.subckt INV VDD VSS IN OUT', '.subckt INV VDD VSS OUT IN'),
             'ordered external pins changed'),
            ('inv', inv, inv.replace('XMN OUT IN ', 'XMN px PX ', 1).replace(
                '.ends INV', 'r1 OUT px 1\nr2 IN PX 1\n.ends INV'), 'merge or lose design nets'),
            ('ota5t', ota, ota.replace(' TAIL ', ' VSS ').replace(
                '.ends OTA5T', 'r1 TAIL px 10\n.ends OTA5T'), 'missing.*TAIL'),
        )
        for name, good, bad, error in cases:
            self.assertNotEqual(good, bad)
            paths = [self.scratch/(name+suffix) for suffix in ('.area-only.spice', '.spice')]
            with patch.object(post_layout.netlist, 'NAMES', (name,)):
                for path in paths:
                    path.write_text(good)
                post_layout.check_connectivity(self.scratch)
                for path in paths:
                    with self.subTest(deck=path.name, error=error):
                        path.write_text(bad)
                        with self.assertRaisesRegex(ValueError, error):
                            post_layout.check_connectivity(self.scratch)
                        path.write_text(good)

    def test_post_layout_rejects_swapped_device_terminals_before_simulation(self):
        design = post_layout.netlist.load('inv')
        deck = post_layout.netlist.render(design)
        area = self.scratch/'inv.area-only.spice'
        extended = self.scratch/'inv.spice'
        area.write_text(deck)
        extended.write_text(deck)
        cards = deck.splitlines()
        index = next(i for i, card in enumerate(cards) if card.startswith('X'))
        fields = cards[index].split()
        fields[1], fields[2] = fields[2], fields[1]
        cards[index] = ' '.join(fields)
        with patch.object(post_layout.netlist, 'NAMES', ('inv',)):
            post_layout.check_connectivity(self.scratch)
            extended.write_text('\n'.join(cards)+'\n')
            with self.assertRaisesRegex(ValueError, 'inv.spice: device connections changed'):
                post_layout.check_connectivity(self.scratch)

    def test_optional_install_and_both_writer_entries(self):
        dest, source = self.scratch/'build/pdk', self.scratch/record.RECORD.name
        self.select_version(dest, '6.0')
        header, body = self.write_complete_record(source, {'grid':'a'})
        for condition in ('current','changed inputs: grid','incomplete qualification','Not a gzipped file','missing record'):
            if condition=='incomplete qualification':
                partial = dict(header,passed=False,stage_failures={'mesh':'failed'})
                del partial['header_sha256']
                partial['header_sha256'] = sha256(canonical(partial)).hexdigest()
                source.write_bytes(gzip.compress(canonical(partial)+b'\n'+body))
            if condition=='Not a gzipped file':
                source.write_bytes(b'invalid')
            if condition=='missing record':
                source.unlink()
            with patch_record('RECORD',source), patch_record('identities',
                    return_value={'grid':'b' if condition=='changed inputs: grid' else 'a'}), patch.object(
                    record,'expected_counts',return_value={'case':1}):
                installed = generate.install(dest)
                self.assertTrue((installed/'qualification.json.gz').exists())
                self.assertEqual((installed/source.name).exists(),condition=='current')
                if condition != 'current':
                    with patch('subprocess.check_output', side_effect=['KLayout', b'']):
                        code, result = self.live_check_result(self.scratch)
                    self.assertEqual((code, result['status']), (1, 'fail'))
                    self.assertIn(condition, result['error'])
                for mode in ('present','complete'):
                    for call,args in ((writer.write,({},None,None)),(writer.write_many,([],))):
                        with patch.object(writer,'substrate_net',side_effect=RuntimeError('geometry')), patch.object(
                                writer,'solve_field_requests',side_effect=RuntimeError('geometry')):
                            if mode=='complete' and condition!='current':
                                with self.assertRaisesRegex(ValueError,condition+'.*Regenerate'):
                                    call(*args,root=self.scratch,wire_model=mode)
                            else:
                                with self.assertRaisesRegex(RuntimeError,'geometry'):
                                    call(*args,root=self.scratch,wire_model=mode)

    def live_check_result(self, root):
        out = root/'result.json'
        with patch('generators.pex.rules.ROOT', root), patch.object(common, 'BUILD', root/'build/checks'), \
                patch('sys.argv', ['check', '--out', str(out)]), redirect_stdout(io.StringIO()):
            code = common.main('pex/complete', complete_live.run)
        return code, json.loads(out.read_text())

    def test_live_check_with_missing_tools_is_could_not_run(self):
        probes = (('KLayout', [FileNotFoundError('KLayout is missing')]),
                  ('pinned Python', ['KLayout', FileNotFoundError('pinned Python is missing')]))
        installed = self.scratch/'build/pdk/libs.tech/pex'
        installed.mkdir(parents=True)
        (installed/'rules.json').touch()
        (installed/'complete-unavailable.txt').write_text('changed inputs: grid\n')
        for tool, outputs in probes:
            with self.subTest(tool=tool), patch('subprocess.check_output', side_effect=outputs):
                code, result = self.live_check_result(self.scratch)
            self.assertEqual((code, result['status']), (2, 'could not run'))
            self.assertIn(f'{tool} is missing', result['error'])

    def test_live_check_without_a_built_kit_says_to_run_make_pdk(self):
        with tempfile.TemporaryDirectory() as folder, patch('subprocess.check_output', side_effect=['KLayout', b'']):
            code, result = self.live_check_result(Path(folder))
        self.assertEqual((code, result['status']), (2, 'could not run'))
        self.assertIn('kit has not been built. Run make pdk', result['error'])

    def test_live_check_with_stale_installed_record_names_the_changed_input(self):
        with temporary_path() as root:
            self.select_version(root/'build/pdk', '6.0')
            source = root/record.RECORD.name
            name = 'generators/pex/complete_mesh.py'
            header, _ = self.write_complete_record(source, {name:'original'})
            with patch_record('RECORD', source), \
                    patch_record('expected_counts', return_value=header['counts']), \
                    patch_record('identities', return_value=header['inputs']) as identities:
                installed = generate.install(root/'build/pdk')
                self.assertTrue((installed/source.name).is_file())
                identities.return_value = {name:'changed'}
                with patch('subprocess.check_output', side_effect=['KLayout', b'']):
                    code, result = self.live_check_result(root)
        self.assertEqual((code, result['status']), (1, 'fail'))
        self.assertIn(f'changed inputs: {name}', result['error'])

    def test_stage_failure_preserves_final_diagnostic(self):
        from subprocess import CompletedProcess
        def stopped(argv,stdout,**kwargs):
            stdout.write('stage output\nAssertionError: negative: undetected for n0/metal1\n')
            return CompletedProcess(argv,1)
        with tempfile.TemporaryDirectory() as folder, patch('subprocess.run',side_effect=stopped):
            with self.assertRaisesRegex(AssertionError,'controls: AssertionError: negative: undetected for n0/metal1'):
                single_process_stage('controls',Path(folder)/'e')

    def test_shorted_total_removes_both_internal_mutuals(self):
        case = dict(name='bus',reference=dict(total=[5.,6.],substrate=[1.,2.],mutual=[[0,3.],[3.,0]]))
        entry = dict(short=[0,1],length_nm=1e9,path='GDS')
        row = shorted_observation(case,entry,dict(substrate_F=3.,total_F=5.))
        self.assertEqual((row['substrate_error'],row['total_error']),(0.,0.))
        self.assertGreater(shorted_observation(case,entry,dict(substrate_F=3.,total_F=11.))['total_error'],.15)
