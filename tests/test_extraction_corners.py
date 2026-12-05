# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the approved wire corners and their relocatable installation."""
from decimal import Decimal
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from generators.klayout import release
from generators.pex import corners, generate


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT/'tech/extraction_corners.json'
MODULE = 'generators/pex/corners.py'
TABLE = 'libs.tech/pex/extraction_corners.json'
FACTORS = ('metal_sheet_r_multiplier', 'via_r_per_cut_multiplier',
           'interconnect_c_multiplier')
ELBOW = 'metal10_elbow_excess_squares'


class ExtractionCornersTests(unittest.TestCase):
    def setUp(self):
        self.original = SOURCE.read_bytes()
        self.kit = dict(json.loads((ROOT/'tech/kit.json').read_bytes()),
                        version='1.5', selectable_versions=['1.3', '1.5'])
        owners = [group for group in self.kit['components']
                  if 'tech/extraction_corners.json' in group['files']]
        self.assertEqual(len(owners), 1)
        self.owner = owners[0]
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.install('1.5')

    def install(self, version):
        release.selectable_versions(self.kit, requested=version)
        marker = self.work/'tech/kit.json'
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(json.dumps({'version': version}))
        generate.install_corners(self.work, selected=release.version(version),
                                 owner=self.owner['release'])

    def load(self, selector='typ', **kwargs):
        return corners.load_corner(selector, kit_root=self.work, **kwargs)

    def replace_document(self, change, diagnostic):
        document = json.loads(self.original)
        change(document)
        self.replace_bytes(json.dumps(document).encode(), diagnostic)

    def replace_bytes(self, data, diagnostic):
        path = self.work/TABLE
        self.assertNotEqual(data, self.original)
        try:
            path.write_bytes(data)
            # Each read validates the whole declaration, including unselected rows.
            with self.assertRaisesRegex(ValueError, rf'extraction_corners\.json: .*(?:{diagnostic})'):
                self.load()
        finally:
            path.write_bytes(self.original)
        self.assertEqual(self.load().selector, 'typ')

    def test_approved_rows_in_fresh_and_relocated_installation(self):
        self.assertEqual(self.owner['release'], '1.4')
        self.assertEqual(set(self.owner['installed']), {TABLE, MODULE})
        self.assertTrue(self.owner['required'])
        self.assertIn('tests/test_extraction_corners.py', self.owner['files'])
        self.assertIn(MODULE, self.owner['files'])
        relocated = self.work/'relocated'
        # Move the generated parts to a different root without a checkout.
        relocated.mkdir()
        for name in ('tech', 'libs.tech', 'generators'):
            shutil.copytree(self.work/name, relocated/name)
        for root in (self.work, relocated):
            self.assertEqual((root/TABLE).read_bytes(), self.original)
            self.assertEqual((root/MODULE).read_bytes(), (ROOT/MODULE).read_bytes())
            for selector, expected in (
                ('low', ('0.90', '0.85', '0.95')),
                ('typ', ('1', '1', '1')),
                ('high', ('1.10', '1.15', '1.05')),
            ):
                with self.subTest(root=root, selector=selector):
                    row = corners.load_corner(selector, kit_root=root)
                    self.assertEqual(row.selector, selector)
                    self.assertEqual(tuple(getattr(row, field) for field in FACTORS),
                                     tuple(map(Decimal, expected)))
                    self.assertEqual(row.metal10_elbow_excess_squares, Decimal('0.386'))
        (relocated/TABLE).unlink()
        with self.assertRaisesRegex(FileNotFoundError, r'extraction_corners\.json'):
            corners.load_corner('typ', kit_root=relocated)
        self.assertEqual(self.load().selector, 'typ')

    def test_downgrade_removes_table_and_reader(self):
        self.install('1.3')
        self.assertFalse((self.work/TABLE).exists())
        self.assertFalse((self.work/MODULE).exists())
        with self.assertRaisesRegex(ValueError, 'requires kit release 1.4'):
            self.load()
        self.install('1.5')
        self.assertEqual((self.work/TABLE).read_bytes(), self.original)
        self.assertEqual(self.load().selector, 'typ')

    def test_unapproved_ordered_decimal_and_elbow_sign_are_rejected(self):
        # The extra digits round back to 0.90 in binary float and preserve
        # low < typ < high. Only the exact-value check can reject this input.
        self.replace_bytes(self.original.replace(b'0.90', b'0.900000000000000001'),
                           r'low\.metal_sheet_r_multiplier: expected the approved factor')
        self.replace_bytes(self.original.replace(b'0.90', b'0.91'),
                           r'low\.metal_sheet_r_multiplier: expected the approved factor')
        self.replace_bytes(self.original.replace(b'0.386', b'-0.386', 1),
                           r'low\.metal10_elbow_excess_squares: expected the approved \+0\.386')

    def test_rejects_invalid_factors_and_order(self):
        for value in (0, -1, True, '0.90', None, float('nan'), float('inf'), -float('inf')):
            with self.subTest(value=value):
                self.replace_document(lambda data: data['corners']['low'].update({FACTORS[0]: value}),
                                      'positive factor|finite number|nonfinite number')
        self.replace_document(lambda data: data['corners']['typ'].update({FACTORS[0]: 1.01}),
                              'expected a unit factor')
        self.replace_document(lambda data: data['corners']['high'].update({FACTORS[1]: 0.85}),
                              'expected low < typ < high')

    def test_rejects_missing_extra_and_duplicate_keys(self):
        for change, diagnostic in (
            (lambda data: data.pop('provenance'), 'declaration: missing keys'),
            (lambda data: data.update(unexpected=1), 'declaration: .*extra keys'),
            (lambda data: data['corners'].pop('low'), 'corners: missing keys'),
            (lambda data: data['corners'].update(early=data['corners']['low']), 'corners: .*extra keys'),
            (lambda data: data['corners']['typ'].pop(ELBOW), 'typ: missing keys'),
            (lambda data: data['corners']['high'].update(unexpected=1), 'high: .*extra keys'),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.replace_document(change, diagnostic)
        for key, initial, duplicate in (
            ('release', b'"release": "1.4",', b'"release": "1.4", "release": "1.4",'),
            ('low', b'"low": {', b'"low": {}, "low": {'),
            (FACTORS[0], b'"metal_sheet_r_multiplier": 0.90,',
             b'"metal_sheet_r_multiplier": 0.90, "metal_sheet_r_multiplier": 0.90,'),
        ):
            with self.subTest(key=key):
                self.replace_bytes(self.original.replace(initial, duplicate, 1), f'duplicate key {key!r}')

    def test_rejects_unsupported_metadata_and_requests(self):
        for field, wrong in (
            ('schema_version', True), ('release', '1.3'), ('release', '1.5'),
            ('reference_temperature_c', 125),
            ('units', {}), ('capacitance_terms', ['mutual']),
            ('elbow_scope', {'layer': 'metal9'}), ('provenance', {}),
        ):
            with self.subTest(field=field):
                self.replace_document(lambda data: data.update({field: wrong}), field)
        for selector in ('tt', 'ss', 'HIGH', '', None, []):
            with self.subTest(selector=selector), self.assertRaisesRegex(ValueError, 'unknown wire corner'):
                self.load(selector)
        for temperature in (-40, 125, '27', None):
            with self.subTest(temperature=temperature), self.assertRaisesRegex(ValueError, 'only 27 °C'):
                self.load(temperature_c=temperature)

    def test_installed_kit_version_must_be_canonical_and_at_least_1_4(self):
        marker = self.work/'tech/kit.json'
        for version in ('1.4', '1.5', '1.6', '1.10', '2.0'):
            with self.subTest(version=version):
                marker.write_text(json.dumps({'version': version}))
                self.assertEqual(self.load().selector, 'typ')
        for version in ('1.2', '1.3', '1.04', '01.5', 'v1.5', '1.5.0', '1.5\n',
                        ' 1.5', '+1.5', '１.５', '', None, 1.5, [1, 5]):
            with self.subTest(version=version):
                marker.write_text(json.dumps({'version': version}))
                with self.assertRaisesRegex(ValueError, 'requires kit release 1.4 or later'):
                    self.load()
        marker.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'requires kit release 1.4 or later'):
            self.load()

    def test_installer_rejects_corrupt_source_without_replacing_installed_table(self):
        candidate = self.work/'tech/extraction_corners.json'
        candidate.write_bytes(self.original.replace(b'0.95', b'0.96', 1))
        with self.assertRaisesRegex(ValueError, r'low\.interconnect_c_multiplier'):
            generate.install_corners(self.work, selected=(1, 4), owner='1.4', source=candidate)
        self.assertEqual((self.work/TABLE).read_bytes(), self.original)
        candidate.write_bytes(self.original)
        generate.install_corners(self.work, selected=(1, 4), owner='1.4', source=candidate)
        self.assertEqual(self.load().selector, 'typ')
