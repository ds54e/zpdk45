# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Deeper SRAM screen coverage and electrical refusal controls."""
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import asdict, replace
from io import StringIO
from itertools import count
import os
from pathlib import Path
from signal import SIGTERM
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.sram.pilot import family, feasibility, screen
from examples.sram.bit.measure import interpolate
from generators.sram.contract import resolve_member
from generators.sram.timing import sweep
from generators.sram.timing.pieces import MemberInputs
from generators.sram.timing.stimulus import (
    QUALIFIED_CYCLE_PS, READBACK_OPEN_PS, Waveform, pin_waves, word_bits,
)


def observations(contract, *, diagnostic=False):
    pins = contract.port_bits['DOUT']

    def lane_rows(word, timed):
        return {pin: dict(expected_bit=bit, errors=[], readback_vdd=[bit, bit], rail_margin_vdd=.1,
                          delay_ps=190. if timed else None, settle_ps=230. if timed else None,
                          transition_ps=45. if timed else None,
                          differential={'signed_delta_v': {'sense': .15, 'selected': .12}})
                for pin, bit in word_bits(pins, word).items()}

    return [
        dict(label=case.label, stimulus=asdict(plan), history=case.history, errors=[],
             bank_select_crossing_ps=5.75*QUALIFIED_CYCLE_PS if case.history == 'bank-walking' else None,
             write_hold_vdd={pin: [bit, bit] for pin, bit in word_bits(pins, plan.before).items()},
             phases=dict(pre_read=dict(row=plan.address, lanes=lane_rows(plan.before, False)),
                         target=dict(row=plan.address, lanes=lane_rows(plan.after, True)),
                         neighbor=dict(row=plan.neighbor, lanes=lane_rows(plan.neighbor_data, case.data_history == 0))))
        for case in screen.screening_cases(contract, diagnostic=diagnostic)
        for plan in [case.plan]
    ]


INPUTS = dict.fromkeys(sweep.CORNERS_ORDER, MemberInputs(
    b'circuit', b'layout', b'loads', b'model', b'grid', b'tool', b'{}'))
BINARY = 'a'*64


def bounds(contract, word):
    return {pin: [float(bit)] * 2 for pin, bit in word_bits(contract.port_bits['DOUT'], word).items()}


def synthetic_screen_wave(contract, plan, *, delay_shift=0, target_delta=.3, write_glitch=False, bank_shift=0):
    period = plan.point.period_ps
    points = pin_waves(contract, plan)
    if bank_shift:
        start, *edges, end = points['A[2]']
        points['A[2]'] = [start, *((time + bank_shift, bit) for time, bit in edges), end]
    pins = contract.port_bits['DOUT']
    for pin, bit in word_bits(pins, plan.before).items():
        neighbor = word_bits(pins, plan.neighbor_data)[pin]
        points[pin] = [(0, bit), (5*period + 200 + delay_shift, bit),
                       (5*period + 300 + delay_shift, 1 - bit), (6*period + 200, 1 - bit),
                       (6*period + 300, neighbor), (plan.end_ps, neighbor)]
        if write_glitch and pin == 'DOUT[0]':
            points[pin][1:1] = [(4*period, bit), (4*period + 50, 1 - bit), (4*period + 100, bit)]
    phases = ((3, plan.address, plan.before), (5, plan.address, plan.after),
              (6, plan.neighbor, plan.neighbor_data))
    for lane in range(len(pins)):
        sense = f'sense{lane}'
        for cycle, row, word in phases:
            start = period * cycle
            wl = f'wl{row}{lane}q'
            for pin, rise in ((wl, 100), (sense, 200)):
                points.setdefault(pin, [(0, 0)]).extend(
                    (start + time, value) for time, value in ((rise, 0), (rise + 10, 1), (350, 1), (360, 0)))
            delta = target_delta if cycle == 5 else .3
            plus = (1 + delta) / 2 if word & (1 << lane) else (1 - delta) / 2
            for tap in (f'_sense{lane}', f'{row}{lane}'):
                points.setdefault(f'bl{tap}', [(0, .5)]).extend(
                    ((start + 200, plus), (start + 210, plus)))
                points.setdefault(f'blb{tap}', [(0, .5)]).extend(
                    ((start + 200, 1 - plus), (start + 210, 1 - plus)))
    for pin, values in points.items():
        if values[-1][0] < plan.end_ps:
            values.append((plan.end_ps, values[-1][1]))
    axis = sorted({time for values in points.values() for time, _ in values})
    return Waveform(axis, {pin: [interpolate(*zip(*values), time) for time in axis]
                           for pin, values in points.items()})


class FamilyScreen(unittest.TestCase):
    def test_all_points_cover_both_edges_for_each_row_and_lane(self):
        for width in (2, 4):
            contract = resolve_member(f'ZPDK45_SRAM_8X{width}')
            seen, walking = set(), set()
            for case in screen.screening_cases(contract):
                plan = case.plan
                p = plan.point
                self.assertEqual(p.period_ps, 800)
                for pin, level in word_bits(contract.port_bits['DOUT'], plan.after).items():
                    seen.add((p.corner, p.clock_slew_ps, p.load_ff, plan.address, pin, level, case.data_history))
                if case.history == 'bank-walking':
                    self.assertEqual(plan.address ^ plan.neighbor, 4)
                    walking.add(plan.before)
            self.assertEqual(walking, {word for b in range(width)
                                      for word in (1 << b, ((1 << width) - 1) ^ (1 << b))})
            for corner in ('tt', 'ss', 'ff'):
                for slew, load in ((20, 2), (2, .25), (2, 4), (160, .25), (160, 4)):
                    for row in range(8):
                        for pin in contract.port_bits['DOUT']:
                            for level in (0, 1):
                                for history in range(2):
                                    self.assertIn((corner, slew, load, row, pin, level, history), seen)
            self.assertEqual(len(seen), 15 * 8 * width * 2 * 2)

    def test_targeted_diagnostic_pairs_both_histories_at_every_selected_point(self):
        for width, bounding, count in ((2, (2, .25), 68), (4, (160, 4), 80)):
            contract = resolve_member(f'ZPDK45_SRAM_8X{width}')
            cases = tuple(screen.screening_cases(contract, diagnostic=True))
            self.assertEqual(len(cases), count)
            all_rows = set()
            for h0, h1 in zip(cases[::2], cases[1::2], strict=True):
                plan = h0.plan
                self.assertEqual((h0.data_history, h1.data_history), (0, 1))
                self.assertEqual(h1.plan, replace(plan, neighbor_data=plan.after))
                self.assertEqual(h1.label, h0.label + '-h1')
                point = plan.point
                self.assertEqual(point.corner, 'ss')
                if (point.clock_slew_ps, point.load_ff) == bounding:
                    all_rows.add((plan.address, h0.history))
            self.assertEqual(all_rows, {(row, path) for row in range(8)
                                       for path in ('adjacent-mixed', 'bank-walking')})

    def test_late_rail_is_detected_despite_valid_half_rail_delay(self):
        lane = screen.late_read_control()
        self.assertLess(lane['delay_ps'], READBACK_OPEN_PS)
        self.assertGreater(lane['settle_ps'], READBACK_OPEN_PS)
        self.assertLess(lane['rail_margin_vdd'], 0)
        self.assertIn('DOUT[0]: escaped the 700 ps read window', lane['errors'])

    def test_refuse_coverage_omission_and_envelope_escape(self):
        contract = resolve_member('ZPDK45_SRAM_8X4')
        rows = observations(contract)
        self.assertEqual(screen.validate_screen(contract, rows), [])
        self.assertIn('Incomplete or duplicate row', screen.validate_screen(contract, rows[1:])[0])
        messed = deepcopy(rows)
        del messed[0]['phases']['target']['lanes']['DOUT[3]']
        self.assertIn('incomplete row/lane', '\n'.join(screen.validate_screen(contract, messed)))
        messed = deepcopy(rows)
        first_bank = next(row for row in messed if row['history'] == 'bank-walking')
        first_bank['bank_select_crossing_ps'] = None
        messed[0]['stimulus']['point']['load_ff'] = 8
        lane = messed[0]['phases']['neighbor']['lanes']['DOUT[0]']
        lane.update(settle_ps=701, readback_vdd=[.4, .6])
        errors = '\n'.join(screen.validate_screen(contract, messed))
        for expected in ('A[2]', '800 ps / 4 fF', 'timing escaped', 'rail bounds escaped'):
            self.assertIn(expected, errors)

    def test_bounds_identify_measured_row_and_history_not_source_row(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        rows = observations(contract)
        case = next(row for row in rows if row['history'] == 'bank-walking'
                    and row['stimulus']['address'] == 3 and row['stimulus']['point']['corner'] == 'ss'
                    and row['stimulus']['point']['clock_slew_ps'] == 160
                    and row['stimulus']['point']['load_ff'] == 4)
        case['phases']['neighbor']['lanes']['DOUT[1]'].update(delay_ps=330, settle_ps=610)
        extrema = screen.screen_extrema(contract, rows)
        for bound in ('latest_settling', 'far_ss_160ps_4ff'):
            value = extrema[bound]
            self.assertEqual((value['row'], value['source_row'], value['history'], value['phase']),
                             (7, 3, 'bank-walking', 'neighbor'))
        self.assertEqual(extrema['two_row_escapes'], [])
        self.assertEqual(extrema['uncompared_groups'], [])

    def test_transition_only_escape_gets_independent_fine_step(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        rows = observations(contract)
        record = next(row for row in rows if row['stimulus']['address'] == 3 and row['label'].endswith('-h1'))
        lane = record['phases']['target']['lanes']['DOUT[0]']
        lane['transition_ps'] = 150
        self.assertEqual(screen.validate_screen(contract, rows), [])
        report = screen.screen_extrema(contract, rows)
        escape, = report['two_row_escapes']
        self.assertEqual((escape['quantity'], escape['row'], escape['value'], escape['distance']),
                         ('transition_ps', 3, 150, 105))
        self.assertEqual(escape['endpoint']['data_history'], 0)
        self.assertEqual(escape['endpoint']['history'], 'adjacent-mixed')
        self.assertIn(record['label'], screen.fine_cases(rows, report))
        by_label = {row['label']: row for row in rows}
        with TemporaryDirectory() as scratch, patch.object(
                screen, 'screen_trial', side_effect=lambda work, contract, inputs, aliases, case,
                independent=False: by_label[case.label]) as simulate, redirect_stdout(StringIO()):
            result = screen.run_screen(Path(scratch)/'screen', contract, INPUTS, {})
        self.assertTrue(result['two_row_envelope_open'])
        self.assertFalse(result['operating_envelope_open'])
        self.assertIn(record['label'], {call.args[-1].label for call in simulate.call_args_list
                                       if call.kwargs.get('independent')})
        lane['settle_ps'] = 340
        lane['differential']['signed_delta_v']['selected'] = .07
        self.assertEqual({escape['quantity'] for escape in screen.screen_extrema(contract, rows)['two_row_escapes']},
                         {'transition_ps', 'settle_ps', 'min_differential_v'})

    def test_run_screen_opens_operating_envelope_on_fine_delay_mismatch(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        rows = observations(contract)
        primary = rows[0]
        by_label = {row['label']: row for row in rows}

        def trial(work, contract, inputs, aliases, case, *, independent=False):
            return fine if independent and case.label == primary['label'] else by_label[case.label]

        for phase in ('target', 'neighbor'):
            with self.subTest(phase=phase):
                fine = deepcopy(primary)
                fine['phases'][phase]['lanes']['DOUT[0]']['delay_ps'] += .5
                with (TemporaryDirectory() as scratch, patch.object(screen, 'screen_trial', side_effect=trial),
                      redirect_stdout(StringIO())):
                    result = screen.run_screen(Path(scratch)/'screen', contract, INPUTS, {})
                message = f'{phase} DOUT[0]: fine-step delay_ps differs by 0.5 ps or more'
                self.assertIn(f'{primary["label"]} fine-step: {message}', result['errors'])
                self.assertTrue(result['operating_envelope_open'])
                self.assertTrue(result['two_row_envelope_open'])

    def test_compare_fine_reports_a_refused_primary(self):
        self.assertEqual(screen.compare_fine({'refusal': 'synthetic primary failure'}, {}),
                         ['Primary trial refused: synthetic primary failure'])

    def test_diagnostic_rechecks_both_pairs_at_distinct_history_minima(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        rows = observations(contract, diagnostic=True)
        by_label = {row['label']: row for row in rows}
        base = []
        for row, history, delta in ((3, 0, .09), (4, 1, .10)):
            record = next(record for record in rows if record['stimulus']['address'] == row
                          and record['label'].endswith('-h1') == bool(history))
            lane = record['phases']['pre_read']['lanes']['DOUT[0]']
            lane['differential']['signed_delta_v']['selected'] = delta
            base.append(record['label'].removesuffix('-h1'))
        with (TemporaryDirectory() as scratch, redirect_stdout(StringIO()),
              patch.object(screen, 'screen_trial',
                           side_effect=lambda *args, **kwargs: by_label[args[-1].label])):
            report = screen.run_screen(Path(scratch)/'screen', contract, INPUTS, {}, diagnostic=True)
        self.assertEqual(report['extrema']['two_row_escapes'], [])
        labels = {row['label'] for row in report['fine_step']}
        self.assertLessEqual({label + suffix for label in base for suffix in ('', '-h1')}, labels)

    def test_diagnostic_persists_groups_without_full_reference_coverage(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        rows = observations(contract, diagnostic=True)
        by_label = {row['label']: row for row in rows}
        with (TemporaryDirectory() as scratch, redirect_stdout(StringIO()),
              patch.object(screen, 'screen_trial',
                           side_effect=lambda *args, **kwargs: by_label[args[-1].label])):
            work = Path(scratch)/'screen'
            report = screen.run_screen(work, contract, INPUTS, {}, diagnostic=True)
            expected = sorted(('ss', 160, 4, pin, bit, quantity)
                              for pin in contract.port_bits['DOUT'] for bit in (0, 1)
                              for quantity in ('delay_ps', 'transition_ps', 'settle_ps', 'min_differential_v'))
            self.assertEqual(report['extrema']['uncompared_groups'], expected)
            self.assertEqual(sweep.read_json(work/'screening.json')['extrema']['uncompared_groups'],
                             list(map(list, expected)))
        complete = screen.screen_extrema(contract, observations(contract))
        self.assertEqual(complete['uncompared_groups'], [])

    def test_full_screen_rejects_incomplete_characterized_reference(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        rows = observations(contract)
        by_label = {row['label']: row for row in rows}
        lane = rows[0]['phases']['neighbor']['lanes']['DOUT[0]']
        lane['transition_ps'] = None
        with (TemporaryDirectory() as scratch, redirect_stdout(StringIO()),
              patch.object(screen, 'screen_trial',
                           side_effect=lambda *args, **kwargs: by_label[args[-1].label])):
            work = Path(scratch)/'screen'
            with self.assertRaisesRegex(ValueError, '^Incomplete characterized read reference$'):
                screen.run_screen(work, contract, INPUTS, {})
            self.assertFalse((work/'screening.json').exists())
        uncompared = screen.screen_extrema(contract, rows)['uncompared_groups']
        self.assertEqual(uncompared, [('tt', 20, 2, 'DOUT[0]', lane['expected_bit'], 'transition_ps')])

    def test_targeted_screen_reports_half_picosecond_history_one_escape(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        rows = observations(contract, diagnostic=True)
        record = next(row for row in rows if row['stimulus']['address'] == 4
                      and row['label'].endswith('-h1'))
        record['phases']['target']['lanes']['DOUT[0]']['delay_ps'] += .5
        by_label = {row['label']: row for row in rows}
        with (TemporaryDirectory() as scratch, redirect_stdout(StringIO()),
              patch.object(screen, 'screen_trial',
                           side_effect=lambda *args, **kwargs: by_label[args[-1].label])):
            report = screen.run_screen(Path(scratch)/'screen', contract, INPUTS, {}, diagnostic=True)
        escape, = report['extrema']['two_row_escapes']
        self.assertEqual((escape['distance'], escape['data_history']), (.5, 1))
        self.assertTrue(report['two_row_envelope_open'])
        self.assertFalse(report['operating_envelope_open'])
        base = escape['label'].removesuffix('-h1')
        labels = {row['label'] for row in report['fine_step']}
        self.assertLessEqual({base, escape['label']}, labels)

    def test_history_one_neighbor_measures_rails_and_differential_without_an_edge(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        cases = tuple(screen.screening_cases(contract, diagnostic=True))
        h1 = cases[1]
        actual = screen.observe_screen(contract, h1.plan, synthetic_screen_wave(contract, h1.plan))
        records = observations(contract, diagnostic=True)
        records[1].update(actual)
        self.assertEqual(screen.validate_screen(contract, records, diagnostic=True), [])
        lane = records[1]['phases']['neighbor']['lanes']['DOUT[0]']
        self.assertIsNone(lane['delay_ps'])
        self.assertGreater(lane['differential']['signed_delta_v']['sense'], .05)
        lane['delay_ps'] = 200
        lane['differential']['signed_delta_v']['sense'] = .049
        errors = '\n'.join(screen.validate_screen(contract, records, diagnostic=True))
        self.assertIn('unexpected timing on a read without a measured transition', errors)
        self.assertIn('missing or insufficient signed differential', errors)
        self.assertIn('Incomplete or duplicate row',
                      screen.validate_screen(contract, records[::2], diagnostic=True)[0])

    def test_validate_screen_rejects_mutated_receipts(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        rows = observations(contract)
        index = next(i for i, row in enumerate(rows) if row['history'] == 'bank-walking')
        for mutation, message in (
            ('row', 'readback row differs'),
            ('bit', 'readback bit differs'),
            ('lane_error', 'synthetic lane error'),
            ('record_error', 'synthetic write-hold error'),
            ('differential', 'insufficient signed differential'),
            ('hold', 'rail bounds escaped during the write'),
            ('bank', 'missing measured A[2] transition'),
        ):
            with self.subTest(mutation=mutation):
                record = deepcopy(rows[index])
                phase = record['phases']['target']
                pin = 'DOUT[0]'
                lane = phase['lanes'][pin]
                if mutation == 'row':
                    phase['row'] ^= 1
                elif mutation == 'bit':
                    lane['expected_bit'] ^= 1
                elif mutation == 'lane_error':
                    lane['errors'].append('synthetic lane error')
                elif mutation == 'record_error':
                    record['errors'].append('synthetic write-hold error')
                elif mutation == 'differential':
                    lane['differential']['signed_delta_v']['sense'] = .049
                elif mutation == 'hold':
                    record['write_hold_vdd'][pin] = [.4, .6]
                else:
                    record['bank_select_crossing_ps'] += 1
                self.assertIn(message, '\n'.join(screen.validate_screen(
                    contract, [*rows[:index], record, *rows[index + 1:]])))

    def test_screen_trial_reports_simulator_abort_and_incomplete_transient(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        case = next(screen.screening_cases(contract))
        rows = observations(contract)

        def short_run(directory, name, **options):
            (directory/'spice.log').write_text('Using KLU as Direct Linear Solver')

        for launch, message in (
            (RuntimeError('synthetic simulator abort'), 'synthetic simulator abort'),
            (short_run, 'Incomplete screen transient'),
        ):
            with (self.subTest(message=message), TemporaryDirectory() as scratch,
                patch.object(screen, 'screen_deck', return_value=('deck', {'CLK': 'v(clk)'})),
                patch.object(sweep, 'ngspice', side_effect=launch),
                patch.object(sweep, 'wave_columns', return_value=Waveform([0, 1], {'v(clk)': [0, 0]})),
            ):
                result = screen.screen_trial(Path(scratch), contract, INPUTS, {}, case)
                self.assertIn(f'{case.label}: refused: {message}', screen.validate_screen(contract, [result, *rows[1:]]))

    def test_observe_screen_wave_and_fine_step_mismatch(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        case = next(case for case in screen.screening_cases(contract) if case.history == 'bank-walking')
        plan = case.plan
        primary = screen.observe_screen(contract, plan, synthetic_screen_wave(contract, plan))
        target = primary['phases']['target']['lanes']['DOUT[0]']
        self.assertEqual(target['errors'], [])
        self.assertEqual(target['delay_ps'], 250)
        self.assertAlmostEqual(target['differential']['signed_delta_v']['sense'], .3)
        self.assertEqual(primary['bank_select_crossing_ps'], 5.75*QUALIFIED_CYCLE_PS)
        self.assertEqual(screen.compare_fine(primary, primary), [])
        fine = screen.observe_screen(contract, plan, synthetic_screen_wave(contract, plan, delay_shift=.6))
        self.assertIn('target DOUT[0]: fine-step delay_ps differs by 0.5 ps or more',
                      screen.compare_fine(primary, fine))

    def test_observe_screen_rejects_low_differential_write_glitch_and_shifted_bank_edge(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        plan = next(case.plan for case in screen.screening_cases(contract) if case.history == 'bank-walking')
        low = screen.observe_screen(contract, plan, synthetic_screen_wave(contract, plan, target_delta=.04))
        self.assertIn('DOUT[0]: signed bitline differential below 50 mV',
                      low['phases']['target']['lanes']['DOUT[0]']['errors'])
        glitch = screen.observe_screen(contract, plan, synthetic_screen_wave(contract, plan, write_glitch=True))
        self.assertEqual(glitch['errors'], ['DOUT[0]: output escaped readback during the write'])
        with self.assertRaisesRegex(ValueError, 'Bank-select transition differs from its schedule'):
            screen.observe_screen(contract, plan, synthetic_screen_wave(contract, plan, bank_shift=1))

    def test_synthetic_fine_signed_differential_reversal_opens_operating_envelope(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        case = next(case for case in screen.screening_cases(contract)
                    if case.history == 'bank-walking' and case.plan.address == 3 and case.data_history == 1)
        rows = observations(contract)
        primary = next(row for row in rows if row['label'] == case.label)
        primary.update(screen.observe_screen(contract, case.plan,
                                              synthetic_screen_wave(contract, case.plan, target_delta=.07)))
        fine = dict(primary, **screen.observe_screen(contract, case.plan,
                                                      synthetic_screen_wave(contract, case.plan, target_delta=.14)))
        self.assertEqual(screen.validate_screen(contract, rows), [])
        escapes = [row for row in screen.screen_extrema(contract, rows)['two_row_escapes']
                   if row['label'] == case.label]
        differential = next(row for row in escapes if row['quantity'] == 'min_differential_v'
                            and row['pin'] == 'DOUT[0]')
        self.assertAlmostEqual(differential['value'], .07)
        self.assertEqual(differential['endpoint']['value'], .12)
        message = 'target DOUT[0]: fine-step signed differential disagrees with the two-row bound'
        self.assertEqual(screen.compare_fine(primary, primary, escapes), [])
        self.assertIn(message, screen.compare_fine(primary, fine, escapes))
        by_label = {row['label']: row for row in rows}

        def trial(work, contract, inputs, aliases, case, *, independent=False):
            return fine if independent and case.label == primary['label'] else by_label[case.label]

        with (TemporaryDirectory() as scratch, patch.object(screen, 'screen_trial', side_effect=trial),
              redirect_stdout(StringIO())):
            result = screen.run_screen(Path(scratch)/'screen', contract, INPUTS, {})
        self.assertIn(f'{primary["label"]} fine-step: {message}', result['errors'])
        self.assertTrue(result['operating_envelope_open'])


class FamilyFeasibility(unittest.TestCase):
    def setUp(self):
        self.contract = resolve_member('ZPDK45_SRAM_8X2')
        self.shards = sweep.inventory(self.contract)
        self.samples = dict(feasibility.samples(self.contract, self.shards))
        self.case = next(case for cases in self.samples.values() for case in cases if case.kind == 'setup')
        self.clock = next(case for cases in self.samples.values() for case in cases if case.kind == 'clock')
        self.enterContext(patch.object(feasibility, 'time', SimpleNamespace(monotonic=count(step=.125).__next__)))

    def search(self, case, probe):
        store = SimpleNamespace(contract=self.contract, observations={})

        def trial(case, offset, **options):
            plan = sweep.plan_for(self.contract, case, offset)
            passed, evidence = probe(plan)
            identity = str(offset)
            result = dict(id=identity, passed=passed, evidence=evidence)
            store.observations[identity] = result
            return result

        store.trial = trial
        return store, sweep.run_case(store, case)

    def signed_probe(self, plan):
        offset = plan.constraint.offset_ps
        passed = offset >= 0
        level = plan.sampled if passed else 1 - plan.sampled
        windows = {str(i): bounds(self.contract, word) for i, word in
                   enumerate(plan.expected(level), plan.probe_cycle - 1)}
        return passed, dict(offset_ps=offset, output_hold=bounds(self.contract, plan.prime_word), readback=windows)

    def clock_probe(self, plan):
        interval = plan.interval_ps
        passed = interval >= 450
        expected = {'4': 0, '5': 0, '6': 0, '7': 0, '8': 3, '9': 0}
        windows = {label: bounds(self.contract, word) for label, word in expected.items()}
        if not passed:
            windows['8'] = bounds(self.contract, 1)
        return passed, dict(interval_ps=interval, readback=windows, expected_words=expected,
                            clipped_clock_edges=[], failures=[] if passed else ['8: expected word 3, observed 1'])

    def test_distinguishable_sample_outcome_required_for_signed_bracket(self):
        for kind in ('setup', 'hold'):
            with self.subTest(kind=kind):
                case = replace(self.case, kind=kind)
                store, result = self.search(case, self.signed_probe)
                feasibility.verify_bracket(store, case, result)
                victim = store.observations[result['fail_piece']]
                victim['evidence']['offset_ps'] += .1
                with self.assertRaisesRegex(ValueError, 'ordered bisection offsets'):
                    feasibility.verify_bracket(store, case, result)
                victim['evidence']['offset_ps'] = result['fail_ps']
                victim['passed'] = True
                with self.assertRaisesRegex(ValueError, 'Search verdict differs from the observed readback'):
                    feasibility.verify_bracket(store, case, result)

    def test_clock_bracket_requires_complete_ordered_electrical_evidence(self):
        for mutation, message in (
            ('unobservable', 'lacks an observable electrical failure'),
            ('sentinel', 'sentinel cycle 7: unsettled output'),
            ('word_4', 'Clock sentinel cycle 4 has the wrong word'),
            ('word_7', 'Clock sentinel cycle 7 has the wrong word'),
            ('contradictory', 'Contradictory search history'),
            ('empty', 'empty trial history'),
            ('unordered', 'ordered bisection offsets'),
            ('endpoint', 'endpoint labels differ'),
            ('window', 'readback labels'),
            ('forged_word', 'expected words differ'),
            ('failure_label', 'failure labels'),
            ('passing_word', 'failure labels'),
        ):
            with self.subTest(mutation=mutation):
                store, result = self.search(self.clock, self.clock_probe)
                feasibility.verify_bracket(store, self.clock, result)
                failed = store.observations[result['fail_piece']]['evidence']
                passed = store.observations[result['pass_piece']]['evidence']
                if mutation == 'unobservable':
                    failed['readback']['8'] = bounds(self.contract, 3)
                    failed['clipped_clock_edges'] = [8]
                    failed['failures'] = ['Stressed clock misses its 20–80% swing']
                elif mutation == 'sentinel':
                    intermediate = next(key for key in result['trials'][2:]
                                        if key not in (result['fail_piece'], result['pass_piece']))
                    store.observations[intermediate]['evidence']['readback']['7']['DOUT[0]'] = [.4, .6]
                elif mutation in ('word_4', 'word_7'):
                    cycle = mutation[-1]
                    failed['readback'][cycle] = bounds(self.contract, 1)
                    failed['failures'].insert(0, f'{cycle}: expected word 0, observed 1')
                elif mutation == 'contradictory':
                    failed['interval_ps'] = passed['interval_ps'] + 1
                elif mutation == 'empty':
                    result['trials'] = []
                elif mutation == 'unordered':
                    result['trials'][2], result['trials'][3] = result['trials'][3], result['trials'][2]
                elif mutation == 'endpoint':
                    result['pass_piece'] = result['trials'][1]
                elif mutation == 'window':
                    passed['readback']['10'] = passed['readback'].pop('8')
                elif mutation == 'forged_word':
                    passed['expected_words']['8'] = 1
                    passed['readback']['8'] = bounds(self.contract, 1)
                elif mutation == 'failure_label':
                    failed['failures'] = ['9: expected word 3, observed 1']
                else:
                    passed['readback']['8'] = bounds(self.contract, 1)
                with self.assertRaisesRegex(ValueError, message):
                    feasibility.verify_bracket(store, self.clock, result)

    def test_intermediate_clock_sentinel_refused_before_another_search_launch(self):
        _, good = self.search(self.clock, self.clock_probe)
        self.assertGreater(len(good['trials']), 3)
        with TemporaryDirectory() as scratch:
            offsets = []

            def measure(directory, contract, plan):
                offsets.append(plan.interval_ps)
                passed, evidence = self.clock_probe(plan)
                if len(offsets) == 3:
                    evidence['readback']['7']['DOUT[0]'] = [.4, .6]
                return passed, evidence

            with patch.object(sweep, 'ngspice'), patch.object(sweep, 'measure', side_effect=measure):
                store = feasibility.PilotStore(Path(scratch), self.contract, INPUTS, binary=BINARY)
                result = feasibility.measured_case(store, self.clock)
            self.assertEqual(result['status'], 'refused')
            self.assertIn('Clock sentinel cycle 7', result['error'])
            self.assertEqual(len(offsets), 3)

    def test_measured_case_reports_bracket_validation_refusal(self):
        store, result = self.search(self.clock, self.clock_probe)
        with patch.object(sweep, 'run_case', return_value=dict(result, trials=[])):
            verdict = feasibility.measured_case(store, self.clock)
        self.assertEqual(verdict['status'], 'refused')
        self.assertIn('empty trial history', verdict['error'])

    def test_abort_unreadable_sentinel_and_unfinished_search_are_refused(self):
        for failure, reason in (('abort', 'Failed ngspice transient'), ('sentinel', 'unsettled output'),
                                ('slice', 'Unfinished search'), ('all-pass', 'Unbracketed constraint')):
            with self.subTest(failure=failure), TemporaryDirectory() as scratch:
                store = feasibility.PilotStore(Path(scratch), self.contract, INPUTS, binary=BINARY,
                                    limit=0 if failure == 'slice' else None)

                def simulator(work, name, **options):
                    if failure == 'abort':
                        raise AssertionError('Failed ngspice transient')

                def reader(work, contract, plan):
                    if failure == 'sentinel':
                        # Keep every target window readable and make the priming
                        # sentinel ambiguous through the actual evidence verdict.
                        pins = contract.port_bits['DOUT']
                        windows = {str(i): {pin: [float(bit)] * 2 for pin, bit in word_bits(pins, word).items()}
                                   for i, word in enumerate(plan.expected(plan.sampled), plan.probe_cycle - 1)}
                        windows[str(plan.probe_cycle - 1)][pins[0]] = [.4, .6]
                        sweep.probe_verdict(contract, plan, dict(offset_ps=plan.constraint.offset_ps,
                                                                readback=windows))
                    return True, {}

                with patch.object(sweep, 'ngspice', simulator), patch.object(sweep, 'measure', reader):
                    result = feasibility.measured_case(store, self.case)
                self.assertEqual(result['status'], 'refused')
                self.assertIn(reason, result['error'])
                self.assertNotIn('fail_ps', result)
                if failure != 'slice':
                    self.assertEqual(store.launched, 1)

    @staticmethod
    def simulate_read(directory, name, *, timeout, omp_thread_limit):
        sweep.atomic_json(directory/'resources.json', dict(exit_status=0, wall_s=.050, peak_rss_kib=320))
        (directory/'spice.log').write_text('synthetic log')
        (directory/'waveform.dat').write_text('synthetic readback')

    @staticmethod
    def measure_read(directory, contract, plan):
        return True, dict(readback=(directory/'waveform.dat').read_text(), load=plan.point.load_ff)

    def test_tt_shard_stop_resume_and_collection_are_separate_campaign_invocations(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            args = ['--master', self.contract.data['master'], '--core', str(root/'core'),
                    '--out', str(root/'build'/'test'), '--stage', 'timing', '--tt-read-phase']
            with (
                patch.object(family, 'ROOT', root),
                patch.object(family, 'screening_handoff', return_value=(INPUTS, {}, {'ngspice_sha256': BINARY})),
                patch.object(sweep, 'ngspice', side_effect=self.simulate_read) as launch,
                patch.object(sweep, 'measure', side_effect=self.measure_read),
                redirect_stdout(StringIO()),
            ):
                for phase, count in (('stop', 1), ('resume', 3), ('collect', 3)):
                    self.assertEqual(family.campaign([*args, phase]), 0)
                    self.assertEqual(launch.call_count, count)
            work = root/'build'/'test'
            report = sweep.read_json(work/'timing-collect-result.json')['sampled_shards'][0]
            self.assertEqual(report['stop_resume'],
                             dict(stopped=dict(launched=1, reused=0), resumed=dict(launched=2, reused=1),
                                  verified_reuse=True))
            self.assertEqual([row['case'] for row in report['cases']], [asdict(c) for c in self.samples['read-tt']])

    def test_tt_shard_collects_interrupted_read_retry_and_checks_attempt_receipt(self):
        launches = []

        def simulate(directory, name, **options):
            launches.append(options['timeout'])
            if len(launches) == 2:
                sweep.atomic_json(directory/'resources.json', dict(exit_status=-int(SIGTERM), wall_s=.050,
                                                                   peak_rss_kib=300))
                (directory/'spice.log').write_text('Error: synthetic signal interruption')
                raise sweep.SimulationSignal('synthetic SIGTERM')
            self.simulate_read(directory, name, **options)

        with (TemporaryDirectory() as scratch, patch.object(sweep, 'ngspice', side_effect=simulate),
              patch.object(sweep, 'measure', side_effect=self.measure_read),
              patch.object(family, 'ROOT', Path(scratch)),
              patch.object(family, 'screening_handoff', return_value=(INPUTS, {}, {'ngspice_sha256': BINARY})),
              redirect_stdout(StringIO())):
            root = Path(scratch)
            work = root/'build'/'test'
            args = ['--master', self.contract.data['master'], '--core', str(root/'core'),
                    '--out', str(work), '--stage', 'timing', '--tt-read-phase']

            def run(phase):
                self.assertEqual(family.campaign([*args, phase]), 0)
                return sweep.read_json(work/f'timing-{phase}-result.json')

            self.assertEqual(run('stop')['sampled_shards'][0]['launched'], 1)
            self.assertEqual(run('resume')['sampled_shards'][0]['launched'], 3)
            report = run('collect')
            self.assertEqual(len(launches), 4)
            self.assertEqual(report['refused_cases'], 0)
            records = report['sampled_shards'][0]['cases']
            self.assertEqual([row['launches'] for row in records], [1, 2, 1])
            self.assertEqual([row['failed_launches'] for row in records], [0, 1, 0])
            self.assertEqual([row['status'] for row in records], ['pass'] * 3)
            self.assertAlmostEqual(records[1]['transient_seconds'], .100)

            shard = work/'timing'/'read-tt'
            attempt, = (shard/'pieces').glob('.probe-*/resources.json')
            original = attempt.read_bytes()
            attempt.unlink()
            with self.assertRaisesRegex(ValueError, 'missing or invalid attempt resource receipt'):
                run('collect')
            attempt.write_bytes((shard/'pieces'/records[2]['piece']/'resources.json').read_bytes())
            with self.assertRaisesRegex(ValueError, 'attempt resource receipt digest differs'):
                run('collect')
            attempt.write_bytes(original)

            case_path = sweep.case_path(shard, self.samples['read-tt'][1])
            saved_case = sweep.read_json(case_path)
            attempt_key = attempt.relative_to(shard).as_posix()

            def rebind(path):
                bindings = {key: value for key, value in saved_case['attempt_receipts'].items()
                            if key != attempt_key}
                bindings[path.relative_to(shard).as_posix()] = sweep.digest(path.read_bytes())
                sweep.atomic_json(case_path, dict(saved_case, attempt_receipts=bindings))

            other = shard/'attempts'
            other.mkdir()
            for folder in (other/attempt.parent.name, attempt.parent.with_name('.renamed-attempt')):
                attempt.parent.rename(folder)
                try:
                    rebind(folder/attempt.name)
                    with self.assertRaisesRegex(ValueError, 'interrupted attempt differs'):
                        run('collect')
                finally:
                    folder.rename(attempt.parent)
            other.rmdir()

            sweep.atomic_json(attempt, dict(sweep.read_json(attempt), exit_status=0))
            rebind(attempt)
            with self.assertRaisesRegex(ValueError, 'interrupted attempt differs'):
                run('collect')
            attempt.write_bytes(original)
            sweep.atomic_json(case_path, saved_case)

            for name in ('bench.cir', 'stimulus.json'):
                changed = attempt.with_name(name)
                saved = changed.read_bytes()
                with self.subTest(name=name):
                    changed.write_bytes(b'synthetic altered evidence')
                    with self.assertRaisesRegex(ValueError, 'interrupted attempt differs'):
                        run('collect')
                changed.write_bytes(saved)

            checkpoint = shard/'resumed.json'
            saved = checkpoint.read_bytes()
            tampered = sweep.read_json(checkpoint)
            tampered['cases'][1]['peak_rss_kib'] += 1
            sweep.atomic_json(checkpoint, tampered)
            with self.assertRaisesRegex(ValueError, 'checkpoint case differs'):
                run('collect')
            checkpoint.write_bytes(saved)

            self.assertEqual(run('collect')['sampled_shards'][0]['cases'], records)
            self.assertEqual(len(launches), 4)

    def test_tt_shard_checks_case_elapsed_time_against_receipts(self):
        cases = self.samples['read-tt']
        with (TemporaryDirectory() as scratch, patch.object(sweep, 'ngspice', side_effect=self.simulate_read),
              patch.object(sweep, 'measure', side_effect=self.measure_read), redirect_stdout(StringIO())):
            work = Path(scratch)
            args = (work, self.contract, INPUTS, BINARY, ('read-tt', cases))
            feasibility.time_shard(*args, phase='stop')
            resumed = feasibility.time_shard(*args, phase='resume')
            shard = work/'read-tt'
            checkpoint = shard/'resumed.json'
            case_path = sweep.case_path(shard, cases[1])
            saved = sweep.read_json(case_path)
            simulator = sweep.read_json(shard/'pieces'/saved['piece']/'resources.json')
            self.assertEqual(simulator['wall_s'], .050)
            resumed['cases'][1]['elapsed_s'] = 0
            sweep.atomic_json(checkpoint, resumed)
            with self.assertRaisesRegex(ValueError, 'checkpoint elapsed time differs from the case receipt'):
                feasibility.time_shard(*args, phase='collect')
            sweep.atomic_json(case_path, dict(saved, elapsed_s=0))
            with self.assertRaisesRegex(ValueError, 'elapsed time is below sequential simulator time'):
                feasibility.time_shard(*args, phase='collect')
            resumed['cases'][1]['elapsed_s'] = .0496
            sweep.atomic_json(checkpoint, resumed)
            sweep.atomic_json(case_path, dict(saved, elapsed_s=.0496))
            report = feasibility.time_shard(*args, phase='collect')
            self.assertEqual(report['cases'][1]['elapsed_s'], .0496)

    def test_tt_shard_refuses_saved_mutations_at_resume_and_collection(self):
        cases = self.samples['read-tt']
        controls = (
            ('stop', 'deleted_case', 'missing or conflicting case receipts'),
            ('stop', 'substituted_case', 'saved case differs'),
            ('stop', 'deleted_checkpoint', 'Cannot read saved receipt'),
            ('stop', 'counters', 'checkpoint launch or reuse counters'),
            ('stop', 'master', 'checkpoint binding'),
            ('stop', 'shard', 'checkpoint binding'),
            ('stop', 'freeze', 'checkpoint binding'),
            ('stop', 'case_list', 'checkpoint binding'),
            ('stop', 'checkpoint_binary', 'checkpoint binding'),
            ('stop', 'piece_binary', 'simulator binary digest differs'),
            ('stop', 'changed_deck', 'saved case differs'),
            ('stop', 'deleted_piece', 'saved case differs'),
            ('stop', 'deleted_resource', 'saved case differs'),
            ('stop', 'extra_piece', 'unexpected completed pieces entry'),
            ('stop', 'extra_resource', 'unexpected case or resource receipts'),
            ('resume', 'deleted_case', 'missing or conflicting case receipts'),
            ('resume', 'substituted_case', 'saved case differs'),
            ('resume', 'conflict', 'missing or conflicting case receipts'),
            ('resume', 'deleted_checkpoint', 'Cannot read saved receipt'),
            ('resume', 'counters', 'checkpoint launch or reuse counters'),
            ('resume', 'master', 'checkpoint binding'),
            ('resume', 'piece_binary', 'simulator binary digest differs'),
            ('resume', 'changed_deck', 'saved case differs'),
            ('resume', 'deleted_piece', 'saved case differs'),
            ('resume', 'extra_piece', 'unexpected completed pieces entry'),
            ('resume', 'extra_resource', 'unexpected case or resource receipts'),
        )
        for boundary, mutation, reason in controls:
            with (self.subTest(boundary=boundary, mutation=mutation), TemporaryDirectory() as scratch,
                  patch.object(sweep, 'ngspice', side_effect=self.simulate_read) as launch,
                  patch.object(sweep, 'measure', side_effect=self.measure_read), redirect_stdout(StringIO())):
                work = Path(scratch)

                def run(phase):
                    return feasibility.time_shard(work, self.contract, INPUTS, BINARY, ('read-tt', cases),
                                                  phase=phase)

                run('stop')
                checkpoint = work/'read-tt'/'stopped.json'
                if boundary == 'resume':
                    run('resume')
                    checkpoint = work/'read-tt'/'resumed.json'
                directory = checkpoint.parent
                case = cases[0 if boundary == 'stop' else -1]
                path = sweep.case_path(directory, case)
                receipt = sweep.read_json(path)
                piece = directory/'pieces'/receipt['piece']
                if mutation == 'deleted_case':
                    path.unlink()
                elif mutation == 'substituted_case':
                    other = sweep.read_json(sweep.case_path(directory, cases[0])) if boundary == 'resume' else {
                        **receipt, 'case': asdict(replace(case, row=0))}
                    sweep.atomic_json(path, other)
                elif mutation == 'conflict':
                    refused = sweep.case_path(directory, case, refused=True)
                    refused.parent.mkdir()
                    sweep.atomic_json(refused, dict(case=asdict(case), error='foreign refusal'))
                elif mutation == 'deleted_checkpoint':
                    checkpoint.unlink()
                elif mutation == 'piece_binary':
                    recorded = sweep.read_json(piece/'piece.json')
                    sweep.atomic_json(piece/'piece.json', dict(recorded, ngspice_binary_sha256='0'*64))
                elif mutation == 'changed_deck':
                    (piece/'bench.cir').write_text('foreign deck')
                elif mutation == 'deleted_piece':
                    piece.rename(work/'removed-probe')
                elif mutation == 'deleted_resource':
                    (piece/'resources.json').unlink()
                elif mutation in ('extra_piece', 'extra_resource'):
                    foreign = directory/'pieces'/'foreign'
                    foreign.mkdir()
                    if mutation == 'extra_resource':
                        (foreign/'resources.json').write_bytes((piece/'resources.json').read_bytes())
                else:
                    data = sweep.read_json(checkpoint)
                    if mutation == 'counters':
                        data['launched'] += 1
                    else:
                        key, value = {
                            'master': ('master', 'ZPDK45_SRAM_8X4'),
                            'shard': ('shard', 'read-ss'),
                            'freeze': ('freeze_sha256', '0'*64),
                            'case_list': ('cases', []),
                            'checkpoint_binary': ('ngspice_binary_sha256', '0'*64),
                        }[mutation]
                        data['binding'][key] = value
                    sweep.atomic_json(checkpoint, data)
                with self.assertRaisesRegex(ValueError, reason):
                    run('resume' if boundary == 'stop' else 'collect')
                self.assertEqual(launch.call_count, 1 if boundary == 'stop' else 3)

    def test_failed_resume_verification_leaves_stopped_shard_reusable(self):
        sample = ('read-tt', self.samples['read-tt'])
        with (TemporaryDirectory() as scratch, redirect_stdout(StringIO()),
              patch.object(sweep, 'ngspice', side_effect=self.simulate_read),
              patch.object(sweep, 'measure', side_effect=self.measure_read)):
            work = Path(scratch)
            args = (work, self.contract, INPUTS, BINARY, sample)
            feasibility.time_shard(*args, phase='stop')
            shard = work/'read-tt'
            stopped = (shard/'stopped.json').read_bytes()
            original_files = {path.relative_to(shard) for path in shard.rglob('*')}
            save_case = sweep.save_case

            def delete_last_case(target, value, label):
                save_case(target, value, label)
                if label == sample[1][-1].label:
                    target.unlink()

            with (patch.object(sweep, 'save_case', side_effect=delete_last_case),
                  self.assertRaisesRegex(ValueError, 'missing or conflicting case receipts')):
                feasibility.time_shard(*args, phase='resume')
            self.assertEqual((shard/'stopped.json').read_bytes(), stopped)
            self.assertEqual({path.relative_to(shard) for path in shard.rglob('*')}, original_files)
            feasibility.time_shard(*args, phase='resume')
            report = feasibility.time_shard(*args, phase='collect')
            self.assertTrue(report['stop_resume']['verified_reuse'])

    def test_interrupted_stop_and_exhausted_resume_keep_logs_and_allow_retry(self):
        sample = ('read-tt', self.samples['read-tt'])

        def interrupt(directory, name, **kwargs):
            sweep.atomic_json(directory/'resources.json', dict(exit_status=-int(SIGTERM), wall_s=.050,
                                                               peak_rss_kib=300))
            (directory/'spice.log').write_text('Error: synthetic SIGTERM')
            raise sweep.SimulationSignal('synthetic SIGTERM')

        with (TemporaryDirectory() as scratch, redirect_stdout(StringIO()),
              patch.object(sweep, 'measure', side_effect=self.measure_read)):
            work = Path(scratch)
            shard = work/'read-tt'
            args = (work, self.contract, INPUTS, BINARY, sample)
            with patch.object(sweep, 'ngspice', side_effect=interrupt):
                stopped = feasibility.time_shard(*args, phase='stop')
            self.assertFalse(shard.exists())
            self.assertEqual(stopped['cases'][0]['status'], 'refused')
            self.assertIn('synthetic SIGTERM', stopped['cases'][0]['error'])
            self.assertIn('Retry stop', stopped['cases'][0]['error'])
            logs = list(work.glob('.read-tt-stop-*/pieces/.probe-*/spice.log'))
            self.assertEqual(len(logs), 1)
            self.assertIn('synthetic SIGTERM', logs[0].read_text())

            with patch.object(sweep, 'ngspice', side_effect=self.simulate_read):
                feasibility.time_shard(*args, phase='stop')
            before = {path.relative_to(shard): path.read_bytes()
                      for path in shard.rglob('*') if path.is_file()}
            with (patch.object(sweep, 'ngspice') as launch,
                  self.assertRaisesRegex(ValueError, 'already has a stop checkpoint')):
                feasibility.time_shard(*args, phase='stop')
            launch.assert_not_called()
            with patch.object(sweep, 'ngspice', side_effect=interrupt) as launch:
                resumed = feasibility.time_shard(*args, phase='resume')
                self.assertEqual(launch.call_count, sweep.PROBE_ATTEMPTS)
            self.assertEqual(resumed['cases'][1]['status'], 'refused')
            self.assertIn('synthetic SIGTERM', resumed['cases'][1]['error'])
            self.assertIn('Retry resume', resumed['cases'][1]['error'])
            self.assertEqual({path.relative_to(shard): path.read_bytes()
                              for path in shard.rglob('*') if path.is_file()}, before)
            logs = list(work.glob('.read-tt-resume-*/read-tt/pieces/.probe-*/spice.log'))
            self.assertEqual(len(logs), sweep.PROBE_ATTEMPTS)
            self.assertTrue(all('synthetic SIGTERM' in log.read_text() for log in logs))
            with patch.object(sweep, 'ngspice', side_effect=self.simulate_read):
                feasibility.time_shard(*args, phase='resume')
                report = feasibility.time_shard(*args, phase='collect')
            self.assertTrue(report['stop_resume']['verified_reuse'])
            self.assertTrue(all(row['status'] == 'pass' for row in report['cases']))

    def test_time_shard_requires_a_resource_receipt_and_obeys_launch_limit(self):
        cases = self.samples['read-tt']
        original_trial = feasibility.PilotStore.trial

        def ignore_limit(store, *args, **kwargs):
            store.limit = None
            return original_trial(store, *args, **kwargs)

        for mutation, message in (('no_resources', 'resource receipts differ'),
                                  ('ignored_limit', 'ignored its launch limit')):
            with (self.subTest(mutation=mutation), TemporaryDirectory() as scratch,
                  patch.object(sweep, 'ngspice', side_effect=self.simulate_read if mutation == 'ignored_limit'
                               else lambda directory, name, **options:
                               (directory/'waveform.dat').write_text('no resource receipt')),
                  patch.object(sweep, 'measure', side_effect=self.measure_read),
                  patch.object(feasibility.PilotStore, 'trial',
                               ignore_limit if mutation == 'ignored_limit' else original_trial),
                  redirect_stdout(StringIO())):
                with self.assertRaisesRegex(ValueError, message):
                    feasibility.time_shard(Path(scratch), self.contract, INPUTS, BINARY, ('read-tt', cases), phase='stop')

    def test_timing_launches_set_child_omp_limit_for_retry_and_replay(self):
        with TemporaryDirectory() as scratch:
            work = Path(scratch)
            binary = work/'fake-spice'
            binary.write_text(f'#!{sys.executable} -B\n'
                              'import os\n'
                              'from pathlib import Path\n'
                              'Path("waveform.dat").write_text(os.environ["OMP_THREAD_LIMIT"])\n')
            binary.chmod(0o755)
            ngspice = sweep.ngspice
            launches = []

            def launch(directory, name, **options):
                launches.append(options['omp_thread_limit'])
                ngspice(directory, name, **options)
                if len(launches) == 1:
                    receipt = directory/'resources.json'
                    sweep.atomic_json(receipt, dict(sweep.read_json(receipt), outcome='timeout',
                                                    wall_s=options['timeout']))
                    raise sweep.SimulationTimeout('force a retry after launching the child')

            case = self.samples['replay-tt'][0]
            with (patch.dict(os.environ, {'OMP_THREAD_LIMIT': '8'}),
                  patch.object(sweep, 'executable', return_value=str(binary)),
                  patch.object(sweep, 'ngspice', side_effect=launch),
                  patch.object(sweep, 'measure', side_effect=self.measure_read),
                  patch.object(sweep, 'independent_evidence', side_effect=self.measure_read),
                  patch.object(sweep, 'compare_replay'), redirect_stdout(StringIO())):
                store = feasibility.PilotStore(work, self.contract, INPUTS, binary=BINARY)
                result = feasibility.measured_case(store, case)
                self.assertEqual(os.environ['OMP_THREAD_LIMIT'], '8')
            self.assertEqual(result['status'], 'pass')
            self.assertEqual(launches, [1, 1, 1])
            self.assertEqual([p.read_text() for p in work.rglob('waveform.dat')], ['1'] * 3)

    def test_projection_uses_completed_search_cost_and_retains_refused_class(self):
        completed = dict(case=asdict(self.case), status='pass', elapsed_s=10., launches=3, failed_launches=0,
                         transient_seconds=8., peak_rss_kib=640, trials=['a', 'b', 'c'],
                         fail_piece='a', pass_piece='b', fail_ps=1., pass_ps=2.)
        hold = replace(self.case, kind='hold')
        refused = dict(case=asdict(hold), status='refused', elapsed_s=7., launches=2, failed_launches=1,
                       transient_seconds=6., peak_rss_kib=800)
        result = feasibility.projection({'signed': [self.case, self.case, hold]}, [completed, refused], 4)
        self.assertAlmostEqual(result['known_process_hours'], 20/3600)
        self.assertAlmostEqual(result['ideal_known_wall_hours'], 20/3600/4)
        self.assertIsNone(result['process_hours'])
        self.assertEqual(result['by_class']['setup']['bracket_lengths'], [3])
        self.assertEqual(result['by_class']['hold']['refused_cases'], 1)

    def test_projection_does_not_hide_a_partial_class_refusal(self):
        completed = dict(case=asdict(self.case), status='pass', elapsed_s=10., launches=3, failed_launches=0,
                         transient_seconds=8., peak_rss_kib=640)
        refused = dict(completed, status='refused', elapsed_s=7.)
        result = feasibility.projection({'signed': [self.case, self.case]}, [completed, refused], 2)
        self.assertIsNone(result['process_hours'])
        self.assertIsNone(result['ideal_wall_hours'])
        self.assertFalse(result['covers_all_classes'])
        self.assertAlmostEqual(result['known_process_hours'], 20/3600)
        self.assertEqual(result['by_class']['setup']['seconds_per_completed_case'], 10)


class Campaign(unittest.TestCase):
    def test_screening_handoff_rejects_wrong_master_and_stale_artifact(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        master = contract.data['master']
        with TemporaryDirectory() as scratch, patch.object(family, 'extraction_inputs', return_value={}):
            work = Path(scratch)
            artifact = work/'loaded.spice'
            artifact.write_bytes(b'original circuit')
            extraction = work/'extraction.json'
            sweep.atomic_json(extraction, dict(master=master, contract=contract.sha256, inputs={},
                                               artifacts={artifact.name: sweep.digest(artifact.read_bytes())}))
            certificate = work/'core.json'
            result = dict(name=family.electrical_work('ZPDK45_SRAM_8X4'), status='pass',
                          measurements={'extraction_sha256': sweep.digest(extraction.read_bytes())})
            sweep.atomic_json(certificate, result)
            with self.assertRaisesRegex(ValueError, 'Stale extraction or routed-core result'):
                family.screening_handoff(work, contract, work, certificate)
            sweep.atomic_json(certificate, dict(result, name=family.electrical_work(master)))
            artifact.write_bytes(b'modified circuit')
            with self.assertRaisesRegex(ValueError, 'Stale extracted artifact: loaded.spice'):
                family.screening_handoff(work, contract, work, certificate)

    def test_open_screen_exits_one(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            out = root/'build'/'test'
            with (patch.object(family, 'ROOT', root),
                  patch.object(family, 'screening_handoff', return_value=(INPUTS, {}, {})),
                  patch.object(screen, 'run_screen', return_value={'two_row_envelope_open': True}) as run,
                  redirect_stdout(StringIO()) as output):
                status = family.campaign(['--master', 'ZPDK45_SRAM_8X2', '--core', str(root/'core'),
                                          '--out', str(out), '--stage', 'screen', '--history-diagnostic'])
            self.assertEqual(status, 1)
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs, {'diagnostic': True})
            self.assertIn('screen: open', output.getvalue())
            self.assertTrue(sweep.read_json(out/'screen-result.json')['two_row_envelope_open'])

    def test_refused_timing_case_exits_one(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            out = root/'build'/'test'
            with (patch.object(family, 'ROOT', root),
                  patch.object(family, 'screening_handoff', return_value=(INPUTS, {}, {'ngspice_sha256': BINARY})),
                  patch.object(feasibility, 'run_feasibility', return_value={'refused_cases': 1}),
                  redirect_stdout(StringIO()) as output):
                status = family.campaign(['--master', 'ZPDK45_SRAM_8X2', '--core', str(root/'core'),
                                          '--out', str(out), '--stage', 'timing'])
            self.assertEqual(status, 1)
            self.assertIn('timing: open', output.getvalue())
            self.assertEqual(sweep.read_json(out/'timing-result.json')['refused_cases'], 1)
