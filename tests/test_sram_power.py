# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""SRAM prototype power semantics without a native power consumer."""
from bisect import bisect_left
from dataclasses import replace
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.common import ROOT
from checks.sram.power import routed
from checks.sram.power.coupon import _assemble_table, _gross_fit, _measured_breakdown
from checks.sram.power.routed import PERIOD_PS, make_schedule
from generators.digital.flow import scripts
from generators.sram.contract import load_contract
from generators.sram.liberty_release import _parse_view
from generators.sram.timing import liberty
from generators.sram.timing.power import (
    ClockPower, Counts, EdgeEnergy, MODE_LEVELS, decompose, fit_limit_fj, leakage_fj, supply_fj, switching_fj,
    emit_power_view, power_filename, read_power_view,
)
from generators.sram.timing.stimulus import Point, Waveform, _spice_nodes, ports_by_role
from generators.sram.timing.sweep import integral, port_waves
from generators.sram.timing.view_guard import POWER_ATTRIBUTE, POWER_MARKER, POWER_NAME_SUFFIX, REFUSAL, guard_file
from generators.sram.timing.view_guard import refuse_power_only


class SramPower(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = load_contract()
        cls.names = [liberty.library_name(cls.contract, 'tt', view) + '.lib' for view in ('min', 'max')]
        cls.shipped = [(ROOT / 'sram/liberty' / name).read_text(encoding='ascii') for name in cls.names]
        cls.base = tuple(liberty.read_library(text, 'tt', view, contract=cls.contract, measured=True)
                         for text, view in zip(cls.shipped, ('min', 'max'), strict=True))
        cls.power = ClockPower(
            (2., 20., 160.),
            {mode: EdgeEnergy((n, n * 69.4285625142116, n * 100.), (0., 0., 0.))
             for n, mode in enumerate(MODE_LEVELS, 1)})
        cls.early, cls.late = (replace(record, clock_power=cls.power) for record in cls.base)
        cls.fixture = liberty.emit_pair(cls.early, cls.late, contract=cls.contract)
        cls.timing = cls.shipped[-1].encode('ascii')
        cls.power_view = emit_power_view(cls.timing, 'tt', cls.power, cls.late.leakage_power, contract=cls.contract)

    def read(self, text, *, power=True, view='max'):
        return liberty.read_library(text, 'tt', view, contract=self.contract, measured=True, power=power)

    def read_power(self, text, timing=None, corner='tt'):
        return read_power_view(text, self.timing if timing is None else timing, corner, contract=self.contract)

    def test_round_trip_preserves_energy_in_both_views_and_shipped_bytes(self):
        for view, name in zip(('min', 'max'), self.names, strict=True):
            text = self.fixture[name]
            self.assertEqual(self.read(text, view=view).clock_power, self.power)
            self.assertIn('index_1 ("0.0020, 0.0200, 0.1600");', text)
            self.assertIn('values ("0.0010, 0.0694285625142116, 0.1000");', text)
            with self.assertRaisesRegex(ValueError, 'power_lut_template'):
                self.read(text, power=False, view=view)
        self.assertEqual(liberty.emit_release_pair(*self.base, contract=self.contract),
                         dict(zip(self.names, self.shipped, strict=True)))
        with self.assertRaisesRegex(ValueError, 'prototype'):
            liberty.emit_release_pair(self.early, self.late, contract=self.contract)

    def test_reader_rejects_missing_or_overlapping_condition(self):
        text = self.fixture[self.names[-1]]
        omit = re.sub(r'(?m)^      internal_power \(\) \{\n        when : "CS & !WE";\n'
                      r'(?s:.*?)^      \}\n', '', text, count=1)
        with self.assertRaisesRegex(ValueError, r"Clock power modes: missing \['read'\]"):
            self.read(omit)
        for replacement in ('CS', 'CS & WE'):
            overlap = text.replace('when : "CS & !WE";', f'when : "{replacement}";', 1)
            with self.assertRaisesRegex(ValueError, 'overlapping clock power condition'):
                self.read(overlap)

    def test_state_stub_is_only_emitted_in_the_separate_power_view(self):
        self.assertNotIn('ff (IQ, IQN)', self.fixture[self.names[-1]])
        text = self.power_view
        self.assertTrue(power_filename(self.contract, 'tt').endswith('.power.lib'))
        self.assertIn('ff (IQ, IQN)', text)
        self.assertEqual(text.count('function : "IQ";'), 2)
        self.assertEqual(self.read_power(text), self.late)
        with self.assertRaisesRegex(ValueError, 'Missing SRAM power-only Liberty header'):
            self.read_power(self.fixture[self.names[-1]])
        for old, new, message in (
                ('next_state : "IQ";', 'next_state : "DIN[1]";', 'next_state'),
                ('clocked_on : "CLK";', 'clocked_on : "!CLK";', 'clocked_on'),
                ('function : "IQ";', 'function : "IQN";', 'function'),
                ('function : "IQ";', '', 'function'),
                ('nom_voltage : 1;', 'nom_voltage : 1.1;', 'nom_voltage'),
                ('    voltage : 1;', '    voltage : 1.1;', 'voltage'),
                ('is_macro_cell : true;', 'is_macro_cell : false;', 'is_macro_cell'),
                ('pin ("DOUT[1]")', 'pin ("DOUT[3]")', 'DOUT'),
                ('zpdk45_view : "power_only";', 'zpdk45_view : "timing";', 'zpdk45_view')):
            with self.subTest(new=new), self.assertRaisesRegex(ValueError, message):
                self.read_power(text.replace(old, new, 1))
        with self.assertRaisesRegex(ValueError, 'timing view SHA-256 mismatch'):
            self.read_power(text, self.timing + b'\n')
        with self.assertRaisesRegex(ValueError, 'Expected SRAM library'):
            self.read_power(text, corner='ff')

    def test_timing_and_synthesis_refuse_original_renamed_and_independent_indicators(self):
        marked = f'library (example) {{ {POWER_ATTRIBUTE} : "power_only"; }}'
        unmarked = '\n'.join(line for line in self.power_view.splitlines()
                             if POWER_MARKER not in line and POWER_ATTRIBUTE not in line)
        unmarked = unmarked.replace(POWER_NAME_SUFFIX, '').replace(
            'ff (IQ, IQN)', 'ff ("held_value", /* harmless comment */\n"held_value_n")').replace(
            'next_state : "IQ";', 'next_state : held_value;')
        latch = unmarked.replace('ff ("held_value"', 'latch ("held_value"').replace(
            'clocked_on :', 'enable :').replace('next_state : held_value;', 'data_in : " held_value ";')
        fixtures = {
            power_filename(self.contract, 'tt'): self.power_view,
            self.names[-1]: self.power_view,
            'marker-only.lib': marked,
            'stub-only.lib': unmarked,
            'latch-only.lib': latch,
        }
        with TemporaryDirectory() as directory:
            for name, text in fixtures.items():
                path = Path(directory) / name
                path.write_text(text, encoding='ascii')
                for consume in (
                        lambda: self.read(text, power=False),
                        lambda: self.read(text),
                        lambda: scripts.read_liberty(path),
                        lambda: scripts.read_liberty((path, ROOT / 'sram/liberty' / self.names[0])),
                        lambda: scripts.synthesis('top', ['design.v'], path),
                        lambda: _parse_view(path.read_bytes(), name, 'tt', 'max', 'wrong hash',
                                            self.contract, measured=True)):
                    with self.subTest(name=name), self.assertRaisesRegex(ValueError, REFUSAL):
                        consume()
        scripts.read_liberty(ROOT / 'sram/liberty' / self.names[-1])
        scripts.synthesis('top', ['design.v'], ROOT / 'sram/liberty' / self.names[-1])

    def test_guard_refuses_stripped_stub_with_irregular_semicolons(self):
        stripped = '\n'.join(line for line in self.power_view.splitlines()
                             if POWER_MARKER not in line and POWER_ATTRIBUTE not in line)
        stripped = stripped.replace(POWER_NAME_SUFFIX, '')
        for original, changed in (
                ('clocked_on : "CLK";', 'clocked_on : "CLK"'),
                ('clocked_on : "CLK";', 'clocked_on : "CLK";;'),
                ('next_state : "IQ";', 'next_state : "IQ"')):
            with self.subTest(changed=changed):
                self.assertIn(original, stripped)
                with self.assertRaisesRegex(ValueError, REFUSAL):
                    refuse_power_only(stripped.replace(original, changed, 1))

    def test_guard_quickly_accepts_normal_ff_with_many_attributes(self):
        attributes = '\n'.join(f'attribute_{index} : true;' for index in range(40))
        text = f'ff (IQ, IQN) {{\n{attributes}\nnext_state : "D";\n}}'
        subprocess.run(
            [sys.executable, '-B', '-c',
             'import sys; from generators.sram.timing.view_guard import refuse_power_only; '
             'refuse_power_only(sys.stdin.read())'],
            input=text, text=True, cwd=ROOT, timeout=1.0, check=True,
        )

    def test_guard_allows_shipped_timing_libraries(self):
        paths = sorted((*ROOT.glob('liberty/*.lib'), *ROOT.glob('sram/liberty/*.lib')))
        self.assertEqual(len(paths), 12)
        for path in paths:
            with self.subTest(path=path.name):
                guard_file(path)

    def test_reader_checks_edge_table_unit_and_shape(self):
        text = self.fixture[self.names[-1]]
        for old, new, message in (
            ('rise_power (clock_power)', 'rise_power (scalar)', 'expected groups'),
            ('values ("0.0010, 0.0694285625142116, 0.1000");', 'values ("0.001, 0.069");', 'one power value'),
            ('values ("0.0010, 0.0694285625142116, 0.1000");', 'values ("0.001, nan, 0.1");', 'Nonfinite'),
            ('  time_unit : "1ns";', '  time_unit : "1ps";', 'time_unit'),
            ('  capacitive_load_unit (1, pf);', '  capacitive_load_unit (1, ff);', 'capacitive_load_unit'),
            ('  leakage_power_unit : "1uW";', '  leakage_power_unit : "1nW";', 'leakage_power_unit'),
            ('  voltage_unit : "1V";', '  voltage_unit : "1mV";', 'voltage_unit'),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.read(text.replace(old, new, 1))

    def test_pair_refuses_different_clock_power(self):
        modes = {**self.power.modes, 'idle': EdgeEnergy((1., 2., 3.), (0., 0., 0.))}
        changed = replace(self.late, clock_power=replace(self.power, modes=modes))
        with self.assertRaisesRegex(ValueError, 'identical clock power tables'):
            liberty.emit_pair(self.early, changed, contract=self.contract)

    def test_independent_units_and_closed_pairs(self):
        self.assertEqual(supply_fj(-.015, 1.), 15.)
        self.assertEqual(leakage_fj(.875, 8000.), 7.)
        loads, counts = (4., 2.), (Counts(2, 2), Counts(1, 1))
        self.assertEqual(switching_fj(loads, counts, 1.), 10.)
        self.assertAlmostEqual(switching_fj(loads, counts, 1.1), 12.1)
        correct = decompose(100., 10., 7.)
        double_counted = decompose(100., 20., 7.)
        self.assertEqual(correct.components(), dict(internal=83., switching=10., leakage=7.))
        self.assertEqual(correct.total, 100.)
        self.assertEqual(double_counted.total, correct.total)
        self.assertEqual(double_counted.internal_fj, 73.)
        self.assertEqual(fit_limit_fj(.5), 1.)
        self.assertEqual(fit_limit_fj(31.), 3.1)
        with self.assertRaisesRegex(ValueError, 'equal rises and falls'):
            Counts(2, 1)
        with self.assertRaises(ValueError):
            switching_fj(loads, counts[:1], 1.)

    def test_convergence_retry_preserves_integration_and_closing_readbacks(self):
        normal = make_schedule(2., 2., .4, True)
        retry = make_schedule(2., 2., .4, True, iteration_limit=80)
        self.assertEqual(normal.histories, retry.histories)
        stop = normal.histories[-1].stop_ps
        for field in ('commands', 'clock'):
            self.assertEqual([event for event in getattr(normal, field) if event[0] <= stop],
                             [event for event in getattr(retry, field) if event[0] <= stop])
        first = next(event for event in retry.commands if event[0] > stop)
        self.assertEqual(first, (stop + PERIOD_PS / 4, ('idle-read', 1, 0)))
        self.assertCountEqual([item[:3] for item in normal.readbacks], [item[:3] for item in retry.readbacks])
        self.assertEqual([item[1] for item in retry.readbacks[-4:]], [1, 3, 2, 0])
        self.assertEqual(retry.readbacks[-1][-1] - normal.readbacks[-1][-1], PERIOD_PS)

    def test_anchor_integral_retry_reaches_one_and_a_half_ps(self):
        def measure(directory, contract, schedule, circuit, *, independent):
            if schedule.point.max_step_ps > 1.5:
                raise routed.IntegrationDisagreement('differing integrals')
            return {'point': {'max_step_ps': schedule.point.max_step_ps}}

        circuit = SimpleNamespace(circuit=b'circuit')
        with TemporaryDirectory() as directory, patch.object(routed, 'measure', side_effect=measure) as meter:
            evidence = routed.run_point(Path(directory), self.contract, circuit, 20., 2., corner='ff')
        self.assertEqual(evidence['point']['max_step_ps'], 1.5)
        self.assertEqual([call.args[2].point.max_step_ps for call in meter.call_args_list], [4., 2., 1.5])

    def test_exhausted_integral_retries_propagate_the_last_failure(self):
        circuit = SimpleNamespace(circuit=b'circuit')
        for holdout, steps in ((False, [4., 2., 1.5, 1.]), (True, [2., 1., .5])):
            failures = [routed.IntegrationDisagreement(f'differing integrals at {step:g} ps') for step in steps]
            with (
                self.subTest(holdout=holdout),
                TemporaryDirectory() as directory,
                patch.object(routed, 'measure', side_effect=failures) as meter,
            ):
                work = Path(directory)
                with self.assertRaises(routed.IntegrationDisagreement) as caught:
                    routed.run_point(work, self.contract, circuit, 20., 2., corner='ff', holdout=holdout)
                self.assertIs(caught.exception, failures[-1])
                self.assertEqual([call.args[2].point.max_step_ps for call in meter.call_args_list], steps)
                self.assertFalse(list(work.rglob('piece.json')))

    def test_standby_nominal_and_long_reference_windows(self):
        for corner in ('tt', 'ss', 'ff'):
            nominal = make_schedule(20., 2., 1.5, False, corner=corner)
            reference = make_schedule(20., 2., 1.5, False, corner=corner, standby_reference=routed.PATTERN)
            for schedule, periods in ((nominal, 32), (reference, 256)):
                rows = [row for row in schedule.histories if row.standby_clock_fall_ps is not None]
                self.assertEqual(len(rows), 5 if schedule is nominal else 1)
                for row in rows:
                    self.assertEqual(row.leak_stop_ps - row.leak_start_ps, PERIOD_PS)
                    self.assertLess(abs(row.leak_stop_ps - row.standby_clock_fall_ps - periods * PERIOD_PS),
                                    PERIOD_PS / 2)

    def test_clock_source_integrates_instantaneous_power_with_delivered_sign(self):
        times = (0., 1., 2., 3., 4.)
        current = (0., -.002, 0., .002, 0.)
        voltage = (0., 1., 1., 0., 0.)
        self.assertEqual(integral(tuple(zip(times, current))), 0.)
        for sign in (1, -1):
            raw = Waveform(times, {'v(clk)': voltage, 'i(vinput0)': tuple(sign * value for value in current)})
            self.assertAlmostEqual(routed._clock_source_fj(raw, 'v(clk)', 0., 4.), sign * 2.)

    def test_integral_cross_check_accepts_rounding_and_refuses_bad_integrals(self):
        history = make_schedule(20., 2., 2., False).histories[0]
        raw = Waveform((0., 1000.), {'i(vsupply)': (-.00001, -.00001)})
        name = f'gross_{history.key}'
        accepted = routed._checked_integral(raw, {name: 10.004}, 'gross', history, 0., 1000., True)
        self.assertEqual(accepted, (10.004, 10., 10.004))
        for native, diagnostic in (({name: 10.0051}, 'differs from trace'),
                                   ({name: -10.}, 'wrong VDD source integral sign'),
                                   ({}, 'Missing independent ngspice integral')):
            with self.subTest(native=native), self.assertRaisesRegex(ValueError, diagnostic):
                routed._checked_integral(raw, native, 'gross', history, 0., 1000., True)

    def synthetic_read(self, fault=None):
        schedule = routed.Schedule(Point(), holdout=False)
        schedule.add('read', True)
        history, = schedule.histories
        start, stop = history.start_ps, history.stop_ps
        schedule.readbacks = [('verified', 0, 3 if fault == 'readback' else 0, stop)]
        events = [(time, level, slew) for time, level, slew in schedule.clock if time < stop]
        if fault == 'clock_edge':
            events.pop()
        if fault == 'clock_slew':
            time, level, slew = events[-1]
            events[-1] = (time, level, slew / 2)
        if fault == 'leakage_clock':
            time = history.leak_start_ps + PERIOD_PS / 4
            events.extend(((time, 1, 20.), (time + PERIOD_PS / 4, 0, 20.)))
            events.sort()
        waves = port_waves(self.contract, schedule.commands, schedule.end_ps, clock_events=events)
        roles = ports_by_role(self.contract)
        outputs = self.contract.port_bits[roles['read_data']['name']]
        high, low = start + PERIOD_PS / 2, start + 1.5 * PERIOD_PS
        cycling = [(0., 0.), (high, 0.), (high+20, 1.), (low, 1.), (low+20, 0.), (schedule.end_ps, 0.)]
        held = [(0., 0.), (schedule.end_ps, 0.)]
        for pin in outputs:
            waves[pin] = cycling
        if fault == 'mode':
            waves[roles['select']['name']] = held
        if fault == 'input_edge':
            waves[self.contract.port_bits[roles['word_address']['name']][0]] = held
        if fault == 'output_edge':
            waves[outputs[0]] = held

        observed = tuple(waves)
        nodes = _spice_nodes(self.contract)
        signals = [f'v({nodes[pin]})' for pin in observed] + ['i(vsupply)', 'i(vinput0)']
        waves['supply'] = [(0., -.00001), (schedule.end_ps, -.00001)]
        waves['drive'] = held
        times = sorted({time for points in waves.values() for time, _ in points})

        def interpolate(points, time):
            index = max(1, bisect_left(points, (time,)))
            left, a = points[index-1]
            right, b = points[index]
            return a + (b-a) * (time-left) / (right-left)

        raw = Waveform(times, {signal: [interpolate(points, time) for time in times]
                               for signal, points in zip(signals, waves.values(), strict=True)})
        native = {f'gross_{history.key}': 32., f'leak_{history.key}': 16.}
        return routed._trace_evidence(self.contract, schedule, raw, native, observed, signals, independent=True)

    def test_routed_trace_refuses_bad_rails_mode_and_transitions(self):
        clean = self.synthetic_read()['histories']['read_cycling']
        self.assertEqual(clean['clock_counts'], dict(rise=2, fall=2))
        self.assertEqual(clean['energy']['switching_fj'], 2 * Point().load_ff)
        for fault, diagnostic in (
                ('readback', 'failed settled readback'),
                ('clock_edge', 'closed edge train'),
                ('clock_slew', 'unexpected clock crossing or slew'),
                ('leakage_clock', 'clock was not held low'),
                ('mode', 'selected the wrong mode'),
                ('input_edge', 'input transitions differ'),
                ('output_edge', 'unexpected DOUT transitions')):
            with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, diagnostic):
                self.synthetic_read(fault)

    def test_standby_settle_refuses_period_drift_above_tolerance(self):
        history = routed.History('idle', 'standby0000', (0,)*4, (), (), 3200., 4800., 3200., 4800., 0.)

        def settle(last_current):
            raw = Waveform((0., 3200., 4800.), {'i(vsupply)': (-1e-6, -1e-6, last_current)})
            native = {f'priorleak_{history.key}': 1.6}
            last_fj = supply_fj(integral(raw.window('i(vsupply)', 3200., 4800.)), routed.VOLTAGE)
            return routed._standby_settle(raw, native, history, last_fj * 1000 / PERIOD_PS, True)

        evidence = settle(-.999e-6)
        self.assertAlmostEqual(evidence['relative_period_drift'], -.0005)
        self.assertEqual(evidence['windows_ps'], ((1600., 3200.), (3200., 4800.)))
        with self.assertRaisesRegex(ValueError, 'standby leakage did not settle'):
            settle(-.996e-6)

    def test_gross_fit_records_out_of_band_workload(self):
        histories = {
            kind: {name + '_fj_per_cycle': dict(total=total)
                   for name, total in zip(('measured', 'table', 'pattern_corrected', 'reported'), values)}
            for kind, values in (('held', (15., 18., 17., 14.)), ('cycling', (25., 27., 27., 24.)))}
        errors = []
        result = _gross_fit(histories, errors, 'read')
        self.assertEqual(result['limit_fj_per_cycle'], 2.)
        self.assertEqual(result['absolute_error_fj_per_cycle'], dict(table=2.5, pattern_corrected=2., reported=1.))
        self.assertEqual(errors, ['read: table gross error 2.5 fJ/cycle exceeds 2'])

    def test_all_breakdown_columns_are_checked_even_when_total_matches(self):
        reported = dict(internal=10., switching=0., leakage=.5, total=10.5)
        measured = dict(internal=8., switching=2., leakage=.5, total=10.5)
        histories = {kind: dict(reported_fj_per_cycle=reported, measured_fj_per_cycle=measured)
                     for kind in ('held', 'cycling')}
        errors = []
        breakdown = _measured_breakdown(histories, errors, 'read')
        self.assertEqual(breakdown['total']['absolute_error'], 0.)
        self.assertEqual(errors, ['read: internal error 2 fJ/cycle exceeds 1',
                                  'read: switching error 2 fJ/cycle exceeds 1'])

    def test_characterization_discloses_both_histories_and_signed_spread(self):
        histories = {f'{mode}_{kind}': dict(kind=kind, energy=dict(internal_fj=energy),
                                            clock_counts=dict(rise=2))
                     for mode in MODE_LEVELS for kind, energy in (('held', 10.), ('cycling', 30.))}
        samples = [dict(point=dict(clock_slew_ps=slew), histories=histories) for slew in routed.SLEWS_PS]
        table, spread = _assemble_table(samples)
        self.assertEqual(table.modes['read'].rise_fj, (10.,) * 7)
        self.assertEqual(spread['read'][0]['histories_fj_per_cycle'], dict(held=5., cycling=15.))
        self.assertEqual(spread['read'][0]['deviation_fj_per_cycle'], dict(held=-5., cycling=5.))
        self.assertEqual(spread['read'][0]['deviation_percent'], dict(held=-50., cycling=50.))

    def test_zero_load_endpoint_omits_external_capacitors_and_uses_corner_model(self):
        schedule = make_schedule(20., 0., 2., True, corner='ss')
        text, _, _ = routed.deck(self.contract, schedule)
        self.assertNotIn('Cload', text)
        self.assertIn('.lib "zpdk45_corner.lib" ss', text)
        self.assertIn('.temp 125', text)
