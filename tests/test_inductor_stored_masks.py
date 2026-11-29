# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the spiral GDS save options and hierarchy guard without KLayout."""
from pathlib import Path
from types import SimpleNamespace
import unittest

from checks.models.inductor.static_gds import LiveSpiralCellError, read_static_gds, write_static_gds


class SaveLayoutOptions:
    def __init__(self):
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


class StoredMasksTests(unittest.TestCase):
    path = Path('layouts/coil_sample.gds')

    def test_writer_disables_context(self):
        layout = Layout()
        write_static_gds(SimpleNamespace(SaveLayoutOptions=SaveLayoutOptions), layout, self.path)
        (path, options), = layout.writes
        self.assertEqual(path, str(self.path))
        self.assertIs(options.write_context_info, False)

    def test_ordinary_coil_child_passes(self):
        layout = Layout(Cell('top'), Cell('ind_spiral'), Cell('other_child'))
        self.assertIs(read_static_gds(SimpleNamespace(Layout=lambda: layout), self.path), layout)
        self.assertEqual(layout.read_path, str(self.path))

    def test_live_coil_child_names_file_and_cell(self):
        for flag in ('variant', 'library'):
            with self.subTest(flag=flag):
                coil = Cell('ind_spiral', **{flag: True})
                layout = Layout(Cell('top'), coil, Cell('other_child'))
                db = SimpleNamespace(Layout=lambda: layout)
                with self.assertRaises(LiveSpiralCellError) as refusal:
                    read_static_gds(db, self.path)
                self.assertEqual(layout.read_path, str(self.path))
                self.assertEqual(refusal.exception.cell_name, coil.name)
                self.assertEqual(str(refusal.exception),
                                 f"{self.path}: GDS restored live spiral cell 'ind_spiral'")
