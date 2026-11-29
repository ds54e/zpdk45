# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check which DC sweep supplies the shared full-gate, low-drain point."""

from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks.models.thkox import bench, criteria, installed
from generators.klayout.release import includes
from models.fit.thkox import inputs
from tests.test_thkox_probe_currents import fixture_cards, geometry_columns, write_observations
from tests.test_thkox_targets import fixture


SIZE_NM = (1250, 1800)


def measure(directory, contract, oxide, clean, changes):
    def execute(_executable, work, text):
        device, writes = fixture_cards(text)
        bias = contract['bench']
        rail = Decimal(str(bias['source_and_body_V']))
        work.mkdir()
        for label, _, points in bench.sweeps(contract):
            name = label + '.dat'
            rows = []
            for gate, drain in points:
                point = float(gate), float(drain)
                current = changes.get((label, point), clean.get(point, 0))
                scale = {'transfer': gate, 'output': drain}.get(label, rail + drain)
                values = [rail + drain, rail + gate, rail, rail, bias['supply_V'], bias['temperature_C'],
                          -current, 0, 0, 0, *([0] * len(bench.DYNAMIC))]
                rows.append((scale, dict(zip(writes[name], values, strict=True))))
            scale_name = 'v-sweep' if label in ('transfer', 'output') else 'v(d)'
            write_observations(work, name, writes[name], scale_name, rows)
        write_observations(work, 'geometry.dat', writes['geometry.dat'], 'v(d)',
                           [(scale, geometry_columns(device, contract))])
        return 0, ''

    devices = bench.circuit(contract, *SIZE_NM, [])
    with patch.object(bench, 'execute', execute):
        return bench.measure(None, directory, contract, bench.deck(contract, devices, oxide), *SIZE_NM, oxide)


class ThickOxideTransferEndpointTests(unittest.TestCase):
    def test_transfer_and_output_readings_are_independent(self):
        for polarity in ('nmos', 'pmos'):
            with self.subTest(polarity=polarity), tempfile.TemporaryDirectory() as scratch:
                table, comparison, settings, coupons = fixture(polarity)
                contract = inputs.contract(polarity[0])
                rows = {int(row['id'][-2:]): row for row in table['rows']}
                clean = coupons[SIZE_NM].copy()
                sign = 1 if polarity == 'nmos' else -1
                clean[0, sign * 1.8] /= 2  # Put the off-current ratio inside its band.
                transfer = rows[13]['condition']
                _, middle_gate, full_gate = transfer['VGS_V']
                low_drain = transfer['VDS_V']
                shared = full_gate, low_drain
                middle = clean[middle_gate, low_drain]
                first_drain, second_drain, _ = rows[12]['condition']['VDS_V']

                def score(label, changes):
                    currents, measured, observation = measure(
                        Path(scratch) / label, contract, rows[4], clean, changes)
                    scores = criteria.check_nominal(table, comparison, settings | measured,
                                                    coupons | {SIZE_NM: currents})
                    return scores, observation

                row12, row13 = ((rows[index]['id'], *SIZE_NM) for index in (12, 13))
                baseline, observation = score('clean', {})
                self.assertEqual({key: row for key, row in baseline.items() if row['status'] != 'pass'}, {})
                installed.require_matching_sweep_endpoint(observation['sweep_endpoint'])
                for label, analysis, value, expected in (
                        ('flat-transfer', 'transfer', middle, 'fail'),
                        ('zero-transfer', 'transfer', 0, 'fail'),
                        ('flat-output', 'output', middle, 'pass')):
                    with self.subTest(control=label):
                        scores, observation = score(label, {(analysis, shared): value})
                        self.assertEqual(scores[row13]['status'], expected)
                        if label == 'zero-transfer' and polarity == 'nmos':
                            # The nMOS output comparison also requires a valid transfer threshold.
                            self.assertEqual(scores[row12], dict(
                                status='fail', reason='missing or ambiguous constant-current crossing'))
                        else:
                            self.assertEqual(scores[row12], baseline[row12])
                        endpoint = observation['sweep_endpoint']
                        self.assertEqual(endpoint['VGS_V'], full_gate)
                        self.assertEqual(endpoint['VDS_V'], low_drain)
                        for sweep in ('transfer', 'output'):
                            expected_current = value if sweep == analysis else clean[shared]
                            self.assertEqual(endpoint[sweep + '_ID_A'], float(expected_current))
                        with self.assertRaisesRegex(ValueError, 'transfer current .* differs from output current'):
                            installed.require_matching_sweep_endpoint(endpoint)

                # The frozen output row does score the first of these drain points.
                scores, _ = score('flat-scored-output', {
                    ('output', (full_gate, first_drain)): clean[full_gate, second_drain],
                })
                self.assertEqual(scores[row12]['status'], 'fail')
                self.assertEqual(scores[row13], baseline[row13])
                restored, observation = score('restored', {})
                self.assertEqual(restored, baseline)
                installed.require_matching_sweep_endpoint(observation['sweep_endpoint'])

    def test_release_ownership(self):
        test_path = 'tests/' + Path(__file__).name
        self.assertFalse(includes(test_path, (1, 1)))
        self.assertTrue(includes(test_path, (1, 2)))
