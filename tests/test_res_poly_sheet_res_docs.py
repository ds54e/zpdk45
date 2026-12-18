# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
from hashlib import sha256
import json
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from docs.guide.generate_reference import user_pages
from generators.klayout.release import Projection
from models.fit import limits
from models.passive.generate import Inputs
from tests.release_support import PUBLISHED_LIMITS_SHA256

ROOT = Path(__file__).resolve().parents[1]


class ResPolySheetResistanceTests(unittest.TestCase):
    def test_shipped_model_and_deferral_are_documented(self):
        for document, release in (('devices/README.md', None), ('models/passive/README.md', None),
                                  ('docs/limits.md', (5, 5)), ('docs/limits.md', (6, 0))):
            with self.subTest(document=document, release=release):
                if release is not None:
                    selected = lambda directory: Projection(directory, selected=release)
                    # The source tree has no sealed 5.5 receipts yet.
                    with patch.object(limits, 'Projection', selected), patch.object(limits, 'v55_lines', return_value=[]):
                        content = limits.render()
                else:
                    content = (ROOT / document).read_text()
                paragraphs = content.replace('`', '').split('\n\n')
                paragraph = next((' '.join(p.split()) for p in paragraphs if 'shipped' in p and 'placeholder' in p), '')
                self.assertIn('shipped res_poly model uses the generic poly sheet resistance of '
                              '7.8 ohm/sq from tech/stack.json as a placeholder', paragraph)
                self.assertRegex(paragraph, r'(?:pending a dedicated silicide-blocked sheet resistance in|'
                                 r'A dedicated(?:, version-gated)? silicide-blocked (?:polyres )?'
                                 r'sheet resistance is deferred to) v7\.0\.')
                if document.endswith('README.md'):
                    self.assertIn('The source leaves the silicide status unspecified.', paragraph)

    def test_release_45_limits_match_the_approved_projection(self):
        for release in ((4, 5), (5, 0)):
            selected = lambda directory: Projection(directory, selected=release)
            with self.subTest(release=release), patch.object(limits, 'Projection', selected):
                digest = sha256(limits.render().encode('utf-8')).hexdigest()
                self.assertEqual(digest, PUBLISHED_LIMITS_SHA256[release])

    def test_device_contract_schema_and_bounds_are_frozen(self):
        digest = sha256((ROOT / 'devices/res_poly.json').read_bytes()).hexdigest()
        self.assertEqual(digest, '36b9c7305c4c683b5765da71ea39502248f9e349a7779f980465fc0c58f2fa8f')
        for name in ('res_poly', 'cap_mom', 'dio_np', 'dio_pn'):
            with self.subTest(device=name):
                text = (ROOT / 'devices' / f'{name}.json').read_text()
                for stale in ('Geometry-only', 'no electrical value or model', 'no LVS'):
                    self.assertNotIn(stale, text)
                description = json.loads(text)['description']
                for feature in ('predictive SPICE subcircuit', 'zpdk45_passive.lib', 'KLayout LVS comparison'):
                    self.assertIn(feature, description)

    def test_typical_square_matches_shipped_library(self):
        data = Inputs()
        library = (ROOT / 'models/lib/zpdk45_passive.lib').read_text()
        typical = library.split('.lib typ\n', 1)[1].split('.endl', 1)[0]
        resistor = typical.split('.subckt res_poly ', 1)[1].split('.ends res_poly', 1)[0]
        self.assertIn('R_body A B body r={_contract_ok*1*(7.7999999999999998*L/W+16)}', resistor.splitlines())
        self.assertEqual(data.quantity('poly', 'sheet_res_ohm_sq'), 7.8)
        self.assertEqual(data.resistance(W=500, L=500), 7.8 + 16)
        with self.assertRaises(ValueError):
            data.resistance(W=501, L=500)

    def test_roadmap_lists_the_planned_model(self):
        path, tech = Path('docs/roadmap.md'), ROOT / 'tech'
        overlay = copytree(tech, Path(self.enterContext(TemporaryDirectory())) / 'tech')
        self.assertEqual((ROOT / path).read_text(), user_pages(ROOT, Projection(tech))[path])
        tag, scope = '| 7.0 (planned) |', 'silicide-blocked sheet resistance for `res_poly`'
        row = (f'{tag} Add a dedicated, version-gated {scope} and preserve the shipped 4.5–5.5 models. | '
               'Use the dedicated sheet resistance when selecting 7.0 |')
        for selected, expected in (((4, 0), []), ((4, 5), []), ((5, 5), [row])):
            page = user_pages(ROOT, Projection(tech, selected=selected, overlay=overlay))[path]
            planned = [line for line in page.splitlines() if tag in line or scope in line]
            self.assertEqual(planned, expected, f'Release {selected}')
