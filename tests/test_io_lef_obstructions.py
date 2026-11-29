# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Blocked routing area in IO LEF abstracts."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from checks.io.views import compare_obstructions, gds_geometry
from generators.io.frame import Frame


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
