# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check converter bench conditions when publishing corner observations."""
import json
import tomllib
import unittest

from checks.mixed import corners
from examples.mixed.converter.refresh_corners import refresh
from tests import test_converter_corners


class RefreshConditionsTests(unittest.TestCase):
    def test_refresh_rejects_invalid_conditions_without_writing(self):
        missing = object()
        for corner, field, value in (
                ('ss', 'temperature_c', -40), ('ff', 'supply_v', 1.1),
                ('ff', 'temperature_c', 125), ('ss', 'supply_v', .9),
                ('ff', 'supply_v', True), ('ss', 'temperature_c', '125'),
                ('ss', 'supply_v', None), ('ff', 'temperature_c', []),
                ('ss', 'temperature_c', missing), ('ss', 'supply_v', missing),
                ('ff', 'temperature_c', missing), ('ff', 'supply_v', missing)):
            with self.subTest(corner=corner, field=field, value='missing' if value is missing else value):
                root, record, readme, mixed = test_converter_corners.CornerTests.refresh_fixture(self)
                original_record = record.read_bytes()
                original_readme = readme.read_bytes()
                sweep = mixed['measurements']['corners'][corner]
                if value is missing:
                    del sweep[field]
                else:
                    sweep[field] = value
                output = root/'mixed.json'
                output.write_text(json.dumps(mixed))

                with self.assertRaisesRegex(ValueError, rf'\b{corner}\b.*\b{field}\b'):
                    refresh(output, root)

                self.assertEqual(record.read_bytes(), original_record)
                self.assertEqual(readme.read_bytes(), original_readme)

    def test_refresh_accepts_equal_json_numbers_and_publishes_changed_delay(self):
        root, record, readme, mixed = test_converter_corners.CornerTests.refresh_fixture(self)
        original_readme = readme.read_text()
        results = mixed['measurements']['corners']
        for sweep in results.values():
            sweep['temperature_c'] = float(sweep['temperature_c'])
            sweep['supply_v'] = int(sweep['supply_v'])

        slow = results['ss']['conversions'][0]
        slow['delay_ps'] += 1
        mixed['error'] = corners.record_errors(results, record)[0]
        self.assertIn('ss VIN=0.55 V delay_ps', mixed['error'])
        output = root/'mixed.json'
        output.write_text(json.dumps(mixed))

        refresh(output, root)

        self.assertEqual(tomllib.loads(record.read_text()), results)
        old_row = next(line for line in original_readme.splitlines() if line.startswith('| 0.55 |'))
        cells = old_row.split(' | ')
        cells[3] = f'{slow["delay_ps"]:.1f}'
        self.assertEqual(readme.read_text(), original_readme.replace(old_row, ' | '.join(cells), 1))
