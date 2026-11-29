# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check Liberty inventory key uniqueness before selection and installation."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.digital.library import LibraryError, install, read
from generators.digital.liberty import record
from tests.library_fixture import file_inventory


class LibertyInventoryKeys(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.directory = self.root/'liberty'
        self.inventory = self.directory/'record.json'

    def test_default_inventory_resolves_both_modes_to_the_same_file(self):
        file_inventory(self.directory)
        libraries = read(self.directory)
        expected = self.directory/'recorded-tt-default.lib'
        self.assertEqual(libraries.path('tt', 'min'), expected)
        self.assertEqual(libraries.path('tt', 'max'), expected)

    def test_paired_inventory_resolves_each_mode_to_a_separate_file(self):
        file_inventory(self.directory, ('min', 'max'))
        libraries = read(self.directory)
        self.assertEqual(libraries.path('tt', 'min'), self.directory/'recorded-tt-min.lib')
        self.assertEqual(libraries.path('tt', 'max'), self.directory/'recorded-tt-max.lib')

    def _write_conflicting_corner(self):
        file_inventory(self.directory, ('min', 'max'))
        raw = self.inventory.read_text()
        self.inventory.write_text(raw.replace('"corner": "tt"', '"corner": "ff", "corner": "tt"', 1))

    def test_read_rejects_conflicting_file_entry_key(self):
        self._write_conflicting_corner()
        with self.assertRaisesRegex(LibraryError, "'corner'"):
            read(self.directory)

    def test_read_rejects_identical_top_level_key(self):
        file_inventory(self.directory)
        raw = self.inventory.read_text()
        self.inventory.write_text(raw.replace('"schema": 4', '"schema": 4, "schema": 4', 1))
        with self.assertRaisesRegex(LibraryError, "'schema'"):
            read(self.directory)

    def test_install_rejects_conflicting_file_entry_key_before_installing(self):
        self._write_conflicting_corner()
        with patch.object(record, 'install') as install_record:
            with self.assertRaisesRegex(LibraryError, "'corner'"):
                install(self.root/'kit', root=self.root)
        install_record.assert_not_called()
