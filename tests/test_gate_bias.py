# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Descriptive sweep coverage and the independent common-excitation criterion."""
import copy
import json
import math
import unittest

from checks.models.grid import capacitance as cap, decks, facts, gate_bias


class GateBiasTests(unittest.TestCase):
    def rows(self):
        return [dict(point=decks.point_id(p), gate_magnitude_v=g, excitation=ex,
                     currents={side:dict(drain_a=[1e-20, 2e-9], source_a=[1e-20, 2e-9])
                               for side in ('normal', 'swapped')})
                for p in cap.points() for g in (0, 1) for ex in gate_bias.EXCITATIONS]

    def test_all_excitations_both_components_and_coverage(self):
        rows = self.rows()
        result = gate_bias.equal_currents(rows)
        self.assertTrue(result['passed'])
        self.assertEqual(result['comparisons'], 120)
        self.assertEqual(result['relative_tolerance'], cap.SYMMETRY_RELATIVE)
        for ex in gate_bias.EXCITATIONS:
            for side in ('normal', 'swapped'):
                for component in (0, 1):
                    bad = copy.deepcopy(rows)
                    row = next(r for r in bad if r['excitation'] == ex)
                    row['currents'][side]['source_a'][component] += 1e-14
                    self.assertFalse(gate_bias.equal_currents(bad)['passed'])
        for bad in (rows[:-1], rows+[rows[0]]):
            with self.assertRaises(ValueError): gate_bias.equal_currents(bad)
        bad = copy.deepcopy(rows);bad[0]['currents'].pop('swapped')
        with self.assertRaises(ValueError): gate_bias.equal_currents(bad)
        bad = copy.deepcopy(rows);bad[0]['currents']['normal']['source_a'][0] = math.nan
        with self.assertRaises(ValueError): gate_bias.equal_currents(bad)

    def test_excitation_decks_and_gate_grid(self):
        for point in cap.points():
            for name, excited in gate_bias.EXCITATIONS.items():
                text = gate_bias.excitation_deck(point, 1, name, 'lib')
                for tag in ('n', 's'):
                    for t in cap.TERMINALS:
                        line = next(s for s in text.splitlines() if s.startswith('V'+t+tag+' '))
                        self.assertTrue(line.endswith('AC '+str(int(t in excited))))
                self.assertIn('real(i(vdn)) imag(i(vdn))', text)
            for gate in gate_bias.GATES:
                self.assertIn('AC 1', cap.deck(point, gate, 'd', 'lib'))
        for gate in (-.1, 1.2, math.nan):
            with self.assertRaises(ValueError): cap.deck(cap.points()[0], gate, 'd', 'lib')

    def test_sweep_summary_comes_from_record(self):
        rows = [dict(point=decks.point_id(p), gate_magnitude_v=g, gate_drain_f=1+g,
                     gate_source_f=1., gate_ratio=1+g, terminal_total_ratio=1+2*g)
                for p in cap.points() for g in gate_bias.GATES]
        record = dict(gate_sweep=rows)
        self.assertEqual(facts.gate_sweep_summary(record)['growing_intervals_v'], [[0, 1.1]])
        row = next(r for r in rows if r['gate_magnitude_v'] == .5)
        row.update(gate_ratio=-3., gate_drain_f=3., gate_source_f=-1., terminal_total_ratio=123.)
        result = facts.gate_sweep_summary(record)
        self.assertTrue(result['opposite_signs'])
        self.assertEqual(result['maxima']['n']['ratio'], 123.)
        self.assertEqual(result['maxima']['n']['gate_magnitude_v'], .5)
        self.assertEqual(result['growing_intervals_v'], [[0, .4], [.6, 1.1]])
        for bad in (rows[:-1], rows+[rows[0]]):
            with self.assertRaises(ValueError): gate_bias.validate_sweep(bad)

    def test_committed_sweep_and_common_currents_are_complete(self):
        record = json.loads(facts.PATH.read_text())
        gate_bias.validate_sweep(record['gate_sweep'])
        self.assertEqual(len(record['gate_sweep']), 120)
        self.assertTrue(gate_bias.equal_currents(record['common_excitation'])['passed'])
        self.assertEqual(facts.gate_sweep_summary(record)['growing_intervals_v'], [[.6, 1.1]])

    def test_impossible_ratios_rejected_by_validator_and_summary(self):
        shipped = json.loads(facts.PATH.read_text())
        for point, gate, ratio in (('n-w0.09-l0.05-tt-t27', .8, -17),
                                   ('n-w0.09-l20-tt-t27', .3, 2),
                                   ('n-w0.09-l0.05-tt-t27', .8, .5)):
            record = copy.deepcopy(shipped)
            rows = record['gate_sweep']
            row = next(r for r in rows if (r['point'], r['gate_magnitude_v']) == (point, gate))
            row['gate_ratio'] = ratio
            for check, data in ((gate_bias.validate_sweep, rows), (facts.gate_sweep_summary, record)):
                with self.subTest(check=check.__name__, point=point, gate=gate, ratio=ratio):
                    with self.assertRaises(ValueError) as error:
                        check(data)
                    self.assertIn(f'invalid gate_ratio {ratio} for {point} at {gate:g} V',
                                  str(error.exception))

    def test_signed_ratio_boundaries(self):
        rows = json.loads(facts.PATH.read_text())['gate_sweep']
        share = abs(rows[0]['gate_drain_f'])
        cases = ((1, 1, 1, True), (-1, 1, -1, True), (-1, 1, 0, False),
                 (-2, -1, .5, True), (-1, -1, 1, True),
                 (-2, -1, 1.01, False), (-2, -1, -1, False), (-2, -1, 0, False),
                 (-1, 0, 0, True), (-1, 0, .5, False),
                 (0, 1, 1, False), (0, 0, 0, False))
        for a, b, ratio, valid in cases:
            for drain, source in ((a, b), (b, a)):
                row = dict(rows[0], gate_drain_f=drain*share, gate_source_f=source*share, gate_ratio=ratio)
                sweep = [row, *rows[1:]]
                with self.subTest(drain=drain, source=source, ratio=ratio):
                    if valid:
                        gate_bias.validate_sweep(sweep)
                    else:
                        with self.assertRaisesRegex(ValueError, 'invalid gate_ratio'):
                            gate_bias.validate_sweep(sweep)

    def test_growth_requires_positive_gate_shares_at_both_ends(self):
        for left, right in ((-5., -1.), (-1.4, 1.8)):
            for share in ('gate_source_f', 'gate_drain_f'):
                rows = [dict(point=decks.point_id(p), gate_magnitude_v=g, gate_drain_f=2.,
                             gate_source_f=1., gate_ratio=2+g, terminal_total_ratio=1+g)
                        for p in cap.points() for g in gate_bias.GATES]
                selected = [r for r in rows if r['point'] == rows[0]['point']]
                selected[0].update(gate_ratio=left, **{share:-1.})
                selected[1].update(gate_ratio=right, **{share:-1. if right < 0 else 1.})
                # Both signed ratios increase on 0 -> .1, which the old rule accepted.
                self.assertGreater(right, left)
                with self.subTest(left=left, right=right, share=share):
                    start = .2 if right < 0 else .1
                    self.assertEqual(facts.gate_sweep_summary(dict(gate_sweep=rows))[
                        'growing_intervals_v'], [[start, 1.1]])
