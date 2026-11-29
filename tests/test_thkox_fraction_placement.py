# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare exact and scalar IO transistor masks through the registered Python PCell."""
from fractions import Fraction
from types import MappingProxyType
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


@unittest.skipUnless(kit_version() >= (1, 2), 'thick-oxide transistors require kit 1.2')
class ThickOxideFractionPlacement(unittest.TestCase):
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

    def test_fraction_width_draws_scalar_masks(self):
        widths = Fraction(2005, 2), Fraction(2015, 2)
        layer_names = {
            (layer['gds_layer'], datatype): f'{name}/{purpose}'
            for name, layer in self.inputs.layers.items()
            for purpose, datatype in layer['purposes'].items()
        }
        indices = {}
        for name in ('active', 'thkox'):
            layer = self.inputs.layers[name]
            pair = layer['gds_layer'], layer['purposes']['drawing']
            indices[layer_names[pair]] = self.layout.layer(*pair)

        active_mask = 'active/drawing'
        active = indices[active_mask]
        first, second = widths
        for device in ('nfet_thkox', 'pfet_thkox'):
            native = {width: self.create(self.layout, device, dict(body='separate', W=float(width)))
                      for width in widths}
            for width, scalar in native.items():
                specimen = f'{device} W={float(width)} nm'
                with self.subTest(specimen=specimen, witnesses=tuple(indices)):
                    exact = self.create(self.layout, device, MappingProxyType(dict(body='separate', W=width)))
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

            specimen = f'{device} W={float(first)} nm vs W={float(second)} nm'
            with self.subTest(specimen=specimen, layer=active_mask):
                self.assertFalse((self.region(native[first], active) ^ self.region(native[second], active)).is_empty(),
                                 f'{specimen} must change the {active_mask} mask')

    def test_width_refusals_precede_native_creation(self):
        width = Fraction(2005, 2)
        off_grid = width + Fraction(1, 2**64)
        self.assertNotEqual(off_grid, width)
        self.assertEqual(float(off_grid), float(width))
        for device in ('nfet_thkox', 'pfet_thkox'):
            with self.subTest(device=device), patch.object(self.layout, 'create_cell') as native_create:
                with self.assertRaisesRegex(ValueError, '^W is outside its range or grid$'):
                    self.create(self.layout, device, dict(body='separate', W=off_grid))
                with self.assertRaisesRegex(ValueError, '^Invalid numeric W$'):
                    self.create(self.layout, device, dict(body='separate', W='1002.5'))
                native_create.assert_not_called()
