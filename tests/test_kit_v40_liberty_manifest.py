# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that the kit installs the Liberty files recorded in the assembly manifest."""
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest.mock import patch

from generators.digital.library import LibraryError
from generators.klayout import pdk


LIBERTY = Path('liberty/v40')
MANIFEST = 'assembly_manifest.json'
TYPICAL = 'zpdk45_v40_tt_1p00V_27C.lib'


class KitLibertyManifestTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.scratch/'kit'

    def install_from_copy(self, change):
        source = self.scratch/'source'
        shutil.copytree(pdk.ROOT/LIBERTY, source/LIBERTY, copy_function=shutil.copyfile)
        for name in ('models', 'tech'):
            (source/name).symlink_to(pdk.ROOT/name, target_is_directory=True)
        change(source/LIBERTY)
        with patch.object(pdk, 'ROOT', source):
            pdk.install_release_assets(self.out, selected=(4, 0))

    def test_clean_install_matches_manifest_at_supported_selections(self):
        for selected in ((4, 0), (4, 5), (5, 5)):
            with self.subTest(selected=selected):
                out = self.out/f'{selected[0]}.{selected[1]}'
                pdk.install_release_assets(out, selected=selected)
                directory = out/LIBERTY
                files = json.loads((directory/MANIFEST).read_bytes())['files']
                installed = {path.name: sha256(path.read_bytes()).hexdigest()
                             for path in directory.glob('*.lib')}
                self.assertEqual(len(installed), 3)
                self.assertEqual(installed, files)

    def test_tampered_liberty_file_is_refused(self):
        def append_comment(directory):
            with (directory/TYPICAL).open('ab') as stream:
                stream.write(b'/* tamper */\n')

        with self.assertRaisesRegex(LibraryError, re.escape(TYPICAL) + r'.*SHA-256 mismatch'):
            self.install_from_copy(append_comment)

    def test_tampered_manifest_digest_is_refused(self):
        def change_digest(directory):
            path = directory/MANIFEST
            manifest = json.loads(path.read_bytes())
            digest = manifest['files'][TYPICAL]
            manifest['files'][TYPICAL] = ('1' if digest[0] == '0' else '0') + digest[1:]
            path.write_text(json.dumps(manifest), encoding='utf-8')

        with self.assertRaisesRegex(LibraryError, re.escape(TYPICAL) + r'.*SHA-256 mismatch'):
            self.install_from_copy(change_digest)

    def test_missing_liberty_file_is_refused(self):
        with self.assertRaisesRegex(LibraryError, re.escape(TYPICAL)):
            self.install_from_copy(lambda directory: (directory/TYPICAL).unlink())

    def test_missing_or_symlinked_installed_file_is_refused(self):
        pdk.install_release_assets(self.out, selected=(4, 0))
        path = self.out/LIBERTY/TYPICAL
        path.unlink()
        with self.assertRaisesRegex(LibraryError, re.escape(TYPICAL)):
            pdk.verify_v40_liberty_manifest(self.out)
        path.symlink_to(pdk.ROOT/LIBERTY/TYPICAL)
        with self.assertRaisesRegex(LibraryError, re.escape(TYPICAL)):
            pdk.verify_v40_liberty_manifest(self.out)

    def test_unlisted_installed_liberty_file_is_refused(self):
        pdk.install_release_assets(self.out, selected=(4, 0))
        (self.out/LIBERTY/'extra.lib').touch()
        with self.assertRaisesRegex(LibraryError, r'extra\.lib.*unlisted'):
            pdk.verify_v40_liberty_manifest(self.out)

    def test_invalid_manifest_is_refused(self):
        path = self.out/LIBERTY/MANIFEST
        path.parent.mkdir(parents=True)
        invalid = (('{"files": {', 'invalid JSON'),
                   ('{"files": {}, "files": {}}', 'duplicate key'),
                   ('[]', 'expected a non-empty files mapping'),
                   ('{}', 'expected a non-empty files mapping'),
                   ('{"files": []}', 'expected a non-empty files mapping'),
                   ('{"files": {}}', 'expected a non-empty files mapping'))
        for content, reason in invalid:
            with self.subTest(content=content):
                path.write_text(content, encoding='utf-8')
                with self.assertRaisesRegex(LibraryError, re.escape(MANIFEST) + '.*' + reason):
                    pdk.verify_v40_liberty_manifest(self.out)

    def test_invalid_manifest_entries_are_refused(self):
        path = self.out/LIBERTY/MANIFEST
        path.parent.mkdir(parents=True)
        for name in ('', '.', '..', '../test.lib', 'a/test.lib', 'a\\test.lib', 'a..lib'):
            with self.subTest(name=name):
                path.write_text(json.dumps({'files': {name: '0'*64}}), encoding='utf-8')
                with self.assertRaisesRegex(LibraryError, 'invalid filename'):
                    pdk.verify_v40_liberty_manifest(self.out)
        for digest in ('A'*64, 'g'*64, 'a'*63, 'a'*64 + '\n', 0):
            with self.subTest(digest=digest):
                path.write_text(json.dumps({'files': {TYPICAL: digest}}), encoding='utf-8')
                with self.assertRaisesRegex(LibraryError, 'invalid SHA-256.*' + re.escape(TYPICAL)):
                    pdk.verify_v40_liberty_manifest(self.out)
