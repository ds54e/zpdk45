# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Keep the shipped LC tank's lower wiring outside the spiral marker."""
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
import tempfile
import unittest

from generators.klayout import release


ROOT = Path(__file__).resolve().parents[1]
# Ownership scans device files. Use the owning layer's release before those reads.
SPIRAL_SELECTED = release.reached(
    next(row['release'] for row in release.read(ROOT/'tech/layers.json')['layers']
         if row['name'] == 'inductor'), release.kit_version())

if SPIRAL_SELECTED:
    from examples.analog.layout.passive import moved, tank
    from examples.inductor.tank import design
    from examples.inductor.tank.generate import install
    from generators.digital.stdcells.gds import write_gds
    from generators.pcells.tapvia import Inputs
    from generators.symbols.generate import generate as generate_symbols
    from tests.test_stdcell_gds import geometry, library_units, records


@unittest.skipUnless(SPIRAL_SELECTED, 'Spiral inductor is absent in this release')
class TankLowerLayers(unittest.TestCase):
    def setUp(self):
        layer_map = release.Projection().data['layers.json']
        self.dbu_nm = Fraction(str(layer_map['database_unit_nm']['value']))
        self.layers = {row['name']: row for row in layer_map['layers']}
        self.metals = {self.drawing(f'metal{i}'): f'metal{i}' for i in range(1, 9)}
        self.vias = {self.drawing(f'via{i}'): f'via{i}' for i in range(1, 9)}

        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        kit = Path(self.enterContext(tempfile.TemporaryDirectory(dir=build))) / 'kit'
        generate_symbols(kit)
        self.path = install(kit)/'layout/TANK.gds'

    def drawing(self, name):
        layer = self.layers[name]
        return layer['gds_layer'], layer['purposes']['drawing']

    def read_layout(self, path):
        data = path.read_bytes()
        stream = list(records(data))
        kinds = [kind for _, kind, _, _ in stream]
        self.assertEqual(kinds[:6], [0, 1, 2, 3, 5, 6], 'Expected one GDS library and structure')
        self.assertEqual(kinds[-2:], [7, 4], 'Expected ENDSTR and ENDLIB')
        self.assertEqual(stream[5][2:], (6, b'TANK'), 'Expected the TANK structure')
        self.assertLessEqual(set(kinds[6:-2]), {8, 12, 13, 14, 16, 17, 22, 25},
                             'Expected a single flat rectangle and text structure')
        self.assertEqual(library_units(data),
                         (float(self.dbu_nm / 1000), float(self.dbu_nm / 10**9)),
                         'GDS UNITS must match the selected database unit')

        boxes, _ = geometry(data)
        marker_layer = self.drawing('inductor')
        markers = [box[2:] for box in boxes.elements() if box[:2] == marker_layer]
        self.assertEqual(len(markers), 1, 'Expected one inductor/drawing marker')
        x1, y1, x2, y2 = markers[0]
        self.assertGreater(x2 - x1, 0, 'Empty inductor/drawing marker')
        self.assertEqual(x2 - x1, y2 - y1, 'Expected a square inductor/drawing marker')

        present = {box[:2] for box in boxes}
        self.assertTrue(present & self.metals.keys(), 'No lower drawing metal rectangles')
        self.assertTrue(present & self.vias.keys(), 'No lower drawing via cuts')
        layers = self.metals | self.vias
        return markers[0], [(layers[box[:2]], box[2:]) for box in boxes.elements()
                            if box[:2] in layers]

    def check_layout(self, path, expected=()):
        marker, lower = self.read_layout(path)
        mx1, my1, mx2, my2 = marker
        diagnoses = []
        for layer, bounds in lower:
            x1, y1, x2, y2 = bounds
            width = min(x2, mx2) - max(x1, mx1)
            height = min(y2, my2) - max(y1, my1)
            if width > 0 and height > 0:
                diagnoses.append(f'{layer}/drawing {bounds} overlaps the inductor marker '
                                 f'by {width * height} DBU²')
        self.assertEqual(diagnoses, list(expected))
        return marker

    def check_shape_edit(self, layout, index, rectangle, expected=()):
        clean = self.path.read_bytes()
        boxes = list(layout.rectangles)
        boxes[index] = rectangle
        try:
            write_gds(replace(layout, rectangles=tuple(boxes)), self.path)
            changes = [after[1] for before, after in
                       zip(records(clean), records(self.path.read_bytes()), strict=True)
                       if before != after]
            expected_changes = [] if rectangle == layout.rectangles[index] else [16]
            self.assertEqual(changes, expected_changes, 'Only the edited rectangle XY record should change')
            self.check_layout(self.path, expected)
        finally:
            write_gds(layout, self.path)
        self.assertEqual(self.path.read_bytes(), clean)
        self.check_layout(self.path)

    def positive_y_bus(self, layout, marker):
        x1, y1, _, y2 = marker
        metal1 = self.drawing('metal1')
        # The bus reaches as far right as the stack landing and starts farther left.
        return max(((index, box) for index, box in enumerate(layout.rectangles)
                    if (box.layer, box.datatype) == metal1
                    and box.x2 <= x1 and y1 <= box.y1 < box.y2 <= y2),
                   key=lambda item: (item[1].x2, -item[1].x1))

    def test_installed_lower_wiring_stays_outside_marker(self):
        self.check_layout(self.path)

    def test_marker_bounds_follow_translated_layout(self):
        x1, y1, x2, y2 = self.check_layout(self.path)
        dx, dy = 3 * (x2 - x1), -2 * (y2 - y1)
        layout = tank(design.COIL, design.MOM, design.PORTS)
        translated = replace(layout,
                             rectangles=tuple(moved(box, dx, dy) for box in layout.rectangles),
                             pins=tuple(moved(box, dx, dy) for box in layout.pins),
                             labels=tuple((layer, purpose, text, x + dx, y + dy)
                                          for layer, purpose, text, x, y in layout.labels))
        path = self.path.with_name('translated.gds')
        write_gds(translated, path)
        self.assertEqual(self.check_layout(path), (x1 + dx, y1 + dy, x2 + dx, y2 + dy))

    def test_metal1_bus_can_touch_marker_edge(self):
        marker = self.check_layout(self.path)
        layout = tank(design.COIL, design.MOM, design.PORTS)
        index, bus = self.positive_y_bus(layout, marker)
        self.check_shape_edit(layout, index, replace(bus, x2=marker[0]))

    def test_metal1_bus_one_grid_step_inside_marker(self):
        marker = self.check_layout(self.path)
        layout = tank(design.COIL, design.MOM, design.PORTS)
        index, bus = self.positive_y_bus(layout, marker)
        grid = int(Inputs().grid)
        right = marker[0] + grid
        area = grid * (bus.y2 - bus.y1)
        bounds = (bus.x1, bus.y1, right, bus.y2)
        self.check_shape_edit(layout, index, replace(bus, x2=right),
                              (f'metal1/drawing {bounds} overlaps the inductor marker by {area} DBU²',))

    def test_via8_cut_wholly_inside_marker(self):
        x1, y1, _, y2 = self.check_layout(self.path)
        layout = tank(design.COIL, design.MOM, design.PORTS)
        via8 = self.drawing('via8')
        (index, cut), = [(index, box) for index, box in enumerate(layout.rectangles)
                         if (box.layer, box.datatype) == via8
                         and box.x2 < x1 and y1 < box.y1 < box.y2 < y2]
        inside = moved(cut, x1 + int(Inputs().grid) - cut.x1, 0)
        area = (cut.x2 - cut.x1) * (cut.y2 - cut.y1)
        bounds = (inside.x1, inside.y1, inside.x2, inside.y2)
        self.check_shape_edit(layout, index, inside,
                              (f'via8/drawing {bounds} overlaps the inductor marker by {area} DBU²',))
