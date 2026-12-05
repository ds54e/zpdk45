# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Coverage, pin histories, refusal paths and durable bracket reconstruction."""
from collections import Counter
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import asdict, replace
import io
from itertools import product
import math
from pathlib import Path
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.sram.timing.samples import (
    check_bracket, check_saved_assembly, compare_case, inventory_errors, ordered,
    summarize, verify_freeze, verify_replays,
)
from generators.sram.contract import load_contract, resolve_member
from generators.sram.timing.pieces import Inputs, MemberInputs
from generators.sram.timing.stimulus import Waveform, observed_pins, word_bits
from generators.sram.timing import sweep
from tests.test_sram_pilot import level


LIVE_READ_CASE = sweep.Case('setup', 'tt', pin='A[1]', mode='read', direction='fall', clock_ps=2, data_ps=2)
LIVE_READ_WORDS = (3, 0, 1, 3, 2)


def write_probe_evidence(contract, plan, words):
    def bounds(word):
        return {pin: [float(bit)] * 2 for pin, bit in word_bits(contract.port_bits['DOUT'], word).items()}

    return dict(readback={str(i): bounds(word) for i, word in enumerate(words, plan.probe_cycle - 1)},
                output_hold=bounds(plan.prime_word), offset_ps=plan.constraint.offset_ps)


def write_probe_waveform(work, contract, plan, words, *, unsettled_cycles=()):
    """Write a synthetic TT trace with legal input edges and the given output words."""
    waves = sweep.probe_waves(contract, plan)
    pins = observed_pins(contract, plan)
    outputs = contract.port_bits['DOUT']
    waves.update({pin: [(0., 0)] for pin in outputs})
    for cycle, word in enumerate(words, plan.probe_cycle - 1):
        t = cycle * plan.point.period_ps
        bits = word_bits(outputs, word)
        if cycle in unsettled_cycles:
            bits['DOUT[0]'] = .5
        for pin, bit in bits.items():
            previous = waves[pin][-1][1]
            if bit != previous:
                waves[pin].extend(((t + 20, previous), (t + 30, bit)))
    for pin in outputs:
        waves[pin].append((plan.end_ps, waves[pin][-1][1]))
    nodes = sweep._spice_nodes(contract)
    times = sorted({t for pin in pins for t, _ in waves[pin]})
    columns = ['time', *(f'v({nodes[pin]})' for pin in pins)]
    with (work/'waveform.dat').open('w', encoding='ascii') as stream:
        stream.write(' '.join(columns) + '\n')
        for t in times:
            stream.write(' '.join(map(str, (t * 1e-12, *(level(waves[pin], t) for pin in pins)))) + '\n')
    (work/'supply.dat').write_text(f'time i(vsupply)\n0 0\n{plan.end_ps * 1e-12} 0\n', encoding='ascii')


def record_successful_simulation(work, name=None, *, timeout=None, mode=None, case=None, omp_thread_limit=None):
    (work/'spice.log').write_text('ngspice completed\n')
    sweep.atomic_json(work/'resources.json', dict(exit_status=0))


class SweepTests(unittest.TestCase):
    binary = 'a' * 64

    @classmethod
    def setUpClass(cls):
        cls.contract = load_contract()
        cls.live_contract = resolve_member('ZPDK45_SRAM_8X2')
        cls.shards = sweep.inventory(cls.contract)
        cls.old_shards = sweep.inventory(cls.contract, split=False)
        cls.cases = cls.old_shards['write-tt-r0-h0']
        cls.inputs = {corner: Inputs(b'circuit', b'layout', b'loads', b'model', b'grid', b'tool')
                      for corner in sweep.CORNERS}
        cls.live_inputs = {corner: MemberInputs(**vars(item), numbering=b'numbering')
                           for corner, item in cls.inputs.items()}

    def test_approved_inventory_and_job_costs(self):
        counts = Counter(c.kind for cases in self.shards.values() for c in cases)
        self.assertEqual(counts, dict(read=1176, setup=1080, hold=1080, clock=1008, capacitance=294,
                                      standby=12, replay=30))
        self.assertEqual(sum(n*(9 if k in ('setup','hold','clock') else 1) for k,n in counts.items()), 30024)
        self.assertEqual(len(self.shards), 189)
        parents = sweep.shard_parents(self.contract, self.shards)
        for old, inventory in self.old_shards.items():
            split = [case for name, cases in self.shards.items() if parents[name] == old for case in cases]
            self.assertCountEqual(split, inventory)
        for name, cases in self.shards.items():
            if name.startswith('write-'):
                self.assertEqual(len(cases), 20)
            for forecast in (sweep.estimate(cases), sweep.slow_estimate(cases)):
                self.assertTrue(math.isfinite(forecast) and forecast > 0)
        self.assertEqual(len(set(c for cases in self.shards.values() for c in cases)), sum(counts.values()))
        self.assertTrue(all(name.startswith('write-') for name in list(self.shards)[:108]))
        self.assertEqual({(c.pin, c.mode) for c in self.cases},
                         {(p,m) for p in ('A[0]', 'A[1]', 'CS') for m in ('read','write')}
                         | {('WE','selected'), ('DIN[1]','write'), ('DIN[0]','write')})
        self.assertEqual({(c.clock_ps,c.data_ps) for c in self.cases}, set(sweep.PAIRS))
        for corner in ('tt','ss','ff'):
            reads = self.shards[f'read-{corner}']
            self.assertEqual(len(reads), 392)
            self.assertEqual(sum(c.load_ff <= 4 for c in reads), 280)

    def test_every_probe_sensitizes_one_pin_and_observes_both_possible_rows(self):
        for name, cases in self.shards.items():
            if not name.startswith('write-'):
                continue
            for case in cases:
                plan = sweep.plan_for(self.contract, case, -64.)
                other = sweep.vector(self.contract, plan.operation(1 - plan.sampled))
                desired = sweep.vector(self.contract, plan.operation(plan.sampled))
                self.assertEqual([p for p in desired if other[p] != desired[p]], [case.pin])
                self.assertEqual(plan.neighbor, case.row ^ 1)
                self.assertEqual(plan.initial[case.row ^ 1], plan.neighbor_data)
                self.assertNotEqual(plan.expected(0), plan.expected(1))
                for op in (plan.operation(0), plan.operation(1)):
                    self.assertIn(op[1], plan.followup)
                self.assertEqual(plan.followup[:2], (case.row, case.row ^ 1))
                if len(plan.followup) == 3:
                    for level in (0, 1):
                        words = plan.expected(level)
                        self.assertNotEqual(words[-1], words[-2])
                self.assertTrue(all(op[0] == 'write' for op in plan.cycles()[:len(plan.initial)]))

    def test_actual_pin_slews_and_signed_offsets(self):
        for case in self.cases:
            for offset in (-64.,64.):
                plan = sweep.plan_for(self.contract, case, offset)
                waves = sweep.probe_waves(self.contract, plan)
                t = plan.probe_cycle * plan.point.period_ps
                for pin, expected_t, rising, slew in (
                        ('CLK', t, True, case.clock_ps),
                        (case.pin, t + (-offset if case.kind == 'setup' else offset),
                         case.direction == 'rise', case.data_ps),
                        ('CLK', t+1000, True, 20), ('CLK', t+2000, True, 20)):
                    times, volts = zip(*waves[pin])
                    wave = Waveform(times, {pin: volts})
                    cross, actual = wave.edge(pin, rising, expected_t-slew/1.2-1, expected_t+slew/1.2+1)
                    self.assertAlmostEqual(cross, expected_t)
                    self.assertAlmostEqual(actual, slew)
                self.assertIn(case.pin, observed_pins(self.contract, plan))
                self.assertEqual(plan.point.load_ff, 2)

    def test_read_history_and_above_limit_deck(self):
        for case in self.shards['read-ss']:
            plan = sweep.plan_for(self.contract, case)
            self.assertEqual(plan.before ^ plan.after, 3)
            self.assertEqual(plan.neighbor_data, plan.after if case.history else plan.before)
            self.assertEqual(plan.point.period_ps, 2000 if case.load_ff > 4 else 1000)
        case = self.shards['read-ss'][-1]
        plan = sweep.plan_for(self.contract, case)
        deck = sweep.deck_for(self.contract, plan)
        self.assertIn('.lib "zpdk45_corner.lib" ss', deck)
        self.assertIn('.temp 125', deck)
        self.assertIn('.tran 1p 14000p', deck)
        self.assertIn('wrdata supply.dat i(vsupply)', deck)

    def test_output_limit_comes_from_read_data_port(self):
        path = sweep.ROOT/'generators/sram/macro.json'
        data = sweep.read_json(path)
        next(p for p in data['ports_in_order'] if p['role'] == 'read_data')['max_capacitance_ff'] = 2
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'macro.json'
            sweep.atomic_json(path, data)
            contract = load_contract(path)
        cases = sweep.inventory(contract)
        self.assertEqual({case.load_ff for case in cases['clock-ss-r3-high-read-read']}, {2})
        read = next(case for case in cases['read-ss'] if case.load_ff == 4)
        self.assertEqual(sweep.plan_for(contract, read).point.period_ps, sweep.EXTENDED_PERIOD_PS)
        rows = [dict(case=asdict(read), piece='read', evidence={'timing': {
            'DOUT[0]': dict(edge='rise', delay_ps=100., transition_ps=30.)}})]
        self.assertTrue(all(bound['beyond_maximum_load'] for bound in summarize(rows, contract)['propagation']))

    def evidence(self, plan, level):
        return write_probe_evidence(self.contract, plan, plan.expected(level))

    def test_fail_pass_wrong_word_unreadable_sentinel_and_missing_readback(self):
        for case in self.cases:
            plan = sweep.plan_for(self.contract, case, 12.)
            for passed in (True, False):
                evidence = self.evidence(plan, plan.sampled if passed else 1-plan.sampled)
                self.assertIs(sweep.probe_verdict(self.contract, plan, evidence), passed)
            del evidence['readback'][str(plan.probe_cycle + 1)]
            with self.assertRaisesRegex(ValueError, 'Missing readback window'):
                sweep.probe_verdict(self.contract, plan, evidence)
        plan = sweep.plan_for(self.contract, self.cases[0], 24.)
        evidence = self.evidence(plan, plan.sampled)
        neighbor = evidence['readback'][str(plan.probe_cycle+2)]
        neighbor['DOUT[0]'] = [.2,.8]
        with self.assertRaisesRegex(ValueError, 'unsettled output'):
            sweep.probe_verdict(self.contract, plan, evidence)
        neighbor['DOUT[0]'] = [1 - (plan.neighbor_data & 1)] * 2
        with self.assertRaisesRegex(ValueError, 'Wrong target, neighbor or sentinel'):
            sweep.probe_verdict(self.contract, plan, evidence)
        evidence = self.evidence(plan, plan.sampled)
        evidence['output_hold']['DOUT[0]'] = [0., 1.]
        with self.assertRaisesRegex(ValueError, 'output hold: unsettled'):
            sweep.probe_verdict(self.contract, plan, evidence)

    def test_live_address_read_metastability_moves_setup_and_hold_brackets(self):
        contract = self.live_contract
        passing_edges = {}
        for kind, boundary in (('setup', 10.), ('hold', -10.)):
            case = replace(LIVE_READ_CASE, kind=kind)
            plan = sweep.plan_for(contract, case, boundary)
            self.assertEqual(case.label, f'{kind}/tt/0/0/A[1]/read/fall/2/2/2/1')
            self.assertEqual(plan.expected(0), [3, 1, 1, 3, 2])
            self.assertEqual(plan.expected(1), [3, 2, 1, 3, 2])

            def passes(offset):
                trial = sweep.plan_for(contract, case, offset)
                sampled = trial.sampled if offset > boundary else 1 - trial.sampled
                words = LIVE_READ_WORDS if offset == boundary else trial.expected(sampled)
                return sweep.probe_verdict(contract, trial, write_probe_evidence(contract, trial, words))

            self.assertIs(passes(boundary), False)
            bounds = sweep.bisect_constraint(passes, *sweep.FULL_SEARCH_PS)
            self.assertEqual((bounds['fail_ps'], bounds['pass_ps']), (boundary, boundary + 1))
            passing_edges[kind] = bounds['pass_ps']
        self.assertGreater(sum(passing_edges.values()), 0)

    def test_metastable_read_never_accepts_bad_priming_or_cell_readback(self):
        contract = self.live_contract
        plan = sweep.plan_for(contract, LIVE_READ_CASE, 10.)
        cycle = plan.probe_cycle
        wrong_word = 'Wrong target, neighbor or sentinel readback'
        for index in (cycle - 1, cycle + 1, cycle + 2, cycle + 3):
            for pin in contract.port_bits['DOUT']:
                with self.subTest(cycle=index, pin=pin):
                    evidence = write_probe_evidence(contract, plan, LIVE_READ_WORDS)
                    window = evidence['readback'][str(index)]
                    window[pin] = [1. - window[pin][0]] * 2
                    with self.assertRaisesRegex(ValueError, wrong_word):
                        sweep.probe_verdict(contract, plan, evidence)
                    probe = evidence['readback'][str(cycle)]
                    probe_bounds = probe['DOUT[0]']
                    probe['DOUT[0]'] = [.3, .7]
                    probe_error = f'cycle {cycle}: unsettled output DOUT[0]'
                    with self.assertRaises(sweep.UnsettledReadbackWord) as caught:
                        sweep.probe_verdict(contract, plan, evidence)
                    self.assertEqual(str(caught.exception), probe_error)
                    window[pin] = [.3, .7]
                    first_error = f'cycle {index}: unsettled output {pin}' if index < cycle else probe_error
                    with self.assertRaises(sweep.UnsettledReadbackWord) as caught:
                        sweep.probe_verdict(contract, plan, evidence)
                    self.assertEqual(str(caught.exception), first_error)
                    probe['DOUT[0]'] = probe_bounds
                    with self.assertRaises(sweep.UnsettledReadbackWord) as caught:
                        sweep.probe_verdict(contract, plan, evidence)
                    self.assertEqual(str(caught.exception), f'cycle {index}: unsettled output {pin}')

    def test_metastable_read_requires_a_valid_measured_offset(self):
        contract = self.live_contract
        for probe_state in ('wrong word', 'unsettled', 'expected word'):
            for trial_offset, offset in ((10., 10.1), (10., float('nan')), (10., float('inf')),
                                         (10., None), (1., True)):
                with self.subTest(probe_state=probe_state, offset=offset):
                    plan = sweep.plan_for(contract, LIVE_READ_CASE, trial_offset)
                    words = plan.expected(plan.sampled) if probe_state == 'expected word' else LIVE_READ_WORDS
                    evidence = write_probe_evidence(contract, plan, words)
                    if probe_state == 'unsettled':
                        evidence['readback'][str(plan.probe_cycle)]['DOUT[0]'] = [.3, .7]
                    evidence['offset_ps'] = offset
                    with self.assertRaisesRegex(ValueError, 'Measured offset differs from trial'):
                        sweep.probe_verdict(contract, plan, evidence)

    def test_metastable_read_refuses_malformed_probe_bounds(self):
        contract = self.live_contract
        plan = sweep.plan_for(contract, LIVE_READ_CASE, 10.)
        cycle = plan.probe_cycle
        for bounds, reason in (([float('nan'), 1.], 'invalid readback bounds'),
                               ([0., float('inf')], 'invalid readback bounds'),
                               ([.9, .1], 'invalid readback bounds'),
                               (None, 'missing readback pin DOUT[1]')):
            for unsettled_followup in (False, True):
                with self.subTest(bounds=bounds, unsettled_followup=unsettled_followup):
                    evidence = write_probe_evidence(contract, plan, LIVE_READ_WORDS)
                    window = evidence['readback'][str(cycle)]
                    window['DOUT[0]'] = [.3, .7]
                    if bounds is None:
                        del window['DOUT[1]']
                    else:
                        window['DOUT[1]'] = bounds
                    if unsettled_followup:
                        evidence['readback'][str(cycle + 1)]['DOUT[0]'] = [.3, .7]
                    with self.assertRaises(ValueError) as caught:
                        sweep.probe_verdict(contract, plan, evidence)
                    self.assertIs(type(caught.exception), ValueError)
                    self.assertEqual(str(caught.exception), f'cycle {cycle}: {reason}')

    def test_stuck_at_zero_read_still_refuses_an_unbracketed_search(self):
        contract = self.live_contract
        attempted = []

        def passes(offset):
            attempted.append(offset)
            plan = sweep.plan_for(contract, LIVE_READ_CASE, offset)
            return sweep.probe_verdict(contract, plan, write_probe_evidence(contract, plan, LIVE_READ_WORDS))

        with self.assertRaisesRegex(ValueError, '^Unbracketed constraint search$'):
            sweep.bisect_constraint(passes, *sweep.FULL_SEARCH_PS)
        self.assertEqual(attempted, [-64., 64.])

    def prepare_saved_write_probe(self, root, contract, inputs, case, plan, words, *,
                                  folder='pieces', unsettled_cycles=()):
        deck = sweep.deck_for(contract, plan)
        inp = inputs[case.corner]
        key = sweep.piece_key(contract, plan, inp, deck)
        path = root/folder/sweep.digest(sweep.canonical(key))
        path.mkdir(parents=True)
        (path/'bench.cir').write_bytes(deck.encode('ascii'))
        sweep.atomic_json(path/'stimulus.json', asdict(plan))
        (path/'circuit.cdl').write_bytes(inp.circuit)
        (path/sweep.MODEL_FILES[case.corner]).write_bytes(inp.model)
        record_successful_simulation(path)
        write_probe_waveform(path, contract, plan, words, unsettled_cycles=unsettled_cycles)
        return path, key

    def test_clean_write_probe_receipts_revalidate_byte_for_byte(self):
        contract, inputs = self.live_contract, self.live_inputs
        cases = tuple(replace(LIVE_READ_CASE, pin=pin, mode=mode) for pin, mode in
                      (('A[1]', 'read'), ('A[1]', 'write'), ('WE', 'selected'), ('CS', 'read'), ('CS', 'write')))
        offsets = (-64., 64., 0., 32., 16., 24., 20., 18., 19.)
        with tempfile.TemporaryDirectory() as tmp, patch.object(sweep, 'ngspice') as launch:
            root = Path(tmp)
            expected_cases = {}
            for case in cases:
                trials = {}
                for offset in offsets:
                    plan = sweep.plan_for(contract, case, offset)
                    passed = offset >= 19.
                    words = plan.expected(plan.sampled if passed else 1 - plan.sampled)
                    path, key = self.prepare_saved_write_probe(root, contract, inputs, case, plan, words)
                    wave = Waveform.read(path/'waveform.dat', contract, plan)
                    evidence = sweep.probe_evidence(contract, plan, wave)
                    evidence['energy_fj'] = sweep.access_energy(path/'supply.dat', plan)
                    receipt = sweep.receipt(key, passed, evidence, self.binary)
                    sweep.atomic_json(path/'piece.json', receipt)
                    trials[offset] = receipt['id']
                expected = dict(case=asdict(case), fail_ps=18., pass_ps=19., estimate_ps=18.5, resolution_ps=1,
                                fail_piece=trials[18.], pass_piece=trials[19.], trials=list(trials.values()))
                sweep.save_case(sweep.case_path(root, case), expected, case.label)
                expected_cases[case] = sweep.canonical(expected) + b'\n'

            saved = {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}
            collector = sweep.Store(root, contract, inputs, collecting=True)
            for case, expected in expected_cases.items():
                with self.subTest(case=case.label):
                    result = sweep.run_case(collector, case)
                    self.assertEqual(sweep.canonical(result) + b'\n', expected)
                    sweep.save_case(sweep.case_path(root, case), result, case.label)
            sweep.require_verified_pieces(collector, 'clean write probes')
            self.assertEqual((collector.launched, collector.reused), (0, len(cases) * len(offsets)))
            launch.assert_not_called()
            self.assertEqual({path: path.read_bytes() for path in root.rglob('*') if path.is_file()}, saved)

    def test_preexisting_metastable_read_refusal_flags_the_new_measurement(self):
        contract, inputs = self.live_contract, self.live_inputs
        case = LIVE_READ_CASE
        plan = sweep.plan_for(contract, case, 10.)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, key = self.prepare_saved_write_probe(root, contract, inputs, case, plan, LIVE_READ_WORDS,
                                                       folder='refusals')
            sweep.atomic_json(path/'refusal.json', dict(
                key=key, id=path.name, case=asdict(case), passed=False, stage='measurement',
                ngspice_binary_sha256=self.binary, files=sweep.probe_files(path),
                error=f'Wrong target, neighbor or sentinel readback: {list(LIVE_READ_WORDS)}'))
            store = sweep.Store(root, contract, inputs, collecting=True)
            with self.assertRaisesRegex(ValueError, 'Refused probe now yields a measurement'):
                store.trial(case, 10.)
            self.assertEqual((store.launched, store.reused), (0, 0))

    def test_saved_write_refusal_keeps_the_first_unsettled_cycle_error(self):
        contract, inputs = self.live_contract, self.live_inputs
        case = replace(LIVE_READ_CASE, pin='DIN[1]', mode='write')
        offset = 10.
        plan = sweep.plan_for(contract, case, offset)
        cycle = plan.probe_cycle
        error = f'cycle {cycle}: unsettled output DOUT[0]'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, key = self.prepare_saved_write_probe(
                root, contract, inputs, case, plan, plan.expected(plan.sampled),
                folder='refusals', unsettled_cycles=(cycle, cycle + 1))
            sweep.atomic_json(path/'refusal.json', dict(
                key=key, id=path.name, case=asdict(case), passed=False, stage='measurement',
                ngspice_binary_sha256=self.binary, files=sweep.probe_files(path), error=error))
            saved = {file: file.read_bytes() for file in path.iterdir()}
            store = sweep.Store(root, contract, inputs, collecting=True)
            with self.assertRaises(sweep.CaseRefusal) as caught:
                store.trial(case, offset)
            self.assertEqual(str(caught.exception), error)
            self.assertEqual(caught.exception.details['refused_piece'], path.name)
            self.assertEqual(store.verified_refusals, {path.name})
            self.assertEqual({file: file.read_bytes() for file in path.iterdir()}, saved)

    def test_interrupted_probe_reuses_only_verified_completed_pieces(self):
        case = self.cases[0]
        launched = []

        def simulator(directory, _, *, timeout, **options):
            offset = sweep.read_json(directory/'stimulus.json')['constraint']['offset_ps']
            launched.append(offset)
            if len(launched) == 4:
                raise KeyboardInterrupt
            record_successful_simulation(directory)
            (directory/'waveform.dat').write_text(str(offset))

        def measure(directory, contract, plan):
            offset = float((directory/'waveform.dat').read_text())
            return offset >= 18.6, self.evidence(plan, plan.sampled if offset >= 18.6 else 1-plan.sampled)

        with tempfile.TemporaryDirectory() as tmp, patch.object(sweep, 'ngspice', simulator), \
                patch.object(sweep, 'measure', measure):
            paths = [Path(tmp)/name for name in ('resumed', 'uninterrupted')]
            for path in paths:
                path.mkdir()
            with self.assertRaises(KeyboardInterrupt):
                sweep.run_case(sweep.Store(paths[0], self.contract, self.inputs, binary=self.binary), case)
            pieces = paths[0]/'pieces'
            saved = {p:p.read_bytes() for p in pieces.glob('[!.]*/piece.json')}
            self.assertEqual(len(saved), 3)
            store = sweep.Store(paths[0], self.contract, self.inputs, binary='b' * 64)
            actual = sweep.run_case(store, case)
            self.assertEqual(store.reused, 3)
            self.assertEqual(store.launched, 6)
            self.assertEqual([actual['fail_ps'], actual['pass_ps']], [18.,19.])
            self.assertTrue(all(p.read_bytes() == data for p,data in saved.items()))
            self.assertEqual(store.binaries, {self.binary})
            self.assertEqual({sweep.read_json(p)['ngspice_binary_sha256']
                              for p in pieces.glob('[!.]*/piece.json')}, {self.binary, 'b' * 64})
            reference = sweep.run_case(sweep.Store(paths[1], self.contract, self.inputs, binary=self.binary), case)
            self.assertEqual(actual, reference)
            self.assertEqual(summarize([actual], self.contract), summarize([reference], self.contract))
            path = next(iter(saved))
            bad = sweep.read_json(path)
            bad['evidence']['offset_ps'] += 1
            sweep.atomic_json(path,bad)
            with self.assertRaisesRegex(ValueError, 'Corrupted sample values'):
                sweep.run_case(sweep.Store(paths[0], self.contract, self.inputs, collecting=True), case)
            bad['evidence_sha256'] = sweep.digest(sweep.canonical(bad['evidence']))
            sweep.atomic_json(path, bad)
            with self.assertRaisesRegex(ValueError, 'sample differs from waveform'):
                sweep.run_case(sweep.Store(paths[0], self.contract, self.inputs, collecting=True), case)

    def test_saved_clock_trials_require_clean_simulator_logs_and_zero_exit(self):
        case = self.shards['clock-ff-r3-period-write-read'][3]

        def measure(work, contract, plan):
            return plan.interval_ps >= 349., {'interval_ps': plan.interval_ps}

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(sweep, 'ngspice', side_effect=record_successful_simulation), \
                patch.object(sweep, 'measure', side_effect=measure):
            root = Path(tmp)
            writer = sweep.Store(root, self.contract, self.inputs, binary=self.binary)
            bracket = sweep.run_case(writer, case)
            collector = sweep.Store(root, self.contract, self.inputs, collecting=True)
            self.assertEqual(sweep.run_case(collector, case), bracket)

            faults = [
                ('pass', 'spice.log', b'progress\rdoAnalyses: TRAN: Timestep too small\n'
                                      b'run simulation(s) aborted\n', 'Timestep too small'),
                ('pass', 'spice.log', b' Error: rejected deck\n', 'Error: rejected deck'),
                ('fail', 'resources.json', b'{"exit_status":1}', 'expected ngspice exit status 0, found 1'),
                ('fail', 'resources.json', b'{}', 'cannot read ngspice exit status'),
                ('pass', 'spice.log', None, 'cannot read saved spice.log'),
            ]
            for endpoint, name, data, reason in faults:
                identity = bracket[endpoint + '_piece']
                path = root/'pieces'/identity/name
                original = path.read_bytes()
                if data is None:
                    path.unlink()
                else:
                    path.write_bytes(data)
                resumed = sweep.Store(root, self.contract, self.inputs, limit=0, binary=self.binary)
                for store in (resumed, collector):
                    with self.subTest(endpoint=endpoint, reason=reason, collecting=store.collecting):
                        with self.assertRaises(ValueError) as caught:
                            store.trial(case, bracket[endpoint + '_ps'])
                        self.assertIn(case.label, str(caught.exception))
                        self.assertIn(identity, str(caught.exception))
                        self.assertIn(reason, str(caught.exception))
                path.write_bytes(original)
            self.assertEqual(sweep.run_case(collector, case), bracket)

    def test_omitted_modes_points_stale_loads_and_refused_brackets(self):
        frozen = sweep.freeze(self.contract, self.inputs, self.shards)
        for name, predicate in [('write-tt-r0-h0-a1-read',lambda c: c.mode != 'read'),
                                ('read-ss',lambda c: c.clock_ps != 160)]:
            changed = dict(self.shards)
            changed[name] = list(filter(predicate, changed[name]))
            other = sweep.freeze(self.contract, self.inputs, changed)
            label = 'write pin/mode inventory' if name.startswith('write') else 'measurement point inventory'
            with self.assertRaisesRegex(ValueError, 'Missing or changed '+label+' in '+name):
                inventory_errors(frozen['inventory'], other['inventory'])
        other = deepcopy(frozen)
        other['inputs']['ff']['loads'] = 'stale'
        with self.assertRaisesRegex(ValueError, 'Stale loads digest at ff'):
            verify_freeze(frozen, other)
        with self.assertRaisesRegex(ValueError, 'Unbracketed constraint search'):
            with patch.object(sweep.Store, 'trial', return_value={'id':'x', 'passed':True}):
                sweep.run_case(sweep.Store(Path(), self.contract, self.inputs, collecting=True), self.cases[0])
        result = dict(fail_ps=1, pass_ps=2., resolution_ps=1, pass_piece='a', fail_piece='b', trials=['a','b'])
        check_bracket(result)
        with self.assertRaisesRegex(ValueError, 'Failed constraint bracket'):
            check_bracket(dict(result, pass_piece='b'))
        with self.assertRaisesRegex(ValueError, 'Inverted constraint bounds'):
            check_bracket(dict(result, fail_ps=3))
        with self.assertRaisesRegex(ValueError, 'Non-finite propagation bounds'):
            ordered(0, float('nan'), 'propagation')

    def test_reduction_keeps_winning_case_and_detects_edited_values(self):
        case = self.shards['read-tt'][0]
        rows = [dict(case=asdict(replace(case,row=row)), piece=str(row), evidence={'timing':{
            'DOUT[0]': dict(edge='rise', delay_ps=delay, transition_ps=slew)}})
            for row,delay,slew in [(0,80.,20.),(3,90.,18.)]]
        delay, transition = summarize(rows, self.contract)['propagation']
        self.assertEqual(delay['earliest']['case']['row'],0)
        self.assertEqual(delay['latest']['case']['row'],3)
        self.assertEqual(transition['earliest']['piece'],'3')
        original = dict(samples=rows, bounds=summarize(rows, self.contract))
        legacy = deepcopy(original)
        for field in ('minimum_period', 'write_only_periods'):
            del legacy['bounds'][field]
        check_saved_assembly(legacy, original, self.contract)
        stored = deepcopy(original)
        bound = stored['bounds']['propagation'][0]
        bound['earliest'], bound['latest'] = bound['latest'], bound['earliest']
        with self.assertRaisesRegex(ValueError, 'Inverted propagation bounds'):
            check_saved_assembly(stored, original, self.contract)
        stored = deepcopy(original)
        stored['samples'][0]['evidence']['timing']['DOUT[0]']['delay_ps'] += 1
        stored['bounds'] = summarize(stored['samples'], self.contract)
        with self.assertRaisesRegex(ValueError, 'Corrupted sample value in stored assembly'):
            check_saved_assembly(stored, original, self.contract)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'case.json'
            sweep.atomic_json(path, rows[0])
            compare_case(path, rows[0])
            bad = deepcopy(rows[0])
            bad['evidence']['timing']['DOUT[0]']['delay_ps'] += 1
            sweep.atomic_json(path, bad)
            with self.assertRaisesRegex(ValueError, 'Corrupted sample value'):
                compare_case(path, rows[0])

    def test_minimum_period_selects_read_inclusive_bounds_and_preserves_write_only_brackets(self):
        from models.fit.limits import sram_period_lines

        def bracket(corner, axis, mode, value, piece, *, slew=2, row=0):
            case = sweep.Case('clock', corner, row, pin=axis, mode=mode, clock_ps=slew,
                              load_ff=sweep.max_load_ff(self.contract))
            return dict(case=asdict(case), fail_ps=value-.75, pass_ps=value, resolution_ps=1,
                        fail_piece=piece+'-fail', pass_piece=piece, trials=[piece+'-fail', piece])

        period = 'minimum_period'
        width = 'min_pulse_width_high'
        rows = [bracket('tt', period, 'read/read', 700.586, 'tt-read'),
                bracket('tt', period, 'read/write', 701.25, 'tt-turnaround', slew=160, row=3),
                bracket('tt', period, 'write/write', 800., 'tt-write', slew=160),
                bracket('tt', period, 'write/write', 799., 'tt-write-neighbor', slew=160, row=3),
                bracket('tt', period, 'write/write', 250., 'tt-write-fast'),
                bracket('ss', period, 'read/read', 701.5, 'ss-read'),
                bracket('ss', period, 'write/read', 710., 'ss-turnaround'),
                bracket('ss', period, 'write/write', 300., 'ss-write'),
                bracket('ff', period, 'read/read', 700.586, 'ff-read'),
                bracket('ff', period, 'write/write', 200., 'ff-write'),
                bracket('tt', width, 'write/write', 100., 'tt-write-width'),
                bracket('tt', width, 'read/read', 50., 'tt-read-width')]
        bounds = summarize(rows, self.contract)
        published = {row['point'][0]: row['most_restrictive'] for row in bounds['minimum_period']}
        self.assertEqual({corner: (entry['value'], entry['case']['mode'], entry['piece'])
                          for corner, entry in published.items()},
                         {'tt': (701.25, 'read/write', 'tt-turnaround'),
                          'ss': (710., 'write/read', 'ss-turnaround'),
                          'ff': (700.586, 'read/read', 'ff-read')})
        self.assertEqual(published['tt']['case']['row'], 3)
        self.assertEqual(published['tt']['fail_piece'], 'tt-turnaround-fail')
        writes = {row['point']: row['most_restrictive'] for row in bounds['write_only_periods']}
        self.assertEqual({point: (entry['value'], entry['piece'], entry['fail_piece'])
                          for point, entry in writes.items() if point[0] == 'tt'},
                         {('tt', period, 160): (800., 'tt-write', 'tt-write-fail'),
                          ('tt', period, 2): (250., 'tt-write-fast', 'tt-write-fast-fail')})
        clocks = {row['point']: row['most_restrictive']['piece'] for row in bounds['clock_limits']}
        self.assertEqual(clocks['tt', period, 160], 'tt-turnaround')
        self.assertEqual(clocks['tt', width, 2], 'tt-write-width')
        complete = dict(complete=True, samples=rows, bounds=bounds)
        text = '\n'.join(sram_period_lines(complete))
        for entry in ('| TT | 701.25 | read/write | 800 |', '| SS | 710 | write/read | 300 |',
                      '| FF | 700.586 | read/read | 200 |'):
            self.assertIn(entry, text)
        with self.assertRaisesRegex(ValueError, 'require a complete checked collection'):
            sram_period_lines(dict(complete, complete=False))
        changed = deepcopy(complete)
        changed['bounds']['write_only_periods'][-1]['most_restrictive']['piece'] = 'tt-turnaround'
        with self.assertRaisesRegex(ValueError, 'Stored bounds differ'):
            check_saved_assembly(changed, complete, self.contract)

    def test_extended_cycle_accepts_a_late_rail_only_above_maximum_load(self):
        from generators.sram.timing.stimulus import capture_evidence, pin_waves
        from tests.test_sram_pilot import level

        case = sweep.Case('read','ss',3,0,clock_ps=160,data_ps=160,load_ff=16,word=2)
        for load in (4,16):
            plan = sweep.plan_for(self.contract, replace(case,load_ff=load))
            period = plan.point.period_ps
            waves = pin_waves(self.contract,plan)
            for bit, pin in enumerate(reversed(self.contract.port_bits['DOUT'])):
                old,new = (plan.before >> bit) & 1, (plan.after >> bit) & 1
                waves[pin] = [(0,old), (5*period+550,old), (5*period+900,new),
                              (6*period+550,new),(6*period+900,old),(plan.end_ps,old)]
            pins = observed_pins(self.contract,plan)
            times = sorted({t for pin in pins for t,_ in waves[pin]})
            wave = Waveform(times, {pin:[level(waves[pin],t) for t in times] for pin in pins})
            if load == 4:
                with self.assertRaisesRegex(ValueError, 'readback: unsettled output'):
                    capture_evidence(self.contract,plan,wave)
            else:
                record = sweep.extended_read(self.contract,plan,wave)
                self.assertTrue(record['beyond_maximum_load'])
                self.assertEqual(record['read_cycle_ps'],2000.)
                for bit in record['timing'].values():
                    self.assertGreater(bit['rail_crossing_ps'],700)
                    self.assertAlmostEqual(bit['delay_ps'],725)
                    self.assertAlmostEqual(bit['transition_ps'],210)

    def test_collector_names_missing_keys_and_invalidates_an_old_assembly(self):
        from checks.sram.timing import samples
        shards = {'read-tt':self.shards['read-tt'][:1],'write-tt-r0-h0':self.cases[:1]}
        frozen = sweep.freeze(self.contract,self.inputs,shards)
        with tempfile.TemporaryDirectory() as tmp, patch.object(samples,'inventory',return_value=shards), \
                patch.object(samples,'handoff',return_value=self.inputs):
            root = Path(tmp)
            sweep.atomic_json(root/'freeze.json',frozen)
            sweep.atomic_json(root/'qualification.json',{})
            summary = samples.collect_samples(root,root/'freeze.json',root,root/'qualification.json')
            self.assertFalse(summary['complete'])
            for record in summary['missing']:
                first, = record['cases']
                self.assertRegex(first['next_piece'], '^[a-f0-9]{64}$')
            frozen['inputs']['tt']['loads'] = 'stale'
            sweep.atomic_json(root/'freeze.json',frozen)
            sweep.atomic_json(root/'collection.json',{'complete':True})
            with self.assertRaisesRegex(ValueError, 'Stale loads digest at tt'):
                samples.collect_samples(root,root/'freeze.json',root,root/'qualification.json')
            self.assertFalse(sweep.read_json(root/'collection.json')['complete'])

    def test_crosscheck_digest_covers_measurements_and_excludes_binary(self):
        lock_digest = sweep.digest(sweep.DEFAULT_LOCK.read_bytes())
        tool = sweep.tool_identity('44.2')
        self.assertEqual(tool, f'["44.2", "{lock_digest}"]'.encode('ascii'))
        self.assertNotEqual(tool, sweep.tool_identity('44.1'))
        self.assertNotEqual(tool, sweep.tool_identity('44.2', legacy_binary=self.binary))
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(sweep, 'qualify_launch') as qualify, patch.object(sweep, 'ngspice', side_effect=record_successful_simulation) as simulate, \
                patch.object(sweep, 'measure', return_value=(True, {'delay_ps': 84.25})):
            root = Path(tmp)
            inputs = {corner: replace(inp, tool=tool) for corner, inp in self.inputs.items()}
            freeze = sweep.freeze(self.contract, inputs, self.shards)
            sweep.atomic_json(root/'freeze.json', freeze)
            sweep.atomic_json(root/'numbering.json', {})
            outputs = []
            for name, binary in (('first', self.binary), ('second', 'b' * 64)):
                out = root/name
                qualify.return_value = (freeze, inputs, binary)
                sweep.crosscheck(SimpleNamespace(out=out, freeze=root/'freeze.json',
                                                rc_numbering=root/'numbering.json'), self.contract, self.shards)
                report = sweep.read_json(out/'crosscheck.json')
                self.assertEqual(report['ngspice_binary_sha256'], binary)
                self.assertEqual({sweep.read_json(p)['ngspice_binary_sha256']
                                  for p in (out/'pieces').glob('*/piece.json')}, {binary})
                data = (out/'measurements.json').read_bytes()
                self.assertEqual(report['measurements_sha256'], sweep.digest(data))
                outputs.append(data)
                read, write = sweep.read_json(out/'measurements.json')
                self.assertEqual((read['case']['corner'], read['case']['row'],
                                  read['case']['clock_ps'], read['case']['load_ff']), ('ss', 3, 160, 4))
                self.assertEqual((write['case']['kind'], write['case']['mode'], write['offset_ps']),
                                 ('setup', 'write', 15.))
            self.assertEqual(simulate.call_count, 4)
            self.assertEqual(*outputs)

    def test_rekey_verifies_legacy_identity_and_rebuilds_complete_and_partial_brackets(self):
        from checks.sram.timing import samples

        shard = 'write-tt-r0-h0'
        first, second = self.cases[:2]
        shards = {shard: [first, second]}
        version = '44.2'
        old_tool = sweep.tool_identity(version, legacy_binary=self.binary)
        old_inputs = {corner: replace(inp, tool=old_tool) for corner, inp in self.inputs.items()}
        inputs = {corner: replace(inp, tool=sweep.tool_identity(version)) for corner, inp in self.inputs.items()}

        def measure(directory, contract, plan):
            passed = plan.constraint.offset_ps >= 19.
            return passed, self.evidence(plan, plan.sampled if passed else 1-plan.sampled)

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(sweep, 'ngspice', side_effect=record_successful_simulation) as simulate, patch.object(sweep, 'measure', side_effect=measure), \
                patch.object(sweep, 'handoff', return_value=inputs), patch.object(samples, 'handoff', return_value=inputs), \
                patch.object(samples, 'inventory', return_value=shards):
            root = Path(tmp)
            source = root/'legacy'
            qualification = source/'qualifications/core-1/qualification-result.json'
            qualification.parent.mkdir(parents=True)
            sweep.atomic_json(qualification, {'tool_versions': {'ngspice': version}})
            sweep.atomic_json(source/'freeze.json', sweep.freeze(self.contract, old_inputs, shards))
            (source/'cases').mkdir()
            store = sweep.Store(source, self.contract, old_inputs, limit=12, binary=self.binary)
            old = sweep.run_case(store, first)
            sweep.atomic_json(sweep.case_path(source, first), old)
            with self.assertRaises(sweep.SliceComplete):
                sweep.run_case(store, second)
            saved = {}
            for path in (source/'pieces').glob('*/piece.json'):
                record = sweep.read_json(path)
                record.pop('ngspice_binary_sha256')
                sweep.atomic_json(path, record)
                saved[path] = path.read_bytes()
            self.assertEqual(len(saved), 12)
            out = root/shard
            args = SimpleNamespace(source=source, out=out, shard=shard, from_binary_sha256='b' * 64)
            with self.assertRaisesRegex(ValueError, 'Legacy freeze does not match the supplied ngspice binary SHA-256'):
                sweep.rekey_shard(args, self.contract, shards)
            self.assertFalse(out.exists())
            args.from_binary_sha256 = self.binary
            path = next(iter(saved))
            record = sweep.read_json(path)
            record['passed'] = not record['passed']
            sweep.atomic_json(path, record)
            with self.assertRaisesRegex(ValueError, 'Saved verdict or sample differs from waveform'):
                sweep.rekey_shard(args, self.contract, shards)
            self.assertFalse(out.exists())
            path.write_bytes(saved[path])
            sweep.rekey_shard(args, self.contract, shards)
            self.assertEqual(simulate.call_count, 12)
            self.assertTrue(all(path.read_bytes() == data for path, data in saved.items()))
            migrated = sweep.read_json(sweep.case_path(out, first))
            self.assertEqual([migrated[k] for k in ('fail_ps', 'pass_ps')], [18., 19.])
            self.assertTrue(set(migrated['trials']).isdisjoint(old['trials']))
            summary = samples.collect_samples(root, out/'freeze.json')
            self.assertEqual((summary['verified_decks'], summary['completed_cases']), (12, 1))
            self.assertEqual(summary['ngspice_binaries'], [self.binary])
            path = out/'pieces'/migrated['fail_piece']/'piece.json'
            record = sweep.read_json(path)
            record['ngspice_binary_sha256'] = 'b' * 64
            sweep.atomic_json(path, record)
            with self.assertRaisesRegex(ValueError, 'piece ngspice binary SHA-256 has no matching qualification'):
                samples.collect_samples(root, out/'freeze.json')
            second_qual = out/'qualifications/core-2/qualification-result.json'
            second_qual.parent.mkdir()
            sweep.atomic_json(second_qual, {'tool_versions': {'ngspice': version}, 'ngspice_binary_sha256': 'b' * 64})
            self.assertEqual(samples.collect_samples(root, out/'freeze.json')['ngspice_binaries'],
                             [self.binary, 'b' * 64])

    def test_jobs_freeze_the_exact_inventory_with_write_shards_first(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sweep,'handoff',return_value=self.inputs), \
                patch.object(sweep,'qualified_numbering',return_value=sweep.freeze_numbering({})):
            root = Path(tmp)
            sweep.atomic_json(root/'qualification.json',{})
            sweep.atomic_json(root/'nominal-rc.json',{})
            args = SimpleNamespace(out=root, core=root, qualification=root/'qualification.json',
                                   results=root/'results', tools_prefix=root/'tools', worker_dir=root)
            with redirect_stdout(io.StringIO()):
                sweep.write_jobs(args,self.contract,self.shards)
            frozen = sweep.read_json(root/'freeze.json')
            inventory = sweep.read_json(root/'inventory.json')
            for name, expected in frozen['inventory'].items():
                self.assertEqual(sweep.digest(sweep.canonical(inventory[name])), expected)
            paths = sorted(root.glob('*.job'))
            self.assertEqual(len(paths), 189)
            self.assertTrue(all('write-' in p.name for p in paths[:108]))
            for path in paths:
                fields = dict(line.split('=',1) for line in path.read_text().splitlines())
                self.assertEqual((fields['PROJECT'],fields['THREADS'],fields['MEM_GB']), ('zpdk45','1','2'))
                name = fields['NAME'].removeprefix('8a-')
                cases = self.shards[name]
                hours = max(sweep.estimate(cases), sweep.slow_estimate(cases))
                self.assertEqual(int(fields['HOURS']), min(sweep.BATCH_MAX_HOURS, max(2, math.ceil(3*hours))))
                self.assertIn('--shard '+name,fields['CMD'])
                self.assertIn('--freeze '+sweep.digest(sweep.canonical(frozen)),fields['CMD'])
                self.assertNotIn('wq-batch',fields['CMD'])
                self.assertNotIn('heavy ',fields['CMD'])
            with (patch.object(sweep, 'estimate', return_value=25.),
                  patch.object(sweep, 'slow_estimate', return_value=35.),
                  redirect_stdout(io.StringIO())):
                sweep.write_jobs(args, self.contract, self.shards)
            self.assertEqual(sweep.read_json(root/'freeze.json'), frozen)
            self.assertEqual(sweep.read_json(root/'inventory.json'), inventory)
            self.assertEqual(sorted(root.glob('*.job')), paths)
            self.assertTrue(all(f'HOURS={sweep.BATCH_MAX_HOURS}\n' in path.read_text() for path in paths))
            self.assertIn('25.00 pilot h   35.00 stressed h', (root/'shards.txt').read_text())

    def test_refused_cases_do_not_stop_the_shard_and_have_verified_receipts(self):
        from checks.sram.timing import samples

        cases = self.cases[:4]
        shard = 'write-tt-r0-h0-din1-write'
        custom = {shard: cases}
        manifest = sweep.freeze(self.contract, self.inputs, custom)

        def simulator(work, name, *, timeout, **options):
            plan = sweep.read_json(work/'stimulus.json')
            if plan['constraint']['kind'] == 'setup' and plan['point']['data_slew_ps'] == 2:
                raise RuntimeError('Simulator stopped before producing a waveform')
            record_successful_simulation(work)

        def measure(work, contract, plan):
            if plan.constraint.kind == 'hold' and plan.point.data_slew_ps == 2:
                raise ValueError('Unreadable neighbor sentinel')
            passed = plan.constraint.offset_ps >= 19 or plan.constraint.kind == 'setup'
            return passed, self.evidence(plan, plan.sampled if passed else 1-plan.sampled)

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()),                 patch.object(sweep, 'ngspice', side_effect=simulator) as launch,                 patch.object(sweep, 'measure', side_effect=measure),                 patch.object(sweep, 'qualify_launch', return_value=(manifest, self.inputs, self.binary)),                 patch.object(samples, 'handoff', return_value=self.inputs),                 patch.object(samples, 'inventory', return_value=custom):
            root = Path(tmp)
            out = root/shard
            qual = out/'qualifications'/'local'/'qualification-result.json'
            qual.parent.mkdir(parents=True)
            sweep.atomic_json(qual, {'ngspice_binary_sha256': self.binary})
            frozen = root/'freeze.json'
            sweep.atomic_json(frozen, manifest)
            order = sweep.base64.b64encode(sweep.zlib.compress(b'{}')).decode()
            args = SimpleNamespace(shard=shard, out=out, limit=None, start=0, rc_order=order,
                                   freeze=sweep.digest(sweep.canonical(manifest)))
            self.assertEqual(sweep.run_shard(args, self.contract, custom), 1)
            self.assertEqual(launch.call_count, 12)
            self.assertEqual(sweep.read_json(out/'progress.json')['refused_cases'], 3)
            saved = {p: p.read_bytes() for p in (out/'refused-cases').glob('*.json')}
            self.assertEqual(sweep.run_shard(args, self.contract, custom), 1)
            self.assertEqual(launch.call_count, 12)
            self.assertTrue(all(p.read_bytes() == original for p, original in saved.items()))
            report = samples.collect_samples(root, frozen)
            self.assertEqual((report['completed_cases'], report['complete'], report['missing']), (1, False, []))
            self.assertCountEqual([r['reason'] for r in report['refused']],
                                  ['Simulator stopped before producing a waveform', 'Unreadable neighbor sentinel',
                                   'Unbracketed constraint search'])
            path = next(iter(saved))
            changed = sweep.read_json(path)
            changed['error'] = 'Different refusal'
            sweep.atomic_json(path, changed)
            with self.assertRaisesRegex(ValueError, 'changed case refusal receipt'):
                samples.collect_samples(root, frozen)

    def test_simulator_distinguishes_timeout_signal_and_deck_exit(self):
        from checks.mixed.check import SimulationSignal, simulate

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            log = work/'spice.log'
            with self.assertRaisesRegex(TimeoutError, r'exceeded 0\.01 s'):
                simulate([sys.executable, '-c', 'import time; time.sleep(10)'], work, log, timeout=.01)
            recorded = sweep.read_json(work/'resources.json')
            self.assertEqual((recorded['exit_status'], recorded['outcome']), (-signal.SIGKILL, 'timeout'))
            with self.assertRaisesRegex(SimulationSignal, f'exited with {-signal.SIGTERM}'):
                simulate([sys.executable, '-c', 'import os, signal; os.kill(os.getpid(), signal.SIGTERM)'], work, log)
            recorded = sweep.read_json(work/'resources.json')
            self.assertEqual((recorded['exit_status'], recorded['outcome']), (-signal.SIGTERM, 'signal'))
            with self.assertRaisesRegex(RuntimeError, 'exited with 1') as rejected:
                simulate([sys.executable, '-c', 'raise SystemExit(1)'], work, log)
            self.assertNotIsInstance(rejected.exception, SimulationSignal)

    def test_independent_replay_retries_with_longer_limits_and_fresh_outputs(self):
        case = self.shards['read-ss'][-1]
        case = replace(case, load_ff=4)
        attempts = []

        def simulator(work, name, *, timeout, **options):
            self.assertFalse((work/'waveform.dat').exists())
            (work/'waveform.dat').write_text('partial' if len(attempts) < 2 else 'complete')
            attempts.append((work, timeout, (work/name).read_bytes()))
            if len(attempts) == 1:
                raise sweep.SimulationTimeout('ngspice exceeded the wall limit')
            if len(attempts) == 2:
                raise sweep.SimulationSignal('ngspice exited with -15')
            record_successful_simulation(work)

        def measure(work, contract, plan):
            self.assertEqual((work/'waveform.dat').read_text(), 'complete')
            self.assertEqual(plan.point.max_step_ps, .1)
            return True, {'delay_ps': 420.}

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch('sys.stderr', new=io.StringIO()), patch.object(sweep, 'ngspice', simulator), \
                patch.object(sweep, 'independent_evidence', side_effect=measure) as checked:
            root = Path(tmp)
            store = sweep.Store(root, self.contract, self.inputs, binary=self.binary)
            piece = store.trial(case, independent=True)
            self.assertEqual([timeout for _, timeout, _ in attempts], [n * sweep.REPLAY_TIMEOUT_S for n in range(1, 4)])
            self.assertEqual(len({work for work, _, _ in attempts}), 3)
            self.assertEqual(len({deck for _, _, deck in attempts}), 1)
            self.assertEqual(piece['key'], sweep.probe_key(self.contract, self.inputs, case, None, independent=True))
            self.assertEqual(store.launched, 3)
            checked.assert_called_once()
            self.assertEqual(list(root.rglob('refusal.json')), [])

    def test_exhausted_probe_stops_shard_and_resume_reuses_the_partial_bracket(self):
        shard = 'write-tt-r0-h0-din1-write'
        custom = {shard: self.cases[:2]}
        manifest = sweep.freeze(self.contract, self.inputs, custom)
        attempts = []

        def interrupted(work, name, *, timeout, **options):
            offset = sweep.read_json(work/'stimulus.json')['constraint']['offset_ps']
            attempts.append((offset, timeout))
            if len(attempts) > 1:
                raise sweep.SimulationTimeout('ngspice exceeded the wall limit')
            record_successful_simulation(work)

        def measure(work, contract, plan):
            passed = plan.constraint.offset_ps >= 19
            return passed, self.evidence(plan, plan.sampled if passed else 1-plan.sampled)

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch('sys.stderr', new=io.StringIO()) as stderr, \
                patch.object(sweep, 'ngspice', side_effect=interrupted) as launch, \
                patch.object(sweep, 'measure', side_effect=measure), \
                patch.object(sweep, 'qualify_launch', return_value=(manifest, self.inputs, self.binary)):
            root = Path(tmp)
            out = root/shard
            order = sweep.base64.b64encode(sweep.zlib.compress(b'{}')).decode()
            args = SimpleNamespace(shard=shard, out=out, limit=None, start=0, rc_order=order,
                                   freeze=sweep.digest(sweep.canonical(manifest)))
            self.assertEqual(sweep.run_shard(args, self.contract, custom), 1)
            guard = sweep.NGSPICE_TIMEOUT_S
            self.assertEqual(attempts, [(-64., guard)] + [(64., n*guard) for n in range(1, 4)])
            self.assertIn('Requeue the shard to resume this probe', stderr.getvalue())
            progress = sweep.read_json(out/'progress.json')
            self.assertIn('attempt 3', progress['interrupted_probe'])
            self.assertEqual((progress['complete_cases'], progress['refused_cases']), (0, 0))
            self.assertEqual(list(out.rglob('refusal.json')), [])
            self.assertFalse((out/'refused-cases').exists())
            saved, = (out/'pieces').glob('*/piece.json')
            original = (saved.read_bytes(), saved.stat().st_mtime_ns)
            launch.reset_mock()
            launch.side_effect = record_successful_simulation
            self.assertEqual(sweep.run_shard(args, self.contract, custom), 0)
            progress = sweep.read_json(out/'progress.json')
            self.assertEqual((progress['reused'], progress['complete_cases']), (1, 2))
            self.assertNotIn('interrupted_probe', progress)
            self.assertEqual((saved.read_bytes(), saved.stat().st_mtime_ns), original)
            reference = root/'reference'
            args.out = reference
            self.assertEqual(sweep.run_shard(args, self.contract, custom), 0)
            self.assertEqual(sweep.read_json(sweep.case_path(out, self.cases[0])),
                             sweep.read_json(sweep.case_path(reference, self.cases[0])))

    def test_requeue_archives_only_legacy_infrastructure_refusals(self):
        cases = self.shards['read-ss'][:3]
        custom = {'read-ss': cases}
        manifest = sweep.freeze(self.contract, self.inputs, custom)
        errors = [
            ('ngspice exceeded 600 s, see /previous/run/spice.log', 0, 600.003),
            (f'ngspice exited with {-signal.SIGTERM}, see /previous/run/spice.log', -signal.SIGTERM, 1.),
            ('ngspice exited with 1, see /previous/run/spice.log', 1, 1.),
        ]

        def legacy_simulator(work, name, *, timeout, **options):
            error, status, wall_s = errors.pop(0)
            sweep.atomic_json(work/'resources.json', dict(exit_status=status, wall_s=wall_s))
            raise RuntimeError(error)

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(sweep, 'ngspice', side_effect=legacy_simulator) as launch, \
                patch.object(sweep, 'measure', return_value=(True, {'delay_ps': 420.})), \
                patch.object(sweep, 'qualify_launch', return_value=(manifest, self.inputs, self.binary)):
            root = Path(tmp)
            order = sweep.base64.b64encode(sweep.zlib.compress(b'{}')).decode()
            args = SimpleNamespace(shard='read-ss', out=root, limit=None, start=0, rc_order=order,
                                   freeze=sweep.digest(sweep.canonical(manifest)))
            self.assertEqual(sweep.run_shard(args, self.contract, custom), 1)
            self.assertEqual(launch.call_count, 3)
            saved = {p: p.read_bytes() for p in (root/'refused-cases').glob('*.json')}
            self.assertEqual(len(saved), 3)
            legacy_timeout = next(p for p, data in saved.items() if b'exceeded' in data)
            timeout_probe = root/'refusals'/sweep.read_json(legacy_timeout)['refused_piece']
            metrics = timeout_probe/'resources.json'
            original = metrics.read_bytes()
            sweep.atomic_json(metrics, {'exit_status': 1})
            with self.assertRaisesRegex(ValueError, 'Invalid legacy interruption receipt'):
                sweep.main(['requeue-timeouts', '--out', str(root)])
            self.assertTrue(all(p.read_bytes() == data for p, data in saved.items()))
            metrics.write_bytes(original)
            self.assertEqual(sweep.main(['requeue-timeouts', '--out', str(root)]), 0)
            self.assertEqual(sweep.main(['requeue-timeouts', '--out', str(root)]), 0)
            legacy_deck_error, = (root/'refused-cases').glob('*.json')
            self.assertIn(b'exited with 1', saved[legacy_deck_error])
            self.assertEqual(legacy_deck_error.read_bytes(), saved[legacy_deck_error])
            archive, = (root/'requeued-timeouts').iterdir()
            archived_cases = {p.name: p.read_bytes() for p in (archive/'refused-cases').glob('*.json')}
            self.assertEqual(archived_cases, {p.name: data for p, data in saved.items() if p != legacy_deck_error})
            launch.reset_mock()
            launch.side_effect = record_successful_simulation
            self.assertEqual(sweep.run_shard(args, self.contract, custom), 1)
            self.assertEqual(launch.call_count, 2)
            self.assertEqual(len(list((root/'cases').glob('*.json'))), 2)
            self.assertEqual(list((root/'refused-cases').glob('*.json')), [legacy_deck_error])

    def write_terminal_abort(self, work, plan, *, when=None, exit_status=0):
        # ngspice writes the error after its CR-delimited progress display.
        when = when or f'{plan.end_ps*1e-12:.15g}'
        (work/'spice.log').write_bytes(
            f' Reference value :  9.99700e-09\rdoAnalyses: TRAN:  Timestep too small; '
            f'time = {when}, timestep = 1.25e-24: trouble with node "vsupply#branch"\n\n'
            'run simulation(s) aborted\n'.encode())
        end = f'{plan.end_ps*1e-12*(1-6e-14):.16e}'
        if isinstance(plan, sweep.PowerProbe):
            signals = sweep.power_signals(self.contract, plan, sweep.power_waves(self.contract, plan))
        else:
            nodes = sweep._spice_nodes(self.contract)
            signals = [f'v({nodes[pin]})' for pin in observed_pins(self.contract, plan)]
            (work/'supply.dat').write_text(f'time i(vsupply)\n0 0\n{end} 0\n')
        values = ' 0' * len(signals)
        (work/'waveform.dat').write_text(f'time {" ".join(signals)}\n0{values}\n{end}{values}\n')
        sweep.atomic_json(work/'resources.json', dict(exit_status=exit_status, wall_s=21))

    def test_terminal_abort_repairs_only_one_deck_and_resumes_the_bracket(self):
        case = self.shards['clock-ff-r0-period-write-read'][-1]
        lo, hi = sweep.search_range(case)
        middle = (lo+hi)/2
        plan, original, _ = sweep.probe_plan(self.contract, case, middle)
        old_key = sweep.probe_key(self.contract, self.inputs, case, middle)
        old_id = sweep.digest(sweep.canonical(old_key))
        final_point = f'+ {plan.end_ps:g}p '
        repaired = ''.join(line for line in original.splitlines(keepends=True) if not line.startswith(final_point))
        self.assertEqual(original.count(final_point), len(sweep.clock_waves(self.contract, plan)))
        launches = []

        def simulator(argv, work, log, *, timeout, **options):
            offset = sweep.read_json(work/'stimulus.json')['interval_ps']
            deck = (work/'bench.cir').read_text()
            launches.append((offset, deck))
            if offset == middle and deck == original:
                self.write_terminal_abort(work, plan)
            else:
                record_successful_simulation(work)

        def measure(work, contract, plan):
            return plan.interval_ps >= middle, {'interval_ps': plan.interval_ps}

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(sweep, 'simulate', side_effect=simulator), patch.object(sweep, 'measure', side_effect=measure):
            root = Path(tmp)
            store = sweep.Store(root, self.contract, self.inputs, limit=3, binary=self.binary)
            with self.assertRaises(sweep.SliceComplete):
                sweep.run_case(store, case)
            self.assertEqual([offset for offset, _ in launches], [lo, hi, middle])
            aborted = root/'terminal-aborts'/old_id
            self.assertEqual(sweep.read_json(aborted/'refusal.json')['key'], old_key)
            self.assertFalse((root/'refusals').exists())
            saved = {p: p.read_bytes() for p in (root/'pieces').glob('*/piece.json')}
            collector = sweep.Store(root, self.contract, self.inputs, collecting=True)
            with self.assertRaises(sweep.MissingPiece) as missing:
                sweep.run_case(collector, case)
            self.assertNotEqual(missing.exception.details['next_piece'], old_id)
            sweep.require_verified_pieces(collector, 'clock-ff')

            store = sweep.Store(root, self.contract, self.inputs, binary=self.binary)
            resumed = sweep.run_case(store, case)
            self.assertEqual(launches[3], (middle, repaired))
            self.assertEqual(store.reused, 2)
            self.assertTrue(all(p.read_bytes() == content for p, content in saved.items()))
            self.assertEqual(resumed['pass_piece'], missing.exception.details['next_piece'])
            check_bracket(resumed)
            collector = sweep.Store(root, self.contract, self.inputs, collecting=True)
            self.assertEqual(sweep.run_case(collector, case), resumed)
            sweep.require_verified_pieces(collector, 'clock-ff')
            self.assertEqual(collector.verified_terminal_aborts, {old_id})
            self.assertEqual(collector.binaries, {self.binary})

            (aborted/'spice.log').write_text('Changed abort evidence')
            with self.assertRaisesRegex(ValueError, 'Corrupted refused probe'):
                sweep.run_case(sweep.Store(root, self.contract, self.inputs, collecting=True), case)

    def test_requeue_refused_archives_only_verified_stop_time_aborts(self):
        from checks.sram.timing import samples

        shard = 'clock-ff-r0-period-write-read'
        cases = [self.shards[shard][i] for i in (0, 1, 7, 8)]
        custom = {shard: cases}
        manifest = sweep.freeze(self.contract, self.inputs, custom)

        def simulator(argv, work, log, *, timeout, **options):
            plan = sweep.read_json(work/'stimulus.json')
            point = plan['point']['clock_slew_ps'], plan['history']
            i = next(i for i, case in enumerate(cases) if (case.clock_ps, case.history) == point)
            probe = sweep.plan_for(self.contract, cases[i], plan['interval_ps'])
            self.write_terminal_abort(work, probe, when='9e-09' if i == 1 else None,
                                      exit_status=1 if i == 3 else 0)
            if i == 2:
                # Same diagnostic, but the waveform did not reach the stop.
                (work/'waveform.dat').write_text('time v(pin0) v(pin7) v(pin8)\n0 0 0 0\n9e-09 0 1.1 1.1\n')

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(sweep, 'qualify_launch', return_value=(manifest, self.inputs, self.binary)), \
                patch.object(samples, 'handoff', return_value=self.inputs), \
                patch.object(samples, 'inventory', return_value=custom):
            root = Path(tmp)
            out = root/shard
            qual = out/'qualifications'/'local'/'qualification-result.json'
            qual.parent.mkdir(parents=True)
            sweep.atomic_json(qual, {'ngspice_binary_sha256': self.binary})
            order = sweep.base64.b64encode(sweep.zlib.compress(b'{}')).decode()
            args = SimpleNamespace(shard=shard, out=out, limit=None, start=0, rc_order=order,
                                   freeze=sweep.digest(sweep.canonical(manifest)))
            with patch.object(sweep, 'terminal_abort', return_value=False), \
                    patch.object(sweep, 'simulate', side_effect=simulator):
                self.assertEqual(sweep.run_shard(args, self.contract, custom), 1)
            legacy_case = sweep.case_path(out, cases[0], True)
            kept = {path: path.read_bytes() for path in (out/'refused-cases').glob('*.json') if path != legacy_case}
            self.assertEqual(len(kept), 3)
            identity = sweep.read_json(legacy_case)['refused_piece']
            probe = out/'refusals'/identity
            # A hash mismatch in an otherwise matching stop-time abort blocks recovery.
            log = probe/'spice.log'
            saved = log.read_bytes()
            log.write_bytes(saved + b'\n')
            command = ['requeue-refused', '--out', str(out)]
            with self.assertRaisesRegex(ValueError, 'Corrupted refused probe'):
                sweep.main(command)
            self.assertTrue(legacy_case.exists())
            log.write_bytes(saved)
            self.assertEqual(sweep.main(command), 0)
            self.assertEqual(sweep.main(command), 0)
            self.assertFalse(legacy_case.exists())
            self.assertEqual({p.name for p in (out/'terminal-aborts').iterdir()}, {identity})
            archive, = (out/'requeued-refusals').iterdir()
            self.assertTrue((archive/legacy_case.name).exists())
            self.assertEqual(set((out/'refused-cases').glob('*.json')), set(kept))

            def measure(work, contract, plan):
                return plan.interval_ps > 435, {'interval_ps': plan.interval_ps}

            with patch.object(sweep, 'ngspice', side_effect=record_successful_simulation) as launch, patch.object(sweep, 'measure', side_effect=measure):
                self.assertEqual(sweep.run_shard(args, self.contract, custom), 1)
                self.assertGreater(launch.call_count, 1)
                self.assertTrue(all(p.read_bytes() == content for p, content in kept.items()))
                summary = samples.collect_samples(root, out/'freeze.json')
            self.assertEqual((summary['completed_cases'], len(summary['refused']), summary['missing']), (1, 3, []))
            self.assertFalse(summary['complete'])

    def test_second_terminal_abort_stays_refused_while_requeue_moves_a_power_probe(self):
        shard = 'power-tt'
        cap, standby = cases = [self.shards[shard][i] for i in (0, -1)]
        custom = {shard: cases}
        manifest = sweep.freeze(self.contract, self.inputs, custom)
        plans = [sweep.plan_for(self.contract, case) for case in cases]

        def simulator(argv, work, log, *, timeout, **options):
            saved = sweep.read_json(work/'stimulus.json')
            plan = next(plan for plan in plans if asdict(plan) == saved)
            self.write_terminal_abort(work, plan)

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as output, \
                patch.object(sweep, 'simulate', side_effect=simulator) as launch:
            out = Path(tmp)
            sweep.atomic_json(out/'freeze.json', manifest)

            def record_refusal(case):
                store = sweep.Store(out, self.contract, self.inputs, binary=self.binary)
                with self.assertRaises(sweep.CaseRefusal) as refused:
                    sweep.run_case(store, case)
                path = sweep.case_path(out, case, refused=True)
                sweep.save_case(path, sweep.case_refusal(case, refused.exception), case.label)
                return path, refused.exception.details['refused_piece']

            with patch.object(sweep, 'terminal_abort', return_value=False):
                standby_receipt, standby_id = record_refusal(standby)
            cap_receipt, cap_id = record_refusal(cap)
            self.assertEqual(launch.call_count, 3)
            cap_original = sweep.digest(sweep.canonical(sweep.probe_key(self.contract, self.inputs, cap, None)))
            self.assertNotEqual(cap_id, cap_original)
            self.assertTrue((out/'terminal-aborts'/cap_original/'refusal.json').is_file())
            self.assertEqual((out/'refusals'/cap_id/'bench.cir').read_text(),
                             sweep.power_deck(self.contract, plans[0], terminal_points=False))
            kept = {p: p.read_bytes() for folder in (out/'refusals'/cap_id, out/'terminal-aborts'/cap_original)
                    for p in folder.iterdir()}
            kept[cap_receipt] = cap_receipt.read_bytes()
            standby_probe = {p.name: p.read_bytes() for p in (out/'refusals'/standby_id).iterdir()}

            for _ in range(2):
                self.assertEqual(sweep.main(['requeue-refused', '--out', str(out)]), 0)
            self.assertIn(f'probe {cap_id}: the repaired deck also aborted', output.getvalue())
            self.assertIn('Requeued 1 stop-time probes and 1 case receipts', output.getvalue())
            self.assertFalse(standby_receipt.exists())
            self.assertEqual({p.name: p.read_bytes() for p in (out/'terminal-aborts'/standby_id).iterdir()},
                             standby_probe)
            self.assertTrue(all(p.read_bytes() == data for p, data in kept.items()))

            store = sweep.Store(out, self.contract, self.inputs, collecting=True)
            with self.assertRaises(sweep.CaseRefusal) as refused:
                sweep.run_case(store, cap)
            self.assertEqual(refused.exception.details['refused_piece'], cap_id)
            self.assertEqual(store.verified_terminal_aborts, {cap_original})

            def successful_standby(work, name, *, timeout, **options):
                record_successful_simulation(work)
                (work/'waveform.dat').write_text(f'time i(vsupply)\n0 -1e-6\n{plans[1].end_ps*1e-12} -1e-6\n')

            with patch.object(sweep, 'ngspice', side_effect=successful_standby):
                store = sweep.Store(out, self.contract, self.inputs, binary=self.binary)
                result = sweep.run_case(store, standby)
            self.assertEqual(store.launched, 1)
            self.assertAlmostEqual(result['evidence']['leakage_uw'], 1.)
            self.assertTrue(all(p.read_bytes() == data for p, data in kept.items()))
            collector = sweep.Store(out, self.contract, self.inputs, collecting=True)
            with self.assertRaises(sweep.CaseRefusal):
                sweep.run_case(collector, cap)
            self.assertEqual(sweep.run_case(collector, standby), result)
            sweep.require_verified_pieces(collector, shard)

    def test_clock_requeue_requires_two_complete_aborts_and_a_clean_padded_trace(self):
        from checks.sram.timing import samples

        shard = 'clock-ff-r3-period-write-read'
        cases = self.shards[shard][:4]
        custom = {shard: cases}
        manifest = sweep.freeze(self.contract, self.inputs, custom)
        plans = {c.clock_ps: sweep.plan_for(self.contract, c, sweep.search_range(c)[0]) for c in cases}
        repaired = {c.clock_ps: sweep.deck_for(self.contract, plans[c.clock_ps], terminal_points=False)
                    for c in cases}
        is_terminal = sweep.terminal_abort

        def round_seven(work, contract, plan):
            if work.parent.name == 'pieces' and (work/'bench.cir').read_text() == repaired[plan.point.clock_slew_ps]:
                return False
            return is_terminal(work, contract, plan)

        def simulator(argv, work, log, *, timeout, **options):
            slew = sweep.read_json(work/'stimulus.json')['point']['clock_slew_ps']
            plan = plans[slew]
            second = (work/'bench.cir').read_text() == repaired[slew]
            self.write_terminal_abort(work, plan, when='9e-9' if second and slew == cases[1].clock_ps else None)
            if second and slew == cases[2].clock_ps:
                (work/'supply.dat').write_text('time i(vsupply)\n0 0\n9e-9 0\n')
            if second and slew == cases[3].clock_ps:
                log.write_text('Error: simulation rejected\n')

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as output, \
                patch.object(samples, 'handoff', return_value=self.inputs), \
                patch.object(samples, 'inventory', return_value=custom):
            root = Path(tmp)
            out = root/shard
            qual = out/'qualifications'/'local'/'qualification-result.json'
            qual.parent.mkdir(parents=True)
            sweep.atomic_json(qual, dict(ngspice_binary_sha256=self.binary))
            sweep.atomic_json(out/'freeze.json', manifest)
            receipts = []
            with patch.object(sweep, 'simulate', side_effect=simulator), patch.object(sweep, 'terminal_abort', round_seven):
                for case in cases:
                    store = sweep.Store(out, self.contract, self.inputs, binary=self.binary)
                    with self.assertRaises(sweep.CaseRefusal) as caught:
                        sweep.run_case(store, case)
                    path = sweep.case_path(out, case, True)
                    sweep.save_case(path, sweep.case_refusal(case, caught.exception), case.label)
                    receipts.append(path.read_bytes())
                    self.assertEqual(store.launched, 2)

            case = cases[0]
            retry_id = sweep.read_json(sweep.case_path(out, case, True))['refused_piece']
            original_receipt = (out/'refusals'/retry_id/'refusal.json').read_bytes()
            # Stop between archiving the dependent case and moving the second probe.
            rename = Path.rename

            def interrupt_move(source, dest):
                if source == out/'refusals'/retry_id:
                    raise InterruptedError('test interrupted probe archive')
                return rename(source, dest)

            with patch.object(Path, 'rename', interrupt_move), self.assertRaises(InterruptedError):
                sweep.requeue_refused(out, self.contract, custom)
            for _ in range(2):
                sweep.requeue_refused(out, self.contract, custom)
            archive = out/'clock-retries'/retry_id
            self.assertEqual((archive/'case.json').read_bytes(), receipts[0])
            self.assertEqual((out/'terminal-aborts'/retry_id/'refusal.json').read_bytes(), original_receipt)
            for other, raw in zip(cases[1:], receipts[1:], strict=True):
                self.assertEqual(sweep.case_path(out, other, True).read_bytes(), raw)
            self.assertIn('simulation refusal on repaired deck: Failed ngspice transient', output.getvalue())

            plan = plans[case.clock_ps]
            padded = repaired[case.clock_ps].replace('.tran 1p 10000p 0 1p', '.tran 1p 10000.5p 0 1p')
            self.assertNotEqual(padded, repaired[case.clock_ps])
            later = sweep.Store(out, self.contract, self.inputs, limit=0, binary=self.binary)
            with self.assertRaises(sweep.SliceComplete):
                later.trial(case, plan.interval_ps)
            self.assertEqual(later.launched, 0)

            # The third deck also aborts. It stays an ordinary refusal, including on restart.
            with patch.object(sweep, 'simulate', side_effect=simulator):
                store = sweep.Store(out, self.contract, self.inputs, binary=self.binary)
                with self.assertRaises(sweep.CaseRefusal) as caught:
                    sweep.run_case(store, case)
            third = caught.exception.details['refused_piece']
            self.assertEqual((out/'refusals'/third/'bench.cir').read_text(), padded)
            sweep.save_case(sweep.case_path(out, case, True), sweep.case_refusal(case, caught.exception), case.label)
            sweep.requeue_refused(out, self.contract, custom)
            self.assertEqual(store.launched, 1)
            summary = samples.collect_samples(root, out/'freeze.json')
            self.assertEqual((len(summary['refused']), summary['missing']), (4, []))

            for path in (archive/'case.json', out/'terminal-aborts'/retry_id/'refusal.json'):
                raw = path.read_bytes()
                path.write_bytes(raw + b'\n')
                with self.assertRaisesRegex(ValueError, 'Changed archived clock retry receipt'):
                    samples.collect_samples(root, out/'freeze.json')
                path.write_bytes(raw)

            # Even an internally consistent archive must match the preceding search.
            saved_case = sweep.read_json(archive/'case.json')
            sweep.atomic_json(archive/'case.json', dict(saved_case, trials=['foreign trial']))
            chain = sweep.read_json(archive/'chain.json')
            sweep.atomic_json(archive/'chain.json', dict(chain, case=sweep.digest((archive/'case.json').read_bytes())))
            with self.assertRaisesRegex(ValueError, 'differs from reconstructed trials'):
                samples.collect_samples(root, out/'freeze.json')

    def test_automatic_clock_padding_checks_both_trace_ends(self):
        case = self.shards['clock-ff-r3-period-write-read'][3]
        offset = 395 + 5/6
        plan = sweep.plan_for(self.contract, case, offset)
        ordinary = sweep.deck_for(self.contract, plan)
        attempts = []

        def simulator(argv, work, log, *, timeout, **options):
            attempts.append((work/'bench.cir').read_text())
            self.write_terminal_abort(work, plan)
            if len(attempts) == 3:
                log.write_text('Completed transient\n')
                for name in ('waveform.dat', 'supply.dat'):
                    p = work/name
                    last = p.read_text().splitlines()[-1].split()
                    p.write_text(p.read_text() + ' '.join(['1.00005e-8', *last[1:]]) + '\n')

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(sweep, 'simulate', side_effect=simulator), \
                patch.object(sweep, 'clock_evidence', return_value=(True, {'interval_ps': offset})):
            out = Path(tmp)
            store = sweep.Store(out, self.contract, self.inputs, binary=self.binary)
            piece = store.trial(case, offset)
            self.assertEqual(attempts[0], ordinary)
            self.assertEqual(attempts[1], sweep.deck_for(self.contract, plan, terminal_points=False))
            self.assertEqual(attempts[2], attempts[1].replace('.tran 1p 10000p ', '.tran 1p 10000.5p '))
            self.assertEqual(len(attempts), 3)
            collector = sweep.Store(out, self.contract, self.inputs, collecting=True)
            self.assertEqual(collector.trial(case, offset), piece)
            sweep.require_verified_pieces(collector, 'clock-ff')
            directory = out/'pieces'/piece['id']
            for name in ('waveform.dat', 'supply.dat'):
                p = directory/name
                raw = p.read_bytes()
                p.write_bytes(b''.join(raw.splitlines(keepends=True)[:-1]))
                with self.assertRaisesRegex(ValueError, 'Incomplete padded clock transient'):
                    sweep.Store(out, self.contract, self.inputs, collecting=True).trial(case, offset)
                p.write_bytes(raw)

    def test_repeated_signal_deaths_leave_probe_pending(self):
        case = self.shards['clock-ff-r3-period-write-read'][3]
        with tempfile.TemporaryDirectory() as tmp, patch('sys.stderr', new=io.StringIO()), \
                patch.object(sweep, 'ngspice', side_effect=sweep.SimulationSignal('exited with -15')) as launch:
            root = Path(tmp)
            store = sweep.Store(root, self.contract, self.inputs, binary=self.binary)
            with self.assertRaisesRegex(sweep.ProbeInterrupted, 'attempt 3'):
                store.trial(case, 395 + 5/6)
            self.assertEqual([call.kwargs['timeout'] for call in launch.call_args_list], [n * sweep.NGSPICE_TIMEOUT_S for n in range(1, 4)])
            self.assertEqual(list(root.rglob('refusal.json')), [])

    def test_write_stop_time_repair_requires_both_traces(self):
        case = self.cases[0]
        offset = sweep.search_range(case)[0]
        plan, ordinary, _ = sweep.probe_plan(self.contract, case, offset)
        final = f'+ {plan.end_ps:g}p '
        expected = ''.join(line for line in ordinary.splitlines(keepends=True) if not line.startswith(final))
        for truncated in (False, True):
            def simulator(argv, work, log, *, timeout, **options):
                deck = (work/'bench.cir').read_text()
                if deck == ordinary:
                    self.write_terminal_abort(work, plan)
                    if truncated:
                        (work/'supply.dat').write_text('time i(vsupply)\n0 0\n1e-9 0\n')
                else:
                    self.assertEqual(deck, expected)
                    record_successful_simulation(work)

            with self.subTest(truncated_supply=truncated), tempfile.TemporaryDirectory() as tmp, \
                    redirect_stdout(io.StringIO()), patch.object(sweep, 'simulate', side_effect=simulator), \
                    patch.object(sweep, 'measure', return_value=(False, {'offset_ps': offset})):
                out = Path(tmp)
                store = sweep.Store(out, self.contract, self.inputs, binary=self.binary)
                if truncated:
                    with self.assertRaisesRegex(sweep.CaseRefusal, 'Failed ngspice transient'):
                        store.trial(case, offset)
                    self.assertFalse((out/'terminal-aborts').exists())
                    self.assertEqual(store.launched, 1)
                else:
                    piece = store.trial(case, offset)
                    self.assertIs(piece['passed'], False)
                    self.assertEqual(store.launched, 2)
                    collector = sweep.Store(out, self.contract, self.inputs, collecting=True)
                    self.assertEqual(collector.trial(case, offset), piece)
                    sweep.require_verified_pieces(collector, 'write-tt')

    def test_carry_partitions_a_completed_and_partial_bracket_with_the_same_ids(self):
        old_name = 'write-tt-r0-h0'
        new_name = old_name + '-din1-write'
        cases = self.cases[:2]
        old, new = {old_name: cases}, {new_name: cases}

        def measure(work, contract, plan):
            passed = plan.constraint.offset_ps >= 19
            return passed, self.evidence(plan, plan.sampled if passed else 1-plan.sampled)

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(sweep, 'ngspice', side_effect=record_successful_simulation) as launch, patch.object(sweep, 'measure', side_effect=measure), \
                patch.object(sweep, 'handoff', return_value=self.inputs), patch.object(sweep, 'inventory', return_value=old):
            root = Path(tmp)
            source = root/'old'/old_name
            qualification = source/'qualifications'/'test'/'qualification-result.json'
            qualification.parent.mkdir(parents=True)
            sweep.atomic_json(qualification, {'ngspice_binary_sha256': self.binary})
            sweep.atomic_json(source/'freeze.json', sweep.freeze(self.contract, self.inputs, old))
            freeze = root/'freeze.json'
            sweep.atomic_json(freeze, sweep.freeze(self.contract, self.inputs, new))
            store = sweep.Store(source, self.contract, self.inputs, limit=12, binary=self.binary)
            first = sweep.run_case(store, cases[0])
            sweep.save_case(sweep.case_path(source, cases[0]), first, cases[0].label)
            with self.assertRaises(sweep.SliceComplete):
                sweep.run_case(store, cases[1])
            out = root/'new'
            sweep.carry_shards(SimpleNamespace(source=source.parent, out=out, freeze=freeze), self.contract, new)
            comparison = {p.relative_to(source): p.read_bytes() for p in (source/'pieces').glob('*/piece.json')}
            self.assertEqual(len(comparison), 12)
            self.assertTrue(all((out/new_name/p).read_bytes() == value for p, value in comparison.items()))
            resumed = sweep.Store(out/new_name, self.contract, self.inputs, limit=0, binary=self.binary)
            self.assertEqual(sweep.run_case(resumed, cases[0]), first)
            with self.assertRaises(sweep.SliceComplete):
                sweep.run_case(resumed, cases[1])
            self.assertEqual((resumed.reused, launch.call_count), (12, 12))

    def test_clock_probes_apply_the_requested_interval_and_legal_followups(self):
        for name, cases in self.shards.items():
            if not name.startswith('clock-'):
                continue
            for case in cases:
                for offset in sweep.clock_range(case):
                    plan = sweep.plan_for(self.contract, case, offset)
                    schedule = plan.schedule()
                    self.assertEqual(tuple(mode for mode, _, _ in plan.cycles()[4:6]), tuple(case.mode.split('/')))
                    self.assertEqual([address for _, address, _ in plan.cycles()[6:]],
                                     [case.row ^ 2, case.row, case.row ^ 1])
                    self.assertEqual([slew for _, _, slew in schedule[6:]], [sweep.FOLLOWUP_CLOCK_PS] * 3)
                    first, second = schedule[4:6]
                    intervals = {'minimum_period': second[0]-first[0],
                                 'min_pulse_width_high': first[1]-first[0],
                                 'min_pulse_width_low': second[0]-first[1]}
                    self.assertAlmostEqual(intervals[case.pin], offset)
                    for pin, points in sweep.clock_waves(self.contract, plan).items():
                        self.assertTrue(all(b[0] > a[0] for a, b in zip(points, points[1:])), (case, pin))
                        self.assertTrue(all(0 <= level <= 1 for _, level in points))

    def clock_wave(self, plan, *, wrong_cycle=None, unsettled_cycles=()):
        from tests.test_sram_pilot import level

        waves = sweep.clock_waves(self.contract, plan)
        output = self.contract.port_bits['DOUT']
        words, output_word = {}, 0
        waves.update({pin: [(0., 0)] for pin in output})
        for idx, ((mode, row, value), (rise, _, _)) in enumerate(zip(plan.cycles(), plan.schedule(), strict=True)):
            if mode == 'write':
                words[row] = value
                continue
            word = words[row] ^ (3 if idx == wrong_cycle else 0)
            for pin, bit in word_bits(output, word).items():
                old_bit = word_bits(output, output_word)[pin]
                if bit != old_bit:
                    waves[pin].extend(((rise+10, old_bit), (rise+20, bit)))
            if idx in unsettled_cycles:
                pin = output[0]
                bit = word_bits(output, word)[pin]
                opening = rise + sweep.READBACK_OPEN_PS
                waves[pin].extend(((opening, bit), (opening+5, .5), (opening+10, bit)))
            output_word = word
        for pin in output:
            waves[pin].append((plan.end_ps, word_bits(output, output_word)[pin]))
        pins = observed_pins(self.contract, plan)
        times = sorted({t for pin in pins for t, _ in waves[pin]})
        return Waveform(times, {pin: [level(waves[pin], t) for t in times] for pin in pins})

    def test_clock_limit_checks_output_hold_and_neighbor_disturbance(self):
        case = self.shards['clock-tt-r0-high-write-read'][0]
        for offset, neighbor_error in ((1., False), (500., False), (500., True)):
            plan = sweep.plan_for(self.contract, case, offset)
            wave = self.clock_wave(plan, wrong_cycle=8 if neighbor_error else None)
            with tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                (directory/'supply.dat').write_text(f'time i(vsupply)\n0 -1e-5\n{plan.end_ps*1e-12} -1e-5\n')
                passed, evidence = sweep.clock_evidence(directory, self.contract, plan, wave)
            self.assertIs(passed, offset == 500. and not neighbor_error)
            self.assertIn('9', evidence['readback'])
            if neighbor_error:
                self.assertIn('9: expected word', evidence['failures'][0])

    def test_unsettled_followup_is_a_failed_endpoint_remeasured_from_its_trace(self):
        case = self.shards['clock-tt-r0-high-write-read'][0]

        def simulate_probe(work, name, *, timeout, **options):
            record_successful_simulation(work)
            offset = sweep.read_json(work/'stimulus.json')['interval_ps']
            plan = sweep.plan_for(self.contract, case, offset)
            wave = self.clock_wave(plan, unsettled_cycles=(6, 7, 8) if offset < 300 else ())
            nodes = sweep._spice_nodes(self.contract)
            header = ['time', *(f'v({nodes[pin]})' for pin in wave.signals)]
            rows = zip((time*1e-12 for time in wave.times), *wave.signals.values(), strict=True)
            (work/'waveform.dat').write_text(' '.join(header)+'\n' +
                                            ''.join(' '.join(map(str, row))+'\n' for row in rows))
            (work/'supply.dat').write_text(f'time i(vsupply)\n0 -1e-5\n{plan.end_ps*1e-12} -1e-5\n')

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(sweep, 'ngspice', side_effect=simulate_probe) as launch:
            out = Path(tmp)
            partial = sweep.Store(out, self.contract, self.inputs, limit=2, binary=self.binary)
            with self.assertRaises(sweep.SliceComplete):
                sweep.run_case(partial, case)
            resumed = sweep.Store(out, self.contract, self.inputs, binary=self.binary)
            result = sweep.run_case(resumed, case)
            self.assertEqual(resumed.reused, 2)
            self.assertLess(result['fail_ps'], 300)
            self.assertGreaterEqual(result['pass_ps'], 300)
            check_bracket(result)
            self.assertFalse((out/'refusals').exists())
            failed = sweep.read_json(out/'pieces'/result['fail_piece']/'piece.json')
            self.assertIs(failed['passed'], False)
            evidence = failed['evidence']
            plan = sweep.plan_for(self.contract, case, result['fail_ps'])
            self.assertEqual(evidence['failures'], [
                f'{index+1}: follow-up read at row {plan.cycles()[index][1]} '
                f'could not resolve expected word {evidence["expected_words"][str(index+1)]}'
                for index in (6, 7, 8)])
            for label in ('7', '8', '9'):
                self.assertTrue(any(.5 in span for span in evidence['readback'][label].values()))
            collector = sweep.Store(out, self.contract, self.inputs, collecting=True)
            self.assertEqual(sweep.run_case(collector, case), result)
            self.assertEqual(collector.reused, launch.call_count)
            wave = self.clock_wave(plan, unsettled_cycles=(3,))
            with self.assertRaisesRegex(ValueError, 'cycle 4: unsettled output'):
                sweep.clock_evidence(out/'pieces'/result['fail_piece'], self.contract, plan, wave)

    def test_invalid_bounds_refuse_stressed_and_followup_clock_reads(self):
        case = self.shards['clock-tt-r0-high-write-read'][0]
        offset = 500.
        plan = sweep.plan_for(self.contract, case, offset)
        wave = self.clock_wave(plan)
        bounds = wave.bounds
        first, second = reversed(self.contract.port_bits['DOUT'])

        def simulate_probe(work, name, *, timeout, **options):
            record_successful_simulation(work)
            (work/'supply.dat').write_text(f'time i(vsupply)\n0 -1e-5\n{plan.end_ps*1e-12} -1e-5\n')

        for cycle, invalid in product((5, 6), ([float('nan'), 1.], [0., float('inf')], [.9, .1])):
            opening = plan.schedule()[cycle][0] + sweep.READBACK_OPEN_PS

            def read_bounds(pin, start, stop):
                if abs(start-opening) < sweep.TIME_TOLERANCE_PS:
                    # Inspect all bounds even if an earlier pin misses both rails.
                    return {first: [.2, .8], second: invalid}[pin]
                return bounds(pin, start, stop)

            with self.subTest(cycle=cycle+1, bounds=invalid), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(sweep, 'ngspice', side_effect=simulate_probe), \
                    patch.object(sweep.Waveform, 'read', return_value=wave), \
                    patch.object(wave, 'bounds', side_effect=read_bounds):
                out = Path(tmp)
                store = sweep.Store(out, self.contract, self.inputs, binary=self.binary)
                message = f'cycle {cycle+1}: invalid readback bounds'
                with self.assertRaisesRegex(sweep.CaseRefusal, message) as refused:
                    store.trial(case, offset)
                identity = refused.exception.details['refused_piece']
                record = sweep.read_json(out/'refusals'/identity/'refusal.json')
                self.assertEqual((record['stage'], record['error']), ('measurement', message))
                self.assertFalse((out/'pieces'/identity).exists())
                collector = sweep.Store(out, self.contract, self.inputs, collecting=True)
                with self.assertRaisesRegex(sweep.CaseRefusal, message):
                    collector.trial(case, offset)
                sweep.require_verified_pieces(collector, 'clock-tt')

    def test_power_uses_the_signed_pin_charge_and_standby_current(self):
        voltage = 1.
        for direction in ('rise', 'fall'):
            case = sweep.Case('capacitance', 'tt', pin='DIN[0]', direction=direction)
            plan = sweep.plan_for(self.contract, case)
            sources = sweep.power_waves(self.contract, plan)
            center = plan.edge_ps
            sign = 1 if direction == 'rise' else -1
            initial, final = (0., voltage) if sign == 1 else (voltage, 0.)
            rows = [(0, initial, 0), (center-20, initial, 0), (center-20/1.2, initial, -sign*1e-4),
                    (center+20/1.2, final, -sign*1e-4), (center+20, final, 0), (plan.end_ps, final, 0)]
            node = sweep._spice_nodes(self.contract)[case.pin]
            index = list(sources).index(case.pin)
            with tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                path = directory/'waveform.dat'
                path.write_text(f'time v({node}) i(vinput{index})\n' +
                                ''.join(f'{t*1e-12:.15g} {v} {i}\n' for t, v, i in rows))
                result = sweep.power_evidence(directory, self.contract, plan)
                self.assertAlmostEqual(result['capacitance_ff'], 11/3)
                path.write_text(f'time v({node}) i(vinput{index})\n' +
                                ''.join(f'{t*1e-12:.15g} {v} {-i}\n' for t, v, i in rows))
                with self.assertRaisesRegex(ValueError, 'Nonpositive input capacitance'):
                    sweep.power_evidence(directory, self.contract, plan)
        plan = sweep.plan_for(self.contract, sweep.Case('standby','tt',word=3))
        self.assertEqual([op[2] for op in plan.cycles()], [3] * self.contract.data['words'])
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory/'waveform.dat').write_text(f'time i(vsupply)\n0 -2e-6\n{plan.end_ps*1e-12} -2e-6\n')
            self.assertAlmostEqual(sweep.power_evidence(directory, self.contract, plan)['leakage_uw'], 2.)

    def test_independent_replay_windows_verdicts_and_strict_tolerances(self):
        replay = sweep.Case('replay', 'ss', mode='on-grid', pin='read')
        primary = sweep.replay_target(self.contract, replay)
        self.assertEqual((primary.row, primary.clock_ps, primary.load_ff), (3, 160, 4))
        plan, deck, _ = sweep.probe_plan(self.contract, primary, None, independent=True)
        self.assertIn('.tran 0.1p 7000p 0 0.1p', deck)
        self.assertIn('.meas tran adjacent1', deck)
        self.assertNotIn('wrdata', deck)
        self.assertEqual(sweep.replay_windows(plan)['readback'], (5700., 6000.))
        replay = sweep.Case('replay', 'tt', mode='between-grid', pin='hold-fail')
        primary = sweep.replay_target(self.contract, replay)
        plan, _, _ = sweep.probe_plan(self.contract, primary, -15., independent=True)
        evidence = self.evidence(plan, 1-plan.sampled)
        actual = dict(passed=False, evidence=deepcopy(evidence))
        reference = dict(passed=False, evidence=evidence)
        sweep.compare_replay(self.contract, reference, actual)
        actual['passed'] = True
        with self.assertRaisesRegex(ValueError, 'bracket verdict differs'):
            sweep.compare_replay(self.contract, reference, actual)
        actual['passed'] = False
        actual['evidence']['offset_ps'] += .051
        with self.assertRaisesRegex(ValueError, 'signed offset differs'):
            sweep.compare_replay(self.contract, reference, actual)

    def test_between_grid_bounds_require_complete_neighboring_points(self):
        case = sweep.Case('replay', 'tt', mode='between-grid', pin='read')
        primary = sweep.replay_target(self.contract, case)
        timing = {'DOUT[0]': dict(edge='fall', delay_ps=100., transition_ps=20.)}
        rows = [dict(case=asdict(case), evidence=dict(timing=deepcopy(timing)))]
        expected = Counter()
        for clock, load in product((20, 40), (2, 4)):
            expected[('tt', clock, load)] += 1
            sample = replace(primary, clock_ps=clock, data_ps=clock, load_ff=load)
            rows.append(dict(case=asdict(sample), piece=str((clock,load)), evidence=dict(timing=deepcopy(timing))))
        checks, refusals = verify_replays(rows, summarize(rows, self.contract), self.contract, expected, {})
        self.assertEqual((checks, refusals), ([case.label], []))
        rows[0]['evidence']['timing']['DOUT[0]']['delay_ps'] += 1
        checks, refusals = verify_replays(rows, summarize(rows, self.contract), self.contract, expected, {})
        self.assertEqual(checks, [])
        self.assertIn('Between-grid DOUT[0] delay_ps outside', refusals[0]['reason'])
        incomplete = rows[:-1]
        self.assertEqual(verify_replays(incomplete, summarize(incomplete, self.contract), self.contract, expected, {}),
                         ([], []))

    def test_limits_state_the_measurement_scope(self):
        text = ' '.join((sweep.ROOT/'docs/limits.md').read_text().split())
        for phrase in ('row 0 represents addresses near the column periphery',
                       'row 3 represents addresses at the far end',
                       'adjacent words are in rows 1 and 2', 'read grid has 49 combinations',
                       'DOUT supports at most 4 fF', '8 and 16 fF points use a 2,000 ps read cycle',
                       ', '.join(f'({clock}, {data})' for clock, data in sweep.PAIRS),
                       'stronger output stage also changes the routing or the write path',
                       'bound among access pairs that include a read',
                       'Write-only minimum periods are reported separately as measurements'):
            self.assertIn(phrase, text)

    def test_frozen_rc_labels_require_exact_connectivity_ports_resistors_and_caps(self):
        old = {'WL': dict(ports={'driver':0,'gate':1}, caps_ff=[[1,.3],[2,.1]],
                         edges=[[0,2,1.25],[0,3,3.5],[1,2,2.0],[1,3,1.25]])}
        numbered = {'WL': dict(ports={'driver':0,'gate':1}, caps_ff=[[1,.3],[3,.1]],
                              edges=[[0,2,3.5],[0,3,1.25],[1,2,1.25],[1,3,2.0]])}
        order = sweep.freeze_numbering(old)
        self.assertEqual(sweep.frozen_networks(numbered,order),old)
        for mutation in ('port','edge','resistance','capacitance'):
            changed = deepcopy(numbered)
            net = changed['WL']
            if mutation == 'port':
                net['ports']['gate'] = 2
            elif mutation == 'edge':
                net['edges'][0][0] = 1
            elif mutation == 'resistance':
                net['edges'][0][2] += 1e-12
            else:
                net['caps_ff'][1][1] += 1e-12
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, 'Stale routed-core RC'):
                sweep.frozen_networks(changed,order)
        broken = deepcopy(order)
        broken['nodes']['WL'][0] = broken['nodes']['WL'][1]
        with self.assertRaisesRegex(ValueError,'RC node inventory'):
            sweep.frozen_networks(numbered,broken)
