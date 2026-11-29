# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reconstruct the loaded IO diagonal currents from the two pad balances."""
from copy import deepcopy
from math import fsum, isclose, ulp
from types import MappingProxyType
import unittest

from generators.klayout.release import kit_version


DRIVE_PADS = {0: ('plus', 'minus'), 1: ('minus', 'plus')}


def pad_balance(observations, pad, other_bank):
    # Each meter reads positive current leaving the pad.
    return fsum((observations[f'i(vrloop_{pad})'], observations[f'i(vrarm_{pad})'],
                 observations[f'i(vsteer_{other_bank}_{pad}_d)']))


def diagonal_discrepancies(drive, observations, state, goal):
    source_pad, sink_pad = DRIVE_PADS[drive]
    totals = (
        ('source_A', source_pad, pad_balance(observations, source_pad, 'n')),
        ('sink_A', sink_pad, -pad_balance(observations, sink_pad, 'p')),
    )
    # Bound floating-point summation and subtraction at the scale of the goal.
    roundoff = 4 * ulp(goal)
    problems = {}
    for end, pad, total in totals:
        for path, expected, observed in (
            (f'diagonal.{end}', total, state['diagonal'][end]),
            (f'deviations.diagonal_A.{end}', total - goal, state['deviations']['diagonal_A'][end]),
        ):
            if not isclose(observed, expected, rel_tol=0, abs_tol=roundoff):
                problems[drive, pad, path] = (f'drive {drive} V, pad {pad}, {path}: '
                                              f'expected {expected:+.17g} A, observed {observed:+.17g} A')
    return problems


@unittest.skipUnless(kit_version() >= (1, 2), 'Thick-oxide diagonal currents require kit 1.2')
class ThickOxideDiagonalCurrents(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.models.thkox import loaded, loaded_bench
        from tests.test_thkox_loaded import LoadedThickOxideTests

        LoadedThickOxideTests.setUpClass()
        balanced = LoadedThickOxideTests()
        rows = {(balanced.contracts[p]['name'], length): row for p in 'np'
                for row in balanced.fits[p][3:5] for length in row['condition']['L_nm']}
        cls.goal = loaded_bench.BoardPath().goal()['diagonal_A']
        cls.outputs = {}
        for drive in DRIVE_PADS:
            circuit = loaded_bench.output_circuit([], balanced.contracts, drive)
            point = balanced.output_point(circuit, drive)
            observations = MappingProxyType(point.copy())
            audit = loaded.Audit()
            state = loaded.output_state(circuit, point, drive, balanced.ranges, rows, audit)
            if audit.failures:
                raise AssertionError(f'drive {drive} V: loaded audit failures {audit.failures}')
            cls.outputs[drive] = observations, state

    def test_reported_diagonal_currents_and_deviations(self):
        for drive, (observations, state) in self.outputs.items():
            with self.subTest(drive=drive):
                problems = diagonal_discrepancies(drive, observations, state, self.goal)
                self.assertEqual(problems, {}, '\n'.join(problems.values()))

    def test_exchanges_are_detected_on_the_changed_drive(self):
        for changed_drive, exchange_totals, expected in (
            (0, True, {(0, 'plus', 'diagonal.source_A'), (0, 'minus', 'diagonal.sink_A'),
                       (0, 'plus', 'deviations.diagonal_A.source_A'),
                       (0, 'minus', 'deviations.diagonal_A.sink_A')}),
            (1, False, {(1, 'minus', 'deviations.diagonal_A.source_A'),
                        (1, 'plus', 'deviations.diagonal_A.sink_A')}),
        ):
            for drive, (observations, state) in self.outputs.items():
                with self.subTest(changed_drive=changed_drive, drive=drive):
                    trial = deepcopy(state)
                    if drive == changed_drive:
                        deviations = trial['deviations']['diagonal_A']
                        deviations['source_A'], deviations['sink_A'] = deviations['sink_A'], deviations['source_A']
                        if exchange_totals:
                            totals = trial['diagonal']
                            totals['source_A'], totals['sink_A'] = totals['sink_A'], totals['source_A']
                    problems = diagonal_discrepancies(drive, observations, trial, self.goal)
                    self.assertEqual(problems.keys(), expected if drive == changed_drive else set(),
                                     '\n'.join(problems.values()))
                    self.assertEqual(diagonal_discrepancies(drive, observations, state, self.goal), {})

    def test_pad_balance_includes_the_other_bank(self):
        # Arithmetic input in amperes with nonzero drain current from both other banks.
        observations = {'i(vrloop_plus)': .003, 'i(vrarm_plus)': .0002, 'i(vsteer_n_plus_d)': .00003,
                        'i(vrloop_minus)': -.0029, 'i(vrarm_minus)': -.0004, 'i(vsteer_p_minus_d)': -.00004}
        source, sink = .00323, .00334
        state = {'diagonal': {'source_A': source, 'sink_A': sink},
                 'deviations': {'diagonal_A': {'source_A': source - self.goal, 'sink_A': sink - self.goal}}}
        self.assertEqual(diagonal_discrepancies(0, observations, state, self.goal), {})
        without_other_banks = {**observations, 'i(vsteer_n_plus_d)': 0.0, 'i(vsteer_p_minus_d)': 0.0}
        problems = diagonal_discrepancies(0, without_other_banks, state, self.goal)
        self.assertEqual(problems.keys(), {(0, 'plus', 'diagonal.source_A'), (0, 'minus', 'diagonal.sink_A'),
                                          (0, 'plus', 'deviations.diagonal_A.source_A'),
                                          (0, 'minus', 'deviations.diagonal_A.sink_A')})
