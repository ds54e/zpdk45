# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise shard planning and staging against local Git histories."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'tools/shard_plan.py'
OVERLAY_DIR = 'de' + 'v'
OVERLAY_PREFIX = f'{OVERLAY_DIR}/'
HELPER = f'{OVERLAY_PREFIX}helper.py'
TEST_PACKAGE = f'{OVERLAY_PREFIX}tests'
TEST_MODULE = f'{OVERLAY_DIR}.tests.foo'
GIT_ATTRIBUTES = '.' + 'gitattributes'
INTERNAL_NOTES = 'INTERNAL_NOTES.md'
LOCAL_GUIDE = 'LOCAL_GUIDE.md'
ATTRIBUTES = (
    f'/{OVERLAY_PREFIX} export-ignore\n'
    f'/{INTERNAL_NOTES} export-ignore\n'
    f'/{LOCAL_GUIDE} export-ignore\n'
    f'/{GIT_ATTRIBUTES} export-ignore\n'
    '/private export-ignore\n'
    '*.omit export-ignore\n'
    '"/with space" export-ignore\n'
    '/examples/**/secret?.txt export-ignore\n'
    '/examples/show.omit -export-ignore\n'
)
FILES = {
    GIT_ATTRIBUTES: ATTRIBUTES,
    INTERNAL_NOTES: 'repository notes\n',
    LOCAL_GUIDE: 'additional notes\n',
    'env/tools.lock.json': '{"tool":"pinned"}\n',
    'public.txt': 'public data\n',
    HELPER: 'print("allowed")\n',
    f'{OVERLAY_PREFIX}__init__.py': '',
    f'{TEST_PACKAGE}/__init__.py': '',
    f'{TEST_PACKAGE}/__main__.py': 'print("package")\n',
    f'{TEST_PACKAGE}/foo.py': 'print("module")\n',
    f'{OVERLAY_PREFIX}nested/extra.py': 'print("also allowed")\n',
    f'{OVERLAY_PREFIX}unused.py': 'print("not selected")\n',
    f'{OVERLAY_PREFIX}holdout_eval.py': 'print("reserved")\n',
    'models/fit/foo.py': 'print("reserved")\n',
    'private/file.txt': 'private data\n',
    'with space': 'private data\n',
    'examples/a/skip.omit': 'private data\n',
    'examples/a/secret3.txt': 'private data\n',
    'examples/show.omit': 'public exception\n',
}
RECORD_KEYS = set(
    'key priority tier purpose host frozen_sha archive_sha name dir threads mem_gb hours cmd '
    'input_digest tree_sha tools_lock_sha256 stage shard export_mode dev_paths dev_overlay_sha256 '
    'dev_overlay_archive approval'.split()
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical_digest(value):
    return digest(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii'))


class ShardPlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM='1')
        self.git('init', '--quiet', '--initial-branch=main', '--template=')
        for path, data in FILES.items():
            self.write_repo(path, data)
        (self.repo / HELPER).chmod(0o755)
        (self.repo / OVERLAY_DIR / 'link').symlink_to('helper.py')
        (self.repo / 'public-link').symlink_to('public.txt')
        self.sha = self.commit()
        self.plan_path = self.root / 'plan.json'
        self.out = self.root / 'queue.jsonl'
        self.overlay_dir = self.root / 'overlay'
        self.dest = self.root / 'staged'
        self.work_root = self.root / 'scratch'
        self.plan = {
            'schema_version': 1,
            'frozen_sha': self.sha,
            'stage': 'timing',
            'approval': {'seats': [
                {'seat': 'Astra', 'verdict': 'ACCEPT', 'sha': self.sha, 'record_sha256': 'a' * 64},
                {'seat': 'Beryl', 'verdict': 'ACCEPT', 'sha': self.sha, 'record_path': 'records/accept.json'},
            ]},
            'input_paths': ['public.txt', 'env/tools.lock.json'],
            'shards': [{
                'shard': 'a', 'name': 'timing-a', 'purpose': 'Check timing', 'cmd': 'cat public.txt',
                'threads': 2, 'mem_gb': 4, 'hours': 1,
            }],
        }

    def git(self, *args):
        return subprocess.run(['git', '-C', self.repo, *args], env=self.env,
                              check=True, capture_output=True, text=True).stdout.strip()

    def write_repo(self, path, data):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(data, encoding='utf-8')

    def commit(self):
        self.git('add', '--all')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid',
                 'commit', '--quiet', '-m', 'fixture')
        return self.git('rev-parse', 'HEAD')

    def cli(self, subcommand, *args, code=0, diagnostic=None, module=False):
        entry = ['-m', 'tools.shard_plan'] if module else ['-I', CLI]
        result = subprocess.run([sys.executable, '-S', '-B', *entry, subcommand,
                                 '--repo', self.repo, *args],
                                cwd=ROOT, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        if diagnostic is not None:
            self.assertIn(diagnostic, result.stderr)
        if code == 0:
            self.assertEqual(result.stderr, '')
        else:
            self.assertEqual(result.stdout, '')
        return result

    def compile(self, plan=None, *, extra=(), root=None, code=0, diagnostic=None):
        if plan is None:
            plan = self.plan
        data = plan if isinstance(plan, bytes) else json.dumps(plan).encode('utf-8')
        self.plan_path.write_bytes(data)
        return self.cli('compile', '--plan', self.plan_path, '--out', self.out, '--work-root',
                        self.work_root if root is None else root, *extra, code=code, diagnostic=diagnostic)

    def stage(self, mode='public-export', *, sha=None, extra=(), code=0, diagnostic=None):
        return self.cli('stage', '--sha', self.sha if sha is None else sha,
                        '--dest', self.dest, '--mode', mode, *extra, code=code, diagnostic=diagnostic)

    def overlay_shard(self, plan, dev_paths=None, **changes):
        if dev_paths is None:
            dev_paths = [HELPER]
        plan['shards'][0].update(export_mode='dev-overlay', dev_paths=dev_paths, **changes)

    def refuse_compile(self, plan=None, *, extra=(), root=None, diagnostic):
        snapshot = self.out.read_bytes() if self.out.exists() else None
        self.compile(plan, extra=extra, root=root, code=2, diagnostic=diagnostic)
        self.assertEqual(self.out.read_bytes() if self.out.exists() else None, snapshot)
        self.assertFalse(self.overlay_dir.exists())

    def test_compile_identity_order_idempotence_and_verify(self):
        first = self.plan['shards'][0]
        first.update(parameters={'corner': 'fast', 'ranges': [1, 2]})
        self.plan['shards'].insert(0, dict(first, shard='z', name='timing-z', parameters={}))
        self.compile()
        initial = self.out.read_bytes()
        self.compile()
        self.assertEqual(self.out.read_bytes(), initial)
        self.compile(extra=['--append'])
        self.assertEqual(self.out.read_bytes(), initial)
        self.cli('verify', '--jsonl', self.out, module=True)
        rows = [json.loads(line) for line in initial.splitlines()]
        self.assertEqual([row['shard'] for row in rows], ['a', 'z'])
        for raw, row in zip(reversed(self.plan['shards']), rows):
            with self.subTest(shard=row['shard']):
                tree = self.git('rev-parse', f'{self.sha}^{{tree}}')
                tools_lock = digest(FILES['env/tools.lock.json'].encode())
                identity = {'tree_sha': tree, 'tools_lock_sha256': tools_lock,
                            'input_files': {path: digest(FILES[path].encode()) for path in self.plan['input_paths']},
                            'export_mode': 'public-export', 'dev_overlay_sha256': None,
                            'parameters': raw['parameters']}
                expected = canonical_digest(identity)
                self.assertEqual(row.keys(), RECORD_KEYS)
                self.assertEqual(row['input_digest'], expected)
                self.assertEqual(row['key'], f'p2:timing:{expected[:16]}:{row["shard"]}')
                self.assertEqual(row['frozen_sha'], self.sha)
                self.assertEqual(row['archive_sha'], self.sha)
                self.assertEqual(row['tree_sha'], tree)
                self.assertEqual(row['tools_lock_sha256'], tools_lock)
                self.assertEqual(row['dir'], str(self.work_root / row['name']))
                self.assertEqual((row['priority'], row['tier'], row['host']), (2, 'P2', 'any'))
                self.assertEqual(row['approval'], self.plan['approval'])
                self.assertEqual(row['dev_paths'], [])
                self.assertIsNone(row['dev_overlay_archive'])

    def test_append_retains_existing_lines_and_adds_new_shards(self):
        self.compile()
        record = self.out.read_bytes().strip()
        self.out.write_bytes(b'# queue notes\n\n ' + record)
        self.plan['shards'].append(dict(self.plan['shards'][0], shard='b', name='timing-b'))
        self.compile(extra=['--append'])
        lines = self.out.read_bytes().splitlines()
        self.assertEqual(lines[:3], [b'# queue notes', b'', b' ' + record])
        self.assertEqual(json.loads(lines[3])['shard'], 'b')
        self.cli('verify', '--jsonl', self.out)

    def test_all_priorities_and_legacy_default(self):
        self.compile()
        implicit = self.out.read_bytes()
        shard = self.plan['shards'][0]
        shard['priority'] = 2
        self.compile()
        self.assertEqual(self.out.read_bytes(), implicit)
        self.plan['shards'] = [dict(shard, priority=priority, shard=f'b{priority}', name=f'timing-b{priority}')
                               for priority in range(4)]
        self.compile()
        rows = [json.loads(line) for line in self.out.read_bytes().splitlines()]
        self.assertEqual(len(rows), 4)
        for priority, row in enumerate(rows):
            self.assertEqual((row['priority'], row['tier']), (priority, f'P{priority}'))
            self.assertEqual(row['key'], f'p{priority}:timing:{row["input_digest"][:16]}:b{priority}')
        self.cli('verify', '--jsonl', self.out)

    def test_verify_refuses_invalid_priorities_and_cross_mismatches(self):
        self.plan['shards'][0]['priority'] = 1
        self.compile()
        row = json.loads(self.out.read_bytes())
        for changes, diagnostic in (({'priority': -1}, 'priority'),
                                    ({'priority': 4}, 'priority'),
                                    ({'priority': True}, 'priority'),
                                    ({'tier': 'P2'}, 'tier'),
                                    ({'key': 'p2' + row['key'][2:]}, 'key'),
                                    ({'input_digest': '0' * 64}, 'input_digest')):
            with self.subTest(changes=changes):
                self.out.write_text(json.dumps(dict(row, **changes)), encoding='utf-8')
                self.cli('verify', '--jsonl', self.out, code=2, diagnostic=diagnostic)

    def test_append_and_verify_refuse_cross_priority_duplicate_shards(self):
        self.plan['shards'][0]['priority'] = 1
        self.compile()
        initial = self.out.read_bytes()
        self.compile(extra=['--append'])
        self.assertEqual(self.out.read_bytes(), initial)

        self.plan['shards'][0].update(priority=2, name='timing-renamed')
        self.refuse_compile(extra=['--append'], diagnostic='duplicate logical shard')
        self.compile()
        duplicate = self.out.read_bytes()
        self.assertEqual(json.loads(duplicate)['input_digest'], json.loads(initial)['input_digest'])
        self.out.write_bytes(initial + duplicate)
        self.cli('verify', '--jsonl', self.out, code=2, diagnostic='line 2: duplicate logical shard')

    def test_append_refuses_invalid_existing_records(self):
        self.compile()
        row = json.loads(self.out.read_bytes())
        self.plan['shards'][0].update(shard='b', name='timing-b')
        self.overlay_shard(self.plan)
        for invalid, diagnostic in (({'key': 'unrelated', 'name': 'prior'}, 'missing keys'),
                                    (dict(row, cmd=f'cat {HELPER}'), 'export-ignored')):
            with self.subTest(invalid=invalid):
                self.out.write_bytes(b'# queue notes\n\n' + json.dumps(invalid).encode())
                result = self.cli('verify', '--jsonl', self.out, code=2, diagnostic='line 3:')
                self.assertIn(diagnostic, result.stderr)
                options = ['--append', '--overlay-dir', self.overlay_dir]
                self.refuse_compile(extra=options, diagnostic=result.stderr.removeprefix('verify: ').strip())
                self.refuse_compile(extra=[*options, '--dry-run'], diagnostic='line 3:')

    def test_stage_uses_frozen_tree_and_attributes(self):
        self.write_repo(GIT_ATTRIBUTES, 'public.txt export-ignore\n')
        self.write_repo('public.txt', 'worktree data\n')
        self.write_repo('.git/info/attributes', f'{OVERLAY_PREFIX} -export-ignore\npublic.txt export-ignore\n')
        self.dest.mkdir()
        self.plan['shards'][0]['cmd'] = 'cat public.txt examples/show.omit'
        self.compile()
        self.stage()
        self.assertEqual((self.dest / 'public.txt').read_text(), FILES['public.txt'])
        self.assertEqual((self.dest / 'examples/show.omit').read_text(), FILES['examples/show.omit'])
        self.assertTrue((self.dest / 'public-link').is_symlink())
        self.assertEqual((self.dest / 'public-link').read_text(), FILES['public.txt'])
        for path in (OVERLAY_DIR, INTERNAL_NOTES, LOCAL_GUIDE, GIT_ATTRIBUTES, 'private',
                     'with space', 'examples/a/skip.omit', 'examples/a/secret3.txt', '.staging-receipt.json'):
            self.assertFalse((self.dest / path).exists(), path)

    def test_dev_overlay_archive_staging_and_receipt(self):
        selected = [f'{OVERLAY_PREFIX}nested/extra.py', HELPER]
        self.overlay_shard(self.plan, selected, cmd=f'python ./{HELPER}',
                           required_paths=selected + ['public.txt'])
        args = ['--overlay-dir', self.overlay_dir]
        summary = self.compile(extra=[*args, '--dry-run'])
        self.assertEqual(json.loads(summary.stdout), {'shards': 1, 'added': 1, 'overlays': 1})
        self.assertFalse(self.out.exists())
        self.assertFalse(self.overlay_dir.exists())
        self.compile(extra=args)
        row = json.loads(self.out.read_bytes())
        self.assertEqual(row['dev_paths'], sorted(selected))
        expected = canonical_digest([(name, digest(FILES[name].encode())) for name in sorted(selected)])
        self.assertEqual(row['dev_overlay_sha256'], expected)
        path = self.overlay_dir / f'{expected}.tar.gz'
        self.assertEqual(row['dev_overlay_archive'], str(path))
        initial = path.read_bytes()
        self.assertEqual(initial[4:8], bytes(4))
        path.unlink()
        self.plan['shards'][0]['dev_paths'].reverse()
        self.compile(extra=args)
        self.assertEqual(path.read_bytes(), initial)
        self.cli('verify', '--jsonl', self.out)

        with tarfile.open(path, 'r:gz') as archive:
            self.assertEqual(archive.getnames(), sorted(selected))
            for info in archive:
                self.assertEqual((info.mtime, info.uid, info.gid, info.uname, info.gname), (0, 0, 0, '', ''))
                self.assertEqual(archive.extractfile(info).read(), FILES[info.name].encode())
        self.stage('dev-overlay', extra=['--dev-path', selected[0], '--dev-path', selected[1]])
        staged = sorted(path.relative_to(self.dest).as_posix()
                        for path in (self.dest / OVERLAY_DIR).rglob('*') if path.is_file())
        self.assertEqual(staged, sorted(selected))
        for name in staged:
            self.assertEqual(digest((self.dest / name).read_bytes()), digest(FILES[name].encode()))
        self.assertTrue((self.dest / HELPER).stat().st_mode & 0o100)
        receipt = json.loads((self.dest / '.staging-receipt.json').read_bytes())
        self.assertEqual(receipt, {'frozen_sha': self.sha, 'tree_sha': row['tree_sha'],
                                   'export_mode': 'dev-overlay', 'dev_paths': sorted(selected),
                                   'dev_overlay_sha256': expected})

    def test_invalid_frozen_shas(self):
        self.out.write_bytes(b'keep original\n')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid',
                 'tag', '-a', 'fixture-tag', '-m', 'fixture')
        tag_object = self.git('rev-parse', 'fixture-tag')
        for sha in ('HEAD', 'main', 'fixture-tag', self.sha[:12], '0' * 40, tag_object):
            with self.subTest(sha=sha):
                plan = dict(self.plan, frozen_sha=sha)
                plan['approval'] = copy.deepcopy(self.plan['approval'])
                for seat in plan['approval']['seats']:
                    seat['sha'] = sha
                diagnostic = 'git rev-parse' if sha == '0' * 40 else 'frozen_sha'
                self.refuse_compile(plan, diagnostic=diagnostic)
                self.stage(sha=sha, code=2, diagnostic=diagnostic)
                self.assertFalse(self.dest.exists())

    def test_invalid_approvals(self):
        base = self.plan['approval']['seats']
        seats = [base[:1], [base[0], dict(base[1], seat='astra')],
                 [dict(base[0], verdict='REVISE'), base[1]], [base[0], dict(base[1], verdict='REVISE')],
                 [base[0], dict(base[1], sha='b' * 40)],
                 [base[0], {key: value for key, value in base[1].items() if key != 'record_path'}],
                 [dict(base[0], record_sha256='g' * 64), base[1]]]
        self.out.write_bytes(b'keep original\n')
        for entry in seats:
            with self.subTest(seats=entry):
                self.refuse_compile(dict(self.plan, approval={'seats': entry}), diagnostic='approval')

    def test_approval_seats_cannot_have_surrounding_whitespace(self):
        self.compile()
        row = json.loads(self.out.read_bytes())
        first, second = row['approval']['seats']
        invalid_queue = self.root / 'invalid.jsonl'
        for name in (' Astra', 'Astra ', '\tAstra'):
            with self.subTest(name=name):
                approval = {'seats': [first, dict(second, seat=name)]}
                self.refuse_compile(dict(self.plan, approval=approval), diagnostic='surrounding whitespace')
                invalid_queue.write_text(json.dumps(dict(row, approval=approval)), encoding='utf-8')
                self.cli('verify', '--jsonl', invalid_queue, code=2, diagnostic='line 1: approval seat name')

    def test_heavy_commands(self):
        for cmd in ('tools/heavy run', '/opt/tools/heavy run', './tools/heavy', 'echo ok && heavy make check',
                    'foo; heavy run', "echo x | 'hea'vy run", 'tools/./heavy run'):
            with self.subTest(cmd=cmd):
                self.plan['shards'][0]['cmd'] = cmd
                self.refuse_compile(diagnostic='tools/heavy')

    def test_holdout_references(self):
        holdout_path = f'{OVERLAY_PREFIX}holdout_eval.py'
        for cmd in ('python HoLdOuT', f'cat {holdout_path}', 'python models//./fit/foo.py',
                    f"python {OVERLAY_PREFIX}hol'dout'_eval.py"):
            with self.subTest(cmd=cmd):
                plan = copy.deepcopy(self.plan)
                plan['shards'][0]['cmd'] = cmd
                self.refuse_compile(plan, diagnostic='holdout')
        for field, value in (('required_paths', [f'{OVERLAY_PREFIX}HOLDOUT_eval.py']),
                             ('parameters', {'nested': [{'script': 'models/fit/foo.py'}]}),
                             ('parameters', {'script': 'models/x/../fit/foo.py'}),
                             ('parameters', {'nested': ['script=models/x/../fit/foo.py enabled']}),
                             ('parameters', {'HOLDOUT': True})):
            with self.subTest(field=field, value=value):
                plan = copy.deepcopy(self.plan)
                plan['shards'][0][field] = value
                self.refuse_compile(plan, diagnostic='holdout')
        self.refuse_compile(dict(self.plan, input_paths=['models/fit/foo.py']), diagnostic='holdout')
        self.overlay_shard(self.plan, [holdout_path])
        self.refuse_compile(extra=['--overlay-dir', self.overlay_dir], diagnostic='holdout')
        self.stage('dev-overlay', extra=['--dev-path', holdout_path], code=2, diagnostic='holdout')
        self.assertFalse(self.dest.exists())

    def test_export_ignored_requirements_and_command_paths(self):
        self.plan['shards'][0]['required_paths'] = [HELPER]
        self.refuse_compile(diagnostic='required_paths')
        del self.plan['shards'][0]['required_paths']
        for cmd in (f'python {HELPER}', f'cat ./{INTERNAL_NOTES}', f"cat '{LOCAL_GUIDE}'", f'python --path=./{HELPER}',
                    f'cat {GIT_ATTRIBUTES}', "python d'e'v/helper.py", 'cat private/file.txt',
                    'cat examples/a/skip.omit', 'cat examples/a/secret3.txt', 'cat "with space"',
                    f'cat ../{HELPER}', f'cat {self.work_root}/timing-a/{HELPER}'):
            with self.subTest(cmd=cmd):
                self.plan['shards'][0]['cmd'] = cmd
                self.refuse_compile(diagnostic='export-ignored')

    def test_absolute_device_paths_are_allowed_in_both_modes(self):
        first = self.plan['shards'][0]
        device_root = f'/{OVERLAY_DIR}'
        commands = (f'cat public.txt >{device_root}/null 2>&1', f'cat <{device_root}/null',
                    f'cat public.txt >{device_root}/stderr', f'cat {self.root}/outside.omit')
        self.plan['shards'] = [dict(first, shard=f'{mode}-{i}', name=f'timing-{mode}-{i}', cmd=cmd,
                                    export_mode=mode, dev_paths=[HELPER] if mode == 'dev-overlay' else [])
                               for mode in ('public-export', 'dev-overlay') for i, cmd in enumerate(commands)]
        self.compile(extra=['--overlay-dir', self.overlay_dir])
        self.cli('verify', '--jsonl', self.out)

    def test_shell_variable_paths_obey_export_rules(self):
        self.compile()
        row = json.loads(self.out.read_bytes())
        invalid_queue = self.root / 'invalid.jsonl'
        for cmd in (f'cat "$PWD/{HELPER}"', f'cat "${{PWD}}/{HELPER}"', f'cat "${{PWD}}//./{HELPER}"'):
            with self.subTest(cmd=cmd):
                self.plan['shards'][0]['cmd'] = cmd
                self.refuse_compile(diagnostic='export-ignored')
                invalid_queue.write_text(json.dumps(dict(row, cmd=cmd)), encoding='utf-8')
                self.cli('verify', '--jsonl', invalid_queue, code=2, diagnostic='line 1: cmd references export-ignored')
        self.overlay_shard(self.plan)
        self.compile(extra=['--overlay-dir', self.overlay_dir])
        self.cli('verify', '--jsonl', self.out)

    def test_python_modules_obey_frozen_export_rules(self):
        self.plan['shards'][0]['cmd'] = f'python3 -m unittest && python3 - -m {TEST_MODULE}'
        self.compile()
        self.cli('verify', '--jsonl', self.out)
        row = json.loads(self.out.read_bytes())
        invalid_queue = self.root / 'invalid.jsonl'
        for cmd in (f'python3 -m {TEST_MODULE}', f'python3.12 -I -W ignore -m {TEST_MODULE}',
                    f'python3 -Im{TEST_MODULE}', f'python3 -m {OVERLAY_DIR}.tests',
                    f"sh -c 'python3 -m {TEST_MODULE}'"):
            with self.subTest(cmd=cmd):
                self.plan['shards'][0]['cmd'] = cmd
                self.refuse_compile(diagnostic='export-ignored')
                invalid_queue.write_text('# queue notes\n' + json.dumps(dict(row, cmd=cmd)), encoding='utf-8')
                self.cli('verify', '--jsonl', invalid_queue, code=2, diagnostic='line 2: cmd references export-ignored')

        selected = [f'{TEST_PACKAGE}/__init__.py', f'{TEST_PACKAGE}/foo.py']
        self.overlay_shard(self.plan, selected, cmd=f'python3 -m {TEST_MODULE}')
        options = ['--overlay-dir', self.overlay_dir]
        self.refuse_compile(extra=options, diagnostic=f'{OVERLAY_PREFIX}__init__.py')
        self.plan['shards'][0]['dev_paths'].append(f'{OVERLAY_PREFIX}__init__.py')
        self.compile(extra=options)
        self.cli('verify', '--jsonl', self.out)

    def test_unittest_selectors_and_redirected_python_obey_frozen_export_rules(self):
        device = f'/{OVERLAY_DIR}/null'
        shard = self.plan['shards'][0]
        for cmd in (f'python3 >{device} -m unittest -k {TEST_MODULE}',
                    f'python3 2 >{device} -m {TEST_MODULE}',
                    f"python3 '>' -m {TEST_MODULE}"):
            with self.subTest(public=cmd):
                shard['cmd'] = cmd
                self.compile()
                self.cli('verify', '--jsonl', self.out)
        row = json.loads(self.out.read_bytes())
        invalid_queue = self.root / 'invalid.jsonl'
        commands = (
            f'python3 -m unittest {TEST_MODULE}',
            f'python3 -m unittest -v {TEST_MODULE}.Example',
            f'python3 -m unittest public_module {TEST_MODULE}.Example.test_run',
            f'python3 2>{device} -m {TEST_MODULE}',
            f'python3 <{device} -I 2>&1 -m {TEST_MODULE}',
            f'sh -c "python3 2> {device} -m unittest {TEST_MODULE}.Example.test_run"',
        )
        options = ['--overlay-dir', self.overlay_dir]
        for cmd in commands:
            with self.subTest(blocked=cmd):
                shard['cmd'] = cmd
                self.refuse_compile(extra=options, diagnostic='export-ignored')
                invalid_queue.write_text('# queue notes\n\n' + json.dumps(dict(row, cmd=cmd)), encoding='utf-8')
                self.cli('verify', '--jsonl', invalid_queue, code=2, diagnostic='line 3: cmd references export-ignored')

        selected = [f'{OVERLAY_PREFIX}__init__.py', f'{TEST_PACKAGE}/__init__.py', f'{TEST_PACKAGE}/foo.py']
        self.overlay_shard(self.plan, selected)
        for cmd in (commands[3], commands[-1]):
            with self.subTest(overlay=cmd):
                shard['cmd'] = cmd
                self.compile(extra=options)
                self.cli('verify', '--jsonl', self.out)

    def test_unittest_discovery_starts_obey_frozen_export_rules(self):
        package = TEST_PACKAGE.replace('/', '.')
        self.write_repo(GIT_ATTRIBUTES, '')
        shard = self.plan['shards'][0]
        for args in ('-s .', f'-p {package} -k {package} -- examples'):
            with self.subTest(public=args):
                shard['cmd'] = f'python3 -m unittest discover {args}'
                self.compile()
                self.cli('verify', '--jsonl', self.out)
        row = json.loads(self.out.read_bytes())
        invalid_queue = self.root / 'invalid.jsonl'
        for start in (TEST_PACKAGE, package):
            spellings = (
                f'-s {start}', f'--start-directory {start}', f'--start-directory={start}',
                f'-s{start}', f'-vs{start}', f'--start={start}', f'-p test_foo.py -- {start}',
                start,
            )
            for args in spellings:
                with self.subTest(blocked=args):
                    cmd = f'python3 -m unittest discover {args}'
                    shard['cmd'] = cmd
                    self.refuse_compile(diagnostic='export-ignored')
                    invalid_queue.write_text('# queue notes\n\n' + json.dumps(dict(row, cmd=cmd)), encoding='utf-8')
                    self.cli('verify', '--jsonl', invalid_queue, code=2,
                             diagnostic='line 3: cmd references export-ignored')

        selected = [f'{OVERLAY_PREFIX}__init__.py', f'{TEST_PACKAGE}/__init__.py']
        self.overlay_shard(self.plan, selected, cmd=f'python3 -m unittest discover -s {package}')
        self.compile(extra=['--overlay-dir', self.overlay_dir])
        self.cli('verify', '--jsonl', self.out)

    def test_invalid_overlay_paths_and_size(self):
        large_path = f'{OVERLAY_PREFIX}large'
        self.write_repo(large_path, 'x' * (2 * 1024 * 1024))
        sha = self.commit()
        self.plan['frozen_sha'] = sha
        for seat in self.plan['approval']['seats']:
            seat['sha'] = sha
        for values, diagnostic in ((['public.txt'], f'under {OVERLAY_PREFIX}'),
                                   ([f'{OVERLAY_PREFIX}../public.txt'], 'relative POSIX'),
                                   ([f'{OVERLAY_PREFIX}missing.py'], 'regular blob'),
                                   ([f'{OVERLAY_PREFIX}link'], 'regular blob'),
                                   ([large_path, HELPER], '2 MiB'), ([], 'non-empty')):
            with self.subTest(paths=values):
                self.overlay_shard(self.plan, values)
                self.refuse_compile(extra=['--overlay-dir', self.overlay_dir], diagnostic=diagnostic)
                options = [item for name in values for item in ('--dev-path', name)]
                self.stage('dev-overlay', sha=sha, extra=options, code=2, diagnostic=diagnostic)
                self.assertFalse(self.dest.exists())

    def test_overlay_requires_directory_and_explicit_paths(self):
        self.overlay_shard(self.plan)
        self.refuse_compile(diagnostic='--overlay-dir')
        unused_path = f'{OVERLAY_PREFIX}unused.py'
        self.plan['shards'][0]['required_paths'] = [unused_path]
        self.refuse_compile(extra=['--overlay-dir', self.overlay_dir], diagnostic='export-ignored')
        self.plan['shards'][0]['required_paths'] = []
        self.plan['shards'][0]['cmd'] = f'python ./{unused_path}'
        self.refuse_compile(extra=['--overlay-dir', self.overlay_dir], diagnostic='export-ignored')
        self.plan['shards'][0]['export_mode'] = 'public-export'
        self.refuse_compile(diagnostic='public-export does not allow dev_paths')

    def test_export_guard_checks_all_shards_before_writing(self):
        self.overlay_shard(self.plan)
        self.plan['shards'].append(dict(self.plan['shards'][0], shard='b', name='timing-b',
                                        export_mode='public-export', cmd=f'cat {INTERNAL_NOTES}', dev_paths=[]))
        self.out.write_bytes(b'keep original\n')
        self.refuse_compile(extra=['--overlay-dir', self.overlay_dir], diagnostic='export-ignored')

    def test_strict_queue_values_and_work_root(self):
        self.out.write_bytes(b'keep original\n')
        for field, value in (('name', 'a' * 42), ('name', 'Upper'), ('name', 'under_score'),
                             ('hours', 25), ('hours', 0), ('threads', True), ('mem_gb', 0), ('mem_gb', 257),
                             ('cmd', 'echo a\necho b'), ('cmd', 'echo a\0b'), ('cmd', 'echo a\rb'),
                             ('priority', -1), ('priority', 4), ('priority', True),
                             ('host', 'Bad_Host'), ('purpose', '  ')):
            with self.subTest(field=field, value=value):
                plan = copy.deepcopy(self.plan)
                plan['shards'][0][field] = value
                self.refuse_compile(plan, diagnostic=field)
        for work_root in ('relative', self.root / 'a/../b', self.root / 'two words', self.root / 'control\x7f'):
            with self.subTest(root=work_root):
                self.refuse_compile(root=work_root, diagnostic='--work-root')

    def test_invalid_plan_json_and_input_paths(self):
        encoded = json.dumps(self.plan).encode()
        self.out.write_bytes(b'keep original\n')
        for value, diagnostic in ((b' ' * (1024 * 1024 + 1), '1 MiB'),
                                  (encoded + b'\xff', 'utf-8'),
                                  (b'{"schema_version":1,' + encoded[1:], 'duplicate JSON key'),
                                  (dict(self.plan, schema_version=True), 'schema_version'),
                                  (dict(self.plan, unexpected=1), 'unknown keys'),
                                  (dict(self.plan, input_paths=[]), 'non-empty'),
                                  (dict(self.plan, input_paths=['public.txt', 'public.txt']), 'duplicate paths'),
                                  (dict(self.plan, input_paths=[f'{OVERLAY_PREFIX}link']), 'regular blob'),
                                  (dict(self.plan, input_paths=['missing']), 'regular blob')):
            with self.subTest(diagnostic=diagnostic):
                self.refuse_compile(value, diagnostic=diagnostic)
        for number in ('NaN', 'Infinity', '-Infinity', '1e400'):
            with self.subTest(number=number):
                self.refuse_compile(encoded.replace(b'"shards": [{', b'"shards": [{"parameters":{"n":'
                                                     + number.encode() + b'},'), diagnostic='non-finite')
        self.plan['shards'][0]['parameters'] = {'deep': []}
        root = self.plan['shards'][0]['parameters']['deep']
        for _ in range(24):
            root.append([])
            root = root[0]
        self.refuse_compile(diagnostic='24 levels')

    def test_append_key_name_conflicts_and_in_plan_duplicates(self):
        self.compile()
        initial = self.out.read_bytes()
        for field, value, diagnostic in (('cmd', 'cat env/tools.lock.json', 'different record'),
                                         ('shard', 'b', 'different key')):
            with self.subTest(field=field):
                plan = copy.deepcopy(self.plan)
                plan['shards'][0][field] = value
                self.refuse_compile(plan, extra=['--append'], diagnostic=diagnostic)
                self.refuse_compile(plan, extra=['--append', '--dry-run'], diagnostic=diagnostic)
        first = self.plan['shards'][0]
        for duplicate in (dict(first, name='timing-b'), dict(first, shard='b')):
            with self.subTest(duplicate=duplicate):
                self.refuse_compile(dict(self.plan, shards=[first, duplicate]), diagnostic='duplicate shard or name')
        self.assertEqual(self.out.read_bytes(), initial)

    def test_stage_refuses_existing_destinations_and_public_overlay(self):
        self.dest.mkdir()
        marker = self.dest / 'marker'
        marker.write_bytes(b'original')
        self.stage(code=2, diagnostic='empty directory')
        self.assertEqual(list(self.dest.iterdir()), [marker])
        self.assertEqual(marker.read_bytes(), b'original')
        marker.unlink()
        self.dest.rmdir()
        self.stage(extra=['--dev-path', HELPER], code=2, diagnostic='public-export')
        self.assertFalse(self.dest.exists())
        self.dest.symlink_to(self.repo, target_is_directory=True)
        self.stage(code=2, diagnostic='symlink')
        self.assertEqual(self.dest.readlink(), self.repo)

    def test_stage_refuses_link_escaping_archive(self):
        (self.repo / 'examples/to-root').symlink_to('..')
        for target in ('../outside', str(self.repo / 'public.txt'), '../tree/public.txt',
                       'examples/to-root/../tree/public.txt'):
            with self.subTest(target=target):
                link = self.repo / 'escape'
                link.symlink_to(target)
                sha = self.commit()
                self.dest.mkdir(exist_ok=True)
                self.stage(sha=sha, code=2, diagnostic='unsafe archive symlink')
                self.assertEqual(list(self.dest.iterdir()), [])
                self.assertEqual(list(self.root.glob('.shard-stage-*')), [])
                link.unlink()

    def test_verify_line_numbers_and_frozen_consistency(self):
        self.compile()
        row = json.loads(self.out.read_bytes())
        for changes, diagnostic in (({'cmd': 'tools/heavy test'}, 'tools/heavy'),
                                    ({'cmd': 'cat forbidden/HOLDOUT'}, 'holdout'),
                                    ({'cmd': f'python {HELPER}'}, 'export-ignored'),
                                    ({'archive_sha': '0' * 40}, 'archive_sha'),
                                    ({'approval': {'seats': []}}, 'approval'),
                                    ({'input_digest': 'z' * 64}, 'input_digest'),
                                    ({'tree_sha': '0' * 40}, 'tree_sha'),
                                    ({'dev_paths': [HELPER]}, 'public-export'),
                                    ({'threads': True}, 'threads')):
            with self.subTest(changes=changes):
                self.out.write_text('\n# comment\n' + json.dumps(dict(row, **changes)), encoding='utf-8')
                result = self.cli('verify', '--jsonl', self.out, code=2, diagnostic='line 3:')
                self.assertIn(diagnostic, result.stderr)
        encoded = json.dumps(row).encode()
        self.out.write_bytes(encoded + b'\n' + encoded + b'\n')
        self.cli('verify', '--jsonl', self.out, code=2, diagnostic='line 2: duplicate')
        for invalid in (b'false', b'{broken', b'\xff'):
            with self.subTest(invalid=invalid):
                self.out.write_bytes(b'# comment\n' + invalid)
                self.cli('verify', '--jsonl', self.out, code=2, diagnostic='line 2:')
