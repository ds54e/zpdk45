# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check layer references in LEF lines with comments."""
import json
import unittest

from generators.digital.platform.routing import layer_map
from generators.pcells.tapvia import ROOT


LAYER_FIXTURES = {
    'PORT': """\
MACRO test_cell
  PIN A
    PORT
      LAYER {layer} ;{comment}
      RECT 0 0 1 1 ;
    END
  END A
END test_cell
""",
    'OBS': """\
MACRO test_cell
  OBS
    LAYER {layer} ;{comment}
    RECT 0 0 1 1 ;
  END
END test_cell
""",
    'VIA': """\
VIA test_via
  LAYER {layer} ;{comment}
    RECT 0 0 1 1 ;
END test_via
""",
    'technology declaration': """\
LAYER {layer}{comment}
  TYPE ROUTING ;
END {layer}
""",
}


class PlatformLayerCommentsTests(unittest.TestCase):
    def test_commented_layer_uses_the_same_drawing_pair(self):
        layers = json.loads((ROOT/'tech/layers.json').read_text())['layers']
        metal = next(layer for layer in layers if layer['name'] == 'metal2')
        expected = {'metal2': {'layer': metal['gds_layer'],
                               'datatype': metal['purposes']['drawing']}}
        for kind, fixture in LAYER_FIXTURES.items():
            with self.subTest(kind=kind):
                plain = fixture.format(layer='metal2', comment='')
                commented = fixture.format(layer='metal2', comment=' # layer annotation')
                self.assertEqual(layer_map(plain), expected)
                self.assertEqual(layer_map(commented), expected)

    def test_unknown_layer_before_comment_is_rejected(self):
        error = r'^LEF layer missing from tech/: missing_layer$'
        for kind, fixture in LAYER_FIXTURES.items():
            with self.subTest(kind=kind):
                lef = fixture.format(layer='missing_layer', comment=' # layer annotation')
                with self.assertRaisesRegex(ValueError, error):
                    layer_map(lef)

    def test_layers_mentioned_only_in_comments_are_ignored(self):
        lef = """\
  # LAYER missing_whole_line ;

LAYER metal2
  LAYER metal1;# LAYER missing_trailing
"""
        actual = layer_map(lef)
        self.assertEqual(actual, layer_map('LAYER metal2\n  LAYER metal1;\n'))
        self.assertEqual(list(actual), ['metal1', 'metal2'])
