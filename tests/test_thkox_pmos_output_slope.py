# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bind the installed pMOS output shape report to the signed DC readings."""

from decimal import Decimal
from itertools import pairwise
import json
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


ROW_ID = 'P-TO-12'
GEOMETRY = (1250, 1800)
BIASES = ((-1.8, -0.45), (-1.8, -0.90), (-1.8, -1.80))
READINGS = dict(zip(BIASES, map(Decimal, ('-12.5000e-6', '-20.3125e-6', '-31.2500e-6')), strict=True))
INCREASES = 'successive_increases_A'
DECREASE = 'decrease_in_slope_A_per_V'
COUPON = f'{ROW_ID} W={GEOMETRY[0]} nm L={GEOMETRY[1]} nm'


def differences(readings, row):
    signed = [readings[bias] for bias in BIASES]
    increases = [right - left for left, right in pairwise(map(abs, signed))]
    first, second = increases
    # Decimal division supplies the only rounding in the numerical comparison.
    decrease = first / Decimal('0.45') - second / Decimal('0.90')
    status = 'pass' if first > 0 and second > 0 and decrease > 0 else 'fail'

    errors = {}

    def compare(field, expected, observed):
        if observed != expected:
            errors[field] = f'{COUPON} {field}: expected {expected}, observed {observed}'

    for field, expected in (('signed_ID_A', signed), (INCREASES, increases)):
        observed = row.get(field)
        if isinstance(observed, (list, tuple)) and len(observed) == len(expected):
            for index, (want, got) in enumerate(zip(expected, observed, strict=True)):
                compare(f'{field}[{index}]', want, got)
        else:
            compare(field, expected, observed)
    compare(DECREASE, decrease, row.get(DECREASE))
    compare('status', status, row.get('status'))
    return errors


@unittest.skipUnless(kit_version() >= (1, 2), 'pMOS output slope requires kit 1.2')
class ThickOxidePmosOutputSlope(unittest.TestCase):
    def measure(self, readings):
        from checks.models.thkox import bench, installed
        from models.fit.thkox import inputs
        from tests.test_thkox_targets import fixture

        table, comparison, settings, coupons = fixture('pmos')
        contract = inputs.contract('p')
        paths = bench.libraries(inputs.ROOT / 'models/lib')
        measured_settings = {key: settings[key] for key in ('supply_V', 'TOXE_nm', 'EPSROX')}
        nominal_width = contract['parameters']['W']['min']

        def acquire(_executable, _directory, _contract, _deck, width, length, _oxide):
            size = (width, length)
            if size in coupons:
                currents = coupons[size].copy()
            else:
                scale = Decimal(str(width)) / nominal_width
                currents = {bias: current * scale for bias, current in coupons[nominal_width, length].items()}
            if size == GEOMETRY:
                currents.update(readings)
            geometry = dict(w=width * 1e-9, l=length * 1e-9, nf=1, m=1)
            return currents, measured_settings.copy(), dict(geometry=geometry)

        with patch.object(bench, 'measure', side_effect=acquire):
            return installed.measure_pair_member(None, inputs.ROOT / 'build', contract,
                                                 table, comparison, paths)

    def output_row(self, rows):
        matches = [row for row in rows if row['id'] == ROW_ID]
        sizes = [(row.get('W_nm'), row.get('L_nm')) for row in matches]
        self.assertEqual(len(matches), 1, f'{COUPON} row count: expected 1, observed {len(matches)} at {sizes}')
        self.assertEqual(sizes, [GEOMETRY], f'{COUPON} geometry: expected {[GEOMETRY]}, observed {sizes}')
        return matches[0]

    def assert_membership(self, member, errors, failed_rows):
        self.assertEqual([row for row in member['rows'] if row['status'] != 'pass'], failed_rows)
        self.assertEqual([json.loads(error) for error in errors], json.loads(json.dumps(failed_rows, default=str)))

    def assert_passing_report(self, readings):
        member, errors = self.measure(readings)
        row = self.output_row(member['rows'])
        self.assertEqual(differences(readings, row), {})
        self.assertEqual(row['status'], 'pass', COUPON)
        self.assert_membership(member, errors, [])

    def test_report_fields_match_acquisition(self):
        from checks.models.thkox import installed

        self.assert_passing_report(READINGS)
        scored_row = installed.scored_row

        def wrong_interval(detail):
            first, second = detail[INCREASES]
            return {DECREASE: first / Decimal('0.45') - second / Decimal('0.45')}

        def swapped_increases(detail):
            return {INCREASES: detail[INCREASES][::-1]}

        for fault, expected in ((wrong_interval, [DECREASE]),
                                (swapped_increases, [f'{INCREASES}[0]', f'{INCREASES}[1]'])):
            def format_with_fault(row, width, length, result):
                detail = scored_row(row, width, length, result)
                if (row['id'], width, length) == (ROW_ID, *GEOMETRY):
                    return {**detail, **fault(detail)}
                return detail

            with self.subTest(fault=fault.__name__):
                with patch.object(installed, 'scored_row', side_effect=format_with_fault):
                    member, errors = self.measure(READINGS)
                row = self.output_row(member['rows'])
                mismatches = differences(READINGS, row)
                self.assertEqual(list(mismatches), expected, f'{COUPON} differences: {mismatches}')
                self.assert_membership(member, errors, [])

        self.assert_passing_report(READINGS)

    def test_strict_slope_follows_middle_current(self):
        changed = READINGS.copy()
        changed[BIASES[1]] = Decimal('-20.0000e-6')
        self.assert_passing_report(changed)

        changed[BIASES[1]] = Decimal('-18.7500e-6')
        member, errors = self.measure(changed)
        row = self.output_row(member['rows'])
        self.assertEqual(differences(changed, row), {})
        self.assertEqual(row[DECREASE], Decimal(0), f'{COUPON} {DECREASE}')
        self.assertEqual(row['status'], 'fail', COUPON)
        self.assert_membership(member, errors, [row])

        self.assert_passing_report(READINGS)
