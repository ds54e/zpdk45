# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure-Python controls for the timed SRAM stimulus, observations and receipts."""
from copy import deepcopy
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.sram.pilot import check as pilot, family
from checks.sram.pilot.family import clock_charge, clock_deck, far_read_headroom
from checks.sram.pilot.check import (
    MODEL_FILES, TransientRuns, load_corner_inputs, refused_read, run_corner_reads, forecast_hours, forecast_memory, independent, liberty_fixture,
    sta_top, sweep_forecast, sweep_workload, write_searches,
)
from generators.digital.liberty.config import CORNERS, GRIDS, corner_conditions
from generators.digital.liberty.parse import numbers, parse
from generators.sram.contract import CONTRACT_PATH, load_contract, resolve_member
from generators.sram.timing.pieces import Inputs, make_piece, piece_key, qualified_inputs, verify_piece
from generators.sram.timing.stimulus import (
    Constraint, Point, Stimulus, UnsettledOutput, Waveform, capture_evidence, observed_pins,
    ARRIVAL_MARGIN_PS, QUALIFIED_CYCLE_PS, READBACK_OPEN_PS, RECEIVER_SETUP_PS, SETTLED_HIGH, SETTLED_LOW,
    pin_waves, ports_by_role, readback_windows, spice_deck, table_read_timing, validate_evidence,
)
from models.fit.limits import ROOT, SRAM_SS_READ, sram_lines


def level(points, time):
    for (t0, v0), (t1, v1) in zip(points, points[1:]):
        if t0 <= time <= t1:
            return v0 + (v1 - v0) * (time - t0) / (t1 - t0)
    raise AssertionError(f'{time} is outside synthetic signal')


class MemberMeasurements(unittest.TestCase):
    def test_member_pilot_refuses_changed_extraction_inputs(self):
        master = 'ZPDK45_SRAM_8X4'
        contract = resolve_member(master)
        with tempfile.TemporaryDirectory() as temporary:
            core = Path(temporary)/'core'
            core.mkdir()
            loaded = core/'loaded.spice'
            loaded.write_bytes(b'loaded circuit')
            identity = {'tools': {'ngspice': 'recorded tool'}}
            extraction = dict(contract=contract.sha256, master=master, inputs=identity,
                              artifacts={loaded.name: hashlib.sha256(loaded.read_bytes()).hexdigest()})
            raw = json.dumps(extraction).encode()
            (core/'extraction.json').write_bytes(raw)
            result = dict(name=family.electrical_work(master), status='pass',
                          measurements=dict(extraction_sha256=hashlib.sha256(raw).hexdigest()))
            core.with_suffix('.json').write_text(json.dumps(result))
            with patch.object(family, 'extraction_inputs', return_value=identity) as inputs:
                loaded.write_bytes(b'changed circuit')
                with self.assertRaisesRegex(ValueError, 'Stale extracted artifact: loaded.spice'):
                    family.run(core.with_name('pilot'), master=master)
                loaded.write_bytes(b'loaded circuit')
                inputs.return_value = {'tools': {'ngspice': 'different tool'}}
                with self.assertRaisesRegex(ValueError, 'Stale extraction or routed-core result for this master'):
                    family.run(core.with_name('pilot'), master=master)

    def test_clock_maximum_requires_each_corner_slew_and_edge(self):
        rows = [dict(corner=corner, requested_slew_ps=slew, directory=f'{corner}-{slew}',
                     edges={'rise': {'capacitance_ff': 20}, 'fall': {'capacitance_ff': 21}})
                for corner in CORNERS for slew in GRIDS['pilot'].slews_ps]
        _, _, largest = family.clock_maxima(rows)
        self.assertEqual(largest['capacitance_ff'], 21)
        rows[-1]['edges'].pop('fall')
        maxima, edges, largest = family.clock_maxima(rows + [rows[0]])
        self.assertEqual(maxima['ff']['fall']['capacitance_ff'], 21)
        self.assertEqual(edges['fall']['capacitance_ff'], 21)
        self.assertIsNone(largest)

    def test_clock_charge_keeps_the_step_and_current_sign_on_both_edges(self):
        point = Point(clock_slew_ps=60, period_ps=800)
        # 0.9 V/VDD with a 100 ps full transition and 45 µA of pin current,
        # integrated over the triangle-plus-trapezoid PWL source response.
        times = (0, 1400, 1550, 1551, 1649, 1650, 1800, 1950, 1951, 2049, 2050, 2200)
        signals = {'clock': (0, 0, 0, .01, .99, 1, 1, 1, .99, .01, 0, 0),
                   'current': (0, 0, 0, -45e-6, -45e-6, 0, 0, 0, 45e-6, 45e-6, 0, 0)}
        rows = clock_charge(Waveform(times, signals), point, .9)
        self.assertAlmostEqual(rows['rise']['capacitance_ff'], 4.95)
        self.assertAlmostEqual(rows['fall']['capacitance_ff'], 4.95)
        self.assertEqual(rows['fall']['delta_v'], -.9)
        with self.assertRaisesRegex(AssertionError, 'rise: nonpositive CLK capacitance'):
            clock_charge(Waveform(times, {**signals, 'current': [-v for v in signals['current']]}), point, .9)
        contract = resolve_member('ZPDK45_SRAM_8X4')
        deck, vectors, stop = clock_deck(contract, point, MODEL_FILES['tt'])
        self.assertEqual(vectors, ('v(pin0)', 'i(vclk)'))
        self.assertEqual(stop, 2400)
        self.assertEqual(sum(line.startswith('Cload') for line in deck.splitlines()), 4)
        self.assertNotRegex(deck, r'(?m)^C\w+ pin0 ')

    def test_per_lane_rail_window_includes_the_next_public_edge(self):
        contract = resolve_member('ZPDK45_SRAM_8X4')
        period = QUALIFIED_CYCLE_PS
        point = Point(period_ps=period, clock_slew_ps=160, data_slew_ps=160, load_ff=4)
        plan = Stimulus(point, 7, 6, 5, 10, 5)
        times = tuple(range(int(plan.end_ps+period/4)+1))
        clock = pin_waves(contract, plan, final_idle_rise=True)['CLK']
        signals = {'CLK': [level(clock, t) for t in times]}
        for bit, pin in enumerate(reversed(contract.port_bits['DOUT'])):
            before = 5 >> bit & 1
            signals[pin] = [before ^ int(5*period+500 <= t < 6*period+500) for t in times]
        rows, errors = far_read_headroom(contract, plan, Waveform(times, signals))
        self.assertEqual(errors, [])
        self.assertEqual(len(rows['far_read_after_write']), 4)
        self.assertAlmostEqual(rows['far_read_after_write']['DOUT[3]']['read_headroom_ps'], 200.1)
        self.assertAlmostEqual(rows['neighbor_read']['DOUT[3]']['window_ps'][-1], 7*period)
        signals['DOUT[3]'][5*period] = .5
        _, errors = far_read_headroom(contract, plan, Waveform(times, signals))
        self.assertTrue(any('cycle 4 write_output_hold DOUT[3]' in error for error in errors))


class TimedPilot(unittest.TestCase):
    def setUp(self):
        self.contract = load_contract()
        self.plan = Stimulus(Point(), 0, 1, 2, 1, 2)
        self.pins = ('DOUT[1]', 'DOUT[0]')
        self.inputs = Inputs(b'loaded netlist', b'layout', b'loads', b'model', b'grid', b'tool')

    def trace(self, plan, *, actual=None, adjacent=None, glitch=False, write_glitch=False):
        """Use an analytic output with known per-bit crossing and slew times."""
        if actual is None:
            actual = plan.after
        if adjacent is None:
            adjacent = plan.neighbor_data
        waves = pin_waves(self.contract, plan)
        for bit, pin in enumerate(reversed(self.pins)):
            pre_word = plan.neighbor_data if plan.constraint else plan.before
            old, new, neighbor = ((word >> bit) & 1 for word in (pre_word, actual, adjacent))
            delay = 60 if bit else 50
            half = 20 if bit else 10
            shape = [(0, old)]
            if write_glitch and bit == 0:
                shape += [(4100, old), (4150, 1 - old), (4200, old)]
            shape += [(5000 + delay - half, old), (5000 + delay + half, new)]
            if glitch and bit == 0:
                shape += [(5150, old), (5200, new)]
            shape += [(6070, new), (6100, neighbor), (7000, neighbor)]
            waves[pin] = shape
        pins = observed_pins(self.contract, plan)
        times = sorted({time for pin in pins for time, _ in waves[pin]})
        return Waveform(times, {pin: [level(waves[pin], time) for time in times] for pin in pins})

    def nominal_piece(self):
        deck = spice_deck(self.contract, self.plan)
        evidence = capture_evidence(self.contract, self.plan, self.trace(self.plan))
        return deck, make_piece(self.contract, self.plan, self.inputs, deck, evidence)

    def test_deck_and_back_to_back_accesses_use_public_ports(self):
        self.assertEqual(self.plan.cycles(),
                         (('write', 1, 2), ('write', 0, 2), ('read', 0, 1),
                          ('write', 0, 1), ('read', 0, 2), ('read', 1, 1)))
        plan = replace(self.plan, address=3, neighbor=2)
        waves = pin_waves(self.contract, plan)
        self.assertEqual(set(waves), {'CLK', 'CS', 'WE', 'A[1]', 'A[0]', 'DIN[1]', 'DIN[0]'})
        for time in (1000, 2000, 3000, 4000, 5000, 6000):
            self.assertAlmostEqual(level(waves['CLK'], time), .5)
        self.assertEqual([level(waves['WE'], time) for time in (1000, 3000, 4000, 5000, 6000)],
                         [1, 0, 1, 0, 0])
        self.assertEqual([level(waves['A[1]'], time) for time in (1000, 5000, 6000)], [1, 1, 1])
        self.assertEqual([level(waves['A[0]'], time) for time in (1000, 5000, 6000)], [0, 1, 0])
        self.assertEqual([level(waves['DIN[0]'], time) for time in (4000, 5000)], [1, 0])
        deck = spice_deck(self.contract, plan, model_file='models.lib')
        self.assertIn('.lib "models.lib" tt', deck)
        self.assertIn('Xmacro pin0 pin1 pin2 pin3 pin4 pin5 pin6 pin7 pin8 pin9 0 ZPDK45_SRAM_4X2', deck)
        self.assertIn('Cload0 pin7 0 2f\nCload1 pin8 0 2f', deck)
        self.assertIn('wrdata waveform.dat v(pin0) v(pin7) v(pin8)', deck)
        self.assertIn('save v(pin0) v(pin7) v(pin8)\nrun', deck)

    def test_routed_handoff_requires_qualified_bytes_and_functional_readbacks(self):
        contents = {'core.cdl': b'hierarchy', 'core.gds': b'routed geometry',
                    'loaded.spice': b'loaded circuit', 'port-nodes.json': b'port mapping'}
        qualification = {'bitline': {'ohm': 30.5}}
        local = {'local pin': {'wire_moment_ps': .01}}
        manifest = dict(files={k: hashlib.sha256(v).hexdigest() for k, v in contents.items()},
                        qualification=qualification, lumped_wire_checks=local,
                        contract_sha256=self.contract.sha256)
        result = dict(route_comparison=qualification, lumped_wire_checks=local,
                      contract_sha256=self.contract.sha256, corner_traces={'tt': {'failed_cycles': 0, 'reads': 1}})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, content in contents.items():
                (root / name).write_bytes(content)
            path = root / 'loads.json'
            path.write_text(json.dumps(manifest))

            def consume(measured=result, **options):
                return qualified_inputs(root, self.contract, measured, model=b'model', grid=b'grid', tool=b'tool', **options)

            inputs = consume()
            self.assertEqual(inputs.circuit, contents['loaded.spice'])
            self.assertEqual(inputs.layout, contents['core.gds'])
            self.assertEqual(inputs.loads, path.read_bytes())
            for name, content in contents.items():
                (root / name).write_bytes(content + b'x')
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'Stale routed-core load digest'):
                    consume()
                (root / name).write_bytes(content)
            for change, cause in (({'contract_sha256': 'old'}, 'Stale contract digest'),
                                  ({'qualification': {}}, 'Load qualification'),
                                  ({'qualification': {'bitline': {'ohm': 31}}}, 'Load qualification'),
                                  ({'lumped_wire_checks': {'different': 1}}, 'Load qualification'),
                                  ({'files': {}}, 'Incomplete routed-core load manifest')):
                path.write_text(json.dumps(manifest | change))
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, cause):
                    consume()
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, 'Stale contract digest'):
                consume(result | {'contract_sha256': 'old'})
            for traces in ({}, {'ss': {'reads': 1, 'failed_cycles': 0}}, {'tt': {}},
                           {'tt': {'failed_cycles': 0, 'reads': 0}}, {'tt': {'reads': 1}},
                           {'tt': {'failed_cycles': 1, 'reads': 1}}):
                with self.subTest(traces=traces), self.assertRaisesRegex(ValueError, 'Missing passing TT readbacks'):
                    consume(result | {'corner_traces': traces})

            passing = dict.fromkeys(CORNERS, result['corner_traces']['tt'])
            for name in set(MODEL_FILES.values()):
                (root / name).write_bytes(name.encode('ascii'))

            def pilot_inputs(traces):
                return load_corner_inputs(root, self.contract, result | {'corner_traces': traces},
                                          root, grid=GRIDS['pilot'], tool=b'locked simulator')

            by_corner = pilot_inputs(passing)
            self.assertEqual({c: v.model for c, v in by_corner.items()},
                             {'tt': b'zpdk45_mc.lib', 'ss': b'zpdk45_corner.lib', 'ff': b'zpdk45_corner.lib'})
            for corner in CORNERS:
                traces = passing | {corner: {'failed_cycles': 1, 'reads': 1}}
                with self.assertRaisesRegex(ValueError, f'Missing passing {corner.upper()} readbacks'):
                    consume(result | {'corner_traces': traces}, required_corners=CORNERS)
                with self.assertRaisesRegex(ValueError, f'Missing passing {corner.upper()} readbacks'):
                    pilot_inputs(traces)

    def test_uses_corner_voltage_section_and_temperature(self):
        plan = replace(self.plan, point=replace(self.plan.point, corner='ss_0p90V_125C'))
        deck = spice_deck(self.contract, plan, model_file='models.lib')
        self.assertIn('.lib "models.lib" ss\n.temp 125\nVsupply pin9 0 0.9', deck)
        with self.assertRaisesRegex(ValueError, 'local file names'):
            spice_deck(self.contract, plan, circuit_file='../circuit.cdl')

    def test_release_decks_select_the_deterministic_section_at_each_corner(self):
        root = Path(__file__).resolve().parents[1]
        for corner, (voltage, temperature, _) in CORNERS.items():
            name = MODEL_FILES[corner]
            model = (root / 'models/lib' / name).read_text().splitlines()
            self.assertIn(f'.lib {corner}', model)
            plan = replace(self.plan, point=replace(self.plan.point, corner=corner))
            deck = spice_deck(self.contract, plan, model_file=name)
            self.assertIn(f'.lib "{name}" {corner}\n.temp {temperature}\nVsupply pin9 0 {voltage:g}', deck)

    def test_propagation_is_measured_for_both_pins_and_polarities(self):
        for before, after in ((2, 1), (1, 2)):
            with self.subTest(before=before):
                plan = replace(self.plan, before=before, after=after)
                evidence = capture_evidence(self.contract, plan, self.trace(plan))
                self.assertTrue(validate_evidence(self.contract, plan, evidence))
                for pin, delay, slew in zip(self.pins, (60, 50), (24, 12), strict=True):
                    observed = evidence['timing'][pin]
                    self.assertAlmostEqual(observed['delay_ps'], delay)
                    self.assertAlmostEqual(observed['transition_ps'], slew)
                self.assertEqual(evidence['timing']['DOUT[0]']['edge'], 'rise' if after == 1 else 'fall')
                self.assertEqual(evidence['timing']['DOUT[1]']['edge'], 'fall' if after == 1 else 'rise')

    def test_setup_and_hold_each_require_a_distinct_stable_legal_read(self):
        for kind, fail, passed in (('setup', -6, -5), ('hold', 19, 20)):
            for before, after, pin in ((2, 3, 'DIN[0]'), (3, 1, 'DIN[1]')):
                for offset, verdict in ((fail, False), (passed, True)):
                    with self.subTest(kind=kind, pin=pin, verdict=verdict):
                        plan = replace(self.plan, before=before, after=after, neighbor_data=0,
                                       constraint=Constraint(kind, pin, offset))
                        crossing = 4000 - offset if kind == 'setup' else 4000 + offset
                        self.assertAlmostEqual(level(pin_waves(self.contract, plan)[pin], crossing), .5)
                        wave = self.trace(plan, actual=after if verdict else before)
                        evidence = capture_evidence(self.contract, plan, wave)
                        self.assertAlmostEqual(evidence['offset_ps'], offset)
                        deck = spice_deck(self.contract, plan)
                        piece = make_piece(self.contract, plan, self.inputs, deck, evidence)
                        self.assertIs(verify_piece(self.contract, plan, self.inputs, deck, piece), verdict)
                        piece['passed'] = not verdict
                        with self.assertRaisesRegex(ValueError, 'verdict differs from legal readback'):
                            verify_piece(self.contract, plan, self.inputs, deck, piece)

    def test_trial_refuses_wrong_pin_bits_and_illegal_bench_points(self):
        for plan, message in (
            (replace(self.plan, address=4), 'valid SRAM addresses'),
            (replace(self.plan, neighbor=0), 'distinct valid SRAM addresses'),
            (replace(self.plan, after=4), 'data is out of range'),
            (replace(self.plan, after=3), 'toggle each output bit'),
            (replace(self.plan, after=3, constraint=Constraint('hold', 'A[0]', 19)),
             'no applicable write-data constraint'),
            (replace(self.plan, after=3, constraint=Constraint('setup', 'DIN[1]', 19)),
             'toggle only the constrained bit'),
            (replace(self.plan, after=3, constraint=Constraint('setup', 'DIN[0]', 19)),
             'distinct sentinel'),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                pin_waves(self.contract, plan)
        with self.assertRaisesRegex(ValueError, 'overlaps a cycle boundary'):
            replace(self.plan, constraint=Constraint('setup', 'DIN[0]', 235))
        with self.assertRaisesRegex(ValueError, 'too coarse'):
            replace(self.plan, point=replace(self.plan.point, max_step_ps=20))

    def test_write_evidence_refuses_wrong_measured_offset(self):
        plan = replace(self.plan, after=3, neighbor_data=0,
                       constraint=Constraint('setup', 'DIN[0]', 12))
        shifted = replace(plan, constraint=replace(plan.constraint, offset_ps=13))
        evidence = capture_evidence(self.contract, plan, self.trace(shifted))
        self.assertAlmostEqual(evidence['offset_ps'], 13)
        with self.assertRaisesRegex(ValueError, 'Write stimulus offset differs from the measured pin crossing'):
            validate_evidence(self.contract, plan, evidence)

    def test_write_cycle_dout_glitch_is_refused_even_with_legal_readback(self):
        plan = replace(self.plan, after=3, neighbor_data=0,
                       constraint=Constraint('hold', 'DIN[0]', 20))
        wave = self.trace(plan, write_glitch=True)
        with self.assertRaisesRegex(ValueError, r'pre_read_and_write_hold: unsettled output DOUT\[0\]'):
            capture_evidence(self.contract, plan, wave)

    def test_crossing_glitch_and_disturbed_neighbor_are_refused(self):
        glitch = self.trace(self.plan, glitch=True)
        with self.assertRaisesRegex(ValueError, r'DOUT\[0\].*one rising crossing'):
            capture_evidence(self.contract, self.plan, glitch)
        disturbed = self.trace(self.plan, adjacent=1)
        with self.assertRaisesRegex(ValueError, 'neighbor_readback: wrong readback'):
            capture_evidence(self.contract, self.plan, disturbed)
        plan = replace(self.plan, before=2, after=3, neighbor_data=0,
                       constraint=Constraint('hold', 'DIN[0]', 20))
        with self.assertRaisesRegex(ValueError, 'readback: wrong readback'):
            capture_evidence(self.contract, plan, self.trace(plan, actual=1))
        with self.assertRaisesRegex(ValueError, 'Missing legal readback'):
            capture_evidence(self.contract, plan, self.trace(plan, actual=0))

    def test_missing_waveform_and_invalid_samples_are_refused(self):
        wave = self.trace(self.plan)
        del wave.signals['DOUT[0]']
        with self.assertRaisesRegex(ValueError, r'Missing readback waveform at DOUT\[0\]'):
            capture_evidence(self.contract, self.plan, wave)
        with self.assertRaisesRegex(ValueError, 'Invalid SRAM waveform'):
            Waveform((0, 1, 1), {'CLK': (0, 0, 1)})
        with self.assertRaisesRegex(ValueError, 'Invalid SRAM waveform'):
            Waveform((0, 1), {'CLK': (0, float('nan'))})

    def test_each_piece_component_is_bound_and_rechecked(self):
        deck, piece = self.nominal_piece()
        stored = json.loads(json.dumps(piece, sort_keys=True))
        self.assertTrue(verify_piece(self.contract, self.plan, self.inputs, deck, stored))
        self.assertEqual(set(piece['key']),
                         {'contract', 'circuit', 'layout', 'loads', 'model',
                          'grid', 'tool', 'history', 'stimulus', 'corner'})
        for role in vars(self.inputs):
            modified = replace(self.inputs, **{role: b'changed'})
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, f'Stale {role} digest'):
                verify_piece(self.contract, self.plan, modified, deck, stored)
        with self.assertRaisesRegex(ValueError, 'Stale contract digest'):
            verify_piece(replace(self.contract, sha256='f' * 64), self.plan, self.inputs, deck, stored)
        with self.assertRaisesRegex(ValueError, 'Stale stimulus digest'):
            verify_piece(self.contract, self.plan, self.inputs, deck + '* edit\n', stored)
        with self.assertRaisesRegex(ValueError, 'Stale history digest'):
            verify_piece(self.contract, replace(self.plan, neighbor_data=1), self.inputs, deck, stored)
        alternate = replace(self.plan, point=replace(self.plan.point, corner='ss'))
        self.assertNotEqual(piece_key(self.contract, alternate, self.inputs, deck)['corner'],
                            piece['key']['corner'])
        with patch('generators.sram.timing.stimulus.READBACK_OPEN_PS', 650):
            with self.assertRaisesRegex(ValueError, 'Stale stimulus digest'):
                verify_piece(self.contract, self.plan, self.inputs, deck, stored)
        stored['id'] = 'a' * 64
        with self.assertRaisesRegex(ValueError, 'Invalid SRAM timing piece ID'):
            verify_piece(self.contract, self.plan, self.inputs, deck, stored)

    def test_receipt_refuses_missing_and_unsettled_readback(self):
        deck, piece = self.nominal_piece()
        corrupt = deepcopy(piece)
        corrupt['evidence']['readback'].pop('readback')
        with self.assertRaisesRegex(ValueError, 'Missing readback window'):
            verify_piece(self.contract, self.plan, self.inputs, deck, corrupt)
        corrupt = deepcopy(piece)
        corrupt['evidence']['readback']['readback']['DOUT[0]'] = [.5, .98]
        with self.assertRaisesRegex(ValueError, r'readback: unsettled output DOUT\[0\]'):
            verify_piece(self.contract, self.plan, self.inputs, deck, corrupt)
        corrupt = deepcopy(piece)
        corrupt['evidence']['timing']['DOUT[0]']['transition_ps'] = -1
        with self.assertRaisesRegex(ValueError, r'DOUT\[0\]: invalid propagation timing'):
            verify_piece(self.contract, self.plan, self.inputs, deck, corrupt)
        corrupt['evidence']['timing']['DOUT[0]']['transition_ps'] = 1
        with self.assertRaisesRegex(ValueError, 'evidence digest mismatch'):
            verify_piece(self.contract, self.plan, self.inputs, deck, corrupt)

    def test_persisted_propagation_and_neighbor_crossings(self):
        for neighbor in (self.plan.before, self.plan.after):
            plan = replace(self.plan, neighbor_data=neighbor)
            deck = spice_deck(self.contract, plan)
            evidence = capture_evidence(self.contract, plan, self.trace(plan))
            piece = make_piece(self.contract, plan, self.inputs, deck, evidence)
            row = evidence['timing']['DOUT[0]']
            invalid = [('rail_crossing_ps', 701), ('delay_ps', row['rail_crossing_ps']),
                       ('delay_ps', row['rail_crossing_ps'] + 1)]
            invalid += [('neighbor_rail_crossing_ps', value) for value in
                        ((0, 701, None) if neighbor != plan.after else (50,))]
            for field, value in invalid:
                with self.subTest(neighbor=neighbor, field=field, value=value):
                    corrupt = deepcopy(piece)
                    corrupt['evidence']['timing']['DOUT[0]'][field] = value
                    with self.assertRaisesRegex(ValueError, r'DOUT\[0\]: invalid propagation timing'):
                        verify_piece(self.contract, plan, self.inputs, deck, corrupt)

    def test_evidence_refuses_the_opposite_edge_for_each_output(self):
        evidence = capture_evidence(self.contract, self.plan, self.trace(self.plan))
        for pin, wrong_edge in (('DOUT[0]', 'fall'), ('DOUT[1]', 'rise')):
            with self.subTest(pin=pin):
                corrupt = deepcopy(evidence)
                corrupt['timing'][pin]['edge'] = wrong_edge
                with self.assertRaises(ValueError) as error:
                    validate_evidence(self.contract, self.plan, corrupt)
                self.assertEqual(str(error.exception), f'{pin}: invalid propagation timing')

    def test_corner_read_loop_preserves_an_unsettled_refusal(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def wave_source(kind, plan):
            target = work / f'{plan.point.corner}-{kind}'
            target.mkdir()
            wave = self.trace(plan)
            if plan.point.corner == 'ss' and kind == 'slow_read':
                wave.signals['DOUT[0]'] = tuple(.5 for _ in wave.times)
            return target, spice_deck(self.contract, plan), wave

        def save(target, plan, deck, evidence):
            piece = make_piece(self.contract, plan, inputs[plan.point.corner], deck, evidence)
            (target / 'piece.json').write_text(json.dumps(piece))
            return piece

        inputs = {corner: replace(self.inputs, model=corner.encode()) for corner in CORNERS}
        records, errors, counts = run_corner_reads(self.contract, inputs, wave_source, save)
        self.assertEqual(counts['failed_corner_reads'], 1)
        self.assertEqual(errors, ['ss slow_read: pre_read_and_write_hold: unsettled output DOUT[0]'])
        self.assertEqual(len(list(work.glob('*/read-result.json'))), 6)
        for corner in ('tt', 'ss', 'ff'):
            for kind, load, slew in (('nominal_read', 2, 20), ('slow_read', 4, 160)):
                record = records[corner][kind]
                point = record['stimulus']['point']
                self.assertEqual((point['corner'], point['load_ff'], point['clock_slew_ps']), (corner, load, slew))
                self.assertEqual(point['data_slew_ps'], slew)
                passed = (corner, kind) != ('ss', 'slow_read')
                self.assertIs(record['passed'], passed)
                self.assertEqual('piece' in record, passed)
                self.assertEqual((work / record['directory'] / 'piece.json').exists(), passed)
                if passed:
                    # The neighbor reaches its rail at +97 ps, later than either target bit.
                    self.assertEqual(record['margin_ps'], READBACK_OPEN_PS - 97)
        refused = records['ss']['slow_read']
        self.assertIn('unsettled output DOUT[0]', refused['refused'])
        point = Point(**refused['stimulus']['point'])
        plan = Stimulus(point, 3, 2, 1, 2, 1)
        self.assertEqual(refused['key'], piece_key(self.contract, plan, inputs['ss'], spice_deck(self.contract, plan)))

    def assert_output_load_text(self, text):
        output = ports_by_role(self.contract)['read_data']
        limit = f"{output['max_capacitance_ff']:g} fF"
        read = SRAM_SS_READ
        margin = READBACK_OPEN_PS - max(*read['target_crossings_ps'], *read['neighbor_crossings_ps'])
        text = ' '.join(text.split())
        self.assertIn(f"Each {output['name']} bit supports a maximum load of {limit}.", text,
                      'maximum load differs from the contract')
        self.assertIn(f'The read-window requirement applies at loads up to {limit}.', text,
                      'read-window range differs from the contract')
        self.assertIn(f"At SS with {read['clock_slew_ps']:g} ps clock slew and {read['load_ff']:g} fF load, "
                      f'the settling margin is {margin:.1f} ps.', text,
                      'settling margin differs from the recorded crossings')

    def test_published_output_load_agrees_with_contract_and_recorded_crossings(self):
        rendered = '\n'.join(sram_lines())
        self.assertIn(rendered, (ROOT / 'docs/limits.md').read_text())
        self.assert_output_load_text(rendered)
        self.assert_output_load_text((ROOT / 'generators/sram/README.md').read_text())

    def test_published_output_load_refuses_changed_readme_numbers(self):
        readme_path = Path('generators/sram/README.md')
        readme = (ROOT / readme_path).read_text()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / readme_path.parent).mkdir(parents=True)
        (root / CONTRACT_PATH.relative_to(ROOT)).write_bytes(CONTRACT_PATH.read_bytes())
        (root / 'liberty').mkdir()
        for _, _, label in CORNERS.values():
            view = Path('liberty') / f'zpdk45_std__{label}__max.lib'
            (root / view).write_bytes((ROOT / view).read_bytes())
        rendered = sram_lines()
        for item, expected, changed in (
            ('maximum load', 'maximum load of 4 fF', 'maximum load of 8 fF'),
            ('read-window range', 'loads up to 4 fF', 'loads up to 8 fF'),
            ('settling margin', 'settling margin is 28.7 ps', 'settling margin is 29.7 ps'),
        ):
            with self.subTest(item=item):
                self.assertIn(expected, readme)
                changed_readme = readme.replace(expected, changed)
                (root / readme_path).write_text(changed_readme)
                self.assertEqual(sram_lines(root), rendered)
                with self.assertRaisesRegex(AssertionError, f'{item} differs from'):
                    self.assert_output_load_text(changed_readme)

    def test_unsettled_output_reports_the_measured_window_bounds(self):
        deck, piece = self.nominal_piece()
        piece['evidence']['readback']['readback']['DOUT[0]'] = [0., .1009]
        with self.assertRaises(UnsettledOutput) as error:
            verify_piece(self.contract, self.plan, self.inputs, deck, piece)
        self.assertEqual(error.exception.observation,
                         dict(window='readback', pin='DOUT[0]', minimum_vdd=0., maximum_vdd=.1009))

    def test_window_uses_qualified_cycle_receiver_setup_and_arrival_margin(self):
        from checks.sram.core.bench import PERIOD_PS

        self.assertEqual(self.contract.data['sample'], {'pin': 'CLK', 'edge': 'rising'})
        self.assertEqual((QUALIFIED_CYCLE_PS, PERIOD_PS), (800, 800))
        self.assertIn('DFF_X1 capture0', sta_top(self.contract))
        worst = {}
        for corner, (_, _, name) in CORNERS.items():
            path = Path(__file__).resolve().parents[1] / 'liberty' / f'zpdk45_std__{name}__max.lib'
            lib = parse(path.read_text())
            self.assertEqual(lib.attrs['time_unit'], '1ns')
            cell, = [g for g in lib.children('cell') if g.args == ('DFF_X1',)]
            pin, = [g for g in cell.children('pin') if g.args == ('D',)]
            arc, = [g for g in pin.children('timing') if g.attrs['timing_type'] == 'setup_rising']
            self.assertEqual(arc.attrs['related_pin'], 'CLK')
            worst[corner] = 1000 * max(value for sense in ('rise_constraint', 'fall_constraint')
                                       for value in numbers(arc.children(sense)[0].attrs['values']))
        self.assertEqual(worst, {'tt': 38.5, 'ss': 49.5, 'ff': 42.5})
        limits = (Path(__file__).resolve().parents[1] / 'docs/limits.md').read_text()
        self.assertIn(f'{max(worst.values()):g} ps across the three maximum timing libraries', limits)
        self.assertEqual((RECEIVER_SETUP_PS, ARRIVAL_MARGIN_PS), (50, 50))
        self.assertEqual(READBACK_OPEN_PS, QUALIFIED_CYCLE_PS - RECEIVER_SETUP_PS - ARRIVAL_MARGIN_PS)
        self.assertEqual((READBACK_OPEN_PS, SETTLED_LOW, SETTLED_HIGH), (700, .1, .9))
        for period in (800, 1000, 1200):
            plan = replace(self.plan, point=replace(self.plan.point, period_ps=period))
            windows = readback_windows(plan)
            self.assertEqual([windows[k][0] for k in ('pre_read_and_write_hold', 'readback', 'neighbor_readback')],
                             [i * period + 700 for i in (3, 5, 6)])
            self.assertEqual(windows['readback'][1], 6 * period)
        with self.assertRaisesRegex(ValueError, 'Frozen readback window'):
            replace(self.plan, point=replace(self.plan.point, period_ps=700))

    def test_rail_crossings_are_measured_even_when_the_read_misses_the_window(self):
        plan = Stimulus(Point(clock_slew_ps=160, data_slew_ps=160, load_ff=4, max_step_ps=1),
                        3, 2, 1, 2, 1)
        pin = 'DOUT[0]'
        for crossing in (5650.822, 5710.321):
            wave = self.trace(plan)
            shape = [(0, 1), (5300, 1), (5500, .18), (crossing, .1),
                     (5800, .01), (6000, .01), (6100, 1), (7000, 1)]
            times = sorted(set(wave.times) | {t for t, _ in shape})
            signals = {q: [level(list(zip(wave.times, v)), t) for t in times] for q, v in wave.signals.items()}
            signals[pin] = [level(shape, t) for t in times]
            wave = Waveform(times, signals)
            if crossing > 5700:
                with self.assertRaisesRegex(UnsettledOutput, 'readback: unsettled') as ctx:
                    capture_evidence(self.contract, plan, wave)
                record = refused_read(self.contract, plan, wave, ctx.exception)
                self.assertEqual(record['pin'], pin)
                self.assertFalse(record['passed'])
                observed = record['windows']['readback'][pin]
                self.assertGreater(observed['opening_vdd'], .1)
                self.assertAlmostEqual(observed['crossing_ps'], crossing - 5000)
            else:
                evidence = capture_evidence(self.contract, plan, wave)
                self.assertTrue(validate_evidence(self.contract, plan, evidence))
                self.assertAlmostEqual(evidence['timing'][pin]['rail_crossing_ps'], crossing - 5000)
                self.assertAlmostEqual(evidence['timing'][pin]['neighbor_rail_crossing_ps'], 100 * .89 / .99)

    def test_overlimit_table_crossings_survive_a_missed_read_window(self):
        for load in (4, 8, 16):
            plan = replace(self.plan, point=replace(self.plan.point, load_ff=load))
            wave = self.trace(plan)
            # DOUT[0] rises from 0 to 1 after the frozen window opens.
            shape = [(0, 0), (5700, 0), (5800, 1), (6070, 1), (6100, 0), (7000, 0)]
            times = sorted(set(wave.times) | {t for t, _ in shape})
            signals = {pin: [level(list(zip(wave.times, v)), t) for t in times]
                       for pin, v in wave.signals.items()}
            signals['DOUT[0]'] = [level(shape, t) for t in times]
            wave = Waveform(times, signals)
            if load == 4:
                with self.assertRaisesRegex(UnsettledOutput, 'unsettled output'):
                    table_read_timing(self.contract, plan, wave)
                accepted = table_read_timing(self.contract, plan, self.trace(plan))
                self.assertFalse(accepted['beyond_max_capacitance'])
                continue
            measured = table_read_timing(self.contract, plan, wave)
            self.assertEqual(measured['beyond_max_capacitance'], load > 4)
            self.assertEqual(measured['timing']['DOUT[0]'], dict(edge='rise', delay_ps=750., transition_ps=60.))
            with self.assertRaisesRegex(ValueError, 'beyond maximum capacitance'):
                capture_evidence(self.contract, plan, wave)
            with self.assertRaisesRegex(ValueError, 'beyond maximum capacitance'):
                make_piece(self.contract, plan, self.inputs, spice_deck(self.contract, plan), measured)

    def test_receipt_refuses_stale_corner_digest(self):
        deck, piece = self.nominal_piece()
        with patch('generators.sram.timing.pieces.corner_conditions', return_value=corner_conditions('ss')):
            stale = make_piece(self.contract, self.plan, self.inputs, deck, piece['evidence'])
        with self.assertRaisesRegex(ValueError, 'Stale corner digest'):
            verify_piece(self.contract, self.plan, self.inputs, deck, stale)

    def test_receipt_refuses_missing_readback_pin(self):
        deck, piece = self.nominal_piece()
        piece['evidence']['readback']['readback'].pop('DOUT[0]')
        with self.assertRaisesRegex(ValueError, 'readback: missing readback pin'):
            verify_piece(self.contract, self.plan, self.inputs, deck, piece)

    def test_sta_fixture_declares_memory_buses_and_mode_conditions(self):
        lib = parse(liberty_fixture(self.contract))
        cell, = lib.children('cell')
        self.assertEqual(cell.args, (self.contract.data['master'],))
        memory, = cell.children('memory')
        self.assertEqual(memory.attrs, dict(type='ram', address_width='2', word_width='2'))
        buses = {group.args[0]: group for group in cell.children('bus')}
        self.assertEqual(set(buses), {'A', 'DIN', 'DOUT'})
        output = buses['DOUT']
        bits = output.children('pin')
        self.assertEqual(tuple(pin.args[0] for pin in bits), self.pins)
        limit_pf = ports_by_role(self.contract)['read_data']['max_capacitance_ff'] / 1000
        for group in (output, *bits):
            with self.subTest(group=group.args[0]):
                self.assertIn('max_capacitance', group.attrs)
                self.assertEqual(float(group.attrs['max_capacitance']), limit_pf)
        self.assertEqual(output.children('memory_read')[0].attrs['address'], 'A')
        self.assertEqual(buses['DIN'].children('memory_write')[0].attrs['address'], 'A')
        for pin in bits:
            arc, = pin.children('timing')
            self.assertEqual(arc.attrs['timing_type'], 'rising_edge')
            self.assertEqual(arc.attrs['when'], 'CS & !WE')
            self.assertEqual(arc.attrs['related_pin'], 'CLK')
        for pin in buses['DIN'].children('pin'):
            arcs = {arc.attrs['timing_type']: arc for arc in pin.children('timing')}
            self.assertEqual(set(arcs), {'setup_rising', 'hold_rising'})
            self.assertTrue(all(arc.attrs['when'] == 'CS & WE' for arc in arcs.values()))
        self.assertIn('.D(read_data[0])', sta_top(self.contract))

    def test_registered_and_heavy_write_plans(self):
        repeats = list(write_searches(self.contract, heavy=False))
        self.assertEqual([(kind, pin, bounds) for kind, pin, _, bounds, _ in repeats],
                         [('setup', 'DIN[0]', (18., 19.)), ('hold', 'DIN[0]', (-11., -10.))])
        full = list(write_searches(self.contract, heavy=True))
        self.assertEqual(len(full), 8)
        self.assertEqual({(kind, pin, plan.after > plan.before) for kind, pin, plan, _, _ in full},
                         {(kind, pin, rising) for kind in ('setup', 'hold') for pin in ('DIN[0]', 'DIN[1]')
                          for rising in (True, False)})
        self.assertTrue(all(bounds == (-64., 64.) for _, _, _, bounds, _ in full))
        self.assertEqual([(kind, plan) for kind, _, plan, _, selected in full if selected],
                         [(kind, plan) for kind, _, plan, _, _ in repeats])

    def test_run_schedules_neighbor_reads_and_independent_replays_by_mode(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # The synthetic SS read reaches its last rail 97 ps after launch.
        for name in ('docs/limits.md', 'generators/sram/README.md'):
            path = work / name
            path.parent.mkdir(parents=True)
            path.write_text('At SS with 160 ps clock slew and 4 fF load, '
                            f'the settling margin is {READBACK_OPEN_PS - 97:.1f} ps.\n')
        self.enterContext(patch.object(pilot, 'ROOT', work))
        lock = pilot.load_lock()
        spice = next(item['version'] for item in lock if item['name'] == 'ngspice')
        sta = next(item['components']['opensta']['version'] for item in lock
                   if 'opensta' in item.get('components', {}))
        versions = {'ngspice': f'ngspice-{spice}', 'sta': sta}

        def qualify(argv, log, *, cwd):
            pilot.write_json(log.parent / 'qualification-result.json',
                             dict(measurements={}, producer_peak_rss_kib=1, child_peak_rss_kib=1))

        def simulate(directory, name, *, extended=False):
            pilot.write_json(directory / 'resources.json', {'peak_rss_kib': 1})

        def waveform(path, contract, plan):
            trial = plan.constraint
            if trial and trial.offset_ps < {'setup': 19, 'hold': -10}[trial.kind]:
                return self.trace(plan, actual=plan.before)
            overloaded = plan.point.load_ff > ports_by_role(contract)['read_data']['max_capacitance_ff']
            return self.trace(plan, write_glitch=overloaded)

        def replay(directory, contract, plan, primary_evidence, transients):
            (directory / 'independent.cir').write_text('* Synthetic replay\n')
            transients.run('independent', directory, 'independent.cir')
            evidence = capture_evidence(contract, plan, waveform(None, contract, plan))
            return validate_evidence(contract, plan, evidence), evidence

        self.enterContext(patch.object(pilot, 'native',
                                      side_effect=lambda tool, *args: SimpleNamespace(stdout=versions[tool])))
        self.enterContext(patch.object(pilot, 'executable', return_value=__file__))
        self.enterContext(patch.object(pilot, 'command', side_effect=qualify))
        self.enterContext(patch.object(pilot, 'load_corner_inputs', return_value=dict.fromkeys(CORNERS, self.inputs)))
        self.enterContext(patch.object(pilot, 'ngspice', side_effect=simulate))
        self.enterContext(patch.object(Waveform, 'read', side_effect=waveform))
        self.enterContext(patch.object(pilot, 'verify_sta', return_value={}))

        nominal = replace(self.plan, point=replace(self.plan.point, max_step_ps=1.))
        replay_point = replace(nominal.point, max_step_ps=.1)
        histories = [(0, 1, 2, 1, 2), (3, 2, 1, 2, 1)]
        extra_histories = [(0, 1, 2, 1, 1), (0, 1, 1, 2, 1), (0, 1, 1, 2, 2),
                           (3, 2, 2, 1, 2), (3, 2, 2, 1, 1), (3, 2, 1, 2, 2)]
        reference = [(replace(nominal, point=replay_point), True)]
        bracket_replays = [
            (Stimulus(replay_point, 0, 1, 2, 3, 1, Constraint(kind, 'DIN[0]', offset)), verdict)
            for kind, offset, verdict in (('setup', 18, False), ('setup', 19, True),
                                          ('hold', -11, False), ('hold', -10, True))
        ]
        for heavy in (False, True):
            with self.subTest(heavy=heavy), patch.object(pilot, 'independent', side_effect=replay) as independent_run:
                measurements = pilot.run(work, heavy=heavy)['measurements']
                self.assertEqual(len(measurements['brackets']), 8 if heavy else 2)
                reads = [(row['address'], row['neighbor'], row['before'], row['after'], row['neighbor_data'])
                         for row in measurements['reads'] if row['point'] == asdict(nominal.point)]
                self.assertCountEqual(reads, histories + (extra_histories if heavy else []))
                replays = [(call.args[2], row['passed'])
                           for call, row in zip(independent_run.call_args_list, measurements['independent'], strict=True)]
                self.assertCountEqual(replays, reference + (bracket_replays if heavy else []))

    def test_forecast_keeps_serial_work_fixed(self):
        counts = {'read': 3, 'constraints': 4}
        times = {'read': 30, 'constraints': 90}
        self.assertAlmostEqual(forecast_hours(counts, times, 60, 2), 285 / 3600)
        self.assertAlmostEqual(forecast_hours(counts, times, 60, 4), 172.5 / 3600)

    def test_independent_deck_compares_both_bits_and_the_full_readback_window(self):
        plan = replace(self.plan, point=replace(self.plan.point, max_step_ps=.1))
        primary = capture_evidence(self.contract, plan, self.trace(plan))
        observations = {}
        for index, word in enumerate((2, 1, 2)):
            for bit in range(2):
                for op in ('min', 'max'):
                    observations[f'w{index}_{op}{bit}'] = (word >> bit) & 1
        observations.update(delay0=50e-12, slew0=12e-12, delay1=60e-12, slew1=24e-12,
                            rail0=58e-12, rail1=76e-12, adjacent0=97e-12, adjacent1=97e-12)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runs = TransientRuns()

            def replay():
                log = '\n'.join(f'{name} = {value}' for name, value in observations.items())
                with patch.object(runs, 'run', return_value=log):
                    return independent(root, self.contract, plan, primary, runs)

            passed, evidence = replay()
            self.assertTrue(passed)
            self.assertTrue(validate_evidence(self.contract, plan, evidence))
            deck = (root / 'independent.cir').read_text()
            self.assertIn('.lib "zpdk45_mc.lib" tt', deck)
            for bit, node in enumerate(('node8', 'node7')):
                for index, (start, stop) in enumerate(readback_windows(plan).values()):
                    for op in ('min', 'max'):
                        self.assertIn(f'.meas tran w{index}_{op}{bit} {op} v({node}) '
                                      f'FROM={start:.12f}p TO={stop:.12f}p', deck)
                rail, adjacent = (SETTLED_HIGH, SETTLED_LOW) if bit == 0 else (SETTLED_LOW, SETTLED_HIGH)
                for label, threshold, cycle in (('rail', rail, 5000), ('adjacent', adjacent, 6000)):
                    direction = 'rise' if threshold == SETTLED_HIGH else 'fall'
                    self.assertIn(f'.meas tran {label}{bit} TRIG v(node0) VAL=.5 RISE=1 TD={cycle - 250}p '
                                  f'TARG v({node}) VAL={threshold} {direction}=1 TD={cycle}p', deck)
            self.assertNotIn('wrdata', deck)
            observations['delay1'] += 1e-12
            with self.assertRaisesRegex(AssertionError, r'Independent DOUT\[1\] delay_ps differs'):
                replay()
            observations['delay1'] -= 1e-12
            observations['w1_min0'] = .89
            with self.assertRaisesRegex(AssertionError, r'Independent readback: unsettled DOUT\[0\]'):
                replay()

    def test_independent_bracket_compares_measured_signed_offset(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runs = TransientRuns()
            for kind, offset in (('setup', 19), ('hold', -18)):
                plan = replace(self.plan, point=replace(self.plan.point, max_step_ps=.1),
                               after=3, neighbor_data=1, constraint=Constraint(kind, 'DIN[0]', offset))
                for actual in (2, 3):
                    primary = capture_evidence(self.contract, plan, self.trace(plan, actual=actual))
                    values = {f'w{index}_{op}{bit}': (word >> bit) & 1
                              for index, word in enumerate((1, actual, 1))
                              for op in ('min', 'max') for bit in range(2)}
                    values['clock_cross'] = 4e-9
                    values['data_cross'] = (4000 + (-offset if kind == 'setup' else offset)) * 1e-12
                    for shift in (0, 1e-12):
                        values['data_cross'] += shift
                        log = '\n'.join(f'{k} = {v}' for k, v in values.items())
                        with self.subTest(kind=kind, actual=actual, shift=shift), patch.object(runs, 'run', return_value=log):
                            if shift:
                                with self.assertRaisesRegex(AssertionError, 'Independent write offset differs'):
                                    independent(root, self.contract, plan, primary, runs)
                            else:
                                passed, evidence = independent(root, self.contract, plan, primary, runs)
                                self.assertIs(passed, actual == 3)
                                self.assertAlmostEqual(evidence['offset_ps'], offset)

    def test_forecast_by_kind_reconciles_to_wall_hours(self):
        durations = dict(nominal_read=[1, 3], slow_read=[10], write_setup=[2, 4],
                         write_hold=[4, 6], independent=[12])
        brackets = [dict(simulator_runs=9, constraint=kind) for kind in ('setup', 'hold')]
        forecast = sweep_forecast(self.contract, GRIDS['pilot'], durations, brackets, 100, .1)
        repeats = [dict(simulator_runs=2, constraint=kind) for kind in ('setup', 'hold')]
        registered = sweep_forecast(self.contract, GRIDS['pilot'], durations, repeats, 100, .1, full_search=False)
        self.assertEqual(registered['probes_per_search'], {'setup': 9, 'hold': 9})
        self.assertEqual(registered['counts'], forecast['counts'])
        rates = dict(nominal_read=2, slow_read=10, write_setup=3, write_hold=5,
                     clock_trial=4, capacitance_or_leakage=2, independent=12)
        for processes in (2, 4):
            hours = 0
            for kind, rate in rates.items():
                row = forecast['by_kind'][kind]
                count = forecast['counts'][kind]
                self.assertEqual(row['transients'], count)
                self.assertAlmostEqual(row['hours'][processes], count * rate / processes / 3600)
                hours += row['hours'][processes]
            self.assertAlmostEqual(hours + forecast['projected_serial_seconds'] / 3600,
                                   forecast['hours']['mean'][processes])

    def test_forecast_memory_keeps_the_serial_qualification_and_worker_peaks(self):
        budget = forecast_memory(driver=10, producer=70, child=200, simulator=100)
        self.assertEqual(budget['qualification_budget_kib'], 280)
        self.assertEqual(budget['simulation_budget_kib'], {2: 210, 4: 410})
        self.assertEqual(budget['peak_budget_kib'], {2: 280, 4: 410})

    def test_full_sweep_counts_transients_and_constraint_modes(self):
        counts = sweep_workload(self.contract, GRIDS['pilot'], {'setup': 9, 'hold': 10})
        # 588 per-bit propagation points for each of eight row/history pairs.
        # Each read produces a measurement on both bits.
        self.assertEqual((counts['nominal_read'] + counts['slow_read']) * 2, 588 * 8)
        self.assertEqual(counts['slow_read'], 3 * 8 * 2 * 13)
        # A in two modes (four); DIN in write (two); WE (one); CS with both WE levels (two).
        searches = 9 * 2 * 49 * 3 * 8
        self.assertEqual(counts['write_setup'], searches * 9)
        self.assertEqual(counts['write_hold'], searches * 10)
        self.assertEqual(counts['clock_trial'], 3 * 8 * 3 * 4 * 7 * 10)
        self.assertEqual(counts['capacitance_or_leakage'], 3 * (7 * 7 * 2 + 4))
        self.assertEqual(counts['independent'], 30)

    def test_transient_accounting_counts_repeated_launches(self):
        runs = TransientRuns()
        with patch('checks.sram.pilot.check.ngspice', side_effect=(RuntimeError('example failure'), '', '')):
            with self.assertRaisesRegex(RuntimeError, 'example failure'):
                runs.run('read', Path('first'), 'bench.cir')
            self.assertEqual(runs.retries, 0)
            runs.run('read', Path('first'), 'bench.cir')
            runs.run('read', Path('second'), 'bench.cir')
        self.assertEqual(runs.retries, 1)
        self.assertEqual(runs.retries_by_type, {'read': 1})
        self.assertEqual(len(runs.seconds_by_type['read']), 3)
