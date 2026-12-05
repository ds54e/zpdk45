# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check Option A2 bundle partitioning and piece-store publication."""
import contextlib
from dataclasses import asdict, fields
import errno
import fcntl
from inspect import getsource
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
from textwrap import indent
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from generators.sram.timing import sweep
from tools import shard_plan, sram_a2_plan as a2


ROOT = Path(__file__).resolve().parents[1]
MASTER_8X2 = 'ZPDK45_SRAM_8X2'
MASTER_8X4 = 'ZPDK45_SRAM_8X4'
NUMBERING = {'nominal_sha256': 'a' * 64, 'nodes': {'example': [1, 2]}}


def inventory(master):
    return sweep.inventory(sweep.resolve_member(master))


def freeze_for(master, numbering=NUMBERING):
    contract = sweep.resolve_member(master)
    inputs = {corner: SimpleNamespace(numbering=sweep.canonical(numbering)) for corner in sweep.CORNERS_ORDER}
    return sweep.freeze(contract, inputs, sweep.inventory(contract))


def make_fixture_directory(path, *, exist_ok=False):
    if not path.parent.is_dir():
        make_fixture_directory(path.parent, exist_ok=True)
    path.mkdir(mode=0o700, exist_ok=exist_ok)


class A2Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "pieces with 'spaces'"
        self.freeze = self.root / 'freeze-8x2.json'
        self.out = self.root / 'out'

    def command(self, args, code=0):
        with contextlib.redirect_stdout(StringIO()) as stdout, contextlib.redirect_stderr(StringIO()) as stderr:
            actual = a2.main([str(arg) for arg in args])
        self.assertEqual(actual, code, stdout.getvalue() + stderr.getvalue())
        return stderr.getvalue()


class A2PlanTests(A2Fixture):
    def setUp(self):
        super().setUp()
        self.repo = self.root / 'repo'
        self.repo.mkdir(mode=0o700)
        self.git('init', '--quiet', '--template=')
        sources = set(a2.INPUT_PATHS)
        for directory in ('checks', 'env', 'examples', 'generators', 'tools'):
            sources.update(path.relative_to(ROOT) for path in (ROOT / directory).rglob('*.py'))
        for directory in ('devices', 'tech'):
            sources.update(path.relative_to(ROOT) for path in (ROOT / directory).rglob('*.json'))
        for name in sources:
            target = self.repo / name
            make_fixture_directory(target.parent, exist_ok=True)
            target.write_bytes((ROOT / name).read_bytes())
        self.sha = self.snapshot()
        self.approval = self.root / 'approval.json'
        self.write_approval(self.sha)
        self.plan = self.root / 'plan.json'
        self.queue = self.root / 'a2.jsonl'
        self.args = ['plan', '--repo', self.repo, '--frozen-sha', self.sha, '--approval-json', self.approval,
                     '--piece-store', self.store, '--work-root', self.root / 'work',
                     '--out-plan', self.plan, '--out-jsonl', self.queue]
        self.inputs = {}
        for slug, master in a2.MASTERS.items():
            freeze, rc = self.root / f'freeze-{slug}.json', self.root / f'rc-{slug}.json'
            numbering = NUMBERING if master == MASTER_8X2 else dict(NUMBERING, nominal_sha256='b' * 64)
            sweep.atomic_json(freeze, freeze_for(master, numbering))
            sweep.atomic_json(rc, numbering)
            self.inputs[master] = [f'--freeze-{slug}', freeze, f'--rc-{slug}', rc]

    def snapshot(self):
        self.git('add', '--all')
        tree = self.git('write-tree')
        return self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid',
                        'commit-tree', tree, data='Fixture snapshot\n')

    def write_approval(self, sha):
        sweep.atomic_json(self.approval, {'seats': [
            dict(seat=seat, verdict='ACCEPT', sha=sha, record_sha256='b' * 64) for seat in ('A', 'B')
        ]})

    def git(self, *args, data=None):
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.run(['git', '-C', self.repo, *args], check=True, capture_output=True,
                              text=True, input=data, env=env).stdout.strip()

    def test_default_plan_partitions_both_inventories_and_verifies_every_command(self):
        args = [*self.args, *self.inputs[MASTER_8X2], *self.inputs[MASTER_8X4]]
        self.command(args)
        plan, queue = self.plan.read_bytes(), self.queue.read_bytes()
        self.command(args)
        self.assertEqual((self.plan.read_bytes(), self.queue.read_bytes()), (plan, queue))
        verified = subprocess.run([sys.executable, ROOT / 'tools/shard_plan.py', 'verify',
                                   '--repo', self.repo, '--jsonl', self.queue], capture_output=True, text=True)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        bundles = json.loads(plan)['shards']
        rows = [json.loads(line) for line in queue.splitlines()]
        self.assertEqual(len(rows), 90)
        tree = self.git('rev-parse', f'{self.sha}^{{tree}}')
        tools_lock = sweep.digest((self.repo / 'env/tools.lock.json').read_bytes())
        for bundle, row in zip(bundles, rows, strict=True):
            self.assertEqual(row['cmd'], bundle['cmd'])
            self.assertEqual(bundle['priority'], 2)
            self.assertEqual((row['priority'], row['tier'], row['host']), (2, 'P2', 'any'))
            size = len(bundle['parameters']['cases'])
            self.assertEqual(row['threads'], min(size, 6))
            self.assertEqual((row['mem_gb'], row['hours']), (min(size * 2, 10), 8))
            self.assertEqual(row['key'], f'p2:sram-a2:{row["input_digest"][:16]}:{row["shard"]}')
            self.assertEqual(row['frozen_sha'], self.sha)
            self.assertEqual(row['archive_sha'], self.sha)
            self.assertEqual(row['tree_sha'], tree)
            self.assertEqual(row['tools_lock_sha256'], tools_lock)
            self.assertEqual(row['export_mode'], 'public-export')
            syntax = subprocess.run(['bash', '-n', '-c', row['cmd']], capture_output=True, text=True)
            self.assertEqual(syntax.returncode, 0, syntax.stderr)

        for master, count, entries, total in ((MASTER_8X2, 43, 255, 9318), (MASTER_8X4, 47, 279, 9918)):
            assigned = [bundle['parameters']['cases'] for bundle in bundles
                        if bundle['parameters']['master'] == master]
            self.assertEqual(len(assigned), count)
            self.assertTrue(all(assigned))
            cases = [(name, cases) for bundle in assigned for name, cases in bundle.items()]
            self.assertEqual(len(cases), entries)
            self.assertEqual(sum(count for _, count in cases), total)
            shards = inventory(master)
            self.assertEqual(dict(cases), {name: len(cases) for name, cases in shards.items()})
            weights = {name: sum(8 if case.kind in ('setup', 'hold') else 1 for case in cases)
                       for name, cases in shards.items()}
            ordered = sorted(shards, key=lambda name: (-weights[name], name))
            q, r = divmod(len(ordered), count)
            sliced = [ordered[i * q + min(i, r):(i + 1) * q + min(i + 1, r)] for i in range(count)]
            loads = [sum(map(weights.get, bundle)) for bundle in assigned]
            self.assertTrue(all(len(set(bundle) & set(ordered[:count])) == 1 for bundle in assigned))
            self.assertLess(max(loads), max(sum(map(weights.get, bundle)) for bundle in sliced))
            self.assertLessEqual(max(loads) - min(loads), max(weights.values()))

        legacy = sweep.inventory(sweep.load_contract())
        self.assertEqual((len(legacy), sum(map(len, legacy.values()))), (189, 4680))

    def test_single_master_requires_its_inputs_and_dry_run_writes_nothing(self):
        only_one_input = self.inputs[MASTER_8X2][:2]
        diagnostic = self.command([*self.args, '--master', MASTER_8X2, *only_one_input], code=2)
        self.assertIn('--rc-8x2', diagnostic)
        diagnostic = self.command([*self.args, *self.inputs[MASTER_8X2]], code=2)
        self.assertIn('--freeze-8x4', diagnostic)
        args = [*self.args, '--master', MASTER_8X4, *self.inputs[MASTER_8X4],
                '--bundles-8x4', 1, '--priority', 3, '--threads', 2, '--mem-gb', 3]
        self.command([*args, '--dry-run'])
        for path in (self.plan, self.queue, self.store):
            self.assertFalse(path.exists())
        self.command(args)
        row = json.loads(self.queue.read_text())
        self.assertEqual((row['tier'], row['priority']), ('P3', 3))
        self.assertEqual((row['threads'], row['mem_gb']), (2, 3))
        self.assertIn('8x4', row['shard'])

    def test_plan_can_explicitly_enable_legacy_adoption(self):
        self.command([*self.args, '--master', MASTER_8X2, *self.inputs[MASTER_8X2], '--bundles-8x2', 1,
                      '--legacy-quiesced', '--min-age-seconds', 450])
        row = json.loads(self.queue.read_bytes())
        self.assertIn('export ZPDK45_A2_LEGACY_QUIESCED=1 ZPDK45_A2_LEGACY_MIN_AGE=450.0;', row['cmd'])

    def test_export_inputs_is_deterministic_and_only_archives_manifest_files(self):
        self.command([*self.args, *self.inputs[MASTER_8X2], *self.inputs[MASTER_8X4],
                      '--bundles-8x2', 1, '--bundles-8x4', 1])
        manifests = {name: digest for shard in json.loads(self.plan.read_bytes())['shards']
                     for name, digest in shard['parameters']['bundle_inputs'].items()}
        self.assertEqual(len(manifests), 3)
        self.assertEqual(set(manifests), {path.relative_to(self.store).as_posix()
                                         for path in self.store.rglob('*') if path.is_file()})
        self.assertFalse((self.store / '.a2-cases').exists())
        out = self.root / 'inputs.tar.gz'
        args = ['export-inputs', '--piece-store', self.store, '--out', out]
        self.command(args)
        first = out.read_bytes()
        self.command(args)
        self.assertEqual(out.read_bytes(), first)
        with tarfile.open(out) as archive:
            self.assertEqual(archive.getnames(), sorted(manifests))
            for item in archive:
                self.assertTrue(item.isfile())
                self.assertEqual(item.mode, 0o600)
                self.assertEqual(sweep.digest(archive.extractfile(item).read()), manifests[item.name])

        extra = b'numbering for an earlier plan'
        (self.store / a2.RC_DIRECTORY / sweep.digest(extra)).write_bytes(extra)
        self.assertIn('select the active plan', self.command(args, code=2))
        self.command([*args, '--plan', self.plan])
        self.assertEqual(out.read_bytes(), first)
        rc = next(name for name in manifests if name.startswith(a2.RC_DIRECTORY + '/'))
        (self.store / rc).write_bytes(b'mismatched input')
        self.assertIn('Bundle input digest mismatch', self.command([*args, '--plan', self.plan], code=2))
        self.assertEqual(out.read_bytes(), first)

    def test_bundle_restores_sys_path_after_importing_frozen_sweep(self):
        imports, _, _ = a2.BUNDLE_PROGRAM.partition('# Bundle validators are inserted here.\n')
        script = '''\
import sys
before = list(sys.path)
''' + imports + '''\
assert Path(sweep.__file__) == Path.cwd() / 'generators/sram/timing/sweep.py', sweep.__file__
assert sys.path == before, (before, sys.path)
'''
        result = subprocess.run([sys.executable, '-I', '-B', '-c', script], cwd=self.repo,
                                capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_embed_runner_works_on_an_older_tree_and_checks_digest(self):
        (self.repo / 'tools/sram_a2_plan.py').unlink()
        sha = self.snapshot()
        self.write_approval(sha)
        args = [*self.args, '--master', MASTER_8X2, *self.inputs[MASTER_8X2], '--embed-runner',
                '--bundles-8x2', 30, '--priority', 1]
        args[args.index('--frozen-sha') + 1] = sha
        self.command(args)
        self.assertLessEqual(self.plan.stat().st_size, shard_plan.PLAN_LIMIT)
        bundle = json.loads(self.plan.read_bytes())['shards'][0]
        row = json.loads(self.queue.read_bytes().splitlines()[0])
        self.assertEqual(bundle['priority'], 1)
        self.assertEqual(row['priority'], 1)
        self.assertEqual(row['cmd'], bundle['cmd'])
        shutil.rmtree(self.store / a2.RUNNER_DIRECTORY)
        parameters = bundle['parameters']
        shards = inventory(MASTER_8X2)
        cases = {name: shards[name] for name in parameters['cases']}
        write_mock_sweep(self.root, cases)
        env = dict(os.environ, WQ_THREADS=str(row['threads']), BARRIER_SIZE='1', PIECE_STORE=str(self.store),
                   LAUNCH_SHA=parameters['launch_sha256'], FREEZE_SHA=parameters['freeze_sha256'],
                   TOOLS_PREFIX=str(Path(sys.executable).absolute().parent.parent))
        self.assertFalse((self.root / 'tools/sram_a2_plan.py').exists())
        payload = a2.compressed_payload(a2.BUNDLE_BYTES)
        self.assertIn(payload, row['cmd'])
        tampered = row['cmd'].replace(payload, a2.compressed_payload(b'raise AssertionError("executed")'))
        result = subprocess.run(['bash', '-c', tampered], cwd=self.root, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f'A2 runner digest mismatch: {a2.BUNDLE_SHA}', result.stderr)
        self.assertFalse((self.root / 'calls').exists())
        result = subprocess.run(['bash', '-c', row['cmd']], cwd=self.root, env=env,
                                capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(cases), {path.name for path in (self.store / MASTER_8X2.lower()).iterdir()})

    def test_embed_runner_refuses_a_plan_above_one_mib(self):
        diagnostic = self.command([*self.args, '--master', MASTER_8X2, *self.inputs[MASTER_8X2],
                                   '--bundles-8x2', 255, '--embed-runner'], code=2)
        self.assertIn('--embed-runner plan exceeds 1 MiB', diagnostic)
        for path in (self.store, self.plan, self.queue):
            self.assertFalse(path.exists())

    def test_group_writable_umask_creates_private_store_and_refuses_untrusted_paths(self):
        self.addCleanup(os.umask, os.umask(0o002))
        store = self.root / 'new-parent' / self.store.name
        args = [*self.args, '--master', MASTER_8X2, *self.inputs[MASTER_8X2]]
        args[args.index('--piece-store') + 1] = store
        self.assertFalse(store.parent.exists())
        self.command(args)
        row = json.loads(self.queue.read_bytes().splitlines()[0])
        bundle = json.loads(self.plan.read_bytes())['shards'][0]['parameters']
        shards = inventory(MASTER_8X2)
        cases = {name: shards[name] for name in bundle['cases']}
        write_mock_sweep(self.root, cases)
        env = dict(os.environ, WQ_THREADS=str(row['threads']), BARRIER_SIZE=str(len(cases)), PIECE_STORE=str(store),
                   LAUNCH_SHA=bundle['launch_sha256'], FREEZE_SHA=bundle['freeze_sha256'],
                   TOOLS_PREFIX=str(Path(sys.executable).absolute().parent.parent))
        result = subprocess.run(['bash', '-c', row['cmd']], cwd=self.root, env=env,
                                capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stderr)

        member = store / MASTER_8X2.lower()
        locks = store / '.a2-locks'
        locks.rmdir()
        partial = member / f'{next(iter(cases))}.tmp.legacy'
        partial.mkdir(mode=0o700)
        prune = ['prune-orphans', '--master', MASTER_8X2, '--piece-store', store,
                 '--legacy-quiesced', '--min-age-seconds', 0]
        out = self.out / 'new-report'
        reduce = ['reduce', '--master', MASTER_8X2, '--piece-store', store,
                  '--freeze', self.freeze, '--out', out, '--verify-only']
        with mock.patch.object(sweep, 'inventory', return_value=cases):
            self.command(prune)
            self.assertFalse(partial.exists())
            self.command(reduce)
        self.assertTrue(sweep.read_json(out / 'reduce-status.json')['complete'])
        for path in (store.parent, store, self.out, out, *(path for path in store.rglob('*') if path.is_dir())):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700, path)
        for directory in (a2.RUNNER_DIRECTORY, a2.RC_DIRECTORY):
            for path in (store / directory).iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)

        for path, mode in ((store, 0o775), (store.parent, 0o770)):
            with self.subTest(path=path, mode=oct(mode)):
                path.chmod(mode)
                try:
                    with mock.patch.object(a2, 'is_private_upg', return_value=False):
                        self.assertIn('Untrusted piece-store directory or ancestor', self.command(args, code=2))
                        self.assertIn('Untrusted piece-store directory or ancestor', self.command(prune, code=2))
                        diagnostic = self.command([*reduce, '--prune-orphans'], code=2)
                        self.assertIn('Untrusted piece-store directory or ancestor', diagnostic)
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
                finally:
                    path.chmod(0o700)

    def test_bundle_count_caps_at_inventory_size(self):
        self.command([*self.args, *self.inputs[MASTER_8X2], *self.inputs[MASTER_8X4],
                      '--bundles-8x2', 1000, '--bundles-8x4', 1000])
        self.assertEqual(len(self.queue.read_bytes().splitlines()), 534)
        self.assertLess(self.plan.stat().st_size, shard_plan.A2_PLAN_LIMIT)
        self.assertTrue(all(len(bundle['parameters']['cases']) == 1
                            for bundle in sweep.read_json(self.plan)['shards']))

    def test_plan_and_queue_are_identical_across_hash_seeds(self):
        queue = self.queue.with_name('wq-shards.jsonl')
        args = [*self.args[:-1], queue, *self.inputs[MASTER_8X2], *self.inputs[MASTER_8X4]]
        for seed in ('1', '42'):
            result = subprocess.run([sys.executable, '-B', '-m', 'tools.sram_a2_plan', *args],
                                    cwd=ROOT, env=dict(os.environ, PYTHONHASHSEED=seed),
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, '90 bundles verified\n')
            for path in (self.plan, queue):
                if seed == '1':
                    shutil.copyfile(path, path.with_suffix('.seed-1'))
                else:
                    comparison = subprocess.run(['cmp', path.with_suffix('.seed-1'), path], capture_output=True)
                    self.assertEqual((comparison.returncode, comparison.stdout, comparison.stderr), (0, b'', b''))

    def test_single_shard_bundles_reserve_one_thread_and_two_gb(self):
        self.command([*self.args, '--master', MASTER_8X2, *self.inputs[MASTER_8X2], '--bundles-8x2', 255])
        rows = [json.loads(line) for line in self.queue.read_bytes().splitlines()]
        self.assertEqual(len(rows), 255)
        self.assertEqual({(row['threads'], row['mem_gb']) for row in rows}, {(1, 2)})

    def test_rejects_a_freeze_with_the_wrong_inventory(self):
        sweep.atomic_json(self.freeze, dict(freeze_for(MASTER_8X2), inventory={}))
        diagnostic = self.command([*self.args, '--master', MASTER_8X2, *self.inputs[MASTER_8X2]], code=2)
        self.assertIn('differs from the sweep inventory', diagnostic)
        self.assertFalse(self.queue.exists())

    def test_requires_nonempty_freeze_inputs(self):
        sweep.atomic_json(self.freeze, dict(freeze_for(MASTER_8X2), inputs={}))
        diagnostic = self.command([*self.args, '--master', MASTER_8X2, *self.inputs[MASTER_8X2]], code=2)
        self.assertIn('freeze inputs must be a non-empty object', diagnostic)
        self.assertFalse(self.queue.exists())

    def test_rejects_numbering_changes_with_the_same_freeze(self):
        rc = self.inputs[MASTER_8X2][-1]
        for changed in (dict(NUMBERING, nominal_sha256='0' * 64), dict(NUMBERING, nodes={'example': [2, 1]})):
            with self.subTest(numbering=changed):
                sweep.atomic_json(rc, changed)
                diagnostic = self.command([*self.args, '--master', MASTER_8X2, *self.inputs[MASTER_8X2]], code=2)
                self.assertIn('RC numbering digest differs from the freeze inputs', diagnostic)
                self.assertFalse(self.queue.exists())

    def test_rejects_freeze_numbering_mismatch_in_either_non_nominal_corner(self):
        args = [*self.args, '--master', MASTER_8X2, *self.inputs[MASTER_8X2], '--bundles-8x2', 1]
        for corner in ('ss', 'ff'):
            with self.subTest(corner=corner):
                frozen = freeze_for(MASTER_8X2)
                frozen['inputs'][corner]['numbering'] = '0' * 64
                sweep.atomic_json(self.freeze, frozen)
                diagnostic = self.command(args, code=2)
                self.assertIn('RC numbering digest differs from the freeze inputs', diagnostic)
                for path in (self.plan, self.queue, self.store, self.root / 'work'):
                    self.assertFalse(path.exists(), path.name)

    def test_checks_the_frozen_commit_for_run_flags_and_member_inventory(self):
        module = self.repo / a2.SWEEP_PATH
        original = module.read_text()
        changes = [
            ("run.add_argument('--rc-order',", "run.add_argument('--rc-ordering', dest='rc_order',",
             'unrecognized arguments: --rc-order'),
            ('    verify_constraint_coverage(contract, shards)\n    return shards',
             "    shards['extra'] = shards['read-tt']\n    return shards",
             'different sweep inventory'),
        ]
        for old, new, expected in changes:
            with self.subTest(change=new):
                self.assertIn(old, original)
                module.write_text(original.replace(old, new))
                sha = self.snapshot()
                module.write_text(original)
                self.assertNotEqual(sha, self.sha)
                self.write_approval(sha)
                args = self.args.copy()
                args[args.index('--frozen-sha') + 1] = sha
                diagnostic = self.command([*args, '--master', MASTER_8X2, *self.inputs[MASTER_8X2]], code=2)
                self.assertIn('incompatible frozen sweep', diagnostic)
                self.assertIn(expected, diagnostic)
                self.assertFalse(self.queue.exists())

    def test_preflight_and_worker_use_a_single_member_frozen_tree(self):
        shard = 'read-tt'
        module = self.repo / a2.SWEEP_PATH
        source, marker, _ = module.read_text().rpartition("\nif __name__ == '__main__':")
        self.assertTrue(marker)
        source += '''

resolve_catalog_member = resolve_member

def resolve_member(master):
    if master != 'ZPDK45_SRAM_8X2':
        raise ValueError(f'Member is absent from this tree: {master}')
    return resolve_catalog_member(master)
'''
        cases = {shard: inventory(MASTER_8X2)[shard]}
        write_mock_sweep(self.repo, cases, frozen_source=source)
        sha = self.snapshot()
        self.write_approval(sha)
        args = [*self.args, '--master', MASTER_8X2, *self.inputs[MASTER_8X2],
                '--bundles-8x2', len(inventory(MASTER_8X2)), '--legacy-quiesced']
        args[args.index('--frozen-sha') + 1] = sha
        self.command(args)

        bundles = sweep.read_json(self.plan)['shards']
        bundle = next(bundle for bundle in bundles if shard in bundle['parameters']['cases'])
        row = next(row for row in map(json.loads, self.queue.read_bytes().splitlines())
                   if row['shard'] == bundle['shard'])
        parameters = bundle['parameters']
        env = dict(os.environ, WQ_THREADS=str(row['threads']), BARRIER_SIZE='1', PIECE_STORE=str(self.store),
                   LAUNCH_SHA=parameters['launch_sha256'], FREEZE_SHA=parameters['freeze_sha256'],
                   TOOLS_PREFIX=str(Path(sys.executable).absolute().parent.parent))
        command = ['bash', '-c', row['cmd']]
        foreign = self.store / '.a2-work-foreign' / shard
        make_fixture_directory(foreign)
        freeze = foreign / 'freeze.json'
        sweep.atomic_json(freeze, freeze_for(MASTER_8X4))
        refused = subprocess.run(command, cwd=self.repo, env=env, capture_output=True, text=True, timeout=40)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn(f'Cannot resolve frozen SRAM member {MASTER_8X4}', refused.stderr)
        self.assertTrue(freeze.is_file())
        self.assertFalse((self.repo / 'calls').exists())

        foreign.rename(foreign.with_name('different-shard'))
        result = subprocess.run(command, cwd=self.repo, env=env, capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.store / MASTER_8X2.lower() / shard
        self.assertTrue(a2.valid_piece(target, MASTER_8X2, shard, parameters['freeze_sha256'],
                                       len(cases[shard]), a2.expected_case_digest(cases[shard])))

    def test_cohorts_weight_binary_search_and_use_stable_ties(self):
        cases = {name: [SimpleNamespace(kind=kind)] * count
                 for name, kind, count in (('e', 'read', 3), ('d', 'read', 3), ('c', 'read', 7),
                                           ('b', 'hold', 1), ('a', 'setup', 1))}
        self.assertEqual(a2.pack(cases, 2), [['a', 'c'], ['b', 'd', 'e']])
        self.assertEqual(a2.pack(dict(reversed(list(cases.items()))), 2), a2.pack(cases, 2))
        self.assertEqual(a2.pack({}, 2), [])


class A2PermissionTests(A2Fixture):
    def test_trust_accepts_only_private_group_write_and_rejects_world_write(self):
        uid, gid = os.geteuid(), os.getegid()
        owner = SimpleNamespace(pw_name='owner', pw_uid=uid, pw_gid=gid)
        foreign = SimpleNamespace(pw_name='other', pw_uid=uid + 1, pw_gid=gid)
        self.store.mkdir(mode=0o700)
        file = self.store / 'runner'
        file.touch()
        self.addCleanup(a2.is_private_upg.cache_clear)
        with (a2.open_directory(self.store) as fd,
              mock.patch.object(a2.pwd, 'getpwuid', return_value=owner),
              mock.patch.object(a2.grp, 'getgrgid') as group,
              mock.patch.object(a2.pwd, 'getpwall') as users):
            for members, accounts, allowed in (([], [owner], True), (['owner'], [owner], True),
                                                (['other'], [owner], False), ([], [owner, foreign], False)):
                with self.subTest(members=members, accounts=accounts):
                    group.return_value = SimpleNamespace(gr_mem=members)
                    users.return_value = accounts
                    a2.is_private_upg.cache_clear()
                    self.store.chmod(0o775)
                    file.chmod(0o664)
                    if allowed:
                        a2.trusted_directory(fd)
                        with a2.open_store(self.store) as opened:
                            self.assertTrue(os.path.samestat(os.fstat(opened), os.fstat(fd)))
                        os.close(a2.trusted_file_fd(file.name, fd))
                    else:
                        with self.assertRaisesRegex(ValueError, 'Untrusted piece-store directory'):
                            a2.trusted_directory(fd)
                        with self.assertRaisesRegex(ValueError, 'Untrusted piece-store directory'):
                            with a2.open_store(self.store):
                                self.fail('untrusted store opened')
                        with self.assertRaisesRegex(ValueError, 'Untrusted bundle input file'):
                            a2.trusted_file_fd(file.name, fd)
                    self.assertEqual(a2.is_private_upg(uid, gid), allowed)
                    self.assertFalse(a2.is_private_upg(uid + 1, gid))
                    self.assertFalse(a2.is_private_upg(uid, gid + 1))
            group.return_value = SimpleNamespace(gr_mem=[])
            users.return_value = [owner]
            a2.is_private_upg.cache_clear()
            self.store.chmod(0o777)
            file.chmod(0o666)
            with self.assertRaisesRegex(ValueError, 'Untrusted piece-store directory'):
                a2.trusted_directory(fd, ancestor=True)
            with self.assertRaisesRegex(ValueError, 'Untrusted bundle input file'):
                a2.trusted_file_fd(file.name, fd)
            self.store.chmod(0o1777)
            a2.trusted_directory(fd, ancestor=True)
            with self.assertRaisesRegex(ValueError, 'Untrusted piece-store directory'):
                a2.trusted_directory(fd)
            for error in (KeyError, OSError):
                with self.subTest(error=error):
                    group.side_effect = error
                    a2.is_private_upg.cache_clear()
                    self.assertFalse(a2.is_private_upg(uid, gid))

    def test_trust_checks_access_acl_on_group_writable_descriptors(self):
        self.store.mkdir(mode=0o700)
        runner = self.store / 'runner'
        runner.touch()
        self.store.chmod(0o775)
        runner.chmod(0o664)
        uid = os.geteuid()
        undefined = 0xffffffff
        owner = (0x01, 7, undefined)
        group = (0x04, 4, undefined)
        mask = (0x10, 7, undefined)
        other = (0x20, 4, undefined)

        def acl(*entries, version=2):
            return struct.pack('<I', version) + b''.join(struct.pack('<HHI', *entry) for entry in entries)

        cases = (
            ('named writer', acl(owner, (0x02, 2, uid + 1), group, mask, other), False),
            ('named reader', acl(owner, (0x02, 4, uid + 1), group, mask, other), False),
            ('named group', acl(owner, group, (0x08, 2, os.getegid()), mask, other), False),
            ('other writer', acl(owner, group, mask, (0x20, 2, undefined)), False),
            ('truncated header', b'\x02', False),
            ('truncated entry', acl(owner, group, mask, other)[:-1], False),
            ('wrong version', acl(owner, group, mask, other, version=3), False),
            ('missing mask', acl(owner, (0x02, 2, uid), group, other), False),
            ('invalid permission', acl(owner, group, mask, (0x20, 8, undefined)), False),
            ('permission error', PermissionError(errno.EACCES, 'unreadable ACL'), False),
            ('unsupported', OSError(errno.EOPNOTSUPP, 'unsupported ACL'), False),
            ('unimplemented', OSError(errno.ENOSYS, 'unimplemented ACL'), False),
            ('no ACL', OSError(errno.ENODATA, 'no ACL'), True),
            ('same user', acl(owner, (0x02, 2, uid), group, mask, other), False),
        )
        with a2.open_directory(self.store) as parent, mock.patch.object(a2, 'is_private_upg', return_value=True):
            for label, value, allowed in cases:
                response = {'side_effect' if isinstance(value, OSError) else 'return_value': value}
                with self.subTest(label=label), mock.patch.object(a2.os, 'getxattr', **response) as getxattr:
                    if allowed:
                        a2.trusted_directory(parent)
                        os.close(a2.trusted_file_fd(runner.name, parent))
                    else:
                        with self.assertRaisesRegex(ValueError, 'Untrusted piece-store directory'):
                            a2.trusted_directory(parent)
                        with self.assertRaisesRegex(ValueError, 'Untrusted bundle input file'):
                            a2.trusted_file_fd(runner.name, parent)
                    self.assertEqual(getxattr.call_count, 2)
                    self.assertEqual(getxattr.call_args_list[0], mock.call(parent, 'system.posix_acl_access'))
                    file_fd, attribute = getxattr.call_args.args
                    self.assertIsInstance(file_fd, int)
                    self.assertNotEqual(file_fd, parent)
                    self.assertEqual(attribute, 'system.posix_acl_access')
            self.store.chmod(0o755)
            runner.chmod(0o644)
            for error in (errno.EOPNOTSUPP, errno.ENOSYS):
                with mock.patch.object(a2.os, 'getxattr', side_effect=OSError(error, 'ACL unavailable')):
                    a2.trusted_directory(parent)
                    os.close(a2.trusted_file_fd(runner.name, parent))


def write_mock_sweep(root, shards, *, master=MASTER_8X2, frozen_source=None):
    frozen = {}
    for owner in (master,) if frozen_source is not None else a2.MASTERS.values():
        catalog = shards if owner == master else inventory(owner)
        frozen[owner] = {name: {sweep.case_path(Path(), case).name: asdict(case) for case in catalog[name]}
                         for name in shards if name in catalog}
    sweep.atomic_json(root / 'fixture-cases.json', frozen)
    module = root / 'generators/sram/timing/sweep.py'
    make_fixture_directory(module.parent, exist_ok=True)
    contracts = {owner: sweep.resolve_member(owner).sha256 for owner in frozen}
    case_fields = [field.name for field in fields(sweep.Case)]
    mock_inventory = f'''\
from dataclasses import make_dataclass
from types import SimpleNamespace
from pathlib import Path
import json
import os
import sys

Case = make_dataclass('Case', {case_fields!r})
contracts = {contracts!r}

def resolve_member(master):
    return SimpleNamespace(name=master, sha256=contracts[master])

def inventory(contract):
    catalog = json.loads(Path('fixture-cases.json').read_bytes())[contract.name]
    return {{shard: [Case(**case) for case in entries.values()] for shard, entries in catalog.items()}}
'''
    worker_fixture = '''
# Install fault-injection hooks only when the verified runner imports this fixture.
if sys.flags.isolated and os.environ.get('A2_WORKER_FIXTURE') == '1':
    import worker_fixture
'''
    mock_run = '''\
import base64, json, os, signal, subprocess, sys, tempfile, time, zlib
from pathlib import Path
''' + '\n'.join(map(getsource, (sweep.canonical, sweep.read_json, sweep.atomic_json, sweep.save_case))) + '''

assert sys.argv[1] == 'run'
args = dict(zip(sys.argv[2::2], sys.argv[3::2], strict=True))
assert args['--master'] == 'ZPDK45_SRAM_8X2'
assert args['--freeze'] == os.environ['LAUNCH_SHA']
assert json.loads(zlib.decompress(base64.b64decode(args['--rc-order']))) == {
    'nominal_sha256': 'a' * 64, 'nodes': {'example': [1, 2]}}
for key in ('OMP_NUM_THREADS', 'OMP_THREAD_LIMIT', 'OPENBLAS_NUM_THREADS'):
    assert os.environ[key] == '1'
assert os.environ['ZPDK45_JOBS'] == '1'
shard = args['--shard']
out = Path(args['--out']).expanduser().resolve()
physical_out = Path(os.path.realpath(out))
assert physical_out.name == shard
store = Path(os.environ['PIECE_STORE'])
resume_member = 'moved-resumes' if os.environ.get('SWAP_BEFORE_SWEEP') else args['--master'].lower()
assert physical_out.parent == store / '.a2-resume' / resume_member
scratch = Path(os.path.realpath(tempfile.gettempdir()))
assert scratch == Path(os.path.realpath(os.environ['TMPDIR']))
assert scratch.parent == store and scratch.name.startswith(f'.a2-tmp-{shard}-')
assert scratch.is_dir()
calls = Path('calls')
calls.mkdir(mode=0o700, exist_ok=True)
with (calls / shard).open('x') as stream:
    print(scratch, file=stream)
deadline = time.monotonic() + 10
while len(list(calls.iterdir())) < int(os.environ['BARRIER_SIZE']):
    if time.monotonic() >= deadline:
        raise TimeoutError('sweep children did not reach the barrier together')
    time.sleep(0.01)
if os.environ.get('SWAP_AFTER_RESOLVE'):
    physical_out.parent.rename(physical_out.parent.with_name('moved-resumes'))
    physical_out.parent.mkdir(mode=0o700)
    physical_out.mkdir(mode=0o700)
    (physical_out / 'sentinel').write_text('preserve me')
    subprocess.run([sys.executable, '-B', '-c',
        'import sys; from pathlib import Path; Path(sys.argv[1]).resolve().write_text("qualification")',
        str(out / 'qualification-write')], check=True)
out.mkdir(mode=0o700, exist_ok=True)
if os.environ.get('FAIL_SHARD') == shard:
    sys.exit(7)
manifest = dict(master=args['--master'], freeze_sha256=os.environ['FREEZE_SHA'])
(out / 'manifest.json').write_text(json.dumps(manifest))
cases = json.loads(Path('fixture-cases.json').read_bytes())[args['--master']][shard]
reused = 0
if not os.environ.get('NO_RECEIPTS'):
    (out / 'cases').mkdir(mode=0o700, exist_ok=True)
    if os.environ.get('BLOCK_SWEEP_SHARD') == shard:
        name, case = next(iter(cases.items()))
        (out / 'cases' / name).write_text(json.dumps(dict(case=case)))
        (out / 'pieces').mkdir(mode=0o700)
        (out / 'pieces' / 'saved-waveform').write_bytes(b'completed waveform')
        def terminated(signum, frame):
            Path('sweep-terminated').touch()
            sys.exit(128 + signum)

        signal.signal(signal.SIGTERM, terminated)
        descendant = subprocess.Popen([sys.executable, '-B', '-c',
            "import os, signal, time; from pathlib import Path; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN) if os.environ.get('STUBBORN') else None; "
            "Path('descendant-ready').write_text(str(os.getpid())); time.sleep(60)"])
        (out / 'sweep-pid').write_text(str(os.getpid()))
        descendant.wait()
        sys.exit('Blocked sweep unexpectedly continued')
    if os.environ.get('STOP_AT_RECEIPT_REPLACE'):
        replace = os.replace

        def interrupt_receipt(source, target):
            if Path(target).parent == out / 'cases':
                os.kill(os.getppid(), signal.SIGTERM)
                time.sleep(60)
                raise TimeoutError('sweep did not receive SIGTERM')
            replace(source, target)

        os.replace = interrupt_receipt

    for name, case in cases.items():
        receipt = out / 'cases' / name
        if receipt.exists():
            assert json.loads(receipt.read_bytes()) == dict(case=case)
            reused += 1
        else:
            save_case(receipt, dict(case=case), name)
(out / 'progress.json').write_text(json.dumps(dict(shard=shard, planned_cases=len(cases),
                                                 complete_cases=len(cases), refused_cases=0, reused=reused)))
if os.environ.get('SWAP_SCRATCH'):
    scratch.rename(scratch.with_name('moved-scratch'))
    scratch.mkdir(mode=0o700)
    (scratch / 'sentinel').write_text('preserve me')
if os.environ.get('SWAP_RESUME_PARENT'):
    physical_out.parent.rename(physical_out.parent.with_name('moved-resumes'))
    physical_out.parent.mkdir(mode=0o700)
    physical_out.mkdir(mode=0o700)
    (physical_out / 'foreign').write_text('preserve me')
'''
    module.write_text((mock_inventory if frozen_source is None else frozen_source) + worker_fixture
                      + '\nif __name__ == "__main__":\n' + indent(mock_run, '    '),
                      encoding='utf-8')


class A2WorkerTests(A2Fixture):
    def setUp(self):
        super().setUp()
        sweep.atomic_json(self.freeze, freeze_for(MASTER_8X2))
        rc = self.root / 'rc.json'
        sweep.atomic_json(rc, NUMBERING)
        self.member = a2.read_member_plan(MASTER_8X2, self.freeze, rc, 100)
        a2.write_bundle_inputs(self.store, [self.member])
        rc_dir = self.store / a2.RC_DIRECTORY
        self.rc_payload = rc_dir / self.member.rc_sha
        shards = inventory(MASTER_8X2)
        self.names = list(shards)[:3]
        write_mock_sweep(self.root, {name: shards[name] for name in [*self.names, 'read-tt']})
        self.env = dict(os.environ, WQ_THREADS='3', LAUNCH_SHA=self.member.launch_sha, PIECE_STORE=str(self.store),
                        FREEZE_SHA=self.member.freeze_sha,
                        TOOLS_PREFIX=str(Path(sys.executable).absolute().parent.parent))
        self.env.pop('ZPDK45_A2_LEGACY_QUIESCED', None)
        self.env.pop('ZPDK45_A2_LEGACY_MIN_AGE', None)
        self.destination = self.store / MASTER_8X2.lower()
        self.calls = self.root / 'calls'

    def worker_command(self, *, names=None, **variables):
        cases = {name: self.member.case_counts[name] for name in (self.names if names is None else names)}
        command = a2.bundle_command(self.store, self.member, 'c' * 40, cases)
        env = dict(self.env, BARRIER_SIZE=str(len(cases)))
        env.update(variables)
        return ['bash', '-c', command], env

    def run_worker(self, *, names=None, **variables):
        command, env = self.worker_command(names=names, **variables)
        return subprocess.run(command, cwd=self.root, env=env,
                              capture_output=True, text=True, timeout=40)

    def marker(self, shard):
        return dict(master=MASTER_8X2, shard=shard, freeze_sha256=self.member.freeze_sha,
                    frozen_sha='c' * 40, case_count=self.member.case_counts[shard])

    def assert_pieces(self, names):
        self.assertCountEqual((path.name for path in self.destination.iterdir()), names)
        for shard in names:
            target = self.destination / shard
            self.assertEqual(sweep.read_json(target / '.complete'), self.marker(shard))
            self.assertTrue(a2.valid_piece(target, MASTER_8X2, shard, self.member.freeze_sha,
                                           self.member.case_counts[shard], self.member.case_digests[shard]))
        self.assertFalse(list(self.store.glob('.a2-work-*')))

    def resume_path(self, shard):
        return self.store / '.a2-resume' / MASTER_8X2.lower() / shard

    def partial_run(self, path, count=1, *, master=MASTER_8X2):
        make_fixture_directory(path)
        frozen = freeze_for(master)
        digest = sweep.digest(sweep.canonical(frozen) + b'\n')
        sweep.atomic_json(path / 'manifest.json', dict(master=master, freeze_sha256=digest))
        (path / 'cases').mkdir(mode=0o700)
        for case in inventory(master)[path.name][:count]:
            sweep.atomic_json(sweep.case_path(path, case), dict(case=asdict(case)))
        return path

    def age_tree(self, path):
        stamp = time.time() - 600
        for entry in [*path.rglob('*'), path]:
            os.utime(entry, (stamp, stamp), follow_symlinks=False)

    def stage_lock(self, path):
        lock = self.store / '.a2-locks' / a2.staging_lock(MASTER_8X2, path.name)
        lock.parent.mkdir(mode=0o700, exist_ok=True)
        info = path.stat()
        sweep.atomic_json(lock, dict(pid=os.getpid(), master=MASTER_8X2, shard=path.name.split('.tmp.')[0],
                                     tmp_name=path.name, st_dev=info.st_dev, st_ino=info.st_ino))
        return lock

    def wait_ready(self, child, *paths):
        deadline = time.monotonic() + 10
        while not all(path.exists() and path.stat().st_size > 0 for path in paths):
            if child.poll() is not None:
                _, stderr = child.communicate(timeout=10)
                self.fail(f'Bundle exited before interruption: {child.returncode}, {stderr}')
            self.assertLess(time.monotonic(), deadline, f'Timed out waiting for {paths}')
            time.sleep(0.02)

    def interrupt_worker(self, signum, *, stubborn=False):
        staging, running, queued = self.names
        (self.root / 'worker_fixture.py').write_text('''\
import os, shutil, time
from pathlib import Path

real_copy = shutil.copy2

def copy(source, target, **options):
    stage_prefix = os.environ['BLOCK_STAGE_SHARD'] + '.tmp.'
    if any(part.startswith(stage_prefix) for part in Path(target).resolve().parts):
        Path('stage-ready').write_text(str(target))
        deadline = time.monotonic() + 10
        while not Path('sweep-terminated').exists():
            if time.monotonic() >= deadline:
                raise TimeoutError('sweep never received SIGTERM')
            time.sleep(0.01)
    return real_copy(source, target, **options)

shutil.copy2 = copy
''', encoding='utf-8')
        command, env = self.worker_command(WQ_THREADS='2', BARRIER_SIZE='2', A2_WORKER_FIXTURE='1',
                                           BLOCK_STAGE_SHARD=staging, BLOCK_SWEEP_SHARD=running,
                                           STUBBORN='1' if stubborn else '')
        with subprocess.Popen(command, cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as process:
            try:
                descendant_ready = self.root / 'descendant-ready'
                running_resume = self.resume_path(running)
                self.wait_ready(process, self.root / 'stage-ready', descendant_ready, running_resume / 'sweep-pid')
                stages = list(self.destination.glob(f'{staging}.tmp.*'))
                self.assertEqual(len(stages), 1)
                stage, = stages
                self.assertEqual(stat.S_IMODE(stage.stat().st_mode), 0o700)
                lock = self.store / '.a2-locks' / a2.staging_lock(MASTER_8X2, stage.name)
                info = stage.stat()
                self.assertEqual(sweep.read_json(lock), dict(pid=process.pid, master=MASTER_8X2, shard=staging,
                                                             tmp_name=stage.name, st_dev=info.st_dev,
                                                             st_ino=info.st_ino))
                with lock.open() as stream, self.assertRaises(BlockingIOError):
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                pids = [int(path.read_text()) for path in (running_resume / 'sweep-pid', descendant_ready)]
                process.send_signal(signum)
                _, stderr = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 128 + signum, stderr)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=15)
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        self.assertCountEqual((path.name for path in self.calls.iterdir()), [staging, running])
        self.assertFalse(self.resume_path(queued).exists())
        self.assertFalse(list(self.destination.iterdir()))
        self.assertFalse(list((self.store / '.a2-locks').iterdir()))
        self.assertFalse(list(self.store.glob('.a2-tmp-*')))
        self.assertTrue((self.root / 'sweep-terminated').exists())
        self.assertEqual(len(list((running_resume / 'cases').iterdir())), 1)
        self.assertEqual((running_resume / 'pieces' / 'saved-waveform').read_bytes(), b'completed waveform')
        self.assertEqual(len(list((self.resume_path(staging) / 'cases').iterdir())), self.member.case_counts[staging])
        return staging, running

    def test_real_sigterm_cleans_stage_reaps_group_and_resumes(self):
        staging, running = self.interrupt_worker(signal.SIGTERM, stubborn=True)
        for shard in (staging, running):
            (self.calls / shard).unlink()
        result = self.run_worker(names=[staging, running])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_pieces([staging, running])
        for shard, expected in ((staging, self.member.case_counts[staging]), (running, 1)):
            self.assertFalse(self.resume_path(shard).exists())
            self.assertEqual(sweep.read_json(self.destination / shard / 'progress.json')['reused'], expected)
        self.assertEqual((self.destination / running / 'pieces' / 'saved-waveform').read_bytes(),
                         b'completed waveform')
        shards = inventory(MASTER_8X2)
        with mock.patch.object(sweep, 'inventory', return_value={name: shards[name] for name in (staging, running)}):
            self.command(['reduce', '--master', MASTER_8X2, '--piece-store', self.store, '--freeze', self.freeze,
                          '--out', self.out, '--verify-only'])
        self.assertTrue(sweep.read_json(self.out / 'reduce-status.json')['complete'])

    def test_real_sigint_cleans_stage_reaps_group_and_preserves_resume(self):
        self.interrupt_worker(signal.SIGINT)

    def test_legacy_adoption_prefers_most_cases_then_sorted_path(self):
        shard = self.names[0]
        paths = [self.partial_run(self.store / f'.a2-work-{name}' / shard, count)
                 for name, count in (('a', 1), ('b', 2), ('c', 2))]
        for path in paths:
            (path / 'legacy-origin').write_text(path.parent.name)
            self.age_tree(path)
        result = self.run_worker(names=[shard], ZPDK45_A2_LEGACY_QUIESCED='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.destination / shard
        self.assertEqual(sweep.read_json(target / '.complete'), self.marker(shard))
        self.assertEqual((target / 'legacy-origin').read_text(), '.a2-work-b')
        self.assertEqual(sweep.read_json(target / 'progress.json')['reused'], 2)
        self.assertTrue(paths[0].exists() and paths[2].exists())
        self.assertFalse(paths[1].exists())
        self.assertFalse(self.resume_path(shard).exists())

    def test_legacy_adoption_requires_quiescence_and_subtree_age(self):
        shard = self.names[0]
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                path = self.partial_run(self.store / '.a2-work-old' / shard)
                self.age_tree(path)
                if enabled:
                    (path / 'cases' / 'tmpabc123').touch()
                # An aged lockless workspace needs consent. With consent, a recent receipt still protects it.
                env = {'ZPDK45_A2_LEGACY_QUIESCED': '1'} if enabled else {}
                result = self.run_worker(names=[shard], **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                if not enabled:
                    self.assertEqual(json.loads(result.stderr)['unknown_ownership'], [path.parent.name])
                else:
                    self.assertTrue((path / 'cases' / 'tmpabc123').is_file())
                self.assertTrue(path.is_dir())
                target = self.destination / shard
                self.assertEqual(sweep.read_json(target / 'progress.json')['reused'], 0)
                shutil.rmtree(target)
                shutil.rmtree(path.parent)
                (self.calls / shard).unlink()

    def test_shared_store_legacy_candidates_are_disambiguated_by_master(self):
        shard = 'read-tt'
        manifest = self.partial_run(self.store / '.a2-work-a' / shard, 3, master=MASTER_8X4)
        frozen = self.partial_run(self.store / '.a2-work-b' / shard, 4, master=MASTER_8X4)
        (frozen / 'manifest.json').unlink()
        sweep.atomic_json(frozen / 'freeze.json', freeze_for(MASTER_8X4))
        current = self.partial_run(self.store / '.a2-work-c' / shard, 2)
        for path in (manifest, frozen, current):
            self.age_tree(path)
        case = next((frozen / 'cases').iterdir())
        valid_receipt = case.read_bytes()
        case.write_text('{"case":{}}')
        refused = self.run_worker(names=[shard], ZPDK45_A2_LEGACY_QUIESCED='1')
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn('Resume case digest mismatch', refused.stderr)
        self.assertFalse(self.calls.exists())
        case.write_bytes(valid_receipt)
        self.age_tree(frozen)

        result = self.run_worker(names=[shard], ZPDK45_A2_LEGACY_QUIESCED='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(current.exists())
        self.assertTrue(manifest.exists() and frozen.exists())
        self.assertEqual(sweep.read_json(self.destination / shard / 'progress.json')['reused'], 2)

    def test_legacy_rejects_foreign_master_receipt_from_another_shard(self):
        shard = 'read-tt'
        foreign = self.partial_run(self.store / '.a2-work-8x4' / shard, master=MASTER_8X4)
        case = next(cases[0] for name, cases in inventory(MASTER_8X4).items() if name.startswith('write-'))
        receipt = sweep.case_path(foreign, case)
        sweep.atomic_json(receipt, dict(case=asdict(case)))
        self.age_tree(foreign)
        result = self.run_worker(names=[shard], ZPDK45_A2_LEGACY_QUIESCED='1')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Resume case is outside the shard', result.stderr)
        self.assertFalse(self.calls.exists())
        self.assertTrue(receipt.is_file())
        self.assertFalse((self.destination / shard).exists())

    def test_legacy_rejects_foreign_shard_outside_owner_inventory_without_cases(self):
        shard = min(inventory(MASTER_8X4).keys() - inventory(MASTER_8X2).keys())
        foreign = self.store / '.a2-work-8x2' / shard
        pieces = foreign / 'pieces'
        make_fixture_directory(pieces)
        sentinel = pieces / 'saved-waveform'
        sentinel.write_bytes(b'preserve me')
        manifest = foreign / 'manifest.json'
        sweep.atomic_json(manifest, dict(master=MASTER_8X2, freeze_sha256=self.member.freeze_sha))
        before = manifest.read_bytes()
        self.age_tree(foreign)

        freeze = self.root / 'freeze-8x4.json'
        sweep.atomic_json(freeze, freeze_for(MASTER_8X4))
        member = a2.read_member_plan(MASTER_8X4, freeze, self.root / 'rc.json', 1)
        write_mock_sweep(self.root, {shard: inventory(MASTER_8X4)[shard]}, master=MASTER_8X4)
        command = a2.bundle_command(self.store, member, 'c' * 40, {shard: member.case_counts[shard]},
                                    legacy_quiesced=True)
        result = subprocess.run(['bash', '-c', command], cwd=self.root, env=self.env,
                                capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f'Resume shard is outside the owner inventory: {shard}', result.stderr)
        self.assertFalse(self.calls.exists())
        self.assertFalse((self.store / MASTER_8X4.lower() / shard).exists())
        self.assertEqual(manifest.read_bytes(), before)
        self.assertEqual(sentinel.read_bytes(), b'preserve me')
        self.assertFalse((foreign / 'cases').exists())

    def test_unmanifested_legacy_qualification_is_preserved(self):
        shard = 'read-tt'
        path = self.store / '.a2-work-early-8x4' / shard
        qualification = path / 'qualifications' / 'core-old'
        make_fixture_directory(qualification)
        (qualification / 'master').write_text(MASTER_8X4)
        self.age_tree(path)
        result = self.run_worker(names=[shard], ZPDK45_A2_LEGACY_QUIESCED='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((qualification / 'master').read_text(), MASTER_8X4)
        self.assertFalse((self.destination / shard / 'qualifications').exists())

    def test_resume_requires_manifest_for_cases_and_pieces(self):
        shard = self.names[0]
        resume = self.resume_path(shard)
        for folder in ('cases', 'pieces'):
            with self.subTest(folder=folder):
                self.partial_run(resume)
                (resume / 'manifest.json').unlink()
                if folder == 'pieces':
                    (resume / 'cases').rename(resume / 'pieces')
                result = self.run_worker(names=[shard])
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('Missing resume manifest', result.stderr)
                self.assertFalse(self.calls.exists())
                self.assertTrue((resume / folder).is_dir())
                shutil.rmtree(resume)

    def test_resume_rejects_genuine_receipt_from_another_shard(self):
        shard, other, _ = self.names
        case = inventory(MASTER_8X2)[other][0]
        for path in (self.resume_path(shard), self.store / '.a2-work-other-shard' / shard):
            with self.subTest(path=path):
                self.partial_run(path)
                receipt = sweep.case_path(path, case)
                sweep.atomic_json(receipt, dict(case=asdict(case)))
                self.age_tree(path)
                result = self.run_worker(names=[shard], ZPDK45_A2_LEGACY_QUIESCED='1')
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('Resume case is outside the shard', result.stderr)
                self.assertFalse(self.calls.exists())
                self.assertTrue(receipt.is_file())
                shutil.rmtree(path)

    def interrupt_atomic_receipt(self, shard, *, linked=True, **variables):
        cases = self.partial_run(self.resume_path(shard)) / 'cases'
        earlier, = cases.iterdir()
        before = earlier.read_bytes()
        result = self.run_worker(names=[shard], **variables)
        self.assertEqual(result.returncode, 143, result.stderr)
        prefix = f'receipt--{MASTER_8X2.lower()}--{shard}.'
        journal, = (self.store / '.a2-locks').glob(prefix + '*')
        device, inode, name = journal.name[len(prefix):].split('.')
        interrupted = cases / name
        self.assertRegex(interrupted.name, r'^tmp[a-z0-9_]{8}$')
        self.assertCountEqual(cases.iterdir(), [earlier, interrupted] if linked else [earlier])
        info = journal.stat()
        self.assertEqual((device, inode), (str(info.st_dev), str(info.st_ino)))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertEqual(info.st_nlink, 2 if linked else 1)
        if linked:
            self.assertTrue(os.path.samestat(interrupted.stat(), info))
        self.assertEqual(earlier.read_bytes(), before)
        (self.calls / shard).unlink()
        return earlier, before, interrupted, journal

    def assert_receipt_retry(self, shard, earlier, before, journal):
        result = self.run_worker(names=[shard])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_pieces([shard])
        published = self.destination / shard
        self.assertEqual((published / 'cases' / earlier.name).read_bytes(), before)
        self.assertEqual(sweep.read_json(published / 'progress.json')['reused'], 1)
        self.assertFalse(earlier.parent.exists())
        self.assertFalse(journal.exists())
        self.assertFalse(list(journal.parent.iterdir()))

    def test_atomic_receipt_interrupted_during_temp_creation_retries(self):
        shard = self.names[0]
        (self.root / 'sitecustomize.py').write_text('''\
import os
from pathlib import Path
import signal
import tempfile

real_create = tempfile.NamedTemporaryFile

def create(*args, dir=None, **kwargs):
    temp = real_create(*args, dir=dir, **kwargs)
    if dir is not None and Path(os.path.realpath(dir)).name == '.a2-locks':
        os.kill(os.getppid(), signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGTERM)
    return temp

tempfile.NamedTemporaryFile = create
''', encoding='utf-8')
        earlier, before, interrupted, journal = self.interrupt_atomic_receipt(shard, PYTHONPATH=str(self.root))
        self.assertEqual(interrupted.read_bytes(), b'')
        self.assert_receipt_retry(shard, earlier, before, journal)

    def assert_hard_interrupted_receipt_retries(self, *, linked):
        shard = self.names[0]
        (self.root / 'sitecustomize.py').write_text('''\
import os
import signal
import time
from pathlib import Path

real_link = os.link

def link(source, target, *, dst_dir_fd=None, **kwargs):
    if dst_dir_fd is None or Path(os.readlink(f'/proc/self/fd/{dst_dir_fd}')).name != 'cases':
        return real_link(source, target, dst_dir_fd=dst_dir_fd, **kwargs)
    if os.environ['STOP_AFTER_CASE_LINK'] == '1':
        real_link(source, target, dst_dir_fd=dst_dir_fd, **kwargs)
    os.kill(os.getppid(), signal.SIGTERM)
    # The sweep masks SIGTERM here. The bundle has to escalate to SIGKILL.
    time.sleep(60)
    raise TimeoutError('sweep did not receive SIGKILL')

os.link = link
''', encoding='utf-8')
        earlier, before, _, journal = self.interrupt_atomic_receipt(
            shard, linked=linked, PYTHONPATH=str(self.root), STOP_AFTER_CASE_LINK=str(int(linked)))
        self.assertEqual(journal.read_bytes(), b'')
        self.assert_receipt_retry(shard, earlier, before, journal)

    def test_sigkill_after_journal_creation_before_case_link_retries(self):
        self.assert_hard_interrupted_receipt_retries(linked=False)

    def test_sigkill_after_case_link_retries(self):
        self.assert_hard_interrupted_receipt_retries(linked=True)

    def test_interrupted_atomic_receipt_retries_after_validation(self):
        shard = self.names[0]
        earlier, before, interrupted, journal = self.interrupt_atomic_receipt(shard, STOP_AT_RECEIPT_REPLACE='1')
        cases = earlier.parent
        interrupted_bytes = interrupted.read_bytes()
        self.assertEqual(sweep.canonical(json.loads(interrupted_bytes)) + b'\n', interrupted_bytes)

        other_case = inventory(MASTER_8X2)[self.names[1]][0]
        other_receipt = sweep.canonical(dict(case=asdict(other_case))) + b'\n'
        note = sweep.canonical(dict(case=json.loads(before)['case'], note='Keep this case note')) + b'\n'
        controls = (('tmp1234567', 0o644, b''), ('tmpabcdefgh', 0o644, b''),
                    ('tmp12345678', None, before), ('tmpprivate1', 0o600, b'unrelated private data\n'),
                    ('tmpother123', 0o600, other_receipt), ('tmpbackup01', 0o600, before),
                    ('tmpcasenote', 0o600, note))
        for name, mode, content in controls:
            with self.subTest(name=name):
                stray = cases / name
                if mode is None:
                    stray.symlink_to(earlier)
                else:
                    stray.write_bytes(content)
                    stray.chmod(mode)
                original = stray.lstat()
                refused = self.run_worker(names=[shard])
                self.assertEqual(refused.returncode, 1, refused.stderr)
                diagnostic = 'Unsafe tree entry' if mode is None else f'Unexpected resume case file: {name}'
                self.assertIn(diagnostic, refused.stderr)
                self.assertFalse((self.calls / shard).exists())
                self.assertEqual(interrupted.read_bytes(), interrupted_bytes)
                self.assertEqual(stray.read_bytes(), content)
                self.assertTrue(os.path.samestat(original, stray.lstat()))
                if mode is not None:
                    self.assertEqual(stat.S_IMODE(stray.stat().st_mode), mode)
                stray.unlink()

        journal.chmod(0o640)
        refused = self.run_worker(names=[shard])
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn('Untrusted pending receipt journal', refused.stderr)
        self.assertEqual(interrupted.read_bytes(), interrupted_bytes)
        self.assertFalse(self.calls.joinpath(shard).exists())
        journal.chmod(0o600)
        self.assert_receipt_retry(shard, earlier, before, journal)

    def test_resume_restores_replacement_swapped_in_at_receipt_claim(self):
        shard = self.names[0]
        earlier, before, interrupted, journal = self.interrupt_atomic_receipt(shard, STOP_AT_RECEIPT_REPLACE='1')
        original = interrupted.stat()
        original_bytes = interrupted.read_bytes()
        replacement = self.root / 'replacement'
        replacement.write_bytes(before)
        replacement.chmod(0o600)
        replacement_info = replacement.stat()
        (self.root / 'worker_fixture.py').write_text('''\
import os

real_rename = os.rename

def rename(source, target, *, src_dir_fd=None, dst_dir_fd=None):
    if source == os.environ['SWAP_RECEIPT'] and target == 'claimed':
        real_rename(source, 'held-receipt', src_dir_fd=src_dir_fd)
        real_rename('replacement', source, dst_dir_fd=src_dir_fd)
    real_rename(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

os.rename = rename
''', encoding='utf-8')
        refused = self.run_worker(names=[shard], A2_WORKER_FIXTURE='1', SWAP_RECEIPT=interrupted.name)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn(f'Unexpected resume case file: {interrupted.name}', refused.stderr)
        self.assertTrue(os.path.samestat(replacement_info, interrupted.stat()))
        self.assertEqual(interrupted.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(interrupted.stat().st_mode), 0o600)
        self.assertTrue(os.path.samestat(original, journal.stat()))
        self.assertEqual(journal.read_bytes(), original_bytes)
        self.assertCountEqual(earlier.parent.iterdir(), [earlier, interrupted])
        self.assertFalse((self.calls / shard).exists())
        self.assert_pieces([])

    def test_resume_restores_replacement_swapped_in_at_journal_claim(self):
        shard = self.names[0]
        earlier, before, _, journal = self.interrupt_atomic_receipt(shard, STOP_AT_RECEIPT_REPLACE='1')
        replacement = journal.with_name('replacement')
        replacement.write_bytes(b'preserve this journal replacement\n')
        replacement.chmod(0o600)
        info = replacement.stat()
        content = replacement.read_bytes()
        (self.root / 'worker_fixture.py').write_text('''\
import os

real_rename = os.rename

def rename(source, target, *, src_dir_fd=None, dst_dir_fd=None):
    if source == os.environ['SWAP_JOURNAL'] and target == 'claimed':
        real_rename(source, 'held-journal', src_dir_fd=src_dir_fd, dst_dir_fd=src_dir_fd)
        real_rename('replacement', source, src_dir_fd=src_dir_fd, dst_dir_fd=src_dir_fd)
    real_rename(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

os.rename = rename
''', encoding='utf-8')
        for env, diagnostic in (
            (dict(A2_WORKER_FIXTURE='1', SWAP_JOURNAL=journal.name), 'Pending receipt journal replaced'),
            ({}, 'Untrusted pending receipt journal'),
        ):
            with self.subTest(diagnostic=diagnostic):
                refused = self.run_worker(names=[shard], **env)
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn(f'{diagnostic}: {journal.name}', refused.stderr)
                self.assertTrue(os.path.samestat(info, journal.stat()))
                self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o600)
                self.assertEqual(journal.read_bytes(), content)
                self.assertEqual(earlier.read_bytes(), before)
                self.assertFalse((self.calls / shard).exists())
                self.assert_pieces([])

    def test_legacy_resume_adopts_aged_temporary_receipt_and_reuses_cases(self):
        shard = self.names[0]
        legacy = self.partial_run(self.store / '.a2-work-legacy' / shard)
        receipt, = (legacy / 'cases').iterdir()
        backup = receipt.with_name('tmpabc123')
        content = receipt.read_bytes()
        backup.write_bytes(content)
        backup.chmod(0o600)
        self.age_tree(legacy)
        result = self.run_worker(names=[shard], ZPDK45_A2_LEGACY_QUIESCED='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(legacy.exists())
        self.assertFalse(self.resume_path(shard).exists())
        target = self.destination / shard
        self.assertFalse((target / 'cases' / backup.name).exists())
        self.assertEqual((target / 'cases' / receipt.name).read_bytes(), content)
        self.assertEqual(sweep.read_json(target / 'progress.json')['reused'], 1)
        self.assertTrue(a2.valid_piece(target, MASTER_8X2, shard, self.member.freeze_sha,
                                       self.member.case_counts[shard], self.member.case_digests[shard]))

    def test_legacy_refuses_unsafe_temp_and_unexpected_or_tampered_receipts(self):
        shard = self.names[0]
        victim = self.root / 'victim'
        victim.write_bytes(b'preserve me')
        for name, create, diagnostic in (
            ('tmplink', lambda path: path.symlink_to(victim), 'Unsafe tree entry'),
            ('tmpfifo', os.mkfifo, 'Unsafe tree entry'),
            ('tmpdirectory', Path.mkdir, 'Expected a regular file'),
            ('evil.json', lambda path: path.write_text('{}'), 'Unexpected resume case file'),
            (None, lambda path: path.write_text('{"case":{}}'), 'Resume case digest mismatch'),
        ):
            with self.subTest(name=name):
                legacy = self.partial_run(self.store / '.a2-work-legacy' / shard)
                cases = legacy / 'cases'
                path = cases / name if name is not None else next(cases.iterdir())
                create(path)
                self.age_tree(legacy)
                refused = self.run_worker(names=[shard], ZPDK45_A2_LEGACY_QUIESCED='1')
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn(diagnostic, refused.stderr)
                self.assertTrue(os.path.lexists(path))
                self.assertFalse(self.resume_path(shard).exists())
                self.assertFalse(self.calls.exists())
                legacy.parent.rename(self.root / f'saved-{name}')
        self.assertEqual(victim.read_bytes(), b'preserve me')

    def test_active_resume_still_refuses_a_temp_without_a_journal(self):
        shard = self.names[0]
        resume = self.partial_run(self.resume_path(shard))
        temp = resume / 'cases' / 'tmpbackup01'
        temp.write_bytes(b'unjournaled data')
        refused = self.run_worker(names=[shard])
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn(f'Unexpected resume case file: {temp.name}', refused.stderr)
        self.assertEqual(temp.read_bytes(), b'unjournaled data')
        self.assertFalse(self.calls.exists())

    def test_validates_frozen_sweep_manifest_using_canonical_launch_digest(self):
        shard = self.names[0]
        resume = self.partial_run(self.resume_path(shard))
        (resume / 'manifest.json').unlink()
        manifest = resume / 'freeze.json'
        manifest.write_text(json.dumps(dict(freeze_for(MASTER_8X2), inputs={}), indent=2))
        refused = self.run_worker(names=[shard])
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn('Invalid resume freeze.json', refused.stderr)
        self.assertFalse(self.calls.exists())
        manifest.write_text(json.dumps(freeze_for(MASTER_8X2), indent=2))
        result = self.run_worker(names=[shard])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_pieces([shard])

    def test_resume_refuses_tampered_cases_manifests_and_unsafe_trees(self):
        shard = self.names[0]
        resume = self.resume_path(shard)
        for fault in ('case', 'stray', 'manifest', 'master', 'freeze', 'duplicate', 'nonfinite', 'link', 'fifo', 'tmp'):
            with self.subTest(fault=fault):
                self.partial_run(resume)
                manifest = resume / 'manifest.json'
                case, = (resume / 'cases').iterdir()
                if fault == 'case':
                    case.write_text('{"case":{"tampered":true}}')
                elif fault == 'stray':
                    (resume / 'cases' / 'stray.json').write_text(case.read_text())
                elif fault == 'manifest':
                    manifest.write_bytes(b'\xff')
                elif fault == 'master':
                    sweep.atomic_json(manifest, dict(master=MASTER_8X4, freeze_sha256=self.member.freeze_sha))
                elif fault == 'freeze':
                    sweep.atomic_json(manifest, dict(master=MASTER_8X2, freeze_sha256='0' * 64))
                elif fault == 'duplicate':
                    case.write_text('{"case":{},"case":{}}')
                elif fault == 'nonfinite':
                    case.write_text('{"case":{},"meta":1e999}')
                elif fault == 'link':
                    (resume / 'link').symlink_to(self.root)
                elif fault == 'fifo':
                    os.mkfifo(resume / 'fifo')
                else:
                    (resume / 'unfinished.tmp.copy').mkdir(mode=0o700)
                result = self.run_worker(names=[shard])
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse(self.calls.exists())
                self.assertFalse((self.destination / shard).exists())
                self.assertTrue(resume.is_dir())
                shutil.rmtree(resume)

    def test_resume_refuses_a_symlinked_member_directory(self):
        shard = self.names[0]
        linked = self.root / 'elsewhere'
        self.partial_run(linked / shard)
        member = self.resume_path(shard).parent
        member.parent.mkdir(mode=0o700)
        member.symlink_to(linked, target_is_directory=True)
        result = self.run_worker(names=[shard])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Unsafe directory', result.stderr)
        self.assertFalse(self.calls.exists())
        self.assertTrue((linked / shard / 'manifest.json').is_file())

    def test_legacy_refuses_invalid_candidate_even_if_earlier_candidate_is_valid(self):
        shard = self.names[0]
        first = self.partial_run(self.store / '.a2-work-a' / shard, 2)
        later = self.partial_run(self.store / '.a2-work-z' / shard)
        (later / 'link').symlink_to(self.root)
        result = self.run_worker(names=[shard], ZPDK45_A2_LEGACY_QUIESCED='1')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Unsafe tree entry: link', result.stderr)
        self.assertTrue(first.exists())
        self.assertTrue((later / 'link').is_symlink())
        self.assertFalse(self.resume_path(shard).exists())
        self.assertFalse(self.calls.exists())
        self.assertFalse(list(self.destination.iterdir()))

    def test_resume_lock_refuses_a_second_worker(self):
        shard = self.names[0]
        resume = self.partial_run(self.resume_path(shard))
        lock = self.store / '.a2-locks' / f'resume--{MASTER_8X2.lower()}--{shard}.lock'
        lock.parent.mkdir(mode=0o700)
        with lock.open('w') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            refused = self.run_worker(names=[shard])
            self.assertEqual(refused.returncode, 1, refused.stderr)
            self.assertIn(f'Resume workspace is locked: {shard}', refused.stderr)
            self.assertTrue(lock.exists())
            self.assertEqual(len(list((resume / 'cases').iterdir())), 1)
            self.assertFalse(self.calls.exists())
        result = self.run_worker(names=[shard])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_pieces([shard])
        self.assertFalse(resume.exists())

    def test_startup_prunes_only_lock_owned_orphans_for_its_shards(self):
        shard, other, _ = self.names
        self.destination.mkdir(mode=0o700)
        dead = self.destination / f'{shard}.tmp.dead'
        fresh = self.destination / f'{shard}.tmp.fresh'
        unassigned = self.destination / f'{other}.tmp.dead'
        for path in (dead, fresh, unassigned):
            path.mkdir(mode=0o700)
        dead_lock, unassigned_lock = self.stage_lock(dead), self.stage_lock(unassigned)
        result = self.run_worker(names=[shard])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(dead.exists() or dead_lock.exists())
        self.assertTrue(fresh.exists() and unassigned.exists() and unassigned_lock.exists())
        self.assertTrue((self.destination / shard / '.complete').exists())

    def test_publication_failure_cleans_staging_but_preserves_resume(self):
        shard = self.names[0]
        self.intercept_publication()
        failed = self.run_worker(names=[shard], A2_WORKER_FIXTURE='1', PUBLISH_TEST='fail')
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn(os.strerror(errno.EIO), failed.stderr)
        self.assert_pieces([])
        self.assertFalse(list((self.store / '.a2-locks').iterdir()))
        self.assertFalse(list(self.store.glob('.a2-tmp-*')))
        resume = self.resume_path(shard)
        self.assertEqual(len(list((resume / 'cases').iterdir())), self.member.case_counts[shard])
        (self.calls / shard).unlink()
        result = self.run_worker(names=[shard])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_pieces([shard])
        self.assertFalse(resume.exists())

    def intercept_publication(self):
        (self.root / 'worker_fixture.py').write_text('''\
import ctypes, errno, fcntl, os, signal, stat, sys, time
from pathlib import Path

real_cdll = ctypes.CDLL

def cdll(*args, **kwargs):
    libc = real_cdll(*args, **kwargs)
    real_rename = libc.renameat2

    def rename(source_dir, source, target_dir, target, flags):
        mode = os.environ.get('PUBLISH_TEST')
        assert source == b'claimed' and flags == 1
        private = Path(f'/proc/self/fd/{source_dir}').resolve()
        store = Path(os.environ['PIECE_STORE'])
        master = 'zpdk45_sram_8x2'
        assert private.parent == store / '.a2-quarantine' / master
        assert stat.S_IMODE(private.stat().st_mode) == 0o700
        lock = store / '.a2-locks' / f'{master}--{private.name}.lock'
        with lock.open() as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError('quarantine lock is not held')
        if mode == 'kill':
            os.kill(os.getpid(), signal.SIGKILL)
        if mode == 'fail':
            ctypes.set_errno(errno.EIO)
            return -1
        if mode == 'compete':
            os.mkdir(target, mode=0o700, dir_fd=target_dir)
            # An empty destination is also a conflict. Ordinary rename would overwrite it.
        result = real_rename(source_dir, source, target_dir, target, flags)
        if mode == 'terminate' and result == 0:
            os.kill(os.getpid(), signal.SIGTERM)
            deadline = time.monotonic() + 5
            while sys.modules['__main__'].stop_signal is None:
                if time.monotonic() > deadline:
                    raise TimeoutError('bundle did not receive SIGTERM')
                time.sleep(0.01)
        return result

    libc.renameat2 = rename
    return libc

ctypes.CDLL = cdll
''', encoding='utf-8')

    def test_sigkill_in_publication_leaves_no_quarantine_inside_pieces(self):
        shard = self.names[0]
        self.intercept_publication()
        killed = self.run_worker(names=[shard], A2_WORKER_FIXTURE='1', PUBLISH_TEST='kill')
        self.assertIn(killed.returncode, (-signal.SIGKILL, 128 + signal.SIGKILL), killed.stderr)
        self.assert_pieces([])
        outside = self.store / '.a2-quarantine' / MASTER_8X2.lower()
        private, = outside.iterdir()
        self.assertTrue((private / 'claimed' / '.complete').is_file())
        lock = self.store / '.a2-locks' / a2.staging_lock(MASTER_8X2, private.name)
        with lock.open() as released:
            fcntl.flock(released, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertTrue(self.resume_path(shard).exists())
        (self.calls / shard).unlink()
        result = self.run_worker(names=[shard])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_pieces([shard])
        with mock.patch.object(sweep, 'inventory', return_value={shard: inventory(MASTER_8X2)[shard]}):
            reduce = ['reduce', '--master', MASTER_8X2, '--piece-store', self.store, '--freeze', self.freeze,
                      '--out', self.out, '--verify-only']
            self.command(reduce)
            self.assertTrue(private.is_dir())
            self.command([*reduce, '--prune-orphans', '--min-age-seconds', 0])
        self.assertFalse(private.exists() or lock.exists())
        self.assertEqual(sweep.read_json(self.out / 'reduce-status.json')['prune_orphans']['pruned'], [private.name])
        self.assert_pieces([shard])

    def test_publication_preserves_concurrently_created_target(self):
        shard = self.names[0]
        self.intercept_publication()
        failed = self.run_worker(names=[shard], A2_WORKER_FIXTURE='1', PUBLISH_TEST='compete')
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn('Conflicting or invalid piece', failed.stderr)
        self.assertEqual(list(self.destination.iterdir()), [self.destination / shard])
        self.assertFalse(list((self.destination / shard).iterdir()))
        self.assertTrue((self.resume_path(shard) / 'progress.json').is_file())

    def test_sigterm_after_publication_reconciles_duplicate_on_retry(self):
        shard = self.names[0]
        self.intercept_publication()
        stopped = self.run_worker(names=[shard], A2_WORKER_FIXTURE='1', PUBLISH_TEST='terminate')
        self.assertEqual(stopped.returncode, 143, stopped.stderr)
        self.assert_pieces([shard])
        resume = self.resume_path(shard)
        self.assertTrue(resume.is_dir())
        # A differing saved file must survive while the completed piece remains usable.
        foreign = resume / 'foreign'
        foreign.write_text('preserve me')
        self.rc_payload.unlink()
        retry = self.run_worker(names=[shard])
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(foreign.read_text(), 'preserve me')
        foreign.unlink()
        retry = self.run_worker(names=[shard])
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse(resume.exists())
        self.assert_pieces([shard])

    def test_sequential_reconciliation_compares_same_size_and_mtime_waveforms(self):
        first, second = self.names[:2]
        result = self.run_worker(names=[first, second])
        self.assertEqual(result.returncode, 0, result.stderr)
        for shard in (first, second):
            published = self.destination / shard
            resume = self.resume_path(shard)
            shutil.copytree(published, resume, ignore=shutil.ignore_patterns('.complete'))
            for parent, content in ((published, b'original'), (resume, b'original' if shard == first else b'conflict')):
                pieces = parent / 'pieces'
                pieces.mkdir(mode=0o700)
                waveform = pieces / 'waveform.dat'
                waveform.write_bytes(content)
                os.utime(waveform, ns=(1_000_000_000, 1_000_000_000))

        result = self.run_worker(names=[first, second], WQ_THREADS='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.resume_path(first).exists())
        waveform = self.resume_path(second) / 'pieces' / 'waveform.dat'
        self.assertEqual(waveform.read_bytes(), b'conflict')
        self.assertEqual((self.destination / second / 'pieces' / waveform.name).read_bytes(), b'original')
        self.assert_pieces([first, second])

    def test_sweep_handoff_refuses_replaced_resume_parent(self):
        shard = self.names[0]
        result = self.run_worker(names=[shard], SWAP_RESUME_PARENT='1')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Directory replaced', result.stderr)
        resume = self.resume_path(shard)
        self.assertEqual((resume / 'foreign').read_text(), 'preserve me')
        original = resume.parent.with_name('moved-resumes') / shard
        self.assertTrue((original / 'progress.json').is_file())
        self.assert_pieces([])

    def test_sweep_launch_uses_pinned_resume_after_parent_replacement(self):
        shard = self.names[0]
        (self.root / 'worker_fixture.py').write_text('''\
import os, subprocess
from pathlib import Path

sweep_popen = subprocess.Popen

def popen(args, **kwargs):
    if '--shard' in args:
        resume = Path(args[args.index('--out') + 1]).resolve()
        resume.parent.rename(resume.parent.with_name('moved-resumes'))
        resume.parent.mkdir(mode=0o700)
        resume.mkdir(mode=0o700)
        (resume / 'foreign').write_text('preserve me')
    return sweep_popen(args, **kwargs)

subprocess.Popen = popen
''', encoding='utf-8')
        result = self.run_worker(names=[shard], A2_WORKER_FIXTURE='1', SWAP_BEFORE_SWEEP='1')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Directory replaced', result.stderr)
        resume = self.resume_path(shard)
        self.assertEqual(list(resume.iterdir()), [resume / 'foreign'])
        self.assertEqual((resume / 'foreign').read_text(), 'preserve me')
        self.assertTrue((resume.parent.with_name('moved-resumes') / shard / 'progress.json').is_file())
        self.assert_pieces([])

    def test_sweep_output_stays_pinned_after_child_resolves_and_parent_is_replaced(self):
        shard = self.names[0]
        result = self.run_worker(names=[shard], SWAP_AFTER_RESOLVE='1')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Directory replaced', result.stderr)
        resume = self.resume_path(shard)
        self.assertEqual(list(resume.iterdir()), [resume / 'sentinel'])
        self.assertEqual((resume / 'sentinel').read_text(), 'preserve me')
        original = resume.parent.with_name('moved-resumes') / shard
        self.assertEqual((original / 'qualification-write').read_text(), 'qualification')
        self.assertTrue((original / 'progress.json').is_file())
        self.assertEqual(len(list((original / 'cases').iterdir())), self.member.case_counts[shard])
        self.assert_pieces([])

    def test_scratch_cleanup_preserves_replacement_swapped_in_before_cleanup(self):
        shard = self.names[0]
        result = self.run_worker(names=[shard], SWAP_SCRATCH='1')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Directory replaced while claiming', result.stderr)
        scratch = Path((self.calls / shard).read_text().strip())
        self.assertEqual(list(scratch.iterdir()), [scratch / 'sentinel'])
        self.assertEqual((scratch / 'sentinel').read_text(), 'preserve me')
        self.assertTrue((self.store / 'moved-scratch').is_dir())
        self.assertFalse(list(self.store.glob('.a2-quarantine-*')))
        self.assertTrue((self.resume_path(shard) / 'progress.json').is_file())
        self.assert_pieces([])

    def test_scratch_preserves_untrusted_replacement_at_first_open(self):
        shard = self.names[0]
        (self.root / 'worker_fixture.py').write_text('''\
import os
from pathlib import Path

real_mkdir = os.mkdir

def mkdir(name, mode=0o777, *, dir_fd=None):
    real_mkdir(name, mode=mode, dir_fd=dir_fd)
    if not str(name).startswith('.a2-tmp-'):
        return
    replacement_mode = os.environ['SCRATCH_MODE']
    os.rename(name, f'moved-scratch-{replacement_mode}', src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    real_mkdir(name, mode=int(replacement_mode, 8), dir_fd=dir_fd)
    if replacement_mode == '700':
        (Path(f'/proc/self/fd/{dir_fd}') / name / 'sentinel').write_text('preserve me')

os.mkdir = mkdir
''', encoding='utf-8')
        for mode, diagnostic in ((0o700, 'not empty'), (0o755, 'not private')):
            with self.subTest(mode=oct(mode)):
                existing = set(self.store.glob('.a2-tmp-*'))
                mode_text = f'{mode:o}'
                result = self.run_worker(names=[shard], A2_WORKER_FIXTURE='1', SCRATCH_MODE=mode_text)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f'Sweep scratch directory is {diagnostic}', result.stderr)
                scratch, = set(self.store.glob('.a2-tmp-*')) - existing
                self.assertEqual(stat.S_IMODE(scratch.stat().st_mode), mode)
                if mode == 0o700:
                    self.assertEqual(list(scratch.iterdir()), [scratch / 'sentinel'])
                    self.assertEqual((scratch / 'sentinel').read_text(), 'preserve me')
                else:
                    self.assertEqual(list(scratch.iterdir()), [])
                self.assertTrue((self.store / f'moved-scratch-{mode_text}').is_dir())
        self.assertFalse(self.calls.exists())
        self.assertFalse(list(self.store.glob('.a2-quarantine-*')))
        self.assert_pieces([])

    def test_publication_handoff_refuses_replaced_piece_parent(self):
        shard = self.names[0]
        (self.root / 'worker_fixture.py').write_text('''\
import shutil
from pathlib import Path

real_copy = shutil.copy2
swapped = False

def copy(source, target, **options):
    global swapped
    if not swapped:
        stage = next(p for p in Path(target).resolve().parents if '.tmp.' in p.name)
        parent = stage.parent
        parent.rename(parent.with_name('moved-pieces'))
        parent.mkdir(mode=0o700)
        (parent / 'foreign').write_text('preserve me')
        swapped = True
    return real_copy(source, target, **options)

shutil.copy2 = copy
''', encoding='utf-8')
        result = self.run_worker(names=[shard], A2_WORKER_FIXTURE='1')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Directory replaced', result.stderr)
        self.assertEqual((self.destination / 'foreign').read_text(), 'preserve me')
        self.assertEqual(list(self.destination.iterdir()), [self.destination / 'foreign'])
        self.assertFalse(list(self.destination.with_name('moved-pieces').iterdir()))
        self.assertTrue((self.resume_path(shard) / 'progress.json').is_file())

    def test_three_workers_reach_a_barrier_with_isolated_tempdirs_and_publish(self):
        self.assertFalse((self.store / '.a2-cases').exists())
        result = self.run_worker()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual((path.name for path in self.calls.iterdir()), self.names)
        scratch = {Path(path.read_text().strip()) for path in self.calls.iterdir()}
        self.assertEqual(len(scratch), 3)
        self.assertTrue(all(not path.exists() for path in scratch))
        self.assert_pieces(self.names)
        self.assertFalse((self.store / '.a2-cases').exists())

    def test_worker_rejects_tampered_rc_numbering_before_launch(self):
        self.rc_payload.write_bytes(b'tampered')
        failed = self.run_worker()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('RC numbering digest mismatch', failed.stderr)
        self.assertFalse(self.calls.exists())

    def test_worker_verifies_shared_runner_and_case_inventory(self):
        shard = self.names[0]
        runner = self.store / a2.RUNNER_DIRECTORY / a2.BUNDLE_SHA
        runner.write_bytes(b'tampered')
        failed = self.run_worker(names=[shard])
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn('A2 runner digest mismatch', failed.stderr)
        self.assertFalse(self.calls.exists())
        runner.write_bytes(a2.BUNDLE_BYTES)
        for field, changed in ((self.member.case_digests, '0' * 64),
                               (self.member.case_counts, self.member.case_counts[shard] + 1)):
            with self.subTest(changed=changed), mock.patch.dict(field, {shard: changed}):
                failed = self.run_worker(names=[shard])
                self.assertEqual(failed.returncode, 1, failed.stderr)
                self.assertIn('Shard case inventory digest mismatch', failed.stderr)
                self.assertFalse(self.calls.exists())
                self.assertFalse(self.destination.exists())

    def test_bootstrap_ignores_cwd_and_pythonpath_before_runner_verification(self):
        shard = self.names[0]
        result = self.run_worker(names=[shard])
        self.assertEqual(result.returncode, 0, result.stderr)
        # A complete piece keeps this test focused on the outer interpreter.
        pythonpath = self.root / 'pythonpath'
        pythonpath.mkdir(mode=0o700)
        for directory in (self.root, pythonpath):
            for name in ('hashlib', 'pwd', 'sitecustomize'):
                (directory / f'{name}.py').write_text(
                    "from pathlib import Path\nPath('shadow-imported').touch()\n"
                    "raise AssertionError('shadow module imported')\n")
        result = self.run_worker(names=[shard], PYTHONPATH=str(pythonpath))
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertFalse((self.root / 'shadow-imported').exists())

        runner = self.store / a2.RUNNER_DIRECTORY / a2.BUNDLE_SHA
        runner.write_bytes(a2.BUNDLE_BYTES + b'\n')
        result = self.run_worker(names=[shard], PYTHONPATH=str(pythonpath))
        self.assertEqual((result.returncode, result.stderr), (1, f'A2 runner digest mismatch: {a2.BUNDLE_SHA}\n'))
        self.assertFalse((self.root / 'shadow-imported').exists())
        self.assert_pieces([shard])

    def test_worker_statically_loads_staged_runner_without_shared_runner(self):
        shard = self.names[0]
        shutil.rmtree(self.store / a2.RUNNER_DIRECTORY)
        planner = self.root / 'tools/sram_a2_plan.py'
        planner.parent.mkdir(mode=0o700)
        source = Path(a2.__file__).read_text() + '\nraise AssertionError("planner was imported")\n'
        planner.write_text(source.replace("sys.exit('Invalid master name')", "sys.exit('tampered')"))
        failed = self.run_worker(names=[shard])
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn('Staged A2 runner digest mismatch', failed.stderr)
        self.assertIn(f'Missing A2 runner {a2.BUNDLE_SHA}', failed.stderr)
        self.assertFalse(self.calls.exists())
        planner.write_text(source)
        result = self.run_worker(names=[shard])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_pieces([shard])
        self.assertFalse((self.store / a2.RUNNER_DIRECTORY).exists())

    def test_worker_refuses_group_write_from_shared_groups(self):
        shard = self.names[0]
        runner_dir = self.store / a2.RUNNER_DIRECTORY
        runner = runner_dir / a2.BUNDLE_SHA
        # Simulate the account database in the isolated interpreter for both trust checks.
        group_hook = '''\
import grp
from types import SimpleNamespace
grp.getgrgid = lambda gid: SimpleNamespace(gr_mem=['foreign-member'])
'''
        for path, mode, diagnostic in ((runner_dir, 0o775, 'Untrusted piece-store directory'),
                                       (runner, 0o664, 'Untrusted bundle input file'),
                                       (self.rc_payload, 0o664, 'Untrusted bundle input file')):
            with self.subTest(path=path, mode=oct(mode)):
                before = stat.S_IMODE(path.stat().st_mode)
                path.chmod(mode)
                try:
                    with mock.patch.object(a2, 'BUNDLE_BOOTSTRAP', group_hook + a2.BUNDLE_BOOTSTRAP):
                        result = self.run_worker(names=[shard])
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(diagnostic, result.stderr)
                    self.assertFalse(self.calls.exists())
                finally:
                    path.chmod(before)

    def test_worker_refuses_untrusted_store_ancestor_before_launch(self):
        self.root.chmod(0o777)
        failed = self.run_worker(names=[self.names[0]])
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn('Untrusted piece-store directory or ancestor', failed.stderr)
        self.assertFalse(self.calls.exists())

    def test_worker_resumes_two_pending_shards_and_skips_an_existing_piece(self):
        first, *pending = self.names
        prepopulated = self.run_worker(names=[first])
        self.assertEqual(prepopulated.returncode, 0, prepopulated.stderr)
        self.assert_pieces([first])
        (self.calls / first).unlink()

        recovered = self.run_worker(BARRIER_SIZE='2')
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertCountEqual((path.name for path in self.calls.iterdir()), pending)
        self.assert_pieces(self.names)

        self.rc_payload.unlink()
        resumed = self.run_worker()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertCountEqual((path.name for path in self.calls.iterdir()), pending)

    def test_worker_failure_preserves_both_siblings_and_can_be_retried(self):
        first, *siblings = self.names
        failed = self.run_worker(FAIL_SHARD=first)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn(f'{first}: sweep run exited with status 7', failed.stderr)
        self.assertCountEqual((path.name for path in self.calls.iterdir()), self.names)
        self.assert_pieces(siblings)

        (self.calls / first).unlink()
        recovered = self.run_worker()
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assert_pieces(self.names)

    def test_worker_system_exit_is_reported_with_other_failures(self):
        first, second, third = self.names
        # Raise inside the first shard's thread before it launches the sweep subprocess.
        (self.root / 'worker_fixture.py').write_text('''\
import os
import subprocess

sweep_popen = subprocess.Popen

def popen(args, **kwargs):
    if '--shard' in args and args[args.index('--shard') + 1] == os.environ['EXIT_SHARD']:
        raise SystemExit(0)
    return sweep_popen(args, **kwargs)

subprocess.Popen = popen
''', encoding='utf-8')
        result = self.run_worker(A2_WORKER_FIXTURE='1', EXIT_SHARD=first, FAIL_SHARD=second, BARRIER_SIZE='2')
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'{first}: 0', result.stderr)
        self.assertIn(f'{second}: sweep run exited with status 7', result.stderr)
        self.assert_pieces([third])

    def test_worker_refuses_to_resume_a_marker_only_piece(self):
        target = self.destination / self.names[-1]
        make_fixture_directory(target)
        sweep.atomic_json(target / '.complete', self.marker(target.name))
        result = self.run_worker()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Invalid existing piece', result.stderr)
        self.assertFalse(self.calls.exists())
        self.assertEqual(list(target.iterdir()), [target / '.complete'])

    def test_worker_refuses_to_publish_progress_without_receipts(self):
        result = self.run_worker(NO_RECEIPTS='1')
        self.assertNotEqual(result.returncode, 0)
        for shard in self.names:
            self.assertIn(f'{shard}: Incomplete or invalid sweep receipts', result.stderr)
        self.assert_pieces([])

    def test_worker_requires_positive_thread_budget(self):
        for slots in ('', '0', '-1', 'invalid'):
            with self.subTest(slots=slots):
                result = self.run_worker(WQ_THREADS=slots)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('WQ_THREADS', result.stderr)
                self.assertFalse(self.calls.exists())


class A2ReduceTests(A2Fixture):
    def setUp(self):
        super().setUp()
        self.shards = inventory(MASTER_8X2)
        self.freeze.write_bytes(b'{"fixture":true}\n')
        self.freeze_sha = sweep.digest(self.freeze.read_bytes())
        self.member = self.store / MASTER_8X2.lower()
        make_fixture_directory(self.member)
        self.args = ['reduce', '--master', MASTER_8X2, '--piece-store', self.store,
                     '--freeze', self.freeze, '--out', self.out]

    def populate(self, omitted=None, *, marker_only=False):
        for shard, cases in self.shards.items():
            if shard == omitted:
                continue
            path = self.member / shard
            path.mkdir(mode=0o700)
            self.marker(shard)
            if not marker_only:
                sweep.atomic_json(path / 'progress.json', dict(shard=shard, planned_cases=len(cases),
                                                               complete_cases=len(cases), refused_cases=0))
                (path / 'cases').mkdir(mode=0o700)
                for case in cases:
                    sweep.atomic_json(sweep.case_path(path, case), dict(case=asdict(case)))

    def marker(self, shard, **changes):
        marker = dict(master=MASTER_8X2, shard=shard, freeze_sha256=self.freeze_sha,
                      frozen_sha='1' * 40, case_count=len(self.shards[shard]))
        sweep.atomic_json(self.member / shard / '.complete', dict(marker, **changes))

    def status(self):
        return sweep.read_json(self.out / 'reduce-status.json')

    def prune(self, *options):
        with contextlib.redirect_stdout(StringIO()) as stdout:
            result = a2.main(['prune-orphans', '--master', MASTER_8X2, '--piece-store', str(self.store), *options])
        self.assertEqual(result, 0)
        return json.loads(stdout.getvalue())

    def staging_lock(self, partial, **fields):
        lock = self.store / '.a2-locks' / a2.staging_lock(MASTER_8X2, partial.name)
        lock.parent.mkdir(mode=0o700, exist_ok=True)
        info = partial.stat()
        owner = dict(pid=os.getpid(), master=MASTER_8X2, shard=partial.name.split('.tmp.')[0], tmp_name=partial.name,
                     st_dev=info.st_dev, st_ino=info.st_ino)
        sweep.atomic_json(lock, dict(owner, **fields))
        return lock

    def test_prune_and_reduce_protect_live_locks_and_refuse_unsafe_entries(self):
        self.populate()
        shard = next(iter(self.shards))
        live, dead, nested, link, fifo, regular, unsafe_lock = [
            self.member / f'{shard}.tmp.{suffix}'
            for suffix in ('live', 'dead', 'nested', 'link', 'fifo', 'regular', 'unsafe_lock')
        ]
        unrelated = [self.member / name for name in ('unrelated', 'other.tmp.dead', f'{shard}.tmp.wrong.suffix')]
        for path in (live, dead, nested, fifo, unsafe_lock, *unrelated):
            path.mkdir(mode=0o700)
        link.symlink_to(self.member / shard)
        (nested / 'symlink').symlink_to(self.member / shard)
        os.mkfifo(fifo / 'pipe')
        regular.write_text('leave this file alone')
        live_lock, dead_lock = self.staging_lock(live), self.staging_lock(dead)
        bad_lock = live_lock.with_name(a2.staging_lock(MASTER_8X2, unsafe_lock.name))
        bad_lock.symlink_to(dead_lock)
        with live_lock.open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.command([*self.args, '--verify-only'], code=2)
            self.assertEqual(self.status()['active_partials'], [live.name])
            self.assertEqual(self.status()['orphaned_partials'], [dead.name])
            self.assertTrue(dead.exists() and dead_lock.exists())
            unsafe = sorted(path.name for path in (nested, link, fifo, regular, unsafe_lock))
            expected = dict(pruned=[dead.name], skipped_active=[live.name], skipped_recent_legacy=[],
                            refused_unsafe=unsafe, unknown_ownership=[])
            self.assertEqual(self.prune('--dry-run'), expected)
            self.assertTrue(dead.exists() and dead_lock.exists())
            self.assertEqual(self.prune(), expected)
            self.assertFalse(dead.exists() or dead_lock.exists())
            self.command([*self.args, '--verify-only', '--prune-orphans'], code=2)
            self.assertEqual(self.status()['prune_orphans'], dict(expected, pruned=[]))
            self.assertEqual(self.status()['active_partials'], [live.name])
        self.assertTrue((self.member / shard / '.complete').is_file())
        self.assertTrue(live.is_dir() and live_lock.is_file())
        self.assertTrue(all(path.exists() for path in (nested, link, fifo, regular, unsafe_lock, *unrelated)))
        self.assertTrue(link.is_symlink() and bad_lock.is_symlink() and (nested / 'symlink').is_symlink())
        self.assertTrue(stat.S_ISFIFO((fifo / 'pipe').stat().st_mode))

    def test_prune_uses_newest_legacy_mtime_and_reduce_only_prunes_on_request(self):
        self.populate()
        shard = next(iter(self.shards))
        fresh, old, corrupt_lock = [self.member / f'{shard}.tmp.{suffix}' for suffix in ('fresh', 'old', 'badmeta')]
        for path in (fresh, old, corrupt_lock):
            path.mkdir(mode=0o700)
        stamp = time.time() - 600
        (fresh / 'waveform').touch()
        os.utime(fresh, (stamp, stamp))
        os.utime(old, (stamp, stamp))
        before = self.store.stat().st_mtime_ns
        self.command([*self.args, '--verify-only'], code=2)
        unknown = sorted(path.name for path in (fresh, old, corrupt_lock))
        self.assertEqual(self.status()['orphaned_partials'], [])
        self.assertEqual(self.status()['unknown_ownership'], unknown)
        self.assertFalse((self.store / '.a2-locks').exists())
        self.assertEqual(self.store.stat().st_mtime_ns, before)
        stale_lock = self.staging_lock(corrupt_lock, pid=True)
        self.assertEqual(self.prune(), dict(pruned=[], skipped_active=[], refused_unsafe=[],
                                           skipped_recent_legacy=[], unknown_ownership=unknown))
        self.assertTrue(old.exists())
        self.command([*self.args, '--prune-orphans', '--verify-only'], code=2)
        self.assertEqual(self.status()['prune_orphans']['unknown_ownership'], unknown)
        self.assertTrue(old.exists())
        self.assertEqual(self.prune('--legacy-quiesced'),
                         dict(pruned=[old.name], skipped_active=[], refused_unsafe=[], unknown_ownership=[],
                              skipped_recent_legacy=sorted([fresh.name, corrupt_lock.name])))
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists() and corrupt_lock.exists() and stale_lock.exists())
        self.command([*self.args, '--prune-orphans', '--legacy-quiesced', '--min-age-seconds', 0, '--verify-only'])
        self.assertEqual(self.status()['prune_orphans']['pruned'], sorted([fresh.name, corrupt_lock.name]))
        self.assertFalse(fresh.exists() or corrupt_lock.exists() or stale_lock.exists())

    def test_reduce_rejects_old_member_quarantines_and_pruning_checks_locks_and_age(self):
        self.populate()
        legacy, owned, active, unsafe, recent, malformed = [
            self.member / ('.a2-quarantine-' + key * size)
            for key, size in (('1', 32), ('2', 32), ('3', 32), ('4', 32), ('5', 32), ('6', 31))
        ]
        for path in (legacy, owned, active, unsafe, recent, malformed):
            path.mkdir(mode=0o700)
            (path / 'claimed').mkdir(mode=0o700)
        stamp = time.time() - 600
        for path in (legacy, unsafe, recent):
            os.utime(path, (stamp, stamp))
        os.utime(legacy / 'claimed', (stamp, stamp))
        (unsafe / 'claimed' / 'link').symlink_to(legacy)
        owned_lock = self.staging_lock(owned, shard=None)
        active_lock = self.staging_lock(active, shard=None)
        with active_lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = {path: path.stat().st_mtime_ns for path in (self.member, self.store, owned_lock, legacy)}
            self.command([*self.args, '--verify-only'], code=2)
            self.assertEqual(self.status()['orphaned_partials'], [owned.name])
            self.assertEqual(self.status()['active_partials'], [active.name])
            self.assertEqual({path: path.stat().st_mtime_ns for path in before}, before)
            self.assertFalse((self.store / '.a2-quarantine').exists())
            expected = dict(pruned=[legacy.name, owned.name], skipped_active=[active.name],
                            skipped_recent_legacy=[recent.name], refused_unsafe=[unsafe.name], unknown_ownership=[])
            self.assertEqual(self.prune('--legacy-quiesced', '--dry-run'), expected)
            self.assertTrue(legacy.exists() and owned.exists())
            self.command([*self.args, '--prune-orphans', '--legacy-quiesced', '--verify-only'], code=2)
            self.assertEqual(self.status()['prune_orphans'], expected)
            self.assertFalse(legacy.exists() or owned.exists() or owned_lock.exists())
        self.assertEqual(self.prune()['pruned'], [active.name])
        self.assertFalse(active.exists() or active_lock.exists())
        self.assertTrue((unsafe / 'claimed' / 'link').is_symlink())
        self.assertTrue(recent.is_dir() and malformed.is_dir())
        for path in (unsafe, recent, malformed):
            shutil.rmtree(path)
        self.command([*self.args, '--verify-only'])

    def test_prune_checks_external_quarantine_age_locks_and_tree(self):
        self.member.rmdir()
        parent = self.store / '.a2-quarantine' / MASTER_8X2.lower()
        dead, live, recent, unsafe, lockless, malformed, mismatch = [
            parent / ('.a2-quarantine-' + key * size)
            for key, size in (('1', 32), ('2', 32), ('3', 32), ('4', 32), ('5', 32), ('6', 31), ('7', 32))
        ]
        stamp = time.time() - 600
        for path in (dead, live, recent, unsafe, lockless, malformed, mismatch):
            make_fixture_directory(path)
            claimed = path / 'claimed'
            claimed.mkdir(mode=0o700)
            if path == unsafe:
                (claimed / 'link').symlink_to(self.store)
            if path != recent:
                os.utime(claimed, (stamp, stamp))
            os.utime(path, (stamp, stamp))
        dead_lock = self.staging_lock(dead, shard=None)
        live_lock = self.staging_lock(live, shard=None)
        recent_lock = self.staging_lock(recent, shard=None)
        mismatch_lock = self.staging_lock(mismatch, shard=None, st_ino=mismatch.stat().st_ino + 1)
        self.staging_lock(unsafe, shard=None)
        unknown = [lockless.name, mismatch.name]
        with live_lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            expected = dict(pruned=[dead.name], skipped_active=[live.name], skipped_recent_legacy=[recent.name],
                            refused_unsafe=[unsafe.name], unknown_ownership=unknown)
            self.assertEqual(self.prune('--dry-run'), expected)
            self.assertTrue(dead.is_dir() and dead_lock.is_file())
            self.assertEqual(self.prune(), expected)
            self.assertFalse(dead.exists() or dead_lock.exists())
            self.assertTrue(live.is_dir() and live_lock.is_file())
        self.assertEqual(self.prune('--legacy-quiesced'), dict(expected, pruned=[live.name], skipped_active=[]))
        self.assertFalse(live.exists() or live_lock.exists())
        self.assertTrue(lockless.is_dir() and mismatch.is_dir() and mismatch_lock.is_file())
        self.assertFalse((live_lock.parent / a2.staging_lock(MASTER_8X2, lockless.name)).exists())
        self.assertTrue(recent.is_dir() and recent_lock.is_file())
        self.assertTrue((unsafe / 'claimed' / 'link').is_symlink())
        self.assertTrue(malformed.is_dir())

    def test_prune_rechecks_candidate_identity_after_flock(self):
        shard = next(iter(self.shards))
        candidate = self.member / f'{shard}.tmp.dead'
        candidate.mkdir(mode=0o700)
        lock = self.staging_lock(candidate)
        flock = fcntl.flock
        moved = self.member / 'moved'

        def swap(fd, flags):
            flock(fd, flags)
            candidate.rename(moved)
            candidate.mkdir(mode=0o700)
            (candidate / 'foreign').touch()

        with mock.patch.object(fcntl, 'flock', side_effect=swap):
            summary = self.prune()
        self.assertEqual(summary['refused_unsafe'], [candidate.name])
        self.assertTrue(moved.is_dir() and (candidate / 'foreign').exists() and lock.is_file())

    def test_prune_preserves_replacement_swapped_in_at_claim(self):
        shard = next(iter(self.shards))
        candidate = self.member / f'{shard}.tmp.dead'
        candidate.mkdir(mode=0o700)
        lock = self.staging_lock(candidate)
        moved = self.member / 'moved'
        rename = os.rename

        def swap(source, target, **options):
            if source == candidate.name:
                private = a2.fd_path(options['dst_dir_fd']).resolve()
                self.assertEqual(private.parent, self.store / '.a2-quarantine' / MASTER_8X2.lower())
                self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)
                lock_name = a2.staging_lock(MASTER_8X2, private.name)
                with (self.store / '.a2-locks' / lock_name).open() as held:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                rename(candidate, moved)
                candidate.mkdir(mode=0o700)
                (candidate / 'sentinel').write_text('preserve me')
            rename(source, target, **options)

        with mock.patch.object(os, 'rename', side_effect=swap):
            summary = self.prune()
        self.assertEqual(summary['refused_unsafe'], [candidate.name])
        second = self.prune()
        self.assertEqual(second['unknown_ownership'], [candidate.name])
        self.assertEqual(second['pruned'], [])
        self.assertEqual((candidate / 'sentinel').read_text(), 'preserve me')
        self.assertTrue(moved.is_dir() and lock.is_file())
        self.assertFalse(list(self.member.glob('.a2-quarantine-*')))

    def test_prune_refuses_symlinked_store_or_master(self):
        candidate = self.member / f'{next(iter(self.shards))}.tmp.dead'
        candidate.mkdir(mode=0o700)
        alias = self.root / 'store-alias'
        alias.symlink_to(self.store)
        self.command(['prune-orphans', '--master', MASTER_8X2, '--piece-store', alias, '--min-age-seconds', 0], code=2)
        target = self.root / 'master-target'
        self.member.rename(target)
        self.member.symlink_to(target)
        self.command(['reduce', *self.args[1:], '--prune-orphans', '--min-age-seconds', 0, '--verify-only'], code=2)
        self.assertIn('Unsafe directory', self.status()['error'])
        self.assertTrue((target / candidate.name).is_dir())

    def test_one_missing_shard_is_reported_without_collection(self):
        missing = next(iter(self.shards))
        self.populate(omitted=missing)
        with mock.patch.object(sweep, 'collect_member') as collect:
            self.command(self.args, code=2)
            collect.assert_not_called()
        self.assertEqual(self.status(), dict(complete=False, status='failed', present_count=254, expected_count=255,
                                             missing_shards=[missing], invalid_shards=[]))

    def test_refuses_tampered_and_corrupt_markers(self):
        self.populate()
        wrong, corrupt, owner = list(self.shards)[:3]
        self.marker(wrong, freeze_sha256='0' * 64)
        (self.member / corrupt / '.complete').write_text('{broken')
        self.marker(owner, master=MASTER_8X4)
        self.command([*self.args, '--verify-only'], code=2)
        self.assertEqual(self.status(), dict(complete=False, status='failed', present_count=255, expected_count=255,
                                             missing_shards=[], invalid_shards=sorted([wrong, corrupt, owner])))

    def test_verify_only_refuses_a_store_of_marker_only_shards(self):
        self.populate(marker_only=True)
        self.command([*self.args, '--verify-only'], code=2)
        self.assertEqual(self.status(), dict(complete=False, status='failed', present_count=255, expected_count=255,
                                             missing_shards=[], invalid_shards=sorted(self.shards)))

    def test_refuses_invalid_progress_and_missing_corrupt_or_wrong_case_receipts(self):
        self.populate()
        progress, missing, corrupt, mismatch = list(self.shards)[:4]
        path = self.member / progress / 'progress.json'
        sweep.atomic_json(path, dict(sweep.read_json(path), complete_cases=0))
        sweep.case_path(self.member / missing, self.shards[missing][0]).unlink()
        sweep.case_path(self.member / corrupt, self.shards[corrupt][0]).write_bytes(b'{broken')
        sweep.atomic_json(sweep.case_path(self.member / mismatch, self.shards[mismatch][0]),
                          dict(case=asdict(self.shards[mismatch][1])))
        self.command([*self.args, '--verify-only'], code=2)
        self.assertEqual(self.status()['invalid_shards'], sorted([progress, missing, corrupt, mismatch]))
        self.assertFalse(self.status()['complete'])

    def test_refuses_unexpected_and_partial_directories_without_removing_them(self):
        self.populate()
        shard = next(iter(self.shards))
        unexpected = self.member / 'extra'
        partial = self.member / f'{shard}.tmp.12'
        nested = self.member / shard / 'results' / '.tmp.34'
        for path in (unexpected, partial, nested):
            make_fixture_directory(path)
        self.command(self.args, code=2)
        self.assertEqual(self.status()['invalid_shards'], sorted([shard, unexpected.name, partial.name]))
        self.assertTrue(all(path.is_dir() for path in (unexpected, partial, nested)))

    def test_verify_only_checks_all_pieces_without_staging(self):
        self.populate()
        with mock.patch.object(sweep, 'collect_member') as collect:
            self.command([*self.args, '--verify-only'])
            collect.assert_not_called()
        self.assertTrue(self.status()['complete'])
        self.assertEqual(self.status()['completed_cases'], 9318)
        self.assertEqual(self.status()['expected_cases'], 9318)
        self.assertIsNone(self.status()['collection_json_sha256'])
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ['reduce-status.json'])

    def test_stages_all_pieces_and_retries_collection_without_changing_the_store(self):
        self.populate()
        linked, copied = list(self.shards)[:2]
        os_link = os.link

        def cross_device(source, destination):
            if copied in Path(source).relative_to(self.member).parts:
                raise OSError(errno.EXDEV, 'cross-device')
            os_link(source, destination)

        def collect(args, contract, shards):
            self.assertEqual((args.out, args.freeze, args.core, args.qualification),
                             (self.out, self.freeze, self.root / 'core', self.root / 'qualification.json'))
            self.assertEqual(contract.data['master'], MASTER_8X2)
            self.assertEqual(shards, self.shards)
            self.assertEqual(self.status(), dict(complete=False, status='in_progress'))
            for name, cases in shards.items():
                receipt = sweep.case_path(args.out / name, cases[0])
                self.assertEqual(sweep.read_json(receipt), dict(case=asdict(cases[0])))
                for directory in (receipt.parent, receipt.parent.parent):
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            for name, hardlinked in ((linked, True), (copied, False)):
                self.assertEqual(sweep.case_path(args.out / name, shards[name][0]).samefile(
                    sweep.case_path(self.member / name, shards[name][0])), hardlinked)
            result = dict(complete=True, completed_cases=9318, expected_cases=9318)
            sweep.atomic_json(args.out / 'collection.json', result)
            return result

        options = [*self.args, '--core', self.root / 'core', '--qualification', self.root / 'qualification.json']
        with mock.patch.object(sweep, 'collect_member', side_effect=collect) as collection:
            with mock.patch.object(a2.os, 'link', side_effect=cross_device):
                self.command(options)
            self.command(options)
        self.assertEqual(collection.call_count, 2)
        self.assertEqual(self.status(), dict(complete=True, status='complete', present_count=255, expected_count=255,
                                             missing_shards=[], invalid_shards=[], completed_cases=9318,
                                             expected_cases=9318, collection_json_sha256=sweep.digest(
                                                 (self.out / 'collection.json').read_bytes())))
        self.assertEqual(sorted(path.name for path in self.member.iterdir()), sorted(self.shards))

    def test_incomplete_collection_is_recorded_and_returns_two(self):
        self.populate()
        result = dict(complete=False, completed_cases=9317, expected_cases=9318)

        def collect(args, contract, shards):
            sweep.atomic_json(args.out / 'collection.json', result)
            return result

        with mock.patch.object(sweep, 'collect_member', side_effect=collect):
            self.command(self.args, code=2)
        self.assertFalse(self.status()['complete'])
        self.assertEqual(self.status()['completed_cases'], 9317)
        self.assertEqual(self.status()['collection_json_sha256'],
                         shard_plan.sha256((self.out / 'collection.json').read_bytes()))

    def test_unavailable_freeze_clears_a_prior_passing_status(self):
        self.populate()
        self.command([*self.args, '--verify-only'])
        self.assertTrue(self.status()['complete'])
        self.freeze.unlink()
        self.command([*self.args, '--verify-only'], code=2)
        status = self.status()
        self.assertFalse(status['complete'])
        self.assertEqual(status['status'], 'failed')
        self.assertIn('FileNotFoundError', status['error'])

    def test_collector_key_error_clears_a_prior_passing_status(self):
        self.populate()
        self.command([*self.args, '--verify-only'])
        self.assertTrue(self.status()['complete'])
        qualification = self.root / 'qualification.json'
        sweep.atomic_json(qualification, {'status': 'pass'})
        self.command([*self.args, '--core', self.root, '--qualification', qualification], code=2)
        status = self.status()
        self.assertFalse(status['complete'])
        self.assertEqual(status['status'], 'failed')
        self.assertIn("KeyError: 'measurements'", status['error'])
