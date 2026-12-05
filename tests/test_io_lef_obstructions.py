# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Blocked routing area in IO LEF abstracts."""
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.io import active, segmented
from checks.io.views import compare_obstructions, expected_geometry, gds_geometry
from generators.io import active as active_library, segmented as segmented_library
from generators.io.frame import Frame
from generators.io.views import cdl, lef, write_gds


MASTER = 'IO_ANA'
LAYER = 'metal1'
PIN = (4, 4, 6, 6)
TILED = ((0, 0, 10, 4), (0, 6, 10, 10), (0, 4, 4, 6), (6, 4, 10, 6))
RECTANGULAR_OBSTRUCTIONS = (
    'MACRO IO_ANA\n'
    '  PIN ANA\n'
    '    PORT LAYER metal1 ; POLYGON 4 4 6 4 6 6 4 6 ; END\n'
    '  END ANA\n'
    '  OBS LAYER metal1 ; # POLYGON here is only a comment\n'
    '    RECT 0 0 10 4 ;\n'
    '  END\n'
    'END IO_ANA\n'
)


class IoLefObstructions(unittest.TestCase):
    def setUp(self):
        import klayout.db as db

        frame = Frame()
        layout = db.Layout()
        layout.dbu = float(frame.inputs.dbu_nm / 1000)
        cell = layout.create_cell(MASTER)
        layer = frame.inputs.layers[LAYER]

        def shapes(purpose):
            return cell.shapes(layout.layer(layer['gds_layer'], layer['purposes'][purpose]))

        shapes('drawing').insert(db.Box(0, 0, 5, 10))
        shapes('drawing').insert(db.Box(5, 0, 10, 10))
        shapes('pin').insert(db.Box(*PIN))
        shapes('label').insert(db.Text('ANA', 5, 5))

        with TemporaryDirectory() as work:
            gds = Path(work) / 'obstructions.gds'
            layout.write(str(gds))
            _, _, self.expected = gds_geometry(gds, MASTER, frame)

    def test_equivalent_tiling(self):
        compare_obstructions({(MASTER, LAYER): TILED}, self.expected,
                             lef_text=RECTANGULAR_OBSTRUCTIONS)

    def test_polygon_obstruction_is_named(self):
        actual = {(MASTER, LAYER): TILED}
        for shape in ('POLYGON', 'polygon'):
            with self.subTest(shape=shape):
                changed = RECTANGULAR_OBSTRUCTIONS.replace(
                    'RECT 0 0 10 4', f'RECT 0 0 10 4 ; {shape}\n 0 0 10 0 10 4 0 4')
                with self.assertRaisesRegex(
                        AssertionError, 'IO_ANA metal1: unsupported LEF POLYGON obstruction'):
                    compare_obstructions(actual, self.expected, lef_text=changed)

    def test_macro_directives_do_not_hide_polygon_obstruction(self):
        density = '  DeNsItY\n    LAYER metal1 ;\n    RECT 0 0 10 4 0.5 ;\n  EnD\n'
        polygon = '  OBS\n    LAYER metal1 ;\n    PoLyGoN\n      0 0 10 0 10 4 0 4 ;\n  END\n'
        for context, prefix in (
            ('density before OBS', 'MACRO IO_ANA\n' + density),
            ('density in preceding macro',
             'MACRO IO_EXTRA\n  OBS LAYER metal1 ; RECT 0 0 10 4 ; END\n'
             + density + 'END IO_EXTRA\nMACRO IO_ANA\n'),
            ('hash in FOREIGN name', 'MACRO IO_ANA\n  FOREIGN IO_ANA#x ;\n'),
        ):
            with self.subTest(context=context):
                with self.assertRaisesRegex(
                        AssertionError, 'IO_ANA metal1: unsupported LEF POLYGON obstruction'):
                    compare_obstructions({(MASTER, LAYER): TILED}, self.expected,
                                         lef_text=prefix + polygon + 'END IO_ANA\n')

    def test_master_or_layer_present_on_one_side(self):
        shared = (MASTER, LAYER)
        drawn = self.expected[shared]
        for key in ((MASTER, 'metal2'), ('IO_EXTRA', LAYER)):
            name, layer = key
            for actual, expected, missing, unexpected in (
                ({shared: TILED, key: TILED}, {shared: drawn}, 0, 96),
                ({shared: TILED}, {shared: drawn, key: drawn}, 96, 0),
            ):
                with self.subTest(master=name, layer=layer, missing=missing):
                    with self.assertRaisesRegex(
                            AssertionError, rf'{name} {layer}: LEF blocked-area mismatch '
                            rf'\(missing {missing} DBU\^2, unexpected {unexpected} DBU\^2\)'):
                        compare_obstructions(actual, expected, lef_text=RECTANGULAR_OBSTRUCTIONS)

    def test_missing_blocked_strip(self):
        boxes = ((0, 0, 10, 3), *TILED[1:])
        with self.assertRaisesRegex(
                AssertionError, r'IO_ANA metal1: LEF blocked-area mismatch '
                r'\(missing 10 DBU\^2, unexpected 0 DBU\^2\)'):
            compare_obstructions({(MASTER, LAYER): boxes}, self.expected,
                                 lef_text=RECTANGULAR_OBSTRUCTIONS)

    def test_pin_opening_wrongly_blocked(self):
        with self.assertRaisesRegex(
                AssertionError, r'IO_ANA metal1: LEF blocked-area mismatch '
                r'\(missing 0 DBU\^2, unexpected 4 DBU\^2\)'):
            compare_obstructions({(MASTER, LAYER): (*TILED, PIN)}, self.expected,
                                 lef_text=RECTANGULAR_OBSTRUCTIONS)


class IoLefObstructionCallers(unittest.TestCase):
    def check_library(self, checker, cell, specs, uses):
        frame = Frame()
        name = cell.name
        cells = {name: cell}
        text = lef(cells.values(), specs=specs, uses=uses)
        before, obs, after = text.partition('  OBS\n    LAYER ')
        layer, _, body = after.partition(' ;\n')
        self.assertTrue(obs and body)
        polygon = '      POLYGON 0 0 1 0 1 1 0 1 ;\n'
        changed = before + obs + layer + ' ;\n' + polygon + body

        with TemporaryDirectory() as work:
            out = Path(work)
            for view in ('gds', 'lef', 'cdl'):
                (out/view).mkdir()
            abstracts = [out/'lef'/f'{stem}.lef' for stem in (name, checker.LIBRARY)]
            for stem in (name, checker.LIBRARY):
                (out/'cdl'/f'{stem}.cdl').write_text(cdl(cell))
            for path in abstracts:
                path.write_text(text)
            gds = out/'gds'/f'{name}.gds'
            write_gds(cell, gds, library=checker.LIBRARY)
            internal = {row[2] for row in cell.labels} - {pin.name for pin in cell.terminals}
            size, pins, blocked = gds_geometry(gds, name, frame, internal_labels=internal)
            geometry = {name: (size, pins)}
            records = expected_geometry(geometry, frame, specs=specs, uses=uses)
            boxes = {}
            for key, region in blocked.items():
                rectangles = (poly.bbox() for poly in region.decompose_trapezoids_to_region().each())
                boxes[key] = [(box.left, box.bottom, box.right, box.top) for box in rectangles]
            tech = out/'tech.lef'

            def readback(path, _out, _tech):
                # The OpenDB rectangle readback can hide a POLYGON in the file.
                if path.name == 'moved-oe.lef':
                    pin = next(row for row in records if row.startswith('RECT IO_BIDIR_IO OE metal1 '))
                    prefix, last = pin.rsplit(' ', 1)
                    return records - Counter([pin]) + Counter([f'{prefix} {int(last) + 1}']), boxes
                return records, boxes

            def check():
                if checker is active:
                    active.check_views(out, out, tech, cells, frame, {})
                else:
                    segmented.check_views(out, out, frame, cells, geometry, blocked, tech)

            with patch.object(checker, 'openroad_geometry', side_effect=readback):
                check()
                for path in abstracts:
                    with self.subTest(lef=path.name):
                        path.write_text(changed)
                        with self.assertRaisesRegex(
                                AssertionError, f'^{name} {layer}: unsupported LEF POLYGON obstruction$'):
                            check()
                    path.write_text(text)

    def test_active_obstructions_use_each_lef(self):
        self.check_library(active, active_library.master('IO_BIDIR_IO'), active_library.DIMENSIONS,
                           active_library.USES)

    def test_segmented_obstructions_use_each_lef(self):
        spec = segmented_library.catalog()['IO_ANA_IO']
        self.check_library(segmented, segmented_library.build_cell(spec), {spec.name: spec.dimensions},
                           segmented_library.pin_uses())
