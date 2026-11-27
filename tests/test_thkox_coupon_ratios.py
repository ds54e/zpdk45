# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check which unloaded DC coupon supplies each reported off-to-core ratio."""

from collections import Counter
from decimal import Decimal
from itertools import pairwise, product
import json
import unittest
from unittest.mock import patch

from generators.klayout import release


def row_key(row):
    return row['id'], row['W_nm'], row['L_nm']


def fill_output_trace(currents, points):
    """Fill the output sweep between the synthetic fixture's scored points."""
    gate = float(points[0][0])
    currents[gate, 0] = Decimal(0)
    anchors = [(d, currents[gate, float(d)]) for _, d in points if (gate, float(d)) in currents]
    for (start, left), (stop, right) in pairwise(anchors):
        for _, drain in points:
            if min(start, stop) < drain < max(start, stop):
                currents[gate, float(drain)] = left + (right - left) * (drain - start) / (stop - start)


class ThickOxideCouponRatios(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not release.uses_oxide(release.ROOT / 'tech', release.kit_version()):
            raise unittest.SkipTest('IO devices require the selected thick-oxide technology')

    def member_fixture(self, polarity):
        from checks.models.thkox import bench, installed
        from models.fit.thkox import inputs
        from tests.test_thkox_targets import fixture

        contract = inputs.contract(polarity)
        table, comparison, settings, reference = fixture(contract['polarity'])
        measured_settings = {key: settings[key] for key in ('supply_V', 'TOXE_nm', 'EPSROX')}
        paths = bench.libraries(inputs.ROOT / 'models/lib')
        row_id = polarity.upper() + '-TO-10'
        ratio_row = next(row for row in table['rows'] if row['id'] == row_id)
        device = contract['name']
        widths = installed.widths(contract)
        lengths = sorted(contract['parameters']['L']['values'])
        self.assertEqual((len(widths), len(set(widths))), (5, 5))
        self.assertEqual((len(lengths), len(set(lengths))), (2, 2))
        reference_width = min(widths)
        sweeps = {label: points for label, _, points in bench.sweeps(contract)}
        core, = (tuple(map(float, point)) for point in sweeps['core'])
        off, = (tuple(map(float, point)) for point in sweeps['off'])
        full_drive = tuple(map(float, sweeps['output'][-1]))
        for length in lengths:
            fill_output_trace(reference[reference_width, length], sweeps['output'])

        readings = {}
        for ordinal, (width, length) in enumerate(product(widths, lengths), 1):
            scale = Decimal(str(width)) / Decimal(str(reference_width))
            # Use a finite fraction of the width-scaled drive for exact probe ratios.
            core_current = reference[reference_width, length][full_drive] * scale * Decimal('0.3')
            readings[device, width, length] = (core_current * Decimal('0.005') * ordinal, core_current)

        def score(ledger):
            def measure(_executable, _work, measured_contract, _deck, width, length, _oxide):
                scale = Decimal(str(width)) / Decimal(str(reference_width))
                currents = {point: current * scale
                            for point, current in reference[reference_width, length].items()}
                currents[off], currents[core] = ledger[measured_contract['name'], width, length]
                probes = {label: dict(VGS_V=g, VDS_V=d, ID_A=currents[g, d],
                                      IG_A=0, IS_A=-currents[g, d], IB_A=0)
                          for label, (g, d) in [('off', off), ('core', core)]}
                geometry = dict(w=width * 1e-9, l=length * 1e-9, nf=1, m=1)
                return currents, measured_settings.copy(), dict(geometry=geometry, probes=probes)

            with patch.object(bench, 'measure', side_effect=measure):
                return installed.measure_pair_member(None, inputs.ROOT / 'build', contract,
                                                     table, comparison, paths)

        return score, readings, ratio_row, (device, widths[len(widths) // 2], lengths[-1])

    def ratio_rows(self, rows, keys):
        rows = [row for row in rows if row['id'].endswith('-10')]
        actual = Counter(map(row_key, rows))
        expected = Counter(keys)
        if actual != expected:
            missing = sorted((expected - actual).elements())
            repeated = sorted(key for key, count in actual.items() if count > 1)
            unexpected = sorted(actual.keys() - expected.keys())
            self.fail(f'Missing row keys {missing}. Repeated row keys {repeated}. Unexpected row keys {unexpected}.')
        return {row_key(row): row for row in rows}

    def assert_ratios(self, member, readings, ratio_row):
        keys = [(ratio_row['id'], width, length) for _, width, length in readings]
        self.assertCountEqual([(c['W_nm'], c['L_nm']) for c in member['coupons']],
                              [(width, length) for _, width, length in keys])
        rows = self.ratio_rows(member['rows'], keys)
        low, high = (Decimal(str(ratio_row['tolerance'][key])) for key in ('min', 'max'))
        for (device, width, length), (off, core) in readings.items():
            key = ratio_row['id'], width, length
            ratio = abs(off) / abs(core)
            verdict = 'pass' if low <= ratio <= high else 'fail'
            with self.subTest(device=device, W_nm=width, L_nm=length):
                self.assertEqual((rows[key].get('value'), rows[key]['status']), (ratio, verdict))

    def assert_failures(self, member, errors, expected):
        for source, rows in (
            ('details', (row for row in member['rows'] if row['status'] != 'pass')),
            ('errors', map(json.loads, errors)),
        ):
            with self.subTest(source=source):
                actual = [(row_key(row), Decimal(str(row['value'])), row['status']) for row in rows]
                self.assertEqual(actual, expected)

    def test_ratios_match_each_coupon(self):
        for polarity in 'np':
            with self.subTest(polarity=polarity):
                score, readings, ratio_row, _ = self.member_fixture(polarity)
                self.assertEqual(len(readings), 10)
                ratios = {abs(off) / abs(core) for off, core in readings.values()}
                self.assertEqual(len(ratios), len(readings))
                self.assertGreater(min(ratios), 0)
                self.assertLess(max(ratios), Decimal(str(ratio_row['tolerance']['max'])))
                member, errors = score(readings)
                self.assert_failures(member, errors, [])
                self.assert_ratios(member, readings, ratio_row)

    def test_only_damaged_long_coupon_fails_then_recovers(self):
        for polarity in 'np':
            with self.subTest(polarity=polarity):
                score, readings, ratio_row, geometry = self.member_fixture(polarity)
                damaged = readings.copy()
                _, core = readings[geometry]
                fault_ratio = Decimal('0.20')
                damaged[geometry] = (core * fault_ratio, core)
                _, width, length = geometry
                member, errors = score(damaged)
                self.assert_failures(member, errors, [((ratio_row['id'], width, length), fault_ratio, 'fail')])
                self.assert_ratios(member, damaged, ratio_row)

                member, errors = score(readings)
                self.assert_failures(member, errors, [])
                self.assert_ratios(member, readings, ratio_row)

    def test_equal_size_row_substitution_breaks_inventory(self):
        for polarity in 'np':
            with self.subTest(polarity=polarity):
                score, readings, ratio_row, (_, width, length) = self.member_fixture(polarity)
                member, _ = score(readings)
                row_id = ratio_row['id']
                keys = [(row_id, w, l) for _, w, l in readings]
                rows = member['rows'].copy()
                original = self.ratio_rows(rows, keys)
                missing = row_id, width, length
                repeated = min(key for key in original if key[2] == length)
                index = rows.index(original[missing])
                rows[index] = original[repeated]
                self.assertEqual(len(rows), len(member['rows']))

                with self.assertRaises(AssertionError) as caught:
                    self.ratio_rows(rows, keys)
                self.assertIn(f'Missing row keys {[missing]}', str(caught.exception))
                self.assertIn(f'Repeated row keys {[repeated]}', str(caught.exception))
                rows[index] = original[missing]
                self.assertEqual(self.ratio_rows(rows, keys), original)
