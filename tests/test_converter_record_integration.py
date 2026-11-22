# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the converter record's source coverage and layout validation calls."""
import ast
import hashlib
import inspect
import unittest

from checks.common import ROOT
from checks.mixed.layout_check import add_layout
from examples.mixed.converter.supply_budget import measurement_hashes, read_record


class ConverterRecordIntegration(unittest.TestCase):
    def test_current_record_tracks_the_supply_and_wire_estimators(self):
        hashes = measurement_hashes({})
        recorded = read_record()['input_hashes']
        for source, relative in (
                ('supply_budget', 'examples/mixed/converter/supply_budget.py'),
                ('wire_loads', 'checks/mixed/wire_loads.py'),
                ('pad_resistance', 'checks/mixed/pad_resistance.py')):
            with self.subTest(source=source):
                digest = hashlib.sha256((ROOT / relative).read_bytes()).hexdigest()
                self.assertEqual(hashes[source], digest)
                self.assertEqual(recorded[source], digest)

    def test_layout_calls_both_validators(self):
        layout, = ast.parse(inspect.getsource(add_layout)).body
        # Check the layout entry point without running its native tools.
        calls = [stmt.value.func.id for stmt in layout.body
                 if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
                 and isinstance(stmt.value.func, ast.Name)]
        for validator in ('verify_current_record', 'require_published_layout'):
            with self.subTest(validator=validator):
                self.assertIn(validator, calls)
