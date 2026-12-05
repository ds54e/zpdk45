# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that the publisher binds the release to the selected SRAM member."""
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import asdict
import fcntl
from io import StringIO
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.sram.timing import samples
from generators.digital.liberty.characterize.identity import json_bytes
from generators.sram.contract import resolve_member
from generators.sram.liberty_release import _measurement_shard, regenerate_release
from generators.sram.timing import publish, sweep
from generators.sram.timing.liberty import library_name
from tests.hvt_fit_fixture import fixture_processes, reap_adopted
from tests.test_sram_liberty_release import synthetic_collection


LEGACY = 'ZPDK45_SRAM_4X2'
MEMBER_8X2 = 'ZPDK45_SRAM_8X2'
MEMBER_8X4 = 'ZPDK45_SRAM_8X4'
COUNTS = {LEGACY: (189, 4680), MEMBER_8X2: (255, 9318), MEMBER_8X4: (279, 9918)}

LOCKED_POOL = '''
import os
from pathlib import Path
import sys
from time import sleep

from checks.sram.timing import samples
from tools.shard_plan import output_lock

output = Path(sys.argv[1])
init_runner = samples._init_shard_runner

def wait_before_init(*args):
    (output / str(os.getpid())).touch()
    while not (output / 'start-initializer').exists():
        sleep(.01)
    init_runner(*args)

def hold_shard():
    (output / str(os.getpid())).touch()
    sleep(30)

if sys.argv[2] == 'before-init':
    samples._init_shard_runner = wait_before_init
with output_lock(output):
    samples.ordered_shard_results(hold_shard, [(), ()], 2)
'''


def fail_shard(checked, started, later_failed, name):
    (checked / name).write_text(str(os.getpid()))
    if name == 'first':
        started.wait(timeout=5)
        if not later_failed.wait(timeout=5):
            raise AssertionError('later shard did not finish in parallel')
        raise ValueError('first shard')
    if name == 'second':
        started.wait(timeout=5)
        later_failed.set()
        raise ValueError('second shard')
    raise AssertionError('queued a shard after an earlier failure')


def complete_report(shards):
    cases = [case for group in shards.values() for case in group]
    return dict(complete=True, expected_cases=len(cases), completed_cases=len(cases), missing=[], refused=[],
                verified_replay_bounds=[case.label for case in cases if case.kind == 'replay'],
                samples=[dict(case=asdict(case)) for case in cases])


def shard_file_state(root, shards):
    files = {}
    for name in shards:
        for path in (root / name).rglob('*'):
            if path.is_file():
                info = path.stat()
                files[path.relative_to(root)] = ((info.st_dev, info.st_ino), info.st_mtime_ns,
                                                 sweep.digest(path.read_bytes()), stat.S_IMODE(info.st_mode),
                                                 info.st_nlink)
    return files


@contextmanager
def member_rebuild_fixture(collected, reference, assembly, contract, tool):
    """Supply synthetic wave measurements while running the real shard collector."""
    inputs = {
        corner: SimpleNamespace(
            **{name: f'synthetic {corner} {name}'.encode()
               for name in ('circuit', 'layout', 'loads', 'model', 'numbering')},
            grid=json.dumps(asdict(sweep.GRID), sort_keys=True).encode('ascii'),
            tool=json.dumps([tool['ngspice_version'], tool['lock_sha256']]).encode('ascii'))
        for corner in sweep.CORNERS_ORDER}
    rows = {sweep.Case(**row['case']): row for row in assembly['samples']}
    for name, cases in sweep.inventory(contract).items():
        shard = collected / name
        sweep.atomic_json(shard / 'freeze.json', reference)
        (shard / 'cases').mkdir()
        for case in cases:
            sweep.atomic_json(sweep.case_path(shard, case), rows[case])

    def run_case(store, case):
        if not store.observations:
            for path in (store.root / 'pieces').glob('*/piece.json'):
                piece = sweep.read_json(path)
                store.observations[piece['id']] = piece
                store.verified_ids.add(piece['id'])
                store.binaries.add(piece['ngspice_binary_sha256'])
                store.reused += 1
        return rows[case]

    with (patch.object(samples, 'handoff', return_value=inputs),
          patch.object(samples, 'run_case', run_case),
          patch.object(samples, 'verify_replays', return_value=(assembly['verified_replay_bounds'], []))):
        yield


class SramMemberPublish(unittest.TestCase):
    def setUp(self):
        build = publish.ROOT / 'build'
        build.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(prefix='sram-member-publish-', dir=build)))

    def test_coverage_counts_labels_and_case_inventory(self):
        shards_by_master = {master: sweep.inventory(resolve_member(master)) for master in COUNTS}
        reports = {master: complete_report(shards) for master, shards in shards_by_master.items()}
        for master, (shard_count, case_count) in COUNTS.items():
            with self.subTest(master=master):
                shards, report = shards_by_master[master], reports[master]
                self.assertEqual((len(shards), report['completed_cases']), (shard_count, case_count))
                publish._verify_coverage(report, shards)
                with self.assertRaisesRegex(ValueError, f'{case_count}/{case_count} cases'):
                    publish._verify_coverage(dict(report, completed_cases=case_count - 1,
                                                  missing=[report['samples'][-1]['case']],
                                                  samples=report['samples'][:-1]), shards)
                labels = report['verified_replay_bounds']
                for bad_labels in (labels[:-1], labels + ['extra'], labels[:-1] + [labels[0]]):
                    with self.assertRaisesRegex(ValueError, f'all {len(labels)} distinct verified replay bounds'):
                        publish._verify_coverage(dict(report, verified_replay_bounds=bad_labels), shards)

        shards = shards_by_master[MEMBER_8X2]
        report = reports[MEMBER_8X2]
        wrong_samples = reports[MEMBER_8X4]['samples'][:report['completed_cases']]
        with self.assertRaisesRegex(ValueError, 'case inventory differs'):
            publish._verify_coverage(dict(report, samples=wrong_samples), shards)

    def test_launch_order_matches_written_jobs(self):
        for master in (MEMBER_8X2, MEMBER_8X4):
            with self.subTest(master=master):
                contract = resolve_member(master)
                shards = sweep.inventory(contract)
                out = self.work / master
                qualification = self.work / 'qualification.json'
                sweep.atomic_json(qualification, {})
                args = SimpleNamespace(out=out, core=self.work, qualification=qualification, results=self.work,
                                       tools_prefix=self.work, worker_dir=self.work)
                inputs = {corner: SimpleNamespace(numbering=b'{}') for corner in sweep.CORNERS_ORDER}
                with patch.object(sweep, 'handoff', return_value=inputs), redirect_stdout(StringIO()):
                    sweep.write_jobs(args, contract, shards)
                reference = sweep.read_json(out / 'freeze.json')
                listing = out / 'shards.txt'
                lines = listing.read_text(encoding='ascii').splitlines()
                shard_count, _ = COUNTS[master]
                self.assertEqual(len(lines), shard_count)
                self.assertTrue(lines[-1].startswith(f'{shard_count:03} '))
                self.assertEqual(publish._launch_order(listing, reference, shards), list(shards))

                for bad_lines in (lines[:-1], ['001' + lines[1][3:], '002' + lines[0][3:], *lines[2:]]):
                    listing.write_text('\n'.join(bad_lines) + '\n', encoding='ascii')
                    with self.assertRaisesRegex(ValueError, 'launch order differs'):
                        publish._launch_order(listing, reference, shards)
                wrong_count = lines[0].replace(f'{len(next(iter(shards.values()))):4} cases', '   0 cases')
                listing.write_text('\n'.join([wrong_count, *lines[1:]]) + '\n', encoding='ascii')
                with self.assertRaisesRegex(ValueError, 'unexpected shard or case count'):
                    publish._launch_order(listing, reference, shards)
                listing.write_text('\n'.join(lines) + '\n', encoding='ascii')
                reference['inventory'][next(iter(shards))] = '0' * 64
                with self.assertRaisesRegex(ValueError, 'launch inventory digests differ'):
                    publish._launch_order(listing, reference, shards)

    def test_receipt_rebuild_uses_member_core_fallback_and_checks_measurements(self):
        contract = resolve_member(MEMBER_8X2)
        name, cases = next(iter(sweep.inventory(contract).items()))
        shards = {name: cases[:1]}
        reference = {'contract': contract.sha256}
        report = dict(complete_report(shards), provisional=False)
        source = self.work / 'source'
        (source / name).mkdir(parents=True)
        freeze_raw, collection_raw = sweep.canonical(reference), sweep.canonical(report)
        core, qualification = self.work / 'core', self.work / 'core.json'
        sweep.atomic_json(qualification, dict(measurements=dict(contract_sha256=contract.sha256)))
        with (patch.object(sweep, 'core_paths', return_value=(core, qualification)) as fallback,
              patch.object(samples, '_collect', return_value=dict(report, provisional=True)) as collector,
              patch('checks.mixed.check.ngspice_version', return_value='44.2'),
              redirect_stdout(StringIO())):
            with publish._verify_receipts(source, freeze_raw, collection_raw, shards, contract,
                                          out=self.work) as (receipts, accepted, _):
                fallback.assert_called_once_with(contract)
                collector.assert_called_once_with(receipts, reference, core, qualification, contract)
                self.assertEqual(accepted, report)
                self.assertEqual((receipts / 'collection.json').read_bytes(), collection_raw)
                self.assertTrue((receipts / name).is_symlink())
            self.assertEqual(list(self.work.glob('sram-liberty-verify-*')), [])
            collector.return_value = dict(report, verified_decks=1)
            with (self.assertRaisesRegex(ValueError, 'Rebuilt collection coverage or bounds differ'),
                  publish._verify_receipts(source, freeze_raw, collection_raw, shards, contract, out=self.work)):
                self.fail('accepted different coverage')
            self.assertEqual(list(self.work.glob('sram-liberty-verify-*')), [])

    def test_member_core_options_are_required_as_a_pair_before_copying(self):
        contract = resolve_member(MEMBER_8X4)
        shards = sweep.inventory(contract)
        with patch.object(publish, 'ROOT', self.work), patch.object(Path, 'symlink_to') as link:
            for option in ('core', 'qualification'):
                with (self.subTest(option=option),
                      self.assertRaisesRegex(ValueError, 'Supply both the core directory and qualification receipt'),
                      publish._verify_receipts(self.work, b'{}', b'{}', shards, contract,
                                               **{option: self.work / option})):
                    self.fail('accepted one core option')
            link.assert_not_called()
        self.assertFalse((self.work / 'build').exists())

    def test_wrong_member_qualification_is_rejected_before_trace_collection(self):
        contract = resolve_member(MEMBER_8X4)
        other = resolve_member(MEMBER_8X2)
        name, cases = next(iter(sweep.inventory(contract).items()))
        shards = {name: cases}
        source = self.work / 'source'
        core = source / name / 'qualifications' / '8x2'
        core.mkdir(parents=True)
        qualification = core / 'qualification-result.json'
        trace = [dict(mode='read', address=0, measured_dout=[0, 1], errors=[])]
        sweep.atomic_json(core / 'stimulus.json', {})
        exports = {'stimulus.json': sweep.digest((core / 'stimulus.json').read_bytes())}
        summaries = {}
        for corner in sweep.CORNERS:
            path = core / f'{corner}-trace.json'
            sweep.atomic_json(path, trace)
            exports[path.name] = sweep.digest(path.read_bytes())
            vdd, temperature, _ = sweep.corner_conditions(corner)
            summaries[corner] = dict(cycles=1, reads=1, vdd=vdd, temperature_c=temperature)
        sweep.atomic_json(qualification, dict(status='pass', measurements=dict(
            contract_sha256=other.sha256, export_sha256=exports, corner_traces=summaries)))
        matching = self.work / 'matching.json'
        sweep.atomic_json(matching, dict(status='pass', measurements=dict(contract_sha256=contract.sha256)))
        for chosen_core, chosen_qualification in ((None, None), (core, qualification), (self.work, matching)):
            with (self.subTest(qualification=chosen_qualification),
                  patch.object(publish, 'ROOT', self.work),
                  patch.object(samples, '_collect', wraps=samples._collect) as collect,
                  patch.object(Path, 'symlink_to') as link,
                  self.assertRaisesRegex(ValueError, f'stale contract digest.*{MEMBER_8X4}'),
                  publish._verify_receipts(source, b'{}', b'{}', shards, contract,
                                           core=chosen_core, qualification=chosen_qualification)):
                self.fail('accepted another member’s qualification')
            collect.assert_not_called()
            link.assert_not_called()
        self.assertFalse((self.work / 'build').exists())

    def test_failed_rebuild_removes_private_links_and_preserves_accepted_collection(self):
        contract = resolve_member(MEMBER_8X4)
        name, cases = next(iter(sweep.inventory(contract).items()))
        shards = {name: cases[:1]}
        source = self.work / 'source'
        first = source / name / 'receipt'
        second = source / name / 'nested' / 'receipt'
        second.parent.mkdir(parents=True)
        collection_raw = sweep.canonical(complete_report(shards))
        (source / 'collection.json').write_bytes(collection_raw)
        first.write_bytes(b'shard receipt')
        first.chmod(0o444)
        second.hardlink_to(first)
        for directory in (first.parent, second.parent):
            self.addCleanup(directory.chmod, 0o755)
            directory.chmod(0o555)
        before = shard_file_state(source, shards)
        self.assertEqual(first.stat().st_nlink, 2)
        qualification = self.work / 'qualification.json'
        sweep.atomic_json(qualification, dict(measurements=dict(contract_sha256=contract.sha256)))
        failure = ValueError('Invalid trace fixture')

        def fail_rebuild(work, *_):
            self.assertTrue((work / name).is_symlink())
            self.assertTrue((work / name).samefile(source / name))
            self.assertEqual(shard_file_state(work, shards), before)
            self.assertFalse((work / 'collection.json').exists())
            raise failure

        with (patch.object(publish, 'ROOT', self.work),
              patch('checks.mixed.check.ngspice_version', return_value='44.2'),
              patch.object(samples, '_collect', side_effect=fail_rebuild) as collect,
              redirect_stdout(StringIO()),
              self.assertRaises(ValueError) as caught,
              publish._verify_receipts(source, b'{}', collection_raw, shards, contract,
                                       core=self.work, qualification=qualification)):
            self.fail('accepted a failed trace rebuild')
        self.assertIs(caught.exception, failure)
        collect.assert_called_once()
        self.assertEqual(list((self.work / 'build').iterdir()), [])
        self.assertEqual((source / 'collection.json').read_bytes(), collection_raw)
        self.assertEqual(shard_file_state(source, shards), before)
        for directory in (first.parent, second.parent):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o555)

    def test_refuses_shard_symlinks_before_reading_any_shard(self):
        contract = resolve_member(MEMBER_8X2)
        (first, cases), (name, other_cases) = list(sweep.inventory(contract).items())[:2]
        shards = {first: cases[:1], name: other_cases[:1]}
        source = self.work / 'source'
        inside, outside = source / first, self.work / 'outside'
        inside.mkdir(parents=True)
        outside.mkdir()
        (inside / 'receipt').write_bytes(b'inside')
        (outside / 'receipt').write_bytes(b'outside')
        collection = source / 'collection.json'
        collection_raw = sweep.canonical(complete_report(shards))
        collection.write_bytes(collection_raw)
        shard = source / name
        for target in (outside, inside, self.work / 'missing'):
            with self.subTest(target=target.name):
                shard.symlink_to(target, target_is_directory=True)
                before = shard_file_state(source, shards)
                outside_before = shard_file_state(self.work, [outside.name])
                collection_before = collection.stat()
                with (patch.object(publish, 'ROOT', self.work),
                      patch.object(sweep, 'qualification_paths') as qualifications,
                      patch.object(Path, 'symlink_to') as link,
                      patch.object(shutil, 'copy2') as copy,
                      self.assertRaisesRegex(ValueError, f'{name}: symbolic link or shard path escapes'),
                      publish._verify_receipts(source, b'{}', collection_raw, shards, contract)):
                    self.fail('accepted a symlinked shard')
                qualifications.assert_not_called()
                link.assert_not_called()
                copy.assert_not_called()
                self.assertFalse((self.work / 'build').exists())
                self.assertEqual(shard.readlink(), target)
                self.assertEqual(shard_file_state(source, shards), before)
                self.assertEqual(shard_file_state(self.work, [outside.name]), outside_before)
                self.assertEqual(collection.read_bytes(), collection_raw)
                self.assertEqual(collection.stat().st_ino, collection_before.st_ino)
                self.assertEqual(collection.stat().st_mtime_ns, collection_before.st_mtime_ns)
                shard.unlink()

    def test_ordered_shard_job_budget(self):
        cases = (
            ('2', None, 4, 2),
            ('1', 4, 5, 4),
            ('1', 3, 2, 3),
            ('1', None, 4, None),
            ('4', 1, 4, None),
            ('4', 0, 4, None),
            ('4', -1, 4, None),
            ('4', None, 1, None),
            ('4', None, 0, None),
        )
        for env_budget, jobs, shard_count, pool_size in cases:
            with (self.subTest(env_budget=env_budget, jobs=jobs, shards=shard_count),
                  patch.dict(os.environ, {'ZPDK45_JOBS': env_budget}),
                  patch.object(samples.os, 'cpu_count', return_value=3),
                  patch.object(samples, 'ProcessPoolExecutor', wraps=samples.ProcessPoolExecutor) as pool):
                shards = range(shard_count)
                results = samples.ordered_shard_results(str, ((shard,) for shard in shards), jobs)
                self.assertEqual(results, list(map(str, shards)))
                if pool_size is None:
                    pool.assert_not_called()
                else:
                    pool.assert_called_once()
                    self.assertEqual(pool.call_args.kwargs['max_workers'], pool_size)

    def test_parallel_failure_reports_first_shard_and_stops_dispatching(self):
        ctx = multiprocessing.get_context('fork')
        started, later_failed = ctx.Barrier(2), ctx.Event()
        with self.assertRaisesRegex(ValueError, '^first shard$'):
            samples.ordered_shard_results(fail_shard, [('first',), ('second',), ('third',)], 2,
                                          shared_args=(self.work, started, later_failed))
        checked = {path.name: int(path.read_text()) for path in self.work.iterdir()}
        self.assertEqual(set(checked), {'first', 'second'})
        self.assertEqual(len({os.getpid(), *checked.values()}), 3)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux parent-death signal')
    def test_interrupted_pool_releases_output_lock(self):
        cases = ((signal.SIGTERM, 'working'), (signal.SIGKILL, 'working'),
                 (signal.SIGKILL, 'before-init'), (signal.SIGINT, 'working'))
        for sig, phase in cases:
            with self.subTest(signal=sig.name, phase=phase), fixture_processes('shard pool') as processes:
                output = self.work / f'{sig.name}-{phase}'
                output.mkdir()
                parent = subprocess.Popen([sys.executable, '-B', '-c', LOCKED_POOL, str(output), phase],
                                          cwd=publish.ROOT, stderr=subprocess.PIPE)
                processes.append(parent)
                self.addCleanup(parent.stderr.close)
                deadline = monotonic() + 10
                while True:
                    child_pids = {int(path.name) for path in output.iterdir() if path.name.isdecimal()}
                    if len(child_pids) >= 2 or parent.poll() is not None or monotonic() >= deadline:
                        break
                    sleep(.01)
                self.assertEqual(len(child_pids), 2)
                self.assertNotIn(parent.pid, child_pids)
                lock = os.open(output, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    deadline = monotonic() + 3
                    parent.send_signal(sig)
                    self.assertEqual(parent.wait(timeout=max(0, deadline - monotonic())), -sig)
                    if phase == 'before-init':
                        (output / 'start-initializer').touch()
                    reap_adopted(child_pids, deadline, 'shard processes')
                    for pid in child_pids:
                        self.assertFalse(Path(f'/proc/{pid}').exists(), f'shard process {pid} is still present')
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(lock)

    def test_parallel_verification_refuses_one_changed_piece_before_publication(self):
        contract = resolve_member(MEMBER_8X2)
        pick = [(name, cases[:1]) for name, cases in sweep.inventory(contract).items()
                if name.startswith('read-')][:4]
        shards = dict(pick)
        damaged_name, (damaged_case,) = pick[1]
        source = self.work / 'collected'
        jobs = self.work / 'jobs'
        jobs.mkdir()
        inputs = {corner: SimpleNamespace(circuit=b'fixture circuit', model=b'fixture model')
                  for corner in sweep.CORNERS_ORDER}
        reference = sweep.freeze(contract, inputs, shards)
        freeze_path = jobs / 'freeze.json'
        sweep.atomic_json(freeze_path, reference)
        (jobs / 'shards.txt').write_text(''.join(f'{index:03} {name} 1 cases   fixture\n'
                                               for index, name in enumerate(shards, 1)))
        deck = 'fixture probe'
        binary = sweep.digest(b'qualified fixture simulator')
        evidence = dict(timing={})
        keys = {}
        qualification = None
        for name, (case,) in pick:
            directory = source / name
            qualified = directory / 'qualifications' / 'core' / 'qualification-result.json'
            qualified.parent.mkdir(parents=True)
            sweep.atomic_json(qualified, dict(ngspice_binary_sha256=binary,
                                             measurements=dict(contract_sha256=contract.sha256)))
            qualification = qualification or qualified
            sweep.atomic_json(directory / 'freeze.json', reference)
            key = reference['inputs'][case.corner] | dict(
                contract=contract.sha256, corner=sweep.digest(sweep.canonical(sweep.corner_conditions(case.corner))),
                stimulus=sweep.digest(sweep.canonical(asdict(case))))
            keys[case] = key
            piece = sweep.receipt(key, True, evidence, binary)
            probe = directory / 'pieces' / piece['id']
            probe.mkdir(parents=True)
            (probe / 'bench.cir').write_text(deck)
            sweep.atomic_json(probe / 'stimulus.json', asdict(case))
            (probe / 'circuit.cdl').write_bytes(inputs[case.corner].circuit)
            (probe / sweep.MODEL_FILES[case.corner]).write_bytes(inputs[case.corner].model)
            sweep.atomic_json(probe / 'piece.json', piece)
            receipt = sweep.case_path(directory, case)
            receipt.parent.mkdir()
            sweep.atomic_json(receipt, dict(case=asdict(case), piece=piece['id'], evidence=evidence))
        damaged = next((source / damaged_name).glob('pieces/*/piece.json'))
        original = damaged.read_bytes()
        stimulus = keys[damaged_case]['stimulus'].encode()
        changed = original.replace(stimulus, bytes([48 if stimulus[0] != 48 else 49]) + stimulus[1:], 1)
        self.assertEqual(sum(a != b for a, b in zip(original, changed, strict=True)), 1)

        parent_pid = os.getpid()
        raw_pid = self.work / 'raw-pid'
        receipt_pid = self.work / 'receipt-pid'

        def plan(contract, case, offset, independent):
            if case == damaged_case:
                self.assertEqual(os.environ['OMP_THREAD_LIMIT'], '1')
                self.assertTrue(sys.dont_write_bytecode)
                raw_pid.write_text(str(os.getpid()))
            return case, deck, lambda *_: (True, evidence)

        with (patch.dict(os.environ, {'ZPDK45_JOBS': '4', 'OMP_THREAD_LIMIT': '7'}),
              patch.object(samples, 'inventory', return_value=shards),
              patch.object(sweep, 'inventory', return_value=shards),
              patch.object(samples, 'handoff', return_value=inputs),
              patch.object(sweep, 'probe_plan', side_effect=plan),
              patch.object(sweep, 'retry_decks', return_value=[(deck, False)]),
              patch.object(sweep, 'piece_key', side_effect=lambda _, case, *_args: keys[case]),
              patch.object(sweep, 'verify_saved_simulation'),
              patch('checks.mixed.check.ngspice_version', return_value='44.2'),
              redirect_stdout(StringIO())):
            collection = source / 'collection.json'
            report = samples._collect(source, reference, qualification.parent, qualification, contract, jobs=4)
            self.assertTrue(report['complete'])
            self.assertEqual(report['verified_decks'], 4)
            sweep.atomic_json(collection, report)
            damaged.write_bytes(changed)
            with self.assertRaisesRegex(ValueError, 'Stale handoff'):
                samples._collect(source, reference, qualification.parent, qualification, contract, jobs=4)
            hashes = dict(freeze_sha256=sweep.digest(freeze_path.read_bytes()),
                          collection_sha256=sweep.digest(collection.read_bytes()))
            published = self.work / 'published'
            raw_pid.unlink()
            with self.assertRaisesRegex(ValueError, 'Stale handoff'):
                publish.publish(jobs, source, published, master=MEMBER_8X2, work_dir=self.work, **hashes)
            self.assertNotEqual(int(raw_pid.read_text()), parent_pid)
            self.assertFalse(published.exists())
            self.assertEqual(list(self.work.glob('sram-liberty-verify-*')), [])

            verify_pieces = publish._piece_receipts

            def piece_receipts(directory, name, *args):
                if name == damaged_name:
                    self.assertEqual(os.environ['OMP_THREAD_LIMIT'], '1')
                    self.assertTrue(sys.dont_write_bytecode)
                    receipt_pid.write_text(str(os.getpid()))
                return verify_pieces(directory, name, *args)

            # Isolate the publication's receipt pass after a successful raw replay.
            with (patch.object(samples, '_collect', return_value=report),
                  patch.object(publish, '_piece_receipts', side_effect=piece_receipts),
                  self.assertRaisesRegex(ValueError, f'{damaged_name}: stale primary or independent key')):
                publish.publish(jobs, source, published, master=MEMBER_8X2, work_dir=self.work, **hashes)
            self.assertNotEqual(int(receipt_pid.read_text()), parent_pid)
            self.assertEqual(os.environ['OMP_THREAD_LIMIT'], '7')
            self.assertFalse(published.exists())
            self.assertEqual(list(self.work.glob('sram-liberty-verify-*')), [])
            self.assertEqual(sweep.digest(collection.read_bytes()), hashes['collection_sha256'])
            self.assertEqual(damaged.read_bytes(), changed)

    def test_8x2_staged_release(self):
        self.check_release(MEMBER_8X2)

    def test_8x4_staged_release(self):
        self.check_release(MEMBER_8X4)

    def test_legacy_default_release(self):
        self.check_release(LEGACY)

    def check_release(self, master):
        contract = resolve_member(master)
        shards = sweep.inventory(contract)
        legacy = master == LEGACY
        selection = [] if legacy else ['--master', master]
        build = self.work / 'build'
        jobs, collected, tool = synthetic_collection(build, contract)
        if legacy:
            shipped = self.work / publish.SOURCE
        else:
            jobs_path = sweep.jobs_directory(contract).relative_to(sweep.ROOT)
            selected_jobs = self.work / jobs_path
            selected_jobs.parent.mkdir(parents=True)
            jobs = jobs.rename(selected_jobs)
            collected = collected.rename(build / f'{master.lower()}-collected')
            shipped = build / 'staged'
        freeze, collection = jobs / 'freeze.json', collected / 'collection.json'
        assembly = sweep.read_json(collection)
        del assembly['provenance']
        if not legacy:
            self.set_adjacent_winner(assembly, collected, contract)
        sweep.atomic_json(collection, assembly)
        lock = build / 'tool-lock'
        lock.write_bytes(b'synthetic tool lock')
        for path in collected.glob('*/qualifications/*/qualification-result.json'):
            if not legacy:
                result = sweep.read_json(path)
                result['measurements'] = dict(contract_sha256=contract.sha256)
                sweep.atomic_json(path, result)
            if path.parent.parent.parent.name == 'replay-tt':
                (path.parent / 'loaded.spice').write_bytes(b'fixture')
        if master == MEMBER_8X2:
            first, second = [sweep.qualification_paths(collected / name)[0] for name in list(shards)[:2]]
            self.assertEqual(first.read_bytes(), second.read_bytes())
            second.unlink()
            second.hardlink_to(first)
            self.assertEqual(first.stat().st_nlink, 2)
        hashes = ['--freeze-sha256', sweep.digest(freeze.read_bytes()),
                  '--collection-sha256', sweep.digest(collection.read_bytes())]
        core, qualification = build / 'core', build / 'qualification.json'
        sources = ['--core', str(core), '--qualification', str(qualification)] if master == MEMBER_8X4 else []
        if sources:
            sweep.atomic_json(qualification, dict(measurements=dict(contract_sha256=contract.sha256)))
        record_path = shipped / 'record.json'
        accepted_record = build / 'accepted.json'
        publish_args = ['publish', '--out', str(shipped), *hashes, *selection, *sources]
        verify_args = ['verify', '--record', str(accepted_record), '--freeze', str(freeze),
                       '--out', str(build / 'private'), *selection, *sources]
        if legacy:
            verify_args.extend(['--collection', str(collection)])
        else:
            verify_args.extend(['--shipped-dir', str(shipped)])

        collect = samples._collect
        reference = sweep.read_json(freeze)

        def rebuild(work, frozen, chosen_core, chosen_qualification, selected_contract):
            self.assertEqual(frozen, reference)
            self.assertEqual(selected_contract.sha256, contract.sha256)
            if work != collected:
                self.assertTrue(all((work / name).is_symlink() for name in shards))
                if master == MEMBER_8X2:
                    staged = work / first.relative_to(collected)
                    self.assertTrue(staged.samefile(first))
                    self.assertEqual(staged.stat().st_nlink, 2)
            if sources:
                self.assertEqual((chosen_core, chosen_qualification), (core, qualification))
            elif legacy and chosen_core is None:
                self.assertIsNone(chosen_core)
                self.assertIsNone(chosen_qualification)
            else:
                copied = next(path for name in shards
                              for path in sweep.qualification_paths(work / name))
                self.assertEqual((chosen_core.resolve(), chosen_qualification.resolve()),
                                 (copied.parent.resolve(), copied.resolve()))
            return assembly if legacy else collect(work, frozen, chosen_core, chosen_qualification, selected_contract)

        fixture = nullcontext() if legacy else member_rebuild_fixture(collected, reference, assembly, contract, tool)
        measurements, digests = {}, {}
        with (fixture, patch.object(publish, 'ROOT', self.work), patch.object(sweep, 'ROOT', self.work),
              patch.object(publish, 'DEFAULT_LOCK', lock), patch.object(sweep, 'qualified_numbering', return_value={}),
              patch('checks.mixed.check.ngspice_version', return_value=tool['ngspice_version']),
              patch.object(samples, '_collect', side_effect=rebuild) as collector, redirect_stdout(StringIO())):
            if master == MEMBER_8X2:
                before = shard_file_state(collected, shards)
                self.assert_bad_publish_inputs(publish_args, jobs, collected)
                collector.assert_not_called()
                self.assertFalse(shipped.exists())
            reducer = SimpleNamespace(out=collected, freeze=freeze,
                                      core=core if sources else None, qualification=qualification if sources else None)
            for jobs in (1,) if legacy else (1, 4):
                destination = shipped if jobs == 1 else build / 'parallel'
                with patch.dict(os.environ, {'ZPDK45_JOBS': str(jobs)}):
                    start = perf_counter()
                    if not legacy:
                        self.assertTrue(sweep.collect_member(reducer, contract, shards)['complete'])
                    self.assertEqual(publish.main([*publish_args[:2], str(destination), *publish_args[3:]]), 0)
                    accepted_record.write_bytes((destination / 'record.json').read_bytes())
                    self.assertEqual(publish.main([str(destination) if arg == str(shipped) else arg
                                                   for arg in verify_args]), 0)
                    measurements[jobs] = perf_counter() - start
                digests[jobs] = {path.name: sweep.digest(path.read_bytes())
                                 for path in [collection, *destination.iterdir()]}
                self.assertEqual(list(build.rglob('sram-liberty-verify-*')), [])
            self.assertEqual(collector.call_count, 2 if legacy else 6)
            if not legacy:
                self.assertEqual(digests[1], digests[4])
            record = sweep.read_json(record_path)
            raw = record_path.read_bytes()
            accepted_record.write_bytes(raw)
            if master == MEMBER_8X2:
                self.assertEqual(shard_file_state(collected, shards), before)
                self.assertTrue(second.samefile(first))

            expected_views = {library_name(contract, corner, view) + '.lib'
                              for corner in sweep.CORNERS_ORDER for view in ('min', 'max')}
            views = regenerate_release(record, contract=contract)
            self.assertEqual(set(views), expected_views)
            self.assertEqual({path.name: path.read_bytes() for path in shipped.glob('*.lib')}, views)
            self.assertEqual((len(record['shards']), record['cases']['completed_cases']), COUNTS[master])
            if legacy:
                self.assertNotIn('phase', record['bounds']['propagation'][0]['earliest'])
            else:
                self.assert_neighbor_evidence(record, contract)

            if master == MEMBER_8X2:
                private = build / 'private'
                successful_receipts = set(private.iterdir())
                self.assertEqual(successful_receipts, set())
                self.assert_bad_verify_inputs(verify_args, accepted_record, raw, shipped, views, record)
                self.assertEqual(set(private.iterdir()), successful_receipts)

        regenerated = build / 'regenerated'
        command = [sys.executable, '-m', 'generators.sram.timing.publish', 'regenerate',
                   '--record', str(record_path), '--out', str(regenerated), *selection]
        result = subprocess.run(command, cwd=publish.ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({path.name: path.read_bytes() for path in regenerated.iterdir()},
                         views | {'record.json': raw})
        return measurements, digests

    def set_adjacent_winner(self, assembly, collected, contract):
        shard = 'read-ss-r1-adj'
        row = next(row for row in assembly['samples'] if row['case']['kind'] == 'read'
                   and _measurement_shard(row['case'], contract) == shard)
        timing = next(iter(row['evidence']['timing'].values()))
        timing['neighbor_delay_ps'] = 100
        path = collected / shard / 'pieces' / row['piece'] / 'piece.json'
        saved = sweep.read_json(path)
        sweep.atomic_json(path, sweep.receipt(saved['key'], saved['passed'], row['evidence'],
                                              saved['ngspice_binary_sha256']))
        assembly['bounds'] = samples.summarize(assembly['samples'], contract)

    def refuse_cli(self, args, message):
        errors = StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as caught:
            publish.main(args)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn(message, errors.getvalue())

    def assert_bad_publish_inputs(self, args, jobs, collected):
        for field, filename in (('--freeze-sha256', 'freeze.json'), ('--collection-sha256', 'collection.json')):
            bad = args.copy()
            bad[bad.index(field) + 1] = '0' * 64
            self.refuse_cli(bad, f'Stale {filename}: SHA-256')
        handoff = [*args[:-2], '--jobs', str(jobs), '--collection', str(collected)]
        self.refuse_cli(handoff + ['--master', MEMBER_8X4], '9918/9918 cases')
        self.refuse_cli(handoff, '4680/4680 cases')

    def assert_bad_verify_inputs(self, args, accepted_record, raw, shipped, views, record):
        for field in ('freeze_sha256', 'collection_sha256'):
            accepted_record.write_bytes(json_bytes(record | {field: '0' * 64}))
            self.refuse_cli(args, f'Installed {field.split("_")[0]} SHA-256 differs from the handoff')
        accepted_record.write_bytes(raw + b'\n')
        self.refuse_cli(args, 'rebuilt SRAM release record differs from --record')
        accepted_record.write_bytes(raw)
        staged_record = shipped / 'record.json'
        staged_record.write_bytes(raw + b'\n')
        self.refuse_cli(args, 'rebuilt SRAM release record differs from shipped bytes')
        staged_record.write_bytes(raw)
        filename, view = next(iter(views.items()))
        (shipped / filename).write_bytes(bytes([view[0] ^ 1]) + view[1:])
        self.refuse_cli(args, 'rebuilt SRAM Liberty view differs from shipped bytes')
        (shipped / filename).write_bytes(view)
        foreign_name = library_name(resolve_member(MEMBER_8X4), 'tt', 'min')
        foreign_view = shipped / (foreign_name + '.lib')
        foreign_view.write_text(f'library ({foreign_name}) {{}}\n', encoding='ascii')
        self.refuse_cli(args, f'{foreign_view.name}: unexpected SRAM Liberty entry')
        foreign_view.unlink()

    def assert_neighbor_evidence(self, record, contract):
        bounds = record['bounds']
        propagation = bounds['propagation']
        winners = [entry[key] for entry in propagation for key in ('earliest', 'latest')]
        self.assertEqual({winner['phase'] for winner in winners}, {'target', 'neighbor'})
        neighbor_shards = {_measurement_shard(winner['case'], contract)
                           for winner in winners if winner['phase'] == 'neighbor'}
        self.assertLessEqual({'read-ss-r2-bank', 'read-ss-r1-adj'}, neighbor_shards)
        energy = next(entry['minimum'] for entry in bounds['access_energy']
                      if entry['point'] == ['ss', 'read', 'legal'])
        self.assertEqual(_measurement_shard(energy['case'], contract), 'read-ss-r1-adj')

        index = next(i for i, entry in enumerate(propagation)
                     if entry['earliest']['phase'] == 'neighbor'
                     and _measurement_shard(entry['earliest']['case'], contract) == 'read-ss-r2-bank')
        entry = propagation[index]
        winner = entry['earliest']
        shift = int(entry['point'][1].split('[')[1].rstrip(']'))
        wrong_word = winner['case']['word'] ^ (1 << shift)
        bad_winner = dict(winner, case=dict(winner['case'], word=wrong_word))
        bad_propagation = list(propagation)
        bad_propagation[index] = dict(entry, earliest=bad_winner)
        damaged = dict(record, bounds=dict(bounds, propagation=bad_propagation))
        with self.assertRaisesRegex(ValueError, 'wrong DOUT polarity'):
            regenerate_release(damaged, contract=contract)
