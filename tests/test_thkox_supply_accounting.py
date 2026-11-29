# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check signed supply reporting for balanced held output observations."""
from copy import deepcopy
from math import isclose
import unittest
from unittest.mock import patch

from generators.klayout.release import ROOT, kit_version


REFERENCE_A = 34.375e-6
CURRENT_DELTA_A = 1e-15


def supply_mismatches(record, expected):
    measured = {
        'raw_supply_A': record['raw_supply_A'],
        'core_supply_A': record['core_supply_A'],
        'deviations.raw_supply_A': record['deviations']['raw_supply_A'],
    }
    return {field: dict(measured_A=measured[field], expected_A=amps)
            for field, amps in expected.items()
            if not isclose(measured[field], amps, rel_tol=0, abs_tol=CURRENT_DELTA_A)}


def with_metered_resistor(circuit, point, start, end, resistance):
    circuit, point = deepcopy(circuit), point.copy()
    # Add the observation to the current ledger only. The supply meters point
    # from the rails to ground, so outward branch current reduces their readings.
    current = (point[f'v({start})'] - point[f'v({end})']) / resistance
    circuit.meter('vtest_load', start, end)
    point['i(vtest_load)'] = current
    for node, outward in ((start, current), (end, -current)):
        if node != '0':
            point[f'i(v{node})'] -= outward
    return circuit, point


@unittest.skipUnless(kit_version() >= (1, 2), 'thick-oxide supply accounting requires kit 1.2')
class SupplyAccountingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.models.thkox import loaded, loaded_bench
        from models.fit.thkox import inputs, nominal
        from tests.test_thkox_loaded import LoadedThickOxideTests

        cls.loaded = loaded
        cls.fixture = loaded_bench
        cls.output_point = LoadedThickOxideTests().output_point
        cls.contracts = {p: inputs.contract(p) for p in 'np'}
        cls.ranges = loaded.read_range(ROOT / loaded.DECLARATION, cls.contracts)['devices']
        cls.rows = {(contract['name'], length): row
                    for p, contract in cls.contracts.items()
                    for row in nominal.target(p)[3:5]
                    for length in row['condition']['L_nm']}

    def test_drive_low(self):
        self.check_drive(0, 'positive', 'plus')

    def test_drive_high(self):
        self.check_drive(1, 'negative', 'minus')

    def check_drive(self, drive, state, high):
        circuit = self.fixture.output_circuit([], self.contracts, drive)
        point = self.output_point(circuit, drive)
        baseline_raw = (-point[f'i(vsteer_p_{high}_d)']
                        + point['i(vgref_n)'] + point['i(vgref_p)'])
        raw_goal = self.fixture.BoardPath().goal()['diagonal_A'] + 2 * REFERENCE_A

        audit = self.loaded.Audit()
        baseline = self.loaded.output_state(circuit, point, drive, self.ranges, self.rows, audit)
        with self.subTest(drive=drive, branch='baseline'):
            self.assertEqual(audit.failures, [])
            self.assertEqual((baseline['state'], baseline['held_input_V']), (state, drive))
            self.check_supply(baseline, baseline_raw, 0.0, raw_goal)

        for branch, start, end, resistance, raw_delta, core_delta in (
            ('raw-to-core', 'raw', 'core', 800_000, 1e-6, -1e-6),
            ('core-to-ground', 'core', '0', 500_000, 0.0, 2e-6),
        ):
            with self.subTest(drive=drive, branch=branch):
                variant, observed = with_metered_resistor(circuit, point, start, end, resistance)
                audit = self.loaded.Audit()
                record = self.loaded.output_state(variant, observed, drive, self.ranges, self.rows, audit)
                self.assertEqual(audit.failures, [])
                for field in ('state', 'held_input_V', 'stimulus', 'latch_V', 'termination_V',
                              'termination_mean_V', 'differential_V', 'termination_current',
                              'diagonal', 'devices'):
                    self.assertEqual(record[field], baseline[field], field)
                self.check_supply(record, baseline_raw + raw_delta, core_delta, raw_goal)

    def check_supply(self, record, raw, core, raw_goal):
        expected = {'raw_supply_A': raw, 'core_supply_A': core, 'deviations.raw_supply_A': raw - raw_goal}
        self.assertEqual(supply_mismatches(record, expected), {})

        measured_raw = record['raw_supply_A']
        measured_core = record['core_supply_A']
        deviation = record['deviations']['raw_supply_A']
        controls = (
            ('folded core', dict(raw_supply_A=measured_raw + measured_core, core_supply_A=0.0),
             {'raw_supply_A', 'core_supply_A'} if core else set()),
            ('unsigned core', dict(core_supply_A=abs(measured_core)),
             {'core_supply_A'} if core < 0 else set()),
            ('shifted deviation', dict(deviations={**record['deviations'], 'raw_supply_A': deviation + REFERENCE_A}),
             {'deviations.raw_supply_A'}),
        )
        for control, changes, fields in controls:
            with self.subTest(control=control):
                trial = deepcopy(record)
                with patch.dict(trial, changes):
                    failures = supply_mismatches(trial, expected)
                    self.assertEqual(failures.keys(), fields, failures)
                self.assertEqual(supply_mismatches(trial, expected), {}, 'restored record')
