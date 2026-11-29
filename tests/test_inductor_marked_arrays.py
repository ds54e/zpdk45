# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Count marked placements in a saved range-orientation fixture."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from generators.klayout.release import kit_version


ARRAY_FRAME = (1, True)
EXPECTED_BUCKETS = {
    (0, False): 1, (0, True): 1,
    (1, False): 1, (1, True): 6,
    (2, False): 1, (2, True): 1,
    (3, False): 1, (3, True): 1,
}
EXPECTED_INVENTORY = (13, EXPECTED_BUCKETS)
PHYSICAL_RECORD_SIZES = [1] * 7 + [6, 6]


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class InductorMarkedArrayTests(unittest.TestCase):
    def setUp(self):
        from klayout import db

        from generators.pcells.tapvia import Inputs

        self.db = db
        self.inputs = Inputs()
        build = Path(__file__).resolve().parents[1] / 'build'
        build.mkdir(exist_ok=True)
        self.scratch = Path(self.enterContext(TemporaryDirectory(prefix='inductor-arrays-', dir=build)))

        self.layout = db.Layout()
        self.layout.dbu = float(self.inputs.dbu_nm / 1000)
        top = self.layout.create_cell('TOP')
        marker = self.inputs.layers['inductor']
        metal = self.inputs.layers['metal10']
        self.marker_layer = self.layout.layer(marker['gds_layer'], marker['purposes']['drawing'])
        metal_layer = self.layout.layer(metal['gds_layer'], metal['purposes']['drawing'])

        def child(index, marked):
            cell = self.layout.create_cell(f'CHILD_{index}')
            # Each child has a distinct metal drawing that survives marker removal.
            cell.shapes(metal_layer).insert(db.Box(0, 0, 400 + 20 * index, 200))
            if marked:
                cell.shapes(self.marker_layer).insert(db.Box(0, 0, 800, 800))
            return cell.cell_index()

        singletons = [(3, True), (1, False), (0, False), (2, True),
                      (3, False), (0, True), (2, False)]
        self.placements = [
            db.CellInstArray(child(index, marked=True), db.Trans(turn, mirror, 2000 * index, 0))
            for index, (turn, mirror) in enumerate(singletons)
        ]
        pitch_a, pitch_b = db.Vector(0, 2000), db.Vector(3000, 0)
        self.marked_array = db.CellInstArray(child(7, marked=True), db.Trans(1, True, 0, 10000),
                                             pitch_a, pitch_b, 2, 3)
        decoy = db.CellInstArray(child(8, marked=False), db.Trans(1, True, 10000, 10000),
                                 pitch_a, pitch_b, 2, 3)
        self.placements.extend((self.marked_array, decoy))
        for placement in self.placements:
            top.insert(placement)

    def save(self, layout, name, physical_record_sizes=PHYSICAL_RECORD_SIZES):
        path = self.scratch / f'{name}.gds'
        layout.write(str(path))
        saved = self.db.Layout()
        saved.read(str(path))
        sizes = [instance.na * instance.nb if instance.is_regular_array() else 1
                 for instance in saved.cell('TOP').each_inst()]
        self.assertCountEqual(sizes, physical_record_sizes)
        return path

    def read_range(self, path):
        from checks.lvs.inductor import check_range_orientations

        return check_range_orientations(self.db, self.inputs, path)

    def inventory(self, path):
        report = self.read_range(path)
        rows = report['range_orientation_counts']
        buckets = {(row['quarter_turns'], row['reflected']): row['count'] for row in rows}
        self.assertEqual(len(buckets), len(rows))
        return report['range_instances'], buckets

    def test_saved_inventory_and_reversed_insertion_order(self):
        self.assertEqual(self.inventory(self.save(self.layout, 'intact')), EXPECTED_INVENTORY)

        reordered = self.layout.dup()
        top = reordered.cell('TOP')
        top.clear_insts()
        for placement in reversed(self.placements):
            top.insert(placement)
        self.assertEqual(self.inventory(self.save(reordered, 'reordered')), EXPECTED_INVENTORY)

    def test_missing_array_marker(self):
        missing = self.layout.dup()
        markers = missing.cell(self.marked_array.cell_index).shapes(self.marker_layer)
        marker, = markers.each()
        box = marker.box
        markers.clear()
        path = self.save(missing, 'missing-marker')
        with self.assertRaises(AssertionError) as caught:
            self.read_range(path)
        self.assertEqual(str(caught.exception),
                         'missing-marker: missing spiral orientations [(1, True)] across 7 placements')

        markers.insert(box)
        restored = self.save(missing, 'restored-marker')
        self.assertEqual(self.inventory(restored), EXPECTED_INVENTORY)

    def test_reduced_marked_array(self):
        reduced = self.layout.dup()
        original = self.marked_array
        instance, = (instance for instance in reduced.cell('TOP').each_inst()
                     if instance.cell_index == original.cell_index)
        instance.cell_inst = self.db.CellInstArray(original.cell_index, original.trans,
                                                   original.a, original.b, 1, 3)
        path = self.save(reduced, 'reduced-array', [1] * 7 + [3, 6])
        actual = self.inventory(path)
        self.assertEqual(actual, (10, {**EXPECTED_BUCKETS, ARRAY_FRAME: 3}))
        with self.assertRaises(AssertionError):
            self.assertEqual(actual, EXPECTED_INVENTORY)

        instance.cell_inst = original
        restored = self.save(reduced, 'restored-array')
        self.assertEqual(self.inventory(restored), EXPECTED_INVENTORY)
