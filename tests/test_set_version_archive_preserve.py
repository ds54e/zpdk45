# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify that rebuilding a selected kit restores its archived check results."""
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.run_all import CHECKS, TOOL_LOCK, render
from checks.status_inputs import STATUS_INPUTS, input_digests, selected_install
from generators.klayout import release, set_version
from generators.klayout.set_version import bind_inputs, copy_checkout, is_filtered_report, select_rows, status_rows
from tests.release_support import NEWER, OLDER
from tests.test_kit_release import make_command


class ArchivePreservationTests(unittest.TestCase):
    def test_checkout_snapshot_applies_ordered_ignore_rules(self):
        build = release.ROOT/'build'
        build.mkdir(exist_ok=True)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=build)))
        (root/'.gitignore').write_text(
            '# Local rules\n\n/only_root\nsub/secret.txt\n*.log\n!keep.log\n'
            'cache/\nblocked/\n!blocked/keep.txt\nreopened/\n!reopened/\n'
            'sub/*.tmp\nsub/**/temp?.txt\nretained/**\n!retained/keep.txt\n'
            '\\#private\nlocal-note  \n', encoding='utf-8')
        kept = {'.gitignore', 'nested/only_root', 'nested/sub/secret.txt', 'keep.log',
                'nested/keep.log', 'nested/cache', 'reopened/keep.txt', 'sub/deep/valid.tmp',
                'retained/keep.txt'}
        ignored = {'only_root', 'sub/secret.txt', 'other.log', 'cache/item', 'blocked/keep.txt',
                   'sub/local.tmp', 'sub/temp1.txt', 'sub/deep/temp2.txt', 'retained/private.txt',
                   '#private', 'local-note'}
        for name in (kept - {'.gitignore'}) | ignored:
            path = root/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        (root/'reopened/cache').symlink_to('../cache', target_is_directory=True)
        self.assertEqual({path.as_posix() for path in set_version.checkout_files(root)},
                         kept | {'reopened/cache'})

    def test_checkout_snapshot_uses_git_bracket_expressions(self):
        build = release.ROOT/'build'
        build.mkdir(exist_ok=True)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=build)))
        (root/'sub').mkdir()
        names = {'.gitignore', 'run1.log', 'sub/run0.log', 'sub/run1.log', 'sub/runx.log',
                 'sub/run].log', 'sub/run-.log', 'sub/runé.log'}
        for name in names:
            (root/name).touch()
        for pattern, ignored in (
                ('[^0]', ('1', 'x', ']', '-')),
                ('[!0]', ('1', 'x', ']', '-')),
                ('[[:digit:]]', ('0', '1')),
                ('[[:digit:]x]', ('0', '1', 'x')),
                ('[![:digit:]]', ('x', ']', '-')),
                (r'[\]\-0-1]', (']', '-', '0', '1')),
                ('[/x]', ('x',)),
                ('[[:unknown:]x]', ()),
                ('[0', ()),
        ):
            with self.subTest(pattern=pattern):
                (root/'.gitignore').write_text(f'sub/run{pattern}.log\n', encoding='utf-8')
                self.assertEqual({path.as_posix() for path in set_version.checkout_files(root)},
                                 names - {f'sub/run{char}.log' for char in ignored})

        (root/'sub/cache1').mkdir()
        (root/'sub/cache1/item').touch()
        (root/'sub/cache2').mkdir()
        (root/'sub/cache2/item').touch()
        (root/'.gitignore').write_text(
            'cache[[:digit:]]/\n!cache1/\n!sub/cache2/item\n**/run[^0].log\n!sub/run[[:alpha:]].log\n',
            encoding='utf-8')
        self.assertEqual({path.as_posix() for path in set_version.checkout_files(root)},
                         (names - {'run1.log', 'sub/run1.log', 'sub/run].log', 'sub/run-.log'})
                         | {'sub/cache1/item'})

    def test_checkout_copies_a_link_to_an_ignored_fifo(self):
        build = release.ROOT/'build'
        build.mkdir(exist_ok=True)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=build)))
        source = root/'source'
        source.mkdir()
        (source/'.gitignore').write_text('signal\n', encoding='utf-8')
        os.mkfifo(source/'signal')
        (source/'link').symlink_to('./signal')

        snapshot = copy_checkout(source, root/'snapshot')
        self.assertEqual(os.readlink(snapshot/'link'), './signal')
        self.assertEqual({path.name for path in snapshot.iterdir()}, {'.gitignore', 'link'})

    def test_release_update_copies_across_filesystems_and_restores_originals(self):
        build = release.ROOT/'build'
        build.mkdir(exist_ok=True)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=build)))
        marker = root/'tech/kit.json'
        marker.parent.mkdir()
        shutil.copyfile(release.ROOT/'tech/kit.json', marker)
        archive = root/'build/release-status'
        archive.mkdir(parents=True)
        os.mkfifo(archive/'signal')
        report = root/'report.md'
        report.write_bytes(b'old report')
        report.chmod(0o640)
        new = root/'new.md'
        docs = root/'docs'
        docs.mkdir()
        link = docs/'link'
        os.mkfifo(docs/'local-signal')
        link.symlink_to('local-signal')
        rename = Path.replace
        read_bytes = Path.read_bytes

        def cross_device_replace(source, target):
            if source.is_relative_to(archive) != target.is_relative_to(archive):
                raise OSError(errno.EXDEV, 'fixture cross-device rename')
            return rename(source, target)

        def refuse_link_read(path):
            self.assertNotEqual(path, link, 'read the live symlink target during replacement')
            return read_bytes(path)

        with (patch.object(set_version, 'ROOT', root),
              patch.object(os, 'link', side_effect=OSError(errno.EXDEV, 'fixture cross-device link')),
              patch.object(Path, 'replace', cross_device_replace)):
            with set_version.release_update(archive) as (replace, _, _):
                replace(report, b'new report')
                replace(new, b'new archive entry')
                replace(link, None)
            self.assertEqual(report.read_bytes(), b'new report')
            self.assertEqual(new.read_bytes(), b'new archive entry')
            self.assertEqual(new.stat().st_mode, marker.stat().st_mode)
            self.assertFalse(os.path.lexists(link))
            for contents in (b'new report', b'replacement'):
                link.symlink_to('../report.md')
                with patch.object(Path, 'read_bytes', refuse_link_read):
                    with set_version.release_update(archive) as (replace, _, _):
                        replace(link, contents)
                self.assertFalse(link.is_symlink())
                self.assertEqual(link.read_bytes(), contents)
                self.assertEqual(link.stat().st_mode, new.stat().st_mode)
                self.assertEqual(report.read_bytes(), b'new report')
                link.unlink()

            # Dangling at its live location, the same link text names a FIFO in staging.
            link.symlink_to('../signal')
            self.assertFalse(link.exists())
            with self.assertRaisesRegex(RuntimeError, 'abort update'):
                with set_version.release_update(archive) as (replace, _, _):
                    replace(report, b'aborted report')
                    replace(link, None)
                    self.assertFalse(os.path.lexists(link))
                    raise RuntimeError('abort update')

        self.assertEqual(report.read_bytes(), b'new report')
        self.assertEqual(report.stat().st_mode & 0o777, 0o640)
        self.assertEqual(os.readlink(link), '../signal')
        self.assertEqual({entry.name for entry in archive.iterdir()}, {'lock', 'signal'})
        self.assertEqual({entry.name for entry in root.iterdir()}, {'tech', 'build', 'report.md', 'new.md', 'docs'})
        self.assertEqual({entry.name for entry in docs.iterdir()}, {'link', 'local-signal'})

    def test_filtered_page_allows_only_a_well_formed_old_lock_digest(self):
        checks = {name: CHECKS[name] for name in ('drc', 'lvs')}
        rows = [dict(name=name, status='pass', counts={}, wall_seconds=1) for name in checks]
        archived = render(rows, 2, 1).encode()
        inputs = bind_inputs(archived, dict.fromkeys(checks, 'a' * 64))
        table, pending = select_rows(archived, inputs, {'drc': inputs['drc']}, checks, render)
        self.assertTrue(pending)
        digest = sha256(TOOL_LOCK.read_bytes()).hexdigest().encode()
        old_digest = b'`' + b'0' * 64 + b'`'
        old = table.replace(b'`' + digest + b'`', old_digest, 1)
        self.assertNotEqual(old, table)
        self.assertTrue(is_filtered_report(old, archived, inputs, checks, render))
        for edit in (old.replace(old_digest, b'``', 1),
                     old.replace(old_digest, b'`' + b'g' * 64 + b'`', 1),
                     old.replace(b' | pass | ', b' | fail | ', 1),
                     old.replace(b' | not run | ', b' | pass | ', 1)):
            self.assertNotEqual(edit, old)
            self.assertFalse(is_filtered_report(edit, archived, inputs, checks, render))

    def test_switch_and_rebuild_restores_verified_rows(self):
        build = release.ROOT/'build'
        build.mkdir(exist_ok=True)
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=build))
        root = copy_checkout(release.ROOT, Path(folder)/'checkout')

        def make(*targets):
            result = make_command(root, *targets)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        def select(version):
            make('kit-version', f'VERSION={version}')

        self.assertEqual(release.read(root/'tech/kit.json')['version'], NEWER)
        make('pdk')
        # Publish deterministic results with the real runner and input evidence.
        runner = """
from unittest.mock import patch
from checks import run_all

rows = [dict(name=name, status='pass', counts={}, wall_seconds=1) for name in run_all.CHECKS]
with patch.object(run_all, 'run_checks', return_value=rows):
    raise SystemExit(run_all.run([]))
"""
        for args in (('-c', runner), ('-m', 'generators.klayout.set_version',
                                      '--publish-status', '--runner-exit', '0')):
            result = subprocess.run([sys.executable, '-B', *args], cwd=root,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (root/'build/checks/results.json').unlink()

        status = root/'docs/status.md'
        companion = root/STATUS_INPUTS
        archive = root/'build/release-status'/f'{NEWER}.md'
        evidence = archive.with_suffix('.toml')
        published = (status.read_bytes(), companion.read_bytes())
        recorded = input_digests(root, CHECKS)
        self.assertEqual(recorded.keys(), CHECKS.keys())
        kit_checks = {name for name, digest in recorded.items() if digest.startswith('kit:')}
        self.assertTrue(kit_checks)

        def assert_pending(names):
            rows = {line.split(' | ')[0][2:]: line.split(' | ')[1]
                    for line in status_rows(status.read_bytes())}
            self.assertEqual(rows, {title: 'not run' if name in names else 'pass'
                                    for name, title in CHECKS.items()})

        def assert_archive():
            self.assertEqual(archive.read_bytes(), published[0])
            self.assertEqual(evidence.read_bytes(), published[1])

        assert_pending(set())
        select(OLDER)
        make('pdk')
        self.assertEqual(json.loads((root/'build/pdk/tech/kit.json').read_bytes())['version'], OLDER)
        select(NEWER)
        self.assertIsNone(selected_install(root, None))
        assert_pending(kit_checks)
        assert_archive()

        # Leaving the same pending view must also preserve the publication.
        select(OLDER)
        assert_archive()
        select(NEWER)
        assert_pending(kit_checks)

        # A temporary lock change invalidates every row, including shared checks.
        lock = root/'env/tools.lock.json'
        original_lock = lock.read_bytes()
        lock.write_bytes(original_lock + b'\n')
        select(NEWER)
        assert_pending(set(CHECKS))
        assert_archive()
        lock.write_bytes(original_lock)
        make('pdk')
        self.assertEqual(input_digests(root, CHECKS), recorded)
        select(NEWER)
        assert_pending(set())
        self.assertEqual((status.read_bytes(), companion.read_bytes()), published)
        assert_archive()

        # This source input belongs to the full-suite digest and survives a kit rebuild.
        with (root/'.gitignore').open('a') as rules:
            rules.write('\n# Changed full-suite input.\n')
        make('pdk')
        current = input_digests(root, CHECKS)
        self.assertEqual({name for name in CHECKS if current.get(name) != recorded[name]}, {'full-tests'})
        select(NEWER)
        assert_pending({'full-tests'})
        assert_archive()
