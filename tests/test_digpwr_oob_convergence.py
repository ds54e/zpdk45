# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for output charge accounting and replay convergence."""
from dataclasses import replace
from math import ulp
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.liberty.power import replay
from generators.digital.power import bench
from generators.digital.power.inventory import Event, plan


class DigpwrConvergence(unittest.TestCase):
    name = 'NOR4_X1'
    event = Event('B', (('A', 0), ('B', 1), ('C', 0), ('D', 0)), 0, 1, 'fall', 'logic_output')
    q_before = .00003
    q_after = .8985
    voltage = .9
    load = 16.

    @classmethod
    def setUpClass(cls):
        cls.spec = plan((cls.name,))[cls.name]

    def observe(self, slew, event):
        with TemporaryDirectory() as folder:
            return replay.observe(Path(folder), 'ngspice', self.name, self.spec, 'ss',
                                  event, slew, self.load)

    def samples(self, before, center, after):
        base, start, mid, end, final = (ns*1e-9 for ns in replay.WINDOW_NS)
        return [(t, 0., q, 0., -1e-6) for t, q in
                ((0., before), (base, before), (start, before), (mid, center),
                 (end, after), (final, after), (11.6e-9, after))]

    def test_account_subtracts_measured_load_charge(self):
        values = dict(gross=15e-15, idle0=2e-9, idle1=1e-9,
                      q_start=self.q_before, q_before=self.q_before,
                      q_after=self.q_after, q_end=self.q_after,
                      in_before=self.voltage, in_after=0.,
                      output_min=self.q_before, output_max=self.q_after)
        row = bench.account(values, self.voltage, self.event, 10, self.load)
        external = row['external_j']
        expected = 16e-15 * .90 * .89847
        self.assertAlmostEqual(external, expected, delta=ulp(expected))
        self.assertGreater(external, 0.)
        self.assertAlmostEqual((16e-15 * .90**2 - external)*1e18, 22.032, places=9)
        self.assertEqual(row['internal_j'], row['gross_j'] - row['leakage_j'] - external)

        samples = self.samples(self.q_before, self.q_after, self.q_after)
        with patch.object(replay.Oracle, 'capture', return_value=samples):
            independent = self.observe(10, self.event)
        self.assertEqual(independent['external_j'], external)

        values['q_end'] -= .003
        with self.assertRaisesRegex(ValueError, 'Output did not settle'):
            bench.account(values, self.voltage, self.event, 10, self.load)

    def test_deck_sets_transient_step_and_ceiling(self):
        for slew, step in ((.5, '0.05'), (2, '0.1'), (5, '0.25'), (10, '0.5'),
                           (20, '1'), (40, '1'), (80, '1'), (160, '1')):
            with self.subTest(slew=slew):
                deck = bench.deck(self.name, self.spec, 'ss', self.event, slew, self.load)
                self.assertIn(f'tran {step}p {bench.STOP_PS}p 0 {step}p', deck.splitlines())

    def test_replay_refines_an_invalid_capture(self):
        invalid = ValueError('Truncated or invalid independent waveform')
        samples = self.samples(self.q_before, self.q_after, self.q_after)
        with patch.object(replay.Oracle, 'capture', side_effect=[invalid, samples]) as capture:
            row = self.observe(20, self.event)
        self.assertEqual(row['step_ps'], .25)
        self.assertEqual([call.kwargs['step_ps'] for call in capture.call_args_list], [.5, .25])
        self.assertTrue(all(call.kwargs['stop'] == 11.6e-9 for call in capture.call_args_list))

    def test_replay_exhausts_each_distinct_step_and_raises_the_last_error(self):
        for slew, steps in ((10, [.5, .25, .2, .1]), (7.5, [.375, .1875, .09375]),
                            (.5, [.05, .025, .0125])):
            with self.subTest(slew=slew):
                errors = [ValueError('Truncated or invalid independent waveform') for _ in steps]
                with patch.object(replay.Oracle, 'capture', side_effect=errors) as capture:
                    with self.assertRaises(ValueError) as failure:
                        self.observe(slew, self.event)
                self.assertIs(failure.exception, errors[-1])
                self.assertEqual([call.kwargs['step_ps'] for call in capture.call_args_list], steps)

    def test_replay_keeps_the_base_step_on_success(self):
        samples = self.samples(self.q_before, self.q_after, self.q_after)
        for slew, step in ((2, .1), (5, .25), (160, .5)):
            with self.subTest(slew=slew):
                with patch.object(replay.Oracle, 'capture', return_value=samples) as capture:
                    row = self.observe(slew, self.event)
                capture.assert_called_once()
                self.assertEqual(capture.call_args.kwargs['step_ps'], step)
                self.assertEqual(row['step_ps'], step)

    def test_replay_does_not_retry_output_failures(self):
        for event, after, message in (
                (self.event, 0., 'output logic mismatch'),
                (replace(self.event, q1=0), self.q_before, 'blocked output switching')):
            with self.subTest(message=message):
                samples = self.samples(self.q_before, self.q_after, after)
                with patch.object(replay.Oracle, 'capture', return_value=samples) as capture:
                    with self.assertRaisesRegex(ValueError, message):
                        self.observe(20, event)
                capture.assert_called_once()
