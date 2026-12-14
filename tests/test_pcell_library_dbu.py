# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the destination DBU check and KLayout's library placement."""
from pathlib import Path
import unittest

from klayout import db

from generators.pcells import zpdk45_pcells as api
from generators.pcells.tapvia import Inputs


ROOT = Path(__file__).resolve().parents[1]
TAP = {"kind": "ptap", "W": 117.5, "L": 117.5}


class PCellLibraryDBUTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        api.register(db, ROOT)
        tech = Inputs(ROOT)
        cls.active = tech.layers["active"]
        cls.grid = tech.grid

    def tap_boxes(self, layout, cell):
        self.assertIsNotNone(cell)
        active = layout.find_layer(self.active["gds_layer"], self.active["purposes"]["drawing"])
        return cell.bbox(active), cell.bbox()

    def test_correct_dbu_preserves_half_nanometer_edges(self):
        for checked in (True, False):
            with self.subTest(checked=checked):
                layout = db.Layout()
                layout.dbu = 0.0005
                cell = (api.create(layout, "tap", TAP) if checked
                        else layout.create_cell("tap", "ZPDK45", TAP))
                self.assertEqual(self.tap_boxes(layout, cell),
                                 (db.Box(0, 0, 235, 235), db.Box(-110, -110, 345, 345)))
                for layer in layout.layer_indexes():
                    for shape in cell.shapes(layer).each():
                        box = shape.bbox()
                        self.assertTrue(all(edge % self.grid == 0 for edge in
                                            (box.left, box.bottom, box.right, box.top)), box)

    def test_create_refuses_one_nanometer_dbu(self):
        layout = db.Layout()
        layout.dbu = 0.001
        with self.assertRaisesRegex(ValueError, "Layout DBU differs from technology DBU"):
            api.create(layout, "tap", TAP)

    def test_direct_library_placement_rounds_in_one_nanometer_dbu(self):
        layout = db.Layout()
        layout.dbu = 0.001
        cell = layout.create_cell("tap", "ZPDK45", TAP)
        self.assertEqual(self.tap_boxes(layout, cell),
                         (db.Box(0, 0, 118, 118), db.Box(-55, -55, 173, 173)))

    def test_direct_placement_documents_rounding(self):
        guide = (ROOT / "docs/guide/own-layout.md").read_text(encoding="utf-8")
        direct_call = 'ly.create_cell(..., "ZPDK45", ...)'
        warning = next((p for p in guide.split("\n\n") if direct_call in p), "")
        warning = " ".join(warning.split())
        for phrase in ("1 nm (0.001 µm)", "silently rounds", "2.5 nm `GRID.1` grid",
                       "ly.dbu = 0.0005", "zpdk45_pcells.create(ly, ...)", "raises `ValueError`"):
            self.assertIn(phrase, warning)
