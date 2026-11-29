# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare exact and scalar spiral masks through the registered Python PCell."""
from fractions import Fraction
from types import MappingProxyType
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class InductorFractionPlacement(unittest.TestCase):
    def setUp(self):
        import klayout.db as db
        from generators.pcells import zpdk45_pcells as api
        from generators.pcells.tapvia import Inputs, ROOT

        self.db = db
        self.create = api.create
        self.inputs = Inputs()
        api.register(db, ROOT)
        self.layout = db.Layout()
        self.layout.dbu = float(self.inputs.dbu_nm / 1000)

    def region(self, cell, index):
        return self.db.Region(cell.begin_shapes_rec(index))

    def test_fraction_count_and_span_draw_scalar_masks(self):
        span = Fraction(120005, 2)
        layer_names = {
            (layer['gds_layer'], datatype): f'{name}/{purpose}'
            for name, layer in self.inputs.layers.items()
            for purpose, datatype in layer['purposes'].items()
        }
        witnesses = (('metal10', 'drawing'), ('via9', 'drawing'),
                     ('metal10', 'pin'), ('metal9', 'pin'))
        indices = {}
        for name, purpose in witnesses:
            layer = self.inputs.layers[name]
            pair = layer['gds_layer'], layer['purposes'][purpose]
            indices[layer_names[pair]] = self.layout.layer(*pair)

        native = {turns: self.create(self.layout, 'ind_spiral', dict(N=turns, DOUT=float(span)))
                  for turns in (2, 3)}
        for turns, scalar in native.items():
            specimen = f'ind_spiral N={turns}, DOUT={float(span)} nm'
            with self.subTest(specimen=specimen, witnesses=tuple(indices)):
                exact = self.create(self.layout, 'ind_spiral', MappingProxyType(dict(N=Fraction(turns), DOUT=span)))
                for source, cell in (('scalar', scalar), ('fraction', exact)):
                    for mask, index in indices.items():
                        self.assertGreater(self.region(cell, index).area(), 0,
                                           f'{specimen} {source} (missing {mask} mask)')
                for index in self.layout.layer_indexes():
                    info = self.layout.get_info(index)
                    mask = layer_names.get((info.layer, info.datatype), f'undeclared layer/purpose {info}')
                    with self.subTest(layer=mask):
                        self.assertTrue((self.region(exact, index) ^ self.region(scalar, index)).is_empty(),
                                        f'{specimen} fraction and scalar {mask} masks differ')

        mask = 'metal10/drawing'
        winding = indices[mask]
        specimen = f'ind_spiral N=2 vs N=3, DOUT={float(span)} nm'
        with self.subTest(specimen=specimen, layer=mask):
            self.assertFalse((self.region(native[2], winding) ^ self.region(native[3], winding)).is_empty(),
                             f'{specimen} must change the {mask} mask')

    def test_count_refusals_precede_native_creation(self):
        count = Fraction(2)
        off_count = count + Fraction(1, 2**64)
        self.assertNotEqual(off_count, count)
        self.assertEqual(float(off_count), float(count))
        with patch.object(self.layout, 'create_cell') as native_create:
            with self.assertRaisesRegex(ValueError, '^N must be an integer$'):
                self.create(self.layout, 'ind_spiral', dict(N=off_count))
            with self.assertRaisesRegex(ValueError, '^Invalid numeric N$'):
                self.create(self.layout, 'ind_spiral', dict(N='2'))
            native_create.assert_not_called()
