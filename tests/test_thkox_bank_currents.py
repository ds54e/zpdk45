# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reconcile the loaded report's signed per-unit currents with its ammeters."""
from copy import deepcopy
import math
from types import MappingProxyType
import unittest

from generators.klayout.release import kit_version


TERMINALS = 'DGSB'
ACTIVE_STEERING = {
    0: {'source': 'steer_p_plus', 'sink': 'steer_n_minus'},
    1: {'source': 'steer_p_minus', 'sink': 'steer_n_plus'},
}


@unittest.skipUnless(kit_version() >= (1, 2), 'Thick-oxide bank currents require kit 1.2')
class ThickOxideBankCurrents(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.models.thkox import loaded, loaded_bench
        from tests.test_thkox_bank_instances import expected_banks
        from tests.test_thkox_loaded import LoadedThickOxideTests

        LoadedThickOxideTests.setUpClass()
        balanced = LoadedThickOxideTests()
        rows = {(balanced.contracts[p]['name'], length): row for p in 'np'
                for row in balanced.fits[p][3:5] for length in row['condition']['L_nm']}
        cls.populations = {bank: count for bank, (_, _, count) in expected_banks().items()}
        cls.diagonal_goal = loaded_bench.BoardPath().goal()['diagonal_A']
        cls.outputs = {}
        for drive in ACTIVE_STEERING:
            circuit = loaded_bench.output_circuit([], balanced.contracts, drive)
            point = balanced.output_point(circuit, drive)
            observations = MappingProxyType(point.copy())
            audit = loaded.Audit()
            state = loaded.output_state(circuit, point, drive, balanced.ranges, rows, audit)
            if audit.failures:
                raise AssertionError(f'drive {drive}: loaded audit failures {audit.failures}')
            cls.outputs[drive] = circuit, observations, state

    def compare_bank(self, label, bank, device, observations):
        count = self.populations[bank]
        self.assertEqual(device['device'], bank, f'{label}, {bank}: device identity')
        self.assertEqual(device['count'], count, f'{label}, {bank}: population')
        currents = device['per_unit_A']
        self.assertEqual(currents.keys(), {f'I{terminal}_A' for terminal in TERMINALS},
                         f'{label}, {bank}: current fields')
        problems = []
        for terminal in TERMINALS:
            # The independent deck inventory pairs each pin with v<bank>_<pin>.
            expected = observations[f'i(v{bank}_{terminal.lower()})']
            observed = currents[f'I{terminal}_A'] * count
            if not math.isclose(observed, expected, rel_tol=1e-14, abs_tol=0.0):
                problems.append(f'{label}, {bank}.{terminal}: expected aggregate {expected:+.12g} A, '
                                f'observed reconstruction {observed:+.12g} A')
        return problems

    def compare_output(self, drive, state, observations):
        label = f'drive {drive}'
        devices = state['devices']
        self.assertEqual(devices.keys(), self.populations.keys(), f'{label}: bank identities')
        problems = [problem for bank in self.populations for problem in
                    self.compare_bank(label, bank, devices[bank], observations)]
        steering = ACTIVE_STEERING[drive]
        for end, bank in steering.items():
            self.assertEqual(state['diagonal'][f'{end}_bank'], bank, f'{label}: active {end} bank')
        comparisons = {
            'mirror_unit_A': {'n': 'mirror_n', 'p': 'mirror_p'},
            'steering_unit_A': steering,
        }
        for field, banks in comparisons.items():
            for end, bank in banks.items():
                count = self.populations[bank]
                measured = abs(observations[f'i(v{bank}_d)'])
                expected = (measured - self.diagonal_goal) / count
                observed = state['deviations'][field][end]
                # Bound subtraction roundoff by the spacing at the per-unit goal.
                if not math.isclose(observed, expected, rel_tol=0.0,
                                    abs_tol=4 * math.ulp(self.diagonal_goal / count)):
                    problems.append(f'{label}, {bank} deviations.{field}.{end}: '
                                    f'expected {expected:+.12g} A, observed {observed:+.12g} A')
        return problems

    def test_output_bank_currents_and_deviations(self):
        for drive, (_, observations, state) in self.outputs.items():
            with self.subTest(drive=drive):
                problems = self.compare_output(drive, state, observations)
                self.assertEqual(problems, [], '\n'.join(problems))

    def test_half_scale_currents_are_detected(self):
        for drive, (_, observations, state) in self.outputs.items():
            with self.subTest(drive=drive):
                damaged = deepcopy(state)
                for bank, count in self.populations.items():
                    if count > 1:
                        currents = damaged['devices'][bank]['per_unit_A']
                        for field in currents:
                            currents[field] *= 0.5
                self.assertEqual(damaged['devices']['ref_p'], state['devices']['ref_p'])
                source, sink = (ACTIVE_STEERING[drive][end] for end in ('source', 'sink'))
                problems = self.compare_output(drive, damaged, observations)
                self.assertIn(f'drive {drive}, {source}.D: expected aggregate -0.0038442 A, '
                              'observed reconstruction -0.0019221 A', problems)
                self.assertIn(f'drive {drive}, {sink}.D: expected aggregate +0.004014476 A, '
                              'observed reconstruction +0.002007238 A', problems)
                self.assertEqual(self.compare_output(drive, state, observations), [])

    def test_terminal_identity_with_distinct_signed_readings(self):
        from checks.models.thkox import loaded

        circuit, observations, state = self.outputs[0]
        bank = 'steer_p_plus'
        self.assertEqual(self.compare_bank('drive 0', bank, state['devices'][bank], observations), [])
        # Use the ordinary bank's report reader with a separate ammeter ledger.
        ledger = {**observations, 'i(vsteer_p_plus_d)': -.004, 'i(vsteer_p_plus_g)': .001,
                  'i(vsteer_p_plus_s)': .005, 'i(vsteer_p_plus_b)': -.002}
        record = loaded.device_readings(circuit.banks[bank], ledger.copy())
        self.assertEqual(self.compare_bank('ledger', bank, record, ledger), [])
        damaged = deepcopy(record)
        currents = damaged['per_unit_A']
        currents['IG_A'], currents['IB_A'] = currents['IB_A'], currents['IG_A']
        self.assertEqual(self.compare_bank('ledger', bank, damaged, ledger), [
            'ledger, steer_p_plus.G: expected aggregate +0.001 A, observed reconstruction -0.002 A',
            'ledger, steer_p_plus.B: expected aggregate -0.002 A, observed reconstruction +0.001 A',
        ])
        self.assertEqual(self.compare_bank('ledger', bank, record, ledger), [])
        self.assertEqual(self.compare_bank('drive 0', bank, state['devices'][bank], observations), [])

    def test_wrong_per_unit_deviation_is_detected(self):
        _, observations, state = self.outputs[1]
        damaged = deepcopy(state)
        damaged['deviations']['steering_unit_A']['source'] += 1e-6
        self.assertEqual(self.compare_output(1, damaged, observations), [
            'drive 1, steer_p_minus deviations.steering_unit_A.source: '
            'expected -8.86162395437e-06 A, observed -7.86162395437e-06 A',
        ])
        self.assertEqual(self.compare_output(1, state, observations), [])
