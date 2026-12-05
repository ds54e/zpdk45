# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Synthetic handoff, installed tables and the independent SPICE measurement interface."""
from concurrent.futures import wait
from copy import deepcopy
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from threading import Barrier, Condition, Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from checks.common import ELASTIC_SLOTS_ENV, ROOT, write_json
from checks.run_all import _write_slot_grant
from checks.mixed import check as mixed
from checks.sram.timing import replay
from checks.sram.timing.check import fixture
from checks.sram.timing.samples import summarize
from generators.sram.contract import load_contract, resolve_member
from generators.sram.liberty_release import (
    SYNTHETIC, read_release_pairs, regenerate_release, release_record,
)
from generators.sram.timing import sweep
from generators.sram.timing.liberty import Arc
from generators.sram.timing.pieces import Inputs, MemberInputs, piece_key
from generators.sram.timing.replay_evidence import compact_grid_row, grid_cases
from generators.sram.timing.stimulus import readback_windows, word_bits


def rails(contract, word):
    return {pin: [float(bit), float(bit)] for pin, bit in word_bits(contract.port_bits['DOUT'], word).items()}


def measurement(contract, plan):
    if plan.constraint:
        passed = plan.constraint.offset_ps >= (12 if plan.constraint.kind == 'setup' else -8)
        level = plan.sampled if passed else 1 - plan.sampled
        words = plan.expected(level)
        readback = {str(i): rails(contract, word) for i, word in enumerate(words, plan.probe_cycle-1)}
        return passed, dict(offset_ps=plan.constraint.offset_ps, readback=readback,
                            output_hold=rails(contract, plan.prime_word))
    adj = word_bits(contract.port_bits['DOUT'], plan.neighbor_data)
    time = (10 + plan.point.clock_slew_ps / 8 + plan.point.load_ff
            + .05 * (plan.address + (plan.neighbor_data == plan.after)))
    timing = {
        pin: dict(edge='rise' if bit else 'fall', delay_ps=time+bit, transition_ps=time/2,
                  rail_crossing_ps=time+15, neighbor_rail_crossing_ps=time+17 if adj[pin] != bit else None)
        for pin, bit in word_bits(contract.port_bits['DOUT'], plan.after).items()
    }
    if contract.data['version'] != 1:
        for pin, bit in word_bits(contract.port_bits['DOUT'], plan.after).items():
            toggles = adj[pin] != bit
            timing[pin].update(neighbor_edge=('rise' if adj[pin] else 'fall') if toggles else None,
                               neighbor_delay_ps=time+2 if toggles else None,
                               neighbor_transition_ps=time/2 if toggles else None)
    readback = dict(zip(readback_windows(plan),
                        (rails(contract, word) for word in (plan.before, plan.after, plan.neighbor_data)), strict=True))
    return True, dict(readback=readback, output_hold=rails(contract, plan.before), timing=timing)


def spice_log(path, contract, plan, *, fresh=False):
    _, evidence = measurement(contract, plan)
    vdd = sweep.CORNERS[plan.point.corner][0]
    values = {}
    for i, window in enumerate(sweep.replay_windows(plan)):
        bounds = evidence['output_hold'] if window == 'output_hold' else evidence['readback'][window]
        for bit, pin in enumerate(contract.port_bits['DOUT']):
            for name, value in zip(('min', 'max'), bounds[pin], strict=True):
                values[f'w{i}_{name}{bit}'] = vdd * value
    if plan.constraint:
        signed = evidence['offset_ps'] * (1 if plan.constraint.kind == 'setup' else -1)
        if fresh:
            signed += .01
        values.update(clock_cross=5e-9, data_cross=5e-9-signed*1e-12)
    else:
        for bit, pin in enumerate(contract.port_bits['DOUT']):
            for field, prefix in (('delay_ps', 'delay'), ('transition_ps', 'slew'),
                                  ('rail_crossing_ps', 'rail'), ('neighbor_rail_crossing_ps', 'adjacent')):
                value = evidence['timing'][pin][field]
                if value is not None:
                    values[f'{prefix}{bit}'] = (value + (.125 if fresh else 0))*1e-12
    (path/'spice.log').write_text(''.join(f'{name} = {value:.17e}\n' for name, value in values.items()))


class SyntheticShard:
    """Write 8a receipts using real case and deck identities."""

    def __init__(self, root, contract, inputs, frozen, binary):
        self.root = root
        self.contract = contract
        self.inputs = inputs
        self.binary = binary
        self.observations = {}
        self.primary_results = {}
        qualification = root/'qualifications'/'synthetic'/'qualification-result.json'
        write_json(qualification, dict(ngspice_binary_sha256=binary))
        write_json(root/'freeze.json', frozen)

    def trial(self, case, offset=None, *, independent=False, prior_trials=None):
        plan, deck, reader = sweep.probe_plan(self.contract, case, offset, independent)
        inp = self.inputs[case.corner]
        key = piece_key(self.contract, plan, inp, deck)
        identity = sweep.digest(sweep.canonical(key))
        if identity in self.observations:
            return self.observations[identity]
        path = self.root/'pieces'/identity
        path.mkdir(parents=True)
        (path/'bench.cir').write_text(deck, encoding='ascii')
        (path/'circuit.cdl').write_bytes(inp.circuit)
        (path/sweep.MODEL_FILES[case.corner]).write_bytes(inp.model)
        write_json(path/'stimulus.json', asdict(plan))
        write_json(path/'resources.json', dict(exit_status=0))
        if independent:
            spice_log(path, self.contract, plan)
            passed, evidence = reader(path, self.contract, plan)
        else:
            (path/'spice.log').write_text('')
            passed, evidence = measurement(self.contract, plan)
            if self.root.name.startswith('replay-') and case.kind == 'read' and case.clock_ps == 160:
                for timing in evidence['timing'].values():
                    timing['delay_ps'] += .1
            write_json(path/'synthetic-primary.json', dict(passed=passed, evidence=evidence))
        piece = sweep.receipt(key, passed, evidence, self.binary)
        write_json(path/'piece.json', piece)
        self.observations[identity] = piece
        return piece

    def case(self, case):
        result = sweep.run_case(self, case)
        write_json(sweep.case_path(self.root, case), result)
        return result


def synthetic_measure(path, contract, plan):
    record = sweep.read_json(path/'synthetic-primary.json')
    return record['passed'], record['evidence']


def measurements_with_bounds(contract, propagation):
    measurements = {}
    for corner in sweep.CORNERS_ORDER:
        measurements[corner] = []
        for view, side in (('min', 'earliest'), ('max', 'latest')):
            record = fixture(contract, corner, view)
            for bound in propagation:
                c, pin, edge, slew, load, quantity = bound['point']
                if c != corner:
                    continue
                arc = Arc(pin, 'CLK', 'rising_edge', 'CS & !WE')
                kind = f'cell_{edge}' if quantity == 'delay_ps' else f'{edge}_transition'
                table = [list(row) for row in record.tables[arc][kind]]
                table[sweep.GRID.slews_ps.index(slew)][sweep.GRID.loads_ff.index(load)] = bound[side]['value']/1000
                record.tables[arc][kind] = table
            record.tables[Arc('DIN[1]', 'CLK', 'hold_rising', 'CS & WE')]['rise_constraint'] = [
                [-.007]*len(sweep.GRID.slews_ps) for _ in sweep.GRID.slews_ps]
            measurements[corner].append(record)
    return measurements


def kit_with_bounds(kit, contract, propagation, freeze, collection):
    measurements = measurements_with_bounds(contract, propagation)
    record = release_record(measurements, contract=contract,
                            freeze_sha256=sweep.digest(freeze.read_bytes()),
                            collection_sha256=sweep.digest(collection.read_bytes()))
    record['provenance'] = SYNTHETIC
    directory = kit/contract.data['library']/'liberty'
    write_json(directory/'record.json', record)
    for name, raw in regenerate_release(record, contract=contract).items():
        (directory/name).write_bytes(raw)


class ReplayTests(unittest.TestCase):
    def test_ngspice_thread_limit_defaults_to_one_and_is_child_only(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        with (patch.object(sweep, 'executable', return_value='ngspice'),
              patch.object(sweep, 'simulate', wraps=mixed.simulate) as simulate,
              patch.object(mixed, 'child_process') as launch):
            process = launch.return_value.__enter__.return_value
            process.returncode = 0
            process.wait.return_value = SimpleNamespace(ru_maxrss=1), False
            for inherited, options, expected in (
                    (None, {'omp_thread_limit': 1}, '1'),
                    ('8', {'omp_thread_limit': 1}, '1'),
                    ('1', {'omp_thread_limit': 2}, '1'),
                    ('0', {'omp_thread_limit': 1}, '1'),
                    ('invalid', {'omp_thread_limit': 1}, '1'),
                    (None, {}, '1'),
                    ('8', {}, '1')):
                with self.subTest(inherited=inherited, options=options):
                    parent = {'OMP_NUM_THREADS': '4', 'OMP_DYNAMIC': 'TRUE'}
                    if inherited is not None:
                        parent['OMP_THREAD_LIMIT'] = inherited
                    child = dict(parent, OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1',
                                 OMP_THREAD_LIMIT=expected)
                    with patch.dict(os.environ, parent, clear=True):
                        sweep.ngspice(directory, 'bench.cir', timeout=60, **options)
                        self.assertEqual(dict(os.environ), parent)
                    self.assertEqual(simulate.call_args.kwargs, dict(timeout=60, mode='sweep', case=None, **options))
                    self.assertEqual(launch.call_args.args, (['ngspice', '-n', '-b', 'bench.cir'],))
                    self.assertEqual(launch.call_args.kwargs['env'], child)

    def test_frozen_stimulus_grid_and_histories(self):
        contract = load_contract()
        shards = sweep.inventory(contract)
        cases = [case for corner in sweep.CORNERS_ORDER for case in shards[f'replay-{corner}']]
        self.assertEqual(len(set(cases)), 30)
        for case in cases:
            with self.subTest(case=case.label):
                target = sweep.replay_target(contract, case)
                on_grid = case.mode == 'on-grid'
                plan, deck, _ = sweep.probe_plan(contract, target, None if case.pin == 'read' else -7,
                                                independent=True)
                self.assertEqual(plan.point.max_step_ps, .1)
                self.assertRegex(deck, r'(?m)^\.tran 0\.1p \d+p 0 0\.1p$')
                self.assertEqual(target.history, 0)
                if case.pin == 'read':
                    self.assertEqual((plan.address, plan.after, plan.neighbor, plan.neighbor_data), (3, 2, 2, 1))
                    self.assertEqual((target.clock_ps, target.load_ff), (160, 4) if on_grid else (30, 3))
                else:
                    self.assertEqual((plan.address, plan.neighbor, target.pin, target.direction),
                                     (0, 1, 'DIN[1]', 'rise'))
                    self.assertEqual((target.clock_ps, target.data_ps, target.load_ff),
                                     (2, 2, 2) if on_grid else (11, 11, 2))

    def test_checks_strict_tolerance_neighbor_crossing_and_hold(self):
        contract = load_contract()
        case = sweep.Case('replay', 'tt', pin='read', mode='on-grid')
        target = sweep.replay_target(contract, case)
        primary = dict(zip(('passed', 'evidence'), measurement(contract, sweep.plan_for(contract, target)),
                           strict=True))
        bounds = {(pin, quantity): (0, 100) for pin in contract.port_bits['DOUT'] for quantity in replay._TABLES}
        item = replay._Replay(case, target, {}, primary, bounds)
        for quantity in ('delay_ps', 'transition_ps', 'rail_crossing_ps', 'neighbor_rail_crossing_ps'):
            with self.subTest(quantity=quantity):
                fresh = deepcopy(primary)
                fresh['evidence']['timing']['DOUT[1]'][quantity] += .5
                with self.assertRaisesRegex(sweep.CaseRefusal, r'DOUT\[1\] '+quantity):
                    replay._compare_fresh(contract, item, fresh)
        fresh = deepcopy(primary)
        fresh['evidence']['output_hold'] = rails(contract, 2)
        with self.assertRaisesRegex(replay.ReplayRefusal, 'DOUT held word'):
            replay._compare_fresh(contract, item, fresh)
        fresh = deepcopy(primary)
        fresh['evidence']['readback']['neighbor_readback'] = rails(contract, 2)
        with self.assertRaisesRegex(sweep.CaseRefusal, 'neighbor_readback'):
            replay._compare_fresh(contract, item, fresh)
        with self.assertRaisesRegex(replay.ReplayRefusal, r'DOUT\[[01]\] delay_ps.*installed min entry'):
            replay._compare_fresh(contract, item, primary)

    def test_signed_scalar_requires_both_views_and_signed_tolerance_is_strict(self):
        contract = load_contract()
        case = sweep.Case('replay', 'ss', pin='hold-pass', mode='on-grid')
        target = sweep.replay_target(contract, case)
        passed, evidence = measurement(contract, sweep.plan_for(contract, target, -8))
        primary = dict(passed=passed, evidence=evidence)
        for bounds, view in (((-.009, -.007), 'min'), ((-.007, -.009), 'max')):
            item = replay._Replay(case, target, {'offset_ps': -8}, primary, bounds)
            with self.assertRaisesRegex(replay.ReplayRefusal, view+' signed scalar'):
                replay._compare_fresh(contract, item, primary)
        item.bounds = (-.008, -.008)
        self.assertEqual(replay._compare_fresh(contract, item, primary), {'offset_ps': 0})
        rounded = dict(primary, evidence=dict(evidence, offset_ps=-7.99999999999909))
        self.assertAlmostEqual(replay._compare_fresh(contract, item, rounded)['offset_ps'], 0.)
        primary['evidence']['offset_ps'] = 0.
        fresh = dict(primary, evidence=dict(primary['evidence'], offset_ps=.05))
        with self.assertRaisesRegex(sweep.CaseRefusal, 'signed offset differs'):
            replay._compare_fresh(contract, item, fresh)

    def test_between_grid_uses_all_four_installed_points(self):
        contract = load_contract()
        case = sweep.Case('replay', 'tt', pin='read', mode='between-grid')
        target = sweep.replay_target(contract, case)
        points = replay._read_points(target, False)
        self.assertEqual(points, ((20, 2), (20, 4), (40, 2), (40, 4)))
        pin, quantity = 'DOUT[1]', 'delay_ps'
        records = [fixture(contract, 'tt', view) for view in ('min', 'max')]
        arc = Arc(pin, 'CLK', 'rising_edge', 'CS & !WE')
        entries = {}
        for point, low, high in zip(points, (8, 5, 7, 6), (10, 11, 13, 9), strict=True):
            for record, value in zip(records, (low, high), strict=True):
                table = [list(row) for row in record.tables[arc]['cell_rise']]
                table[sweep.GRID.slews_ps.index(point[0])][sweep.GRID.loads_ff.index(point[1])] = value/1000
                record.tables[arc]['cell_rise'] = table
            entries['tt', pin, 'rise', *point, quantity] = dict(earliest={'value': low}, latest={'value': high})
        read = dict(case=asdict(target), evidence=dict(timing={pin: dict(edge='rise', delay_ps=9, transition_ps=11)}))
        for slew, load in points:
            i, j = sweep.GRID.slews_ps.index(slew), sweep.GRID.loads_ff.index(load)
            entries['tt', pin, 'rise', slew, load, 'transition_ps'] = {
                side: {'value': record.tables[arc]['rise_transition'][i][j]*1000}
                for side, record in zip(('earliest', 'latest'), records, strict=True)}
        self.assertEqual(replay._propagation(records, contract, read, entries, points)[pin, quantity], (5, 13))

    def test_installed_record_cannot_substitute_another_history_inside_the_envelope(self):
        contract = load_contract()
        cases = [sweep.Case('read', 'tt', history=history) for history in (0, 1)]
        rows = [dict(case=asdict(case), piece='primary-'+str(case.history),
                     evidence=measurement(contract, sweep.plan_for(contract, case))[1])
                for case in cases]
        propagation = replay._index_propagation(summarize(rows, contract)['propagation'], 'collection')
        published = deepcopy(propagation)
        point, bound = next(iter(published.items()))
        self.assertNotEqual(bound['earliest']['case']['history'], bound['latest']['case']['history'])
        bound['earliest'] = bound['latest']
        shards = sweep.inventory(contract)
        shards['read-tt'] = cases
        receipts = Mock(contract=contract, shards=shards)
        receipts.case.side_effect = lambda name, case: rows[case.history]
        sources = {'collection': propagation, 'installed record': published}
        with self.assertRaisesRegex(replay.ReplayRefusal, 'installed record.*bound differs.*claimed case'):
            replay._read_bounds(receipts, sources, 'tt', [(20, 2)])

        point, bound = next(iter(propagation.items()))
        with_phase = dict(propagation)
        with_phase[point] = dict(bound, earliest=dict(bound['earliest'], phase='target'))
        with self.assertRaisesRegex(replay.ReplayRefusal, "expected phase None, claimed 'target'"):
            replay._read_bounds(receipts, {'installed record': with_phase}, 'tt', [(20, 2)])

    def test_multishard_read_bounds_refuse_invalid_shard_sets_and_changed_neighbors(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        shards = sweep.inventory(contract)
        points = {(20, 2)}
        selected = [(name, case) for name, members in shards.items()
                    if name == 'read-ss' or name.startswith('read-ss-')
                    for case in members if (case.clock_ps, case.load_ff) in points]
        rows = {(name, case): dict(case=asdict(case), piece=case.label,
                                   evidence=measurement(contract, sweep.plan_for(contract, case))[1])
                for name, case in selected}
        first = next(iter(rows.values()))
        pin, timing = next(iter(first['evidence']['timing'].items()))
        key = next(key for key, row in rows.items() if key[0] == 'read-ss-r2-bank'
                   and row['evidence']['timing'][pin]['neighbor_edge'] == timing['edge'])
        rows[key]['evidence']['timing'][pin]['neighbor_delay_ps'] = 1
        propagation = replay._index_propagation(summarize(rows.values(), contract)['propagation'], 'collection')
        point = 'ss', pin, timing['edge'], 20, 2, 'delay_ps'
        bound = propagation[point]
        winner = bound['earliest']
        self.assertEqual((winner['phase'], winner['piece']), ('neighbor', rows[key]['piece']))
        receipts = SimpleNamespace(contract=contract, shards=shards,
                                   case=Mock(side_effect=lambda name, case: rows[name, case]))
        sources = {'collection': propagation}
        read_rows = replay._read_bounds(receipts, sources, 'ss', points)
        self.assertEqual(read_rows, list(rows.values()))
        self.assertEqual([call.args for call in receipts.case.call_args_list], selected)
        controls = replay._controls(read_rows, propagation, contract)
        self.assertEqual([control['control'] for control in controls], ['corrupted sample', 'substituted history'])
        self.assertIn(winner['piece'], controls[1]['refusal'])

        for name in ('read-ss-r2-bank', 'read-ss'):
            with self.subTest(shard=name):
                receipts.shards = {key: members for key, members in shards.items() if key != name}
                with self.assertRaisesRegex(replay.ReplayRefusal, f'Missing replay read shard {name}'):
                    replay._read_bounds(receipts, sources, 'ss', points)
        extra = 'read-ss-extra'
        duplicate = selected[0][1]
        rows[extra, duplicate] = first
        receipts.shards = {**shards, extra: [duplicate]}
        with self.assertRaisesRegex(replay.ReplayRefusal, f'Unexpected replay read shard {extra}'):
            replay._read_bounds(receipts, sources, 'ss', points)
        receipts.shards = shards
        changes = (
            (dict(winner, phase='target'), "expected phase 'neighbor', claimed 'target'"),
            (dict(winner, phase='unknown'), "expected phase 'neighbor', claimed 'unknown'"),
            ({name: value for name, value in winner.items() if name != 'phase'}, 'claimed None'),
            (dict(winner, piece=first['piece']), 'bound differs.*claimed case'),
        )
        for changed, message in changes:
            with self.subTest(control=message):
                tampered = dict(propagation)
                tampered[point] = dict(bound, earliest=changed)
                with self.assertRaisesRegex(replay.ReplayRefusal, message):
                    replay._read_bounds(receipts, {'collection': tampered}, 'ss', points)


class SyntheticReplayTests(unittest.TestCase):
    @staticmethod
    def trials(count):
        return tuple(SimpleNamespace(saved={'piece': index}, target=SimpleNamespace(kind='read'))
                     for index in range(count))

    def test_replay_pool_takes_idle_grants_without_reordering_results(self):
        run = Path(self.enterContext(TemporaryDirectory()))
        grant = run/'grant.json'
        trials = self.trials(12)
        self.enterContext(patch.dict(os.environ, {'ZPDK45_JOBS': '2', ELASTIC_SLOTS_ENV: str(grant)}))
        _write_slot_grant(grant, 2, 12)
        ready = Condition()
        release = [Event() for _ in trials]
        active = set()
        grants = [2, 6, 12]
        observed = []

        def execute(run, contract, inputs, binary, item):
            index = item.saved['piece']
            with ready:
                active.add(index)
                ready.notify_all()
            if not release[index].wait(5):
                raise AssertionError(f'Replay {index} was never released')
            with ready:
                active.remove(index)
            return dict(piece=index, differences_ps={})

        def poll(futures, *, timeout, return_when):
            self.assertEqual(timeout, 0.5)
            if grants:
                slots = grants.pop(0)
                self.assertEqual(len(futures), slots)
                with ready:
                    self.assertTrue(ready.wait_for(lambda: len(active) == slots, timeout=5))
                observed.append(slots)
                if grants:
                    done, pending = wait(futures, timeout=timeout, return_when=return_when)
                    self.assertFalse(done)
                    _write_slot_grant(grant, grants[0], 12)
                    return done, pending
                release[-1].set()
                done, pending = wait(futures, timeout=5, return_when=return_when)
                self.assertEqual(len(done), 1)
                return done, pending
            else:
                for event in release:
                    event.set()
            return wait(futures, timeout=timeout, return_when=return_when)

        try:
            with (patch.object(replay, '_run_fresh', side_effect=execute),
                  patch.object(replay, 'wait', side_effect=poll)):
                result = replay._execute_replays(run, None, trials, None, 'synthetic', 'binary', [])
        finally:
            for event in release:
                event.set()
        observations = json.loads((run/'observations.json').read_text())
        self.assertEqual(observed, [2, 6, 12])
        self.assertEqual(result['replay_process_budget'], 12)
        self.assertEqual(observations['replay_initial_process_budget'], 2)
        self.assertEqual(observations['replay_peak_in_flight'], 12)
        self.assertEqual([case['piece'] for case in observations['cases']], list(range(12)))

    def test_failed_replay_settles_live_trials_and_leaves_pending_trials_unsubmitted(self):
        with patch.dict(os.environ, ZPDK45_JOBS='2'):
            os.environ.pop(ELASTIC_SLOTS_ENV, None)
            for error_type in (replay.ReplayRefusal, replay.ReplaySimulationError):
                with self.subTest(error=error_type), TemporaryDirectory() as directory:
                    error = error_type('synthetic replay failure')
                    started = Barrier(2, timeout=5)
                    finish_other = Event()
                    settled = Event()

                    def execute(run, contract, inputs, binary, item):
                        started.wait()
                        if item.saved['piece'] == 0:
                            raise error
                        self.assertTrue(finish_other.wait(5))
                        settled.set()

                    def finish_failure(futures, *, timeout, return_when):
                        done, pending = wait(futures, timeout=5, return_when=return_when)
                        finish_other.set()
                        return done, pending

                    with (patch.object(replay, '_run_fresh', side_effect=execute) as simulate,
                          patch.object(replay, 'wait', side_effect=finish_failure)):
                        with self.assertRaises(error_type) as caught:
                            replay._execute_replays(Path(directory), None, self.trials(8), None, '', '', [])
                    self.assertIs(caught.exception, error)
                    self.assertEqual(simulate.call_count, 2)
                    self.assertTrue(settled.is_set())
                    self.assertFalse((Path(directory)/'observations.json').exists())

    def test_failure_after_wait_snapshot_blocks_submissions_under_a_new_grant(self):
        run = Path(self.enterContext(TemporaryDirectory()))
        grant = run/'grant.json'
        self.enterContext(patch.dict(os.environ, {'ZPDK45_JOBS': '5', ELASTIC_SLOTS_ENV: str(grant)}))
        _write_slot_grant(grant, 5, 10)
        error = replay.ReplayRefusal('replay failed after completion snapshot')
        finish_first, fail_second, finish_others = Event(), Event(), Event()
        futures_by_trial = {}
        submitted_after_failure = []
        submit = replay.ThreadPoolExecutor.submit

        def record_submission(pool, fn, item):
            index = item.saved['piece']
            second = futures_by_trial.get(1)
            if second is not None and second.done():
                submitted_after_failure.append(index)
            future = futures_by_trial[index] = submit(pool, fn, item)
            return future

        def execute(run, contract, inputs, binary, item):
            index = item.saved['piece']
            release = {0: finish_first, 1: fail_second}.get(index, finish_others)
            self.assertTrue(release.wait(5))
            if index == 1:
                raise error
            return dict(piece=index, differences_ps={})

        def poll(futures, *, timeout, return_when):
            if finish_first.is_set():
                return wait(futures, timeout=timeout, return_when=return_when)
            try:
                finish_first.set()
                done, pending = wait(futures, timeout=5, return_when=return_when)
                self.assertEqual(done, {futures_by_trial[0]})
                fail_second.set()
                self.assertIs(futures_by_trial[1].exception(timeout=5), error)
                _write_slot_grant(grant, 10, 10)
                return done, pending
            finally:
                fail_second.set()
                finish_others.set()

        with (patch.object(replay, '_run_fresh', side_effect=execute),
              patch.object(replay.ThreadPoolExecutor, 'submit', autospec=True, side_effect=record_submission),
              patch.object(replay, 'wait', side_effect=poll), self.assertRaises(replay.ReplayRefusal) as caught):
            replay._execute_replays(run, None, self.trials(12), None, '', '', [])
        self.assertIs(caught.exception, error)
        self.assertEqual(submitted_after_failure, [])
        self.assertEqual(list(futures_by_trial), list(range(5)))
        self.assertTrue(all(future.done() for future in futures_by_trial.values()))
        self.assertFalse((run/'observations.json').exists())
    def test_prepare_member_release_replay_with_neighbor_winners(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        shards = sweep.inventory(contract)
        owners = {case: name for name, cases in shards.items() for case in cases}
        inputs = {corner: MemberInputs(b'circuit', b'layout', b'loads', b'model', b'grid', b'tool', b'numbering')
                  for corner in sweep.CORNERS_ORDER}

        def trial(case, offset=None, independent=False):
            plan, deck, _ = sweep.probe_plan(contract, case, offset, independent=independent)
            identity = sweep.digest(sweep.canonical(piece_key(contract, plan, inputs[case.corner], deck)))
            return plan, identity

        def bracket_offsets(case):
            high = 12 if case.kind == 'setup' else -8
            return high - .5, high

        grid, primary, replays, pieces = [], {}, [], {}
        for case in grid_cases(contract, shards):
            if case.kind == 'read':
                plan, identity = trial(case)
                _, evidence = measurement(contract, plan)
                if owners[case] == 'read-tt-r2-bank':
                    for bit in evidence['timing'].values():
                        bit['neighbor_delay_ps'] = 1
                row = dict(case=asdict(case), piece=identity, evidence=evidence)
                identities = [identity]
            else:
                low, high = bracket_offsets(case)
                identities = [trial(case, offset)[1] for offset in (low, high)]
                row = dict(case=asdict(case), fail_ps=low, pass_ps=high,
                           fail_piece=identities[0], pass_piece=identities[1])
            grid.append(compact_grid_row(row))
            pieces.setdefault(owners[case], []).extend(identities)

        for corner in sweep.CORNERS_ORDER:
            for case in shards[f'replay-{corner}']:
                target = sweep.replay_target(contract, case)
                offset, endpoints = None, None
                if target.kind != 'read':
                    low, high = bracket_offsets(target)
                    endpoints = dict(fail_ps=low, pass_ps=high, fail_piece=trial(target, low)[1],
                                     pass_piece=trial(target, high)[1])
                    offset = low if case.pin.endswith('-fail') else high
                plan, identity = trial(target, offset)
                passed, evidence = measurement(contract, plan)
                primary[identity] = dict(passed=passed, evidence=evidence,
                                         evidence_sha256=sweep.digest(sweep.canonical(evidence)))
                replays.append(dict(case=asdict(case), primary_case=asdict(target), primary_piece=identity,
                                    piece=trial(target, offset, independent=True)[1], offset_ps=offset,
                                    primary_endpoints=endpoints, passed=passed))

        bounds = summarize([row for row in grid if row['case']['kind'] == 'read'], contract)['propagation']
        installed = measurements_with_bounds(contract, bounds)
        record = dict(replay_reference=dict(grid=list(reversed(grid)), primary=primary, numbering={}),
                      cases=dict(replays=replays), inputs=sweep.freeze(contract, inputs, shards)['inputs'],
                      shards=[dict(name=name, pieces={'binary': ids}) for name, ids in pieces.items()],
                      bounds=dict(propagation=bounds))
        with patch.object(replay, '_read_pairs', return_value=installed):
            trials, controls = replay.prepare_release_replay(contract, record, {}, shards)
        self.assertEqual(len(trials), 30)
        self.assertEqual(sum(trial.target.kind == 'read' for trial in trials), 6)
        self.assertIn("expected phase 'neighbor', claimed 'target'", controls[1]['refusal'])
        on_grid = {trial.case.corner: trial for trial in trials
                   if trial.target.kind == 'read' and trial.case.mode == 'on-grid'}
        self.assertEqual(set(on_grid), set(sweep.CORNERS_ORDER))
        tt = on_grid['tt']
        pin = 'DOUT[0]'
        delay = tt.primary['evidence']['timing'][pin]['delay_ps']
        self.assertEqual(tt.bounds[pin, 'delay_ps'][0], 1)
        self.assertGreater(delay - tt.bounds[pin, 'delay_ps'][0], .5)
        for corner, read in on_grid.items():
            with self.subTest(corner=corner):
                differences = replay._compare_fresh(contract, read, deepcopy(read.primary))
                self.assertEqual(differences['delay_ps'], 0)
                self.assertEqual(set(differences.values()), {0})

        fresh = deepcopy(tt.primary)
        fresh['evidence']['timing'][pin]['delay_ps'] += .5
        with self.assertRaisesRegex(sweep.CaseRefusal, r'DOUT\[0\] delay_ps differs by 0\.5 ps'):
            replay._compare_fresh(contract, tt, fresh)

        read = next(trial for trial in trials if trial.target.kind == 'read' and trial.case.mode == 'between-grid')
        differences = replay._compare_fresh(contract, read, read.primary)
        self.assertEqual(differences['neighbor_delay_ps'], 0)
        self.assertEqual(differences['neighbor_transition_ps'], 0)

    def test_relocated_pair_handoff_receipts_and_30_fresh_decks(self):
        contract = load_contract()
        shards = sweep.inventory(contract)
        inputs = {corner: Inputs(*(f'synthetic {name}'.encode() for name in ('circuit', 'layout', 'loads')),
                                 f'synthetic {corner} model'.encode(), b'grid', b'tool')
                  for corner in sweep.CORNERS_ORDER}
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        base = Path(self.enterContext(TemporaryDirectory(prefix='synthetic-sram-replay-', dir=build)))
        binary_path = base/'ngspice'
        binary_path.write_bytes(b'synthetic simulator')
        binary = sweep.digest(binary_path.read_bytes())
        frozen = sweep.freeze(contract, inputs, shards)
        frozen_path = base/'freeze.json'
        write_json(frozen_path, frozen)
        collection_path = base/'collection.json'
        rows = []
        for name, cases in shards.items():
            store = None
            for case in cases:
                wanted = (case.kind == 'replay'
                          or case.kind == 'read' and (case.clock_ps, case.load_ff) in
                          {(160, 4), (20, 2), (20, 4), (40, 2), (40, 4)}
                          or case.kind in ('setup', 'hold') and case.pin == 'DIN[1]'
                          and case.history == case.row == 0 and case.direction == 'rise'
                          and case.clock_ps == case.data_ps in (2, 20))
                if wanted and store is None:
                    store = SyntheticShard(base/name, contract, inputs, frozen, binary)
                rows.append(store.case(case) if wanted else dict(case=asdict(case)))
        bound_rows = [row for row in rows if 'piece' in row and row['case']['kind'] == 'read']
        propagation = summarize(bound_rows, contract)['propagation']
        replay_labels = [case.label for name in shards if name.startswith('replay-') for case in shards[name]]
        write_json(collection_path, dict(complete=True, expected_cases=len(rows), completed_cases=len(rows),
                                         missing=[], refused=[], samples=rows, bounds=dict(propagation=propagation),
                                         verified_replay_bounds=replay_labels))
        original = base/'kit'
        kit_with_bounds(original, contract, propagation, frozen_path, collection_path)
        kit = copytree(original, base/'relocated kit')
        work = base/'results'
        paths = (work, kit, frozen_path, collection_path)
        with self.assertRaisesRegex(ValueError, 'expected measured provenance'):
            replay.qualify_replay(*paths)
        with patch.object(replay, 'read_release_pairs', side_effect=lambda directory, contract: read_release_pairs(
                directory, contract, provenance=SYNTHETIC)):
            for path, name in ((frozen_path, 'freeze'), (collection_path, 'collection')):
                raw = path.read_bytes()
                path.write_bytes(raw+b' ')
                with self.assertRaisesRegex(replay.ReplayRefusal, name+' SHA-256'):
                    replay.qualify_replay(*paths)
                path.write_bytes(raw)

            def simulate(directory, name, *, timeout, mode, case, omp_thread_limit):
                stimulus = sweep.read_json(directory/'stimulus.json')
                candidate = next(row for row in rows if row['case']['kind'] == 'replay'
                                 and Path(directory).name.startswith(
                                     f'{row["case"]["corner"]}-{row["case"]["mode"]}-{row["case"]["pin"]}-'))
                target = sweep.Case(**candidate['primary_case'])
                plan, deck, _ = sweep.probe_plan(contract, target, candidate['offset_ps'], independent=True)
                self.assertEqual(stimulus, asdict(plan))
                self.assertEqual((directory/name).read_text(), deck)
                self.assertEqual((directory/'circuit.cdl').read_bytes(), inputs[target.corner].circuit)
                self.assertEqual((directory/sweep.MODEL_FILES[target.corner]).read_bytes(), inputs[target.corner].model)
                self.assertFalse((directory/'spice.log').exists())
                self.assertEqual(timeout, sweep.REPLAY_TIMEOUT_S)
                self.assertEqual(mode, 'installed-replay')
                self.assertIn(candidate['case']['pin'], case)
                self.assertEqual(omp_thread_limit, 1)
                spice_log(directory, contract, plan, fresh=True)

            with (patch.object(replay, 'handoff', return_value=inputs),
                  patch.object(replay, 'executable', return_value=str(binary_path)),
                  patch.object(replay, 'ngspice_version', return_value='synthetic'),
                  patch.object(sweep, 'measure', side_effect=synthetic_measure),
                  patch.object(replay, 'ngspice', side_effect=simulate) as simulator):
                row = next(row for row in bound_rows if row['case']['corner'] == 'tt')
                piece = base/'read-tt'/'pieces'/row['piece']
                resources = piece/'resources.json'
                write_json(resources, dict(exit_status=1))
                with self.assertRaisesRegex(replay.ReplayRefusal, row['piece']+'.*expected ngspice exit status 0'):
                    replay.qualify_replay(*paths)
                write_json(resources, dict(exit_status=0))

                bench = piece/'bench.cir'
                raw = bench.read_bytes()
                bench.write_bytes(raw+b'* changed deck\n')
                with self.assertRaisesRegex(replay.ReplayRefusal, row['piece']+'.*Stale deck'):
                    replay.qualify_replay(*paths)
                bench.write_bytes(raw)

                path = piece/'piece.json'
                raw = path.read_bytes()
                receipt = sweep.read_json(path)
                write_json(path, dict(receipt, ngspice_binary_sha256='0'*64))
                with self.assertRaisesRegex(replay.ReplayRefusal, row['piece']+'.*without matching core qualification'):
                    replay.qualify_replay(*paths)
                path.write_bytes(raw)
                simulator.assert_not_called()

                result = replay.qualify_replay(*paths)
        self.assertEqual(result['counts'], dict(replay_decks=30, replay_read_decks=6,
                                                replay_write_decks=24, replay_controls=2))
        self.assertEqual(simulator.call_count, 30)
        logs = list(work.glob('replay-*/*/spice.log'))
        self.assertEqual(len(logs), 30)
        self.assertEqual(len({call.args[0] for call in simulator.call_args_list}), 30)
        self.assertEqual(len({sweep.read_json(log.parent/'piece.json')['id'] for log in logs}), 30)
        observations, = work.glob('replay-*/observations.json')
        for row in sweep.read_json(observations)['cases']:
            if row['case']['pin'] == 'read' and row['case']['mode'] == 'on-grid':
                self.assertAlmostEqual(row['differences_ps']['delay_ps'], .125)
        for quantity in ('delay_ps', 'transition_ps', 'rail_crossing_ps', 'neighbor_rail_crossing_ps'):
            self.assertAlmostEqual(result['worst_abs_differences_ps'][quantity], .125)
        self.assertAlmostEqual(result['worst_abs_differences_ps']['installed_delay_ps'], .275)
        self.assertAlmostEqual(result['worst_abs_differences_ps']['installed_transition_ps'], .2)
        self.assertAlmostEqual(result['worst_abs_differences_ps']['offset_ps'], .01)
        corrupt, history = result['controls']
        self.assertRegex(corrupt['refusal'], r'tt/.*piece [0-9a-f]{64}.*DOUT\[[01]\] delay_ps')
        self.assertRegex(history['refusal'], r'tt DOUT\[[01]\].*delay_ps earliest.*claimed case read/tt/')
        print(corrupt['refusal'], history['refusal'], sep='\n')

    def test_simulation_failure_has_its_own_diagnostic(self):
        contract = load_contract()
        case = sweep.Case('replay', 'ff', pin='setup-fail', mode='on-grid')
        target = sweep.replay_target(contract, case)
        inp = Inputs(b'circuit', b'layout', b'loads', b'model', b'grid', b'tool')
        plan, deck, _ = sweep.probe_plan(contract, target, 11., independent=True)
        identity = sweep.digest(sweep.canonical(piece_key(contract, plan, inp, deck)))
        item = replay._Replay(case, target, {'offset_ps': 11., 'piece': identity}, {'id': 'primary-id'}, ())
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        work = Path(self.enterContext(TemporaryDirectory(prefix='replay-simulation-', dir=build)))
        with patch.object(replay, 'ngspice', side_effect=TimeoutError('synthetic timeout')):
            with self.assertRaisesRegex(replay.ReplaySimulationError,
                                        r'ff/.*DIN\[1\].*ngspice execution failed.*synthetic timeout'):
                replay._run_fresh(work, contract, {'ff': inp}, '1'*64, item)
