# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the versioned SRAM area, measured release and LEF guard."""
from decimal import Context, Decimal, localcontext
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.sram.timing.check import ROOT, _release_kit
from checks.sram.timing.inputs import resolve_release
from generators.sram import install
from generators.sram.contract import load_contract
from generators.sram.liberty_release import regenerate_release
from generators.sram.timing import liberty


class SramLibertyAreaGuard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(dir=build)))
        cls.kit = cls.work / 'kit'
        _release_kit(cls.kit)
        cls.contract = load_contract()
        cls.source = ROOT / 'sram/liberty'
        cls.source_v55 = ROOT / 'sram/liberty_v55'

    def install_release(self, version):
        (self.kit / 'tech/kit.json').write_text(json.dumps({'version': version}))
        return install.install_views(self.kit)

    def test_version_selection_and_exact_area_round_trip(self):
        for version in ('4.5', '5.0', '5.5'):
            with self.subTest(version=version):
                source = self.source_v55 if version == '5.5' else self.source
                with localcontext(Context(prec=7)):
                    target = self.install_release(version)
                installed = target / 'liberty'
                record, pairs, _ = resolve_release(ROOT, self.kit, self.contract)
                self.assertEqual((installed / 'record.json').read_bytes(), (source / 'record.json').read_bytes())
                self.assertEqual(len(list(installed.iterdir())), 7)
                self.assertEqual(record['cases']['completed_cases'], 4680)
                with localcontext(Context(prec=7)):
                    regenerated = regenerate_release(record, contract=self.contract)
                for path in (path for pair in pairs.values() for path in pair):
                    self.assertEqual(path.read_bytes(), (source / path.name).read_bytes())
                    self.assertEqual(regenerated[path.name], path.read_bytes())
                    if version != '5.5':
                        self.assertNotIn(b'    area :', regenerated[path.name])
        lef = next((target / 'lef').glob('*.lef')).read_text()
        width, height = re.search(r'SIZE (\S+) BY (\S+) ;', lef).groups()
        area = Decimal(width) * Decimal(height)
        self.assertEqual(area, Decimal('1314.2262'))
        early, late = (liberty.read_library(path.read_text(), 'tt', view, measured=True)
                       for path, view in zip(pairs['tt'], ('min', 'max'), strict=True))
        with localcontext(Context(prec=7)):
            self.assertEqual(liberty.macro_area_um2(self.contract), area)
            rendered = liberty.emit_release_pair(early, late, contract=self.contract, area_um2=area)
        for path, view, expected in zip(pairs['tt'], ('min', 'max'), (early, late), strict=True):
            self.assertIn('    area : 1314.2262;', rendered[path.name])
            self.assertEqual(rendered[path.name].encode(), regenerated[path.name])
            self.assertEqual(liberty.read_library(rendered[path.name], 'tt', view, measured=True,
                                                  expected_area_um2=area, require_area=True), expected)

    def test_release_pair_preserves_areas_just_outside_tolerance(self):
        names = [liberty.library_name(self.contract, 'ss', view) + '.lib' for view in ('min', 'max')]
        early, late = (liberty.read_library((self.source_v55 / name).read_text(), 'ss', view, measured=True)
                       for name, view in zip(names, ('min', 'max'), strict=True))
        with localcontext(Context(prec=28)):
            for value, endpoint in (('1314.22609999999999999999999999999999999', '1314.2261'),
                                    ('1314.22630000000000000000000000000000001', '1314.2263')):
                with self.subTest(area=value):
                    area = Decimal(value)
                    rendered = liberty.emit_release_pair(early, late, contract=self.contract, area_um2=area)
                    for name, view in zip(names, ('min', 'max'), strict=True):
                        self.assertIn(f'    area : {value};', rendered[name])
                        with self.assertRaisesRegex(ValueError, 'area .* differs'):
                            liberty.read_library(rendered[name], 'ss', view, measured=True,
                                                 expected_area_um2=Decimal('1314.2262'))
                    with patch.object(liberty, 'format_macro_area', return_value=endpoint):
                        with self.assertRaisesRegex(ValueError, 'area differs after Liberty round trip'):
                            liberty.emit_release_pair(early, late, contract=self.contract, area_um2=area)

    def test_guard_rejects_missing_and_invalid_area(self):
        target = self.install_release('5.5')
        path = next((target / 'liberty').glob('*__ss_*__min.lib'))
        original = path.read_text()
        self.addCleanup(path.write_text, original)
        valid = ('1314.2261', '1314.2263', '/* before */ 1314.2262 /* after */')
        invalid = (None, '0', 'NaN', '13 /* boundary */ 14.2262', '13 14.2262', '1314.2262 \\',
                   '1314.2262 // comment\n', '// comment\n 1314.2262',
                   '1314.22630000000000000000000000000000001', '1314.22609999999999999999999999999999999')
        for value in (*valid, *invalid):
            with self.subTest(area=value):
                text = original.replace('area : 1314.2262;', '' if value is None else f'area : {value};')
                path.write_text(text)
                for check in (
                    lambda: liberty.read_library(text, 'ss', 'min', measured=True,
                                                 expected_area_um2=Decimal('1314.2262'), require_area=True),
                    lambda: install.check_sram_liberty_areas(self.kit, target),
                ):
                    if value in valid:
                        check()
                    else:
                        with self.assertRaisesRegex(ValueError, 'area'):
                            check()
