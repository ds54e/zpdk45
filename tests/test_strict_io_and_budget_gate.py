#
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
#
"""Exercise strict I/O and budget accounting with deliberate failures."""
import errno
import io
import os
from pathlib import Path
import stat
import struct
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from tools import code_budget_gate, strict_io

ROOT = Path(__file__).absolute().parents[1]

class JsonTests(unittest.TestCase):
    def test_strict_json_refuses_invalid_input(self):
        for raw in (b'{"outer":{"key":1,"key":2}}', b'NaN', b'Infinity', b'-Infinity', b'1e999', b'-1e999',
                    b'[' * 1000 + b'0' + b']' * 1000, b'"\xff"', b'{"key":}'):
            with self.subTest(raw=raw[:40]), self.assertRaisesRegex(ValueError, 'receipt: invalid JSON'):
                strict_io.parse_strict_json(raw, 'receipt')
    def test_canonical_json_round_trip(self):
        value = {'z': [True, 1, None], 'a': 'α', 'float': -0.5}
        raw = strict_io.canonical_json(value)
        self.assertEqual(raw, b'{"a":"\\u03b1","float":-0.5,"z":[true,1,null]}\n')
        self.assertEqual(strict_io.parse_strict_json(raw, 'receipt'), value)
        self.assertRaises(ValueError, strict_io.canonical_json, {'value': float('nan')})
    def test_require_int_checks_type_and_inclusive_bounds(self):
        for invalid in (False, True, 2.0, '2', 0, 4):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'count'):
                strict_io.require_int(invalid, 'count', minimum=1, maximum=3)
        self.assertEqual([strict_io.require_int(n, 'count', minimum=1, maximum=3) for n in (1, 2, 3)], [1, 2, 3])
class ScratchTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

class FilesystemTests(ScratchTest):
    def directory_fd(self):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        return fd
    def test_safe_path_checks_both_spellings_and_resolution(self):
        leaf = self.write('folder/data', b'data')
        folder = leaf.parent
        self.assertEqual(strict_io.safe_path(folder / '..' / 'folder' / 'data'), leaf)
        self.assertEqual(strict_io.safe_path(folder / 'new' / 'data', allow_missing=True), folder / 'new' / 'data')
        self.assertRaises(FileNotFoundError, strict_io.safe_path, folder / 'new')
        with mock.patch.object(Path, 'resolve', return_value=folder), self.assertRaisesRegex(ValueError, 'resolved spelling'):
            strict_io.safe_path(leaf)
    def test_safe_path_refuses_symlinks_even_when_normalized_away(self):
        leaf = self.write('folder/data', b'')
        for name, target in (('parent-link', leaf.parent), ('leaf-link', leaf), ('dangling', leaf.parent / 'missing')):
            (self.root / name).symlink_to(target)
        for path in map(self.root.joinpath, ('parent-link/data', 'leaf-link', 'dangling', 'parent-link/../folder/data')):
            for allow_missing in (False, True):
                with self.subTest(path=path, allow_missing=allow_missing), self.assertRaises(ValueError):
                    strict_io.safe_path(path, allow_missing=allow_missing)
    def test_private_parent_checks_modes_and_overflow_owner(self):
        fd = self.directory_fd()
        strict_io.private_parent(fd)
        for mode in (0o777, 0o555):
            os.fchmod(fd, mode)
            with self.subTest(mode=oct(mode)), self.assertRaises(ValueError):
                strict_io.private_parent(fd)
        overflow = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=65534, st_gid=65534)
        with (mock.patch.object(os, 'fstat', return_value=overflow),
              mock.patch.object(os, 'geteuid', return_value=65534), self.assertRaises(ValueError)):
            strict_io.private_parent(fd)
    def test_group_write_requires_private_group(self):
        info = SimpleNamespace(st_mode=stat.S_IFDIR | 0o775, st_uid=123, st_gid=456)
        user, peer = (SimpleNamespace(pw_name=name, pw_gid=456) for name in ('user', 'peer'))
        with (mock.patch.object(os, 'fstat', return_value=info), mock.patch.object(os, 'geteuid', return_value=123),
              mock.patch.object(os, 'getxattr', side_effect=OSError(errno.ENODATA, 'absent')),
              mock.patch.object(strict_io.pwd, 'getpwuid', return_value=user),
              mock.patch.object(strict_io.grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=[])),
              mock.patch.object(strict_io.pwd, 'getpwall', return_value=[user]) as members):
            strict_io.private_parent(0)
            members.return_value = [user, peer]
            self.assertRaisesRegex(ValueError, 'group', strict_io.private_parent, 0)
            info.st_gid = info.st_uid
            strict_io.private_parent(0)
    def test_access_and_default_acls(self):
        def acl(*entries):
            return struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in entries)
        unspecified = 0xffffffff
        valid = acl((1, 7, unspecified), (4, 0, unspecified), (32, 0, unspecified))
        named = acl((1, 7, unspecified), (2, 2, 123), (4, 0, unspecified), (16, 2, unspecified), (32, 0, unspecified))
        shared_default = acl((1, 7, unspecified), (4, 0, unspecified), (32, 2, unspecified))
        fd = self.directory_fd()
        absent = OSError(errno.ENODATA, 'absent')
        for side_effect in ((named, absent), (absent, named), (absent, shared_default), (valid[:-1], absent),
                            *(OSError(code, 'unavailable') for code in (errno.ENOSYS, errno.EACCES, errno.EIO))):
            with self.subTest(side_effect=side_effect), mock.patch.object(os, 'getxattr', side_effect=side_effect):
                self.assertRaises(ValueError, strict_io.private_parent, fd)
        with mock.patch.object(os, 'getxattr', side_effect=[valid, valid]) as getxattr:
            strict_io.private_parent(fd)
        self.assertEqual(getxattr.call_args_list, [mock.call(fd, 'system.posix_acl_access'),
                                                  mock.call(fd, 'system.posix_acl_default')])
    def test_publish_directory_is_atomic_and_refuses_existing_target(self):
        staged, out = self.write('stage/new', b'').parent, self.root / 'out'
        out.mkdir()
        fd = self.directory_fd()
        self.assertRaises(FileExistsError, strict_io.atomic_publish_dir, fd, staged.name, out.name)
        self.assertEqual(list(out.iterdir()), [])
        self.assertRaises(ValueError, strict_io.atomic_publish_dir, fd, staged.name, '../escaped')
        (self.root / 'staged-link').symlink_to(staged)
        self.assertRaises(ValueError, strict_io.atomic_publish_dir, fd, 'staged-link', 'published')
        strict_io.atomic_publish_dir(fd, staged.name, 'published')
        self.assertEqual(((self.root / 'published' / 'new').is_file(), staged.exists()), (True, False))
    def test_atomic_file_write_replace_and_cleanup(self):
        parent = self.root / 'parent'
        parent.mkdir(mode=0o700)
        self.root.chmod(0o300)
        self.addCleanup(self.root.chmod, 0o700)
        output = parent / 'output'
        strict_io.atomic_write_file(output, b'first')
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        with mock.patch.object(os, 'replace', side_effect=OSError(errno.EIO, 'failed')), self.assertRaises(OSError):
            strict_io.atomic_write_file(output, b'failed')
        self.assertEqual((list(parent.iterdir()), output.read_bytes()), ([output], b'first'))
        strict_io.atomic_write_file(output, b'second')
        (self.root / 'link').symlink_to(output)
        self.assertRaises(ValueError, strict_io.atomic_write_file, self.root / 'link', b'changed')
        self.assertEqual(output.read_bytes(), b'second')
    def test_tree_digest_binds_relative_names_and_bytes(self):
        for folder, order in (('first', 'ab'), ('second', 'ba')):
            for name in order:
                self.write(f'{folder}/{name}', name.encode())
        first, second = self.root / 'first', self.root / 'second'
        digest = strict_io.sha256_tree(first)
        self.assertRegex(digest, r'^[0-9a-f]{64}$')
        self.assertEqual(strict_io.sha256_tree(second), digest)
        (second / 'a').rename(second / 'c')
        self.assertNotEqual(strict_io.sha256_tree(second), digest)
        (first / 'b').write_bytes(b'changed')
        self.assertNotEqual(strict_io.sha256_tree(first), digest)
        (second / 'link').symlink_to(first / 'a')
        self.assertRaises(ValueError, strict_io.sha256_tree, second)
    def test_ast_audit_checks_io_and_status(self):
        decoder = ' import loads as decode\n'
        reader = 'def read():\n    return decode(receipt_bytes)\n'
        run = 'result = subprocess.run(command)\n'
        saved = 'def status():\n    ' + run + '    '
        tried = 'try:\n    ' + run + 'except subprocess.TimeoutExpired: raise\n'
        parsed = 'def run(cmd):\n    try:\n        proc = subprocess.run(cmd, check=False, capture_output=True)\n'
        decode = 'from json import loads as decode\n'
        gather = 'base = out / {!r}\nrows = {{p.stem: json.loads(p.read_bytes()) for d in [base] for p in d.glob("*.json")}}'
        zipped = decode + 'def f(telemetry, receipt_ids): return {{key: decode(raw) for key, raw in zip({}, {})}}'
        observe = 'def assess(code, out): return {"ok": code == 0, "has_output": bool(out)}\n'
        use_field = saved + 'observed = assess(result.returncode, result.stdout)\n    return observed[{}]'
        for expected, source in (
            (':2:17: use parse_strict_json', gather.format('receipts')), (None, gather.format('telemetry')),
            ('use parse_strict_json', decode + 'BASE = Path("receipts")\ndef f(): return [decode(p.read_bytes()) for p in BASE.glob("*.json")]'),
            ('use parse_strict_json', zipped.format('telemetry', 'receipt_ids')), (None, zipped.format('receipt_ids', 'telemetry')),
            *((None, tried + check) for check in ('if result.returncode: raise ValueError', 'else: result.check_returncode()')),
            ('returncode', tried + 'result = None'),
            *((expected, parsed + body + '    return proc.returncode') for expected, body in (
                ('returncode', '        count = int(proc.stdout)\n    except ValueError: return 0\n'),
                (None, '    except subprocess.TimeoutExpired: raise\n'))),
            (None, observe + use_field.format('"ok"')), ('returncode', observe + use_field.format('"has_output"')),
            ('returncode', 'def helper(code, out): return bool(out)\n' + saved
                + 'res = helper(result.returncode, result.stdout)\n    return res'),
            (None, 'def assess(status): return {"errors": bool(status)}\n' + run
                + 'obs = assess(status=result.returncode)\nif obs["errors"]: raise ValueError'),
            *((expected, 'def assess(proc): return proc.returncode != 0\n' + run + sink) for expected, sink in (
                (None, 'errs = assess(result)\nassert not errs'), ('returncode', 'errs = assess(result)\nlog(errs)'),
                ('returncode', 'log(result.returncode)'), ('returncode', 'assess(result)'))),
            *(('use parse_strict_json', source) for source in (
                'raw = receipt_path.read_bytes()\njson.loads(raw)', 'from json import loads as decode\nkit = decode(payload)',
                'raw = (d / "manifest.json").read_bytes()\ntry: json.loads(raw)\nexcept ValueError: raise',
                'raw = receipt_path.read_bytes()\nif enabled:\n    payload = raw\n    json.loads(payload)',
                'with open("receipt.json") as f:\n    json.loads(f.read())',
                'for line in open("receipts.jsonl"):\n    json.loads(line)',
                'from json import loads\nif enabled: raw = d.joinpath("manifest.json").read_bytes()\n'
                'else: raw = fallback\nloads(raw)')),
            (':3:5: use parse_strict_json', 'def first():\n    from json import loads as decode\n    decode(receipt_bytes)\n'
                'def second():\n    from tomllib import loads as decode\n    decode(receipt_bytes)'),
            (':2:1: use parse_strict_json', f'from json{decoder}decode(receipt_bytes)\nfrom tomllib{decoder}decode(receipt_bytes)'),
            (':4:1: use parse_strict_json', f'from tomllib{decoder}decode(receipt_bytes)\nfrom json{decoder}decode(receipt_bytes)'),
            (':2:12: use parse_strict_json', f'{reader}from json{decoder}read()'),
            *((':3:12: use parse_strict_json', f'from {first}{decoder}{reader}read()\nfrom {second}{decoder}read()')
              for first, second in (('json', 'tomllib'), ('tomllib', 'json'))),
            *((':5:1: use parse_strict_json', f'if enabled:\n    from {first}{decoder}else:\n    from {second}{decoder}'
                'decode(manifest_bytes)') for first, second in (('json', 'tomllib'), ('tomllib', 'json'))),
            *(('broad exceptions with pass', f'try: read()\nexcept {kind}: pass')
              for kind in ('Exception', 'BaseException', '(ValueError, BaseException)')),
            *(('returncode', f'subprocess.run({args})') for args in ('command, check=False', 'command')),
            ('returncode', 'from subprocess import run as start\nresult = start(command)\nresult.returncode'),
            *(('returncode', source) for source in ('rc = subprocess.run(command).returncode\nrc',
                run + 'if enabled: result.check_returncode()\nelse: read()', run + 'if (result.returncode if verbose else 0): report()',
                saved + 'rc = result.returncode\n    return 0', saved + 'rc = result.returncode\n    rc = 0\n    return rc',
                saved + 'return [result.returncode for item in ()]', 'with context():\n    ' + run,
                saved + 'return (result.returncode for item in items)', saved + 'return lambda: result.returncode',
                'def status(result):\n    if enabled:\n        ' + run + '        return\n    result.check_returncode()')),
            *(('returncode', run + f'if {left} result.returncode: report()') for left in ('verbose and', 'verbose or', '1 < 0 <')),
        ):
            with self.subTest(source=source):
                diagnostics = strict_io.strict_io_ast_audit([self.write('sample.py', source.encode())])
                self.assertEqual(len(diagnostics), int(expected is not None), diagnostics)
                self.assertIn(expected or '', ''.join(diagnostics))
    def test_ast_audit_accepts_checked_calls_and_new_modules(self):
        path = self.write('sample.py', b'import subprocess as sp\nfrom json import loads as decode\n'
            b'if enabled: raw = online_telemetry()\nelse: raw = offline_telemetry()\ndecode(raw)\n'
            b'try: read()\nexcept FileNotFoundError: pass\noutcome = sp.run(command, check=False)\n'
            b'if enabled: report() if outcome.returncode else read()\nelif outcome.returncode and verbose: report()\n'
            b'outcome = sp.run(command)\nif (outcome.returncode if enabled else outcome.returncode): report()\n'
            b'rc = sp.run(command).returncode\nif rc != 0: report()\n'
            b'def status(): return sp.run(command).returncode if enabled else 0\n'
            b'def copy_status():\n    outcome = sp.run(command)\n    rc = outcome.returncode\n    return rc\n'
            b'def eager_status():\n    outcome = sp.run(command)\n    return (item for item in range(outcome.returncode))\n'
            b'def list_status():\n    outcome = sp.run(command)\n    return [item for item in range(outcome.returncode)]\n'
            b'with context():\n    outcome = sp.run(command)\noutcome.check_returncode()\n'
            b'outcome = sp.run(command)\nif 0 < outcome.returncode < limit: report()\n'
            b'if enabled: outcome = sp.run(command)\nelse: outcome = sp.run(command)\noutcome.check_returncode()\n'
            b'def read_manifest(): return decode(manifest_bytes)\nfrom tomllib import loads as decode\nread_manifest()\n'
            b'def read_early(): return decode(manifest_bytes)\nread_early()\nfrom json import loads as decode\n'
            b'sp.run(command, check=False).check_returncode()\nsp.run(command, check=True)\n')
        self.assertEqual(strict_io.strict_io_ast_audit([path, ROOT / 'tools/strict_io.py', ROOT / 'tools/code_budget_gate.py']), [])

class BudgetTests(ScratchTest):
    def test_moving_5000_lines_to_json_preserves_budget(self):
        original = self.write('tests/contracts.py', b'[\n' + b'0,\n' * 4997 + b'0\n]\n')
        self.write('generators/main.py', b'# product\n' * 3000)
        before = code_budget_gate.budget_report(self.root)
        original.rename(original.with_suffix('.json'))
        self.assertEqual(before['verif_loc'], 5000)
        self.assertEqual(code_budget_gate.budget_report(self.root), before)
    def test_scopes_and_frozen_reference(self):
        for folder in code_budget_gate.PRODUCT_DIRS:
            self.write(f'{folder}/nested/source.py', b'# first\r\n\r\n# last')
            self.write(f'{folder}/ignored.json', b'{}\n')
        for name, data in (('tools/v99.py', b'# one\n# two\n'), ('tools/nested/version.py', b'# counted\n'),
                           (Path('de' + 'v') / 'ignored.py', b'# ignored\n'), ('tests/ignored.txt', b'ignored\n')):
            self.write(name, data)
        for name in ('data.py', 'data.json', 'data.toml', 'data.yaml', 'data.yml',
                     'build/ignored.py', '__pycache__/ignored.py', '.git/ignored.py'):
            self.write(f'checks/nested/{name}', b'\n')
        frozen = self.write('tests/cell_physical_bytes.json', (ROOT / 'tests/cell_physical_bytes.json').read_bytes())
        report = code_budget_gate.budget_report(self.root)
        self.assertEqual((report['verif_loc'], report['prod_loc'], report['per_dir_loc']['tools']), (5, 22, 4))
        self.assertEqual((report['unpromoted_v_tools'], report['ratio']), ({'count': 1, 'loc': 2}, 5 / 22))
        frozen.write_bytes(b'{}\n')
        self.assertEqual(code_budget_gate.budget_report(self.root)['verif_loc'], 6)
    def test_budget_refuses_symlink_directories_and_special_files(self):
        source = self.write('other/source.py', b'\n')
        for folder in ('tests', 'generators'):
            link = self.root / folder / 'nested'
            link.parent.mkdir()
            link.symlink_to(source.parent, target_is_directory=True)
            with self.subTest(folder=folder), self.assertRaisesRegex(ValueError, 'Symlink'):
                code_budget_gate.budget_report(self.root)
            link.unlink()
        os.mkfifo(self.root / 'tests/pipe.py')
        self.assertRaisesRegex(ValueError, 'regular file', code_budget_gate.budget_report, self.root)
    def test_git_budget_uses_only_tracked_paths_and_rejects_replaced_ancestors(self):
        subprocess.run(['git', 'init', '-q'], cwd=self.root, check=True)
        self.write('.gitignore', b'generators/build/\n')
        tracked = self.write('tests/nested/contract.py', b'\n' * 2)
        self.write('generators/main.py', b'\n' * 4)
        subprocess.run(['git', 'add', '--', 'tests', 'generators'], cwd=self.root, check=True)
        for name in ('generators/build/generated.py', 'tests/untracked.py'):
            self.write(name, b'\n' * 20)
        report = code_budget_gate.budget_report(self.root)
        self.assertEqual((report['verif_loc'], report['prod_loc']), (2, 4))
        moved = tracked.parent.rename(self.root / 'moved')
        tracked.parent.symlink_to(moved, target_is_directory=True)
        self.assertRaisesRegex(ValueError, 'Symlink', code_budget_gate.budget_report, self.root)
    def test_exact_limits_and_cli_exit_codes(self):
        for number in range(3):
            self.write(f'tools/v{number}.py', b'\n')
        for prod, verif, stage0, v40 in ((0, 0, 'fail', 'fail'), (50, 90, 'pass', 'fail'),
            (50, 91, 'fail', 'fail'), (110_000, 165_001, 'fail', 'fail'), (110_000, 165_000, 'pass', 'pass')):
            self.write('tools/budgeted.py', b'\n' * prod)
            self.write('tests/contract.py', b'\n' * verif)
            with self.subTest(prod=prod, verif=verif):
                self.assertEqual(code_budget_gate.budget_report(self.root)['status'],
                                 {'stage0': stage0, 'v40': v40, 'v50': 'fail', 'v55': 'fail'})
        self.write('tools/v3.py', b'')
        too_many_tools = code_budget_gate.budget_report(self.root)
        self.assertEqual(too_many_tools['status'], {'stage0': 'pass', 'v40': 'fail', 'v50': 'fail', 'v55': 'fail'})
        stage0, v40 = ['--enforce', '--stage', 'stage0'], ['--enforce', '--stage', 'v40']
        v55 = ['--enforce', '--stage', 'v55']
        for args, result in ((['--report'], 0), (stage0, 0), (v40, 1), (v55, 1)):
            output = io.BytesIO()
            with (mock.patch.object(code_budget_gate, 'budget_report', return_value=too_many_tools),
                  mock.patch.object(code_budget_gate.sys, 'stdout', SimpleNamespace(buffer=output))):
                self.assertEqual(code_budget_gate.main(args), result)
            self.assertEqual(output.getvalue(), strict_io.canonical_json(too_many_tools))


class RelativePathAndNoopHandlerTests(ScratchTest):
    def test_open_directory_accepts_relative_paths_but_refuses_symlinks(self):
        (self.root / 'sub_dir').mkdir()
        (self.root / 'link').symlink_to(self.root / 'sub_dir')
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.root)
        for relative in (Path('sub_dir'), Path('.')):
            with self.subTest(path=relative), strict_io._open_directory(relative) as fd:
                self.assertEqual(os.fstat(fd).st_ino, os.stat(relative).st_ino)
        for relative in (Path('link'), Path('link/.'), Path('link/child')):
            with self.subTest(path=relative), self.assertRaises(OSError):
                with strict_io._open_directory(relative):
                    pass

    def test_ast_audit_flags_noop_broad_handlers(self):
        for body in ('...', "'ignored'", "'ignored'\n    pass", 'pass\n    ...'):
            for kind in ('Exception', ''):
                source = f'try:\n    read()\nexcept {kind}:\n    {body}\n'.replace('except :', 'except:')
                with self.subTest(source=source):
                    diagnostics = strict_io.strict_io_ast_audit([self.write('noop.py', source.encode())])
                    self.assertEqual(len(diagnostics), 1, diagnostics)
                    self.assertIn('broad exceptions with pass', diagnostics[0])
        for source in ('try:\n    read()\nexcept ValueError:\n    ...\n',
                       'try:\n    read()\nexcept Exception:\n    report()\n'):
            with self.subTest(source=source):
                self.assertEqual(strict_io.strict_io_ast_audit([self.write('ok.py', source.encode())]), [])
