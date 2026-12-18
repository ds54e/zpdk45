# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Parity and negative controls for the parallel and split check paths."""
import errno, json, os, subprocess, sys, unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from tests import test_mutation_matrix_and_fuzzer as catalog, test_release_selection as releases
from tools import m2_liberty_reseal as reseal

DECK = f'.lib {reseal.power_bench.power_model("tt")} tt\n'
SPLIT = ('ReleaseCommandTests', 'ReleaseCommandCacheTests', 'ReleaseCommandDigestTests')
ORIGINAL = [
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
]
VIEW_AUDIT = ['test_view_audit_card.ViewAuditSuppliedViewsTest', 'test_view_audit_card.ViewAuditOneCellFaultsViewsTest',
              'test_view_audit_card.ViewAuditOneCellFaultsSealedTest']
TAIL = [*VIEW_AUDIT, 'test_corners_kib_and_dnwell_sub.CompiledMemoryTests',
        'test_corners_kib_and_dnwell_sub.BenchEntryPointTests',
        'test_sram_reduce_path_all_rows_and_dout.LiveReadbackTests',
        'test_set_version_archive_preserve.ArchivePreservationTests',
        'test_mutation_matrix_and_fuzzer.MutationCatalogTests']
FIRST_TAIL = len(ORIGINAL)  # the tail starts right after index 18
VIEW_AUDIT_METHODS = {
    'ViewAuditSuppliedViewsTest': ['test_supplied_views'],
    'ViewAuditOneCellFaultsViewsTest': ['test_one_cell_faults_views'],
    'ViewAuditOneCellFaultsSealedTest': ['test_one_cell_faults_sealed'],
    'ViewAuditCardContractsTest': ['test_built_in_views_pass_and_output_is_private',
                                   'test_static_short_through_internal_nets',
                                   'test_unusable_tables_and_event_controls',
                                   'test_clear_preset_priority_and_gate_fingers', 'test_collector_fails_closed'],
}
METHODS = ['test_' + name for name in '''committed_companion_names_the_exact_page full_tests_digest_tracks_the_public_export
publication_requires_complete_matching_runner_results companions_require_canonical_complete_contents
noise_digest_uses_the_source_pin_across_cache_locations install_digest_requires_access_to_every_directory
read_errors_in_kit_or_receipt_invalidate_the_digest published_kit_rows_require_the_recorded_build
option_shaped_version_cannot_publish_status non_string_requests_are_refused_before_creating_the_lock
republication_of_identical_report_refreshes_archived_bindings
older_report_with_one_shared_binding_restores_measured_rows
complete_command_checks_its_publication_and_preserves_runner_failure'''.split()]
PLAN = '''
import json, sys; sys.path.insert(0, 'tests'); import run_tests
jobs = run_tests.plan('fast', class_fixtures=(fixtures := set()))
closure, *groups = run_tests.group_jobs(jobs, class_fixtures=fixtures)
first = list(dict.fromkeys(g[0][0].rpartition('.')[0] for g in groups))[:5]
run_tests.LONG_RUNNING_GROUPS += ('test_release_selection.AbsentCommandTests',)
try: run_tests.plan('fast')
except ValueError as error:
    print(json.dumps(dict(ids=[job[0] for job in jobs], closure=closure, first=first, refused=str(error))))
'''

class SplitTests(unittest.TestCase):
    def test_release_split_keeps_every_method_once_and_the_runner_plans_it_first(self):
        names = [n for group in SPLIT for n in unittest.defaultTestLoader.getTestCaseNames(getattr(releases, group))]
        self.assertCountEqual(names, METHODS)
        result = subprocess.run([sys.executable, '-B', '-c', PLAN], cwd=catalog.ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual(plan['closure'], [[
            'test_routed_closure_euler_liberty.RoutedClosureLibertyTests.test_live_sram_ctrl_default_and_explicit_liberty',
            0, 1]])
        self.assertLessEqual({'test_release_selection.' + group for group in SPLIT}, set(plan['first']))
        self.assertCountEqual([n.rpartition('.')[2] for n in plan['ids'] if n.split('.')[1] in SPLIT], METHODS)
        self.assertIn('AbsentCommandTests', plan['refused'])  # The runner refuses an absent long-running class.
    def test_appended_long_running_classes_plan_after_every_earlier_group_and_before_the_default_ones(self):
        code = """
import json, sys; sys.path.insert(0, 'tests'); import run_tests
from pathlib import Path
if sys.argv[1] == 'public': run_tests.EXTRA_TESTS = Path('/nonexistent-extra-tests')  # The public export omits the extra test directory.
jobs = run_tests.plan('fast', class_fixtures=(fixtures := set()))
groups = run_tests.group_jobs(jobs, class_fixtures=fixtures)
print(json.dumps(dict(named=run_tests.LONG_RUNNING_GROUPS, ids=[j[0] for j in jobs],
                      order=[[j[0] for j in group] for group in groups], extra=run_tests.EXTRA_TESTS.is_dir())))
"""
        for layout in ('checkout', 'public'):  # The public export has no extra groups; the checkout has all of them.
            with self.subTest(layout=layout):
                result = subprocess.run([sys.executable, '-B', '-c', code, layout], cwd=catalog.ROOT,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)  # plan() accepted every entry: no ValueError
                plan = json.loads(result.stdout)
                self.assertEqual(plan['named'][:FIRST_TAIL], ORIGINAL)  # Independent copy: indices 0..18 are untouched.
                self.assertEqual(plan['named'][FIRST_TAIL:], TAIL)  # Strict tail append.
                rank = {name: index for index, name in enumerate(plan['named'])}
                ranks = [min(rank.get(i.rpartition('.')[0], rank.get(i, len(rank))) for i in ids)
                         for ids in plan['order']]
                self.assertEqual(ranks, sorted(ranks))  # Registered groups in order, then every unprioritised group.
                # Each earlier group the planned jobs contain, and always the three new classes, is scheduled.
                planned = {i.rpartition('.')[0] for i in plan['ids']} | set(plan['ids'])
                required = {index for index, name in enumerate(plan['named']) if name in planned} | set(range(FIRST_TAIL, FIRST_TAIL + len(TAIL)))
                if plan['extra'] and layout == 'checkout':
                    self.assertEqual(required, set(range(FIRST_TAIL + len(TAIL))))
                self.assertLessEqual(required, set(ranks), ranks)
                self.assertLess(max(r for r in ranks if r < FIRST_TAIL), min(r for r in ranks if r >= FIRST_TAIL))
                self.assertGreater(min(r for r in ranks if r >= FIRST_TAIL + len(TAIL)), FIRST_TAIL + len(TAIL) - 1)  # Default groups follow the new classes.
    def test_view_audit_card_is_split_into_four_groups_that_keep_every_method_once(self):
        from tests import test_view_audit_card as audit_card
        self.assertFalse(hasattr(audit_card, 'ViewAuditCardTest'))  # no residual class duplicating the methods
        found = {}
        for name, expected in VIEW_AUDIT_METHODS.items():
            case = getattr(audit_card, name)
            self.assertTrue(issubclass(case, unittest.TestCase), name)
            found[name] = unittest.defaultTestLoader.getTestCaseNames(case)
            self.assertEqual(found[name], sorted(expected), name)
        self.assertEqual(sum(map(len, found.values())), 8)
        self.assertEqual(len({m for ms in found.values() for m in ms}), 8)  # no method in two classes
        self.assertEqual(unittest.defaultTestLoader.getTestCaseNames(audit_card._ViewAuditCardMixin), [])  # mixin runs nothing
        code = """
import json, sys; sys.path.insert(0, 'tests'); import run_tests
jobs = run_tests.plan('fast', class_fixtures=(fixtures := set()))
groups = run_tests.group_jobs(jobs, class_fixtures=fixtures)
print(json.dumps([[j[0] for j in g] for g in groups if any('test_view_audit_card.' in j[0] for j in g)]))
"""
        result = subprocess.run([sys.executable, '-B', '-c', code], cwd=catalog.ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        groups = json.loads(result.stdout)
        self.assertEqual(len(groups), 4, groups)  # one process group per split class
        self.assertEqual(sorted(g[0].rpartition('.')[0].rpartition('.')[2] for g in groups), sorted(VIEW_AUDIT_METHODS))
        for group in groups:
            self.assertEqual(len({i.rpartition('.')[0] for i in group}), 1, group)  # a group never mixes classes
        self.assertCountEqual([i.rpartition('.')[2] for g in groups for i in g],
                              [m for ms in VIEW_AUDIT_METHODS.values() for m in ms])
    def test_shard_coverage_check_catches_one_dropped_verification(self):
        def coverage():
            result = unittest.TestResult()
            catalog.MutationCatalogTests('test_catalog_selector_shards_cover_all_unique_verifications').run(result)
            return result.wasSuccessful()
        def drop_one(case):
            if os.environ.get('ZPDK45_NO_MUTATION_SHARD') != '1':
                case._check_catalog_selectors(sorted({m.verification for m in catalog.matrix.CATALOG})[15::16][:-1])
        self.assertTrue(coverage())
        with patch.object(catalog.MutationCatalogTests, 'test_catalog_selectors_shard_15', drop_one):
            self.assertFalse(coverage())

def together(execute, parties=4):
    """Hold the first calls until `parties` of them are in flight at once."""
    barrier, calls = Barrier(parties, timeout=120), iter(range(parties))
    def gated(*args, **kwargs):
        if next(calls, None) is not None:
            barrier.wait()
        return execute(*args, **kwargs)
    return gated

def bare_simulator(work):
    work.mkdir()
    sim = object.__new__(reseal.Simulator)  # No ngspice: skip the version probe.
    sim.directory, sim.corner, sim.model, sim.binary, sim.environment = work, 'tt', 'm.lib', 'x', {}
    sim.inputs = ('m.lib', 'dut.cdl')
    for name in sim.inputs:
        (work / name).write_text(name)
    return sim

class PrivateRunTests(unittest.TestCase):
    def test_concurrent_runs_keep_their_own_decks_and_leave_no_directory(self):
        write = Path.write_bytes
        for mode in ('free', 'missing', 'readonly', 'full'):
            with self.subTest(scratch=mode), TemporaryDirectory() as temporary:
                work, scratch = Path(temporary, 'work'), Path(temporary, 'scratch')
                if mode != 'missing':
                    scratch.mkdir(mode=0o555 if mode == 'readonly' else 0o755)
                sim, barrier, seen = bare_simulator(work), Barrier(4, timeout=30), []
                def spice(argv, *, cwd, **_):
                    seen.append((cwd, cwd.stat().st_mode & 0o777))
                    barrier.wait()  # Every deck is written before any is read.
                    tag = (cwd / argv[-1]).read_text().split()[-1]
                    (cwd / (tag + '.wave')).write_text(tag)
                    return subprocess.CompletedProcess(argv, int(tag == 'bad'), tag)
                def filling(path, data):  # The scratch filesystem fills up after its directory exists.
                    if mode == 'full' and scratch in path.parents:
                        raise OSError(errno.ENOSPC, 'No space left on device')
                    return write(path, data)
                tags, run = [*'abcd'], lambda tag: sim.execute(DECK + f'* {tag}\n', tag)
                with patch.object(reseal, 'SCRATCH', scratch), patch.object(reseal.subprocess, 'run', spice), \
                        patch.object(Path, 'write_bytes', filling):
                    self.assertEqual(reseal.parallel_map(run, tags, 4), tags)
                    barrier = Barrier(1)
                    self.assertRaisesRegex(ValueError, 'ngspice failed', run, 'bad')
                used = scratch if mode == 'free' or (mode == 'readonly' and os.access(scratch, os.W_OK)) else work
                self.assertEqual(len({path for path, _ in seen}), 5)
                self.assertEqual({(path.parent, mode) for path, mode in seen}, {(used, 0o700)})
                self.assertFalse(any(path.exists() for path, _ in seen) or list(scratch.glob('*')))
                self.assertEqual({p.name for p in work.iterdir()}, {*sim.inputs, *(t + '.wave' for t in tags)})
    def test_inputs_that_are_links_or_not_regular_files_are_refused_without_leaks_or_retry(self):
        for kind in ('link', 'directory', 'second_input'):
            with self.subTest(kind), TemporaryDirectory() as scratch:
                work, bad = Path(scratch, 'work'), 'dut.cdl' if kind == 'second_input' else 'm.lib'
                sim, before = bare_simulator(work), len(os.listdir('/proc/self/fd'))
                (work / bad).unlink()
                (work / bad).symlink_to(work / 'dut.cdl') if kind == 'link' else (work / bad).mkdir()
                with patch.object(reseal, 'SCRATCH', Path(scratch)), patch.object(reseal.subprocess, 'run') as spice, \
                        patch.object(reseal, 'mkdtemp') as staged:
                    self.assertRaises((OSError, ValueError), sim.execute, DECK)
                self.assertEqual(len(os.listdir('/proc/self/fd')), before)  # No descriptor leaked.
                self.assertFalse(spice.called or staged.called)  # Refused before staging: no retry on disk.
                self.assertEqual({p.name for p in Path(scratch).iterdir()}, {'work'})
    def test_default_and_capped_job_counts(self):
        for env, jobs, expected in (({}, None, 1), (dict(ZPDK45_JOBS='3'), None, 3), ({}, 40, 16),
                                    (dict(ZPDK45_JOBS='3', ZPDK45_RESEAL_JOBS='64'), None, 16)):
            with self.subTest(env=env, jobs=jobs), patch.dict(os.environ, env, clear=True), \
                    patch.object(reseal, 'ThreadPoolExecutor', wraps=reseal.ThreadPoolExecutor) as pool:
                self.assertEqual(reseal.parallel_map(str, [2, 1], jobs), ['2', '1'])
                pool.assert_called_once_with(max_workers=expected)

@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned ngspice 44.2')
class NativeParityTests(unittest.TestCase):
    def test_inverter_pieces_are_identical_with_one_and_four_jobs(self):
        (nominal, corners, _), (cdl, _), pieces = reseal.verified_inputs(None), reseal.cell_view('INV_X1'), {}
        with TemporaryDirectory(dir=reseal.SCRATCH if os.access(reseal.SCRATCH, os.W_OK) else None) as free, \
                TemporaryDirectory() as locked:
            os.chmod(locked, 0o555)  # Runs on this root take the disk fallback.
            for jobs, root in ((1, free), (4, free), (4, locked)):
                for make in (reseal.timing_piece, reseal.power_piece):
                    with TemporaryDirectory() as work, patch.object(reseal, 'SCRATCH', Path(root)):
                        sim = reseal.Simulator(Path(work), 'INV_X1', 'tt', nominal, corners, cdl)
                        sim.execute = together(sim.execute) if jobs == 4 else sim.execute
                        result = make(sim, 'INV_X1', jobs=jobs)
                        self.assertEqual(set(os.listdir(work)), set(sim.inputs))
                    pieces.setdefault(make.__name__, []).append(reseal.strict_io.canonical_json(result))
                    self.assertEqual(os.listdir(root), [])
        self.assertEqual([len(set(group)) for group in pieces.values()], [1, 1], sorted(pieces))
