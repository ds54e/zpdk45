# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the HVT save options and readback guard without KLayout."""

from pathlib import Path
from types import SimpleNamespace
import unittest

from generators.klayout.release import kit_version


class SaveLayoutOptions:
    def __init__(self):
        self.gds2_write_timestamps = True
        self.write_context_info = True


class Cell:
    def __init__(self, name, *, variant=False, library=False):
        self.name = name
        self.variant = variant
        self.library = library

    def is_pcell_variant(self):
        return self.variant

    def is_library_cell(self):
        return self.library


class Layout:
    def __init__(self, *cells):
        self.cells = cells
        self.read_path = None
        self.writes = []

    def write(self, path, options):
        self.writes.append((path, options))

    def read(self, path):
        self.read_path = path

    def each_cell(self):
        return iter(self.cells)


@unittest.skipUnless(kit_version() >= (1, 2), 'stored oxide marker requires kit 1.2')
class HVTStoredOxideMarkerTests(unittest.TestCase):
    path = Path('layouts/nfet_hvt_stored.gds')

    @classmethod
    def setUpClass(cls):
        from checks.pcells import hvt

        cls.hvt = hvt

    def test_writer_disables_context_and_timestamps(self):
        layout = Layout()
        db = SimpleNamespace(SaveLayoutOptions=SaveLayoutOptions)
        self.hvt.write_gds(db, layout, self.path)
        (path, options), = layout.writes
        self.assertEqual(path, str(self.path))
        self.assertIs(options.write_context_info, False)
        self.assertIs(options.gds2_write_timestamps, False)

    def test_reader_accepts_ordinary_child(self):
        layout = Layout(Cell('VARIANT'), Cell('nfet_hvt'))
        db = SimpleNamespace(Layout=lambda: layout)
        self.assertIs(self.hvt.read_gds(db, self.path), layout)
        self.assertEqual(layout.read_path, str(self.path))

    def test_reader_names_live_child_and_file(self):
        for flag in ('variant', 'library'):
            with self.subTest(flag=flag):
                child = Cell('nfet_hvt', **{flag: True})
                layout = Layout(Cell('VARIANT'), Cell('ordinary'), child)
                db = SimpleNamespace(Layout=lambda: layout)
                with self.assertRaises(AssertionError) as refusal:
                    self.hvt.read_gds(db, self.path)
                self.assertEqual(layout.read_path, str(self.path))
                self.assertEqual(str(refusal.exception), f"{self.path}: GDS restored live cell 'nfet_hvt'")
