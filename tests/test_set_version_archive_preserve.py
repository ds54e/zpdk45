# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify that rebuilding a selected kit restores its archived check results."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from checks.run_all import CHECKS, TOOL_LOCK, render
from checks.status_inputs import STATUS_INPUTS, input_digests, selected_install
from generators.klayout import release
from generators.klayout.set_version import bind_inputs, copy_checkout, is_filtered_report, select_rows, status_rows
from tests.release_support import NEWER, OLDER
from tests.test_kit_release import make_command


class ArchivePreservationTests(unittest.TestCase):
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
