# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""SRAM family shard, stimulus and piece identities without simulation."""
from collections import Counter
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from io import StringIO
from itertools import combinations, product
from pathlib import Path
import shlex
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.sram.core.bench import operations
from checks.sram.timing.samples import summarize, verify_freeze
from generators.sram.contract import member_names, resolve_member
from generators.sram.core.layout import Core
from generators.sram.core.loads import Circuit
from generators.sram.timing import sweep
from generators.sram.timing.pieces import Inputs, MemberInputs, make_piece, verify_piece
from generators.sram.timing.replay_evidence import grid_cases
from generators.sram.timing.stimulus import (
    READBACK_OPEN_PS, Waveform, observed_pins, pin_waves, table_read_timing, validate_evidence, word_bits,
)
from tests.test_sram_pilot import level
from tests.test_sram_sweep import write_probe_evidence


def encoded_inventory(shards):
    return sweep.canonical([[name, [asdict(case) for case in cases]] for name, cases in shards.items()])


def read_evidence(contract, plan):
    pins = contract.port_bits['DOUT']
    adjacent = word_bits(pins, plan.neighbor_data)

    def bounds(word):
        return {pin: [float(bit)] * 2 for pin, bit in word_bits(pins, word).items()}

    timing = {}
    for pin, bit in word_bits(pins, plan.after).items():
        toggles = adjacent[pin] != bit
        timing[pin] = dict(edge='rise' if bit else 'fall', delay_ps=100., transition_ps=20.,
                           rail_crossing_ps=130., neighbor_rail_crossing_ps=130. if toggles else None)
        if contract.data['version'] != 1:
            timing[pin].update(neighbor_edge=('rise' if adjacent[pin] else 'fall') if toggles else None,
                               neighbor_delay_ps=100. if toggles else None,
                               neighbor_transition_ps=20. if toggles else None)
    return dict(readback=dict(pre_read_and_write_hold=bounds(plan.before), readback=bounds(plan.after),
                              neighbor_readback=bounds(plan.neighbor_data)), timing=timing)


def qualified_core(root, contract):
    """A synthetic RC graph and digital trace with the routed handoff file structure."""
    root.mkdir()
    circuit = Circuit(Core(contract))
    networks = {}
    for name, points in circuit.points.items():
        if name not in ('VDD', 'VSS'):
            ports = {pin: index for index, pin in enumerate(points)}
            anchor = ports[name]
            networks[name] = dict(ports=ports, edges=[[anchor, n, 1] for n in ports.values() if n != anchor],
                                  caps_ff=[[anchor, 1]])
    loaded, aliases = circuit.loaded(networks)
    (root/'loaded.spice').write_text(loaded)
    sweep.atomic_json(root/'port-nodes.json', aliases)
    sweep.atomic_json(root/'nominal-rc.json', networks)
    (root/'core.cdl').write_text(loaded)
    (root/'core.gds').write_bytes(b'test layout')
    files = ('core.cdl', 'core.gds', 'loaded.spice', 'port-nodes.json')
    comparisons = {'present': True}
    sweep.atomic_json(root/'loads.json', dict(contract_sha256=contract.sha256, qualification=comparisons,
        lumped_wire_checks=comparisons, files={name: sweep.digest((root/name).read_bytes()) for name in files}))

    words, bits = contract.data['words'], contract.data['bits_per_word']
    trace, memory = [], {}
    for op in operations(words, bits, extended=True):
        mode = ('write' if op.writing else 'read') if op.selected else 'idle'
        row = dict(mode=mode, address=op.address, data=op.data, writing=op.writing, errors=[])
        if mode == 'write':
            memory[op.address] = op.data
        elif mode == 'read':
            row['measured_dout'] = [memory[op.address] >> bit & 1 for bit in reversed(range(bits))]
        trace.append(row)
    sweep.atomic_json(root/'stimulus.json', dict(contract_sha256=contract.sha256))
    traces = {}
    for corner, (vdd, temp, _) in sweep.CORNERS.items():
        sweep.atomic_json(root/f'{corner}-trace.json', trace)
        traces[corner] = dict(cycles=len(trace), reads=sum(row['mode'] == 'read' for row in trace),
                              failed_cycles=0, vdd=vdd, temperature_c=temp)
    exports = ('stimulus.json', *(f'{corner}-trace.json' for corner in sweep.CORNERS_ORDER))
    measurements = dict(contract_sha256=contract.sha256, route_comparison=comparisons,
                        lumped_wire_checks=comparisons, corner_traces=traces,
                        export_sha256={name: sweep.digest((root/name).read_bytes()) for name in exports})
    qualification = root.with_suffix('.json')
    sweep.atomic_json(qualification, dict(status='pass', measurements=measurements, tool_versions={'ngspice': 'test'}))
    return qualification


class FamilyInventory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.legacy, *cls.members = map(resolve_member, member_names())

    def test_legacy_order_case_ids_and_initial_piece_keys_match_the_baseline(self):
        # Captured from the unchanged inventory with the synthetic inputs below.
        cases = {
            True: '69bdd146f3f6fe92613bc337eaa724e8d125082e4f9b72e4bfc0dbf95a84e46b',
            False: '72e690a731a4281ac72e64b56d457802674a790af9feb00304729369a5e33d62',
        }
        for split, expected in cases.items():
            shards = sweep.inventory(self.legacy, split=split)
            self.assertEqual((sum(map(len, shards.values())), len(shards)), (4680, 189 if split else 27))
            self.assertEqual(sweep.digest(encoded_inventory(shards)), expected)
        inputs = dict.fromkeys(sweep.CORNERS_ORDER, Inputs(b'circuit', b'layout', b'loads', b'model', b'grid', b'tool'))
        keys = []
        for shard in sweep.inventory(self.legacy).values():
            for case in shard:
                replay = case.kind == 'replay'
                target = sweep.replay_target(self.legacy, case) if replay else case
                offset = sweep.search_range(target)[0] if target.kind in ('setup', 'hold', 'clock') else None
                keys.append([case.label, sweep.probe_key(self.legacy, inputs, target, offset, replay)])
        self.assertEqual(sweep.digest(sweep.canonical(keys)),
                         '58ad797c1ff44744786f296df7f5419b356369e926d922dba1629b71cf0c798f')

    def test_freeze_sha256_matches_the_prechange_bytes_for_every_member(self):
        baseline = {
            'ZPDK45_SRAM_4X2': '5531d4852d1faf87b88b31597084308869421067590383a6bf97770869c1d1e3',
            'ZPDK45_SRAM_8X2': '89e304cf246cacfd3d42a42a1a24e0b1cd4b8524e4d693f611b657ed651ed525',
            'ZPDK45_SRAM_8X4': 'e034f353012ce0165c06e532e3591721d9d86e203964c09cef1ad11c897af44a',
        }
        inputs = Inputs(b'circuit', b'layout', b'loads', b'model', b'grid', b'tool')
        numbered = MemberInputs(**vars(inputs), numbering=b'numbering')
        for contract, fixture in zip((self.legacy, *self.members), (inputs, numbered, numbered), strict=True):
            master = contract.data['master']
            with self.subTest(master=master):
                by_corner = dict.fromkeys(sweep.CORNERS_ORDER, fixture)
                frozen = sweep.freeze(contract, by_corner, sweep.inventory(contract))
                self.assertEqual(sweep.digest(sweep.canonical(frozen)), baseline[master])

    def test_read_plans_refuse_unknown_modes_and_legacy_bank_mode(self):
        for contract, mode in ((self.legacy, 'bank'), (self.members[0], 'unknown')):
            with self.subTest(master=contract.data['master'], mode=mode):
                with self.assertRaisesRegex(ValueError, 'Unknown read mode'):
                    sweep.plan_for(contract, sweep.Case('read', 'ss', mode=mode))

    def test_following_read_evidence_refuses_each_corrupted_field(self):
        contract = self.members[0]
        case = sweep.Case('read', 'ss', row=2, mode='bank')
        pin = contract.port_bits['DOUT'][0]
        for history, field, value in (
            (0, 'neighbor_delay_ps', 'missing'),
            (0, 'neighbor_delay_ps', 130.),
            (0, 'neighbor_delay_ps', 0.),
            (0, 'neighbor_delay_ps', float('inf')),
            (0, 'neighbor_edge', 'fall'),
            (0, 'neighbor_transition_ps', 0.),
            (0, 'neighbor_transition_ps', float('nan')),
            (0, 'neighbor_transition_ps', READBACK_OPEN_PS + .5),
            (1, 'neighbor_delay_ps', 100.),
            (1, 'neighbor_edge', 'rise'),
            (1, 'neighbor_transition_ps', 20.),
            (1, 'neighbor_rail_crossing_ps', 130.),
        ):
            with self.subTest(history=history, field=field, value=value):
                plan = sweep.plan_for(contract, replace(case, history=history))
                evidence = read_evidence(contract, plan)
                self.assertTrue(validate_evidence(contract, plan, evidence))
                values = evidence['timing'][pin]
                if value == 'missing':
                    del values[field]
                else:
                    values[field] = value
                with self.assertRaisesRegex(ValueError, 'propagation timing'):
                    validate_evidence(contract, plan, evidence)

    def test_following_read_extended_measurements_and_non_toggling_bits(self):
        for contract in (self.legacy, *self.members):
            for history in (0, 1):
                with self.subTest(master=contract.data['master'], history=history):
                    case = sweep.Case('read', 'ss', history=history, load_ff=16)
                    plan = sweep.plan_for(contract, case)
                    period = plan.point.period_ps
                    waves = pin_waves(contract, plan)
                    pins = contract.port_bits['DOUT']
                    before, after, following = (word_bits(pins, word) for word in
                                                 (plan.before, plan.after, plan.neighbor_data))
                    for pin in pins:
                        waves[pin] = [(0, before[pin]), (5*period + 550, before[pin]), (5*period + 900, after[pin]),
                                      (6*period + 650, after[pin]), (6*period + 950, following[pin]),
                                      (plan.end_ps, following[pin])]
                    observed = observed_pins(contract, plan)
                    times = sorted({t for pin in observed for t, _ in waves[pin]})
                    wave = Waveform(times, {pin: [level(waves[pin], t) for t in times] for pin in observed})
                    extended = sweep.extended_read(contract, plan, wave)['timing']
                    table = table_read_timing(contract, plan, wave)['timing']
                    for pin in pins:
                        if contract is self.legacy:
                            self.assertEqual(set(extended[pin]), {'edge', 'delay_ps', 'transition_ps',
                                                                 'rail_crossing_ps', 'neighbor_rail_crossing_ps'})
                            self.assertEqual(set(table[pin]), {'edge', 'delay_ps', 'transition_ps'})
                            continue
                        for measured in (extended[pin], table[pin]):
                            if history:
                                self.assertIsNone(measured['neighbor_edge'])
                                self.assertIsNone(measured['neighbor_delay_ps'])
                                self.assertIsNone(measured['neighbor_transition_ps'])
                            else:
                                self.assertEqual(measured['neighbor_edge'], 'rise' if following[pin] else 'fall')
                                self.assertAlmostEqual(measured['neighbor_delay_ps'], 800.)
                                self.assertAlmostEqual(measured['neighbor_transition_ps'], 180.)
                    if contract is not self.legacy and history == 0:
                        original_edge = wave.edge

                        def delayed_crossing(pin, rising, start, stop):
                            crossing, slew = original_edge(pin, rising, start, stop)
                            return (stop if pin in pins and start == 6*period else crossing), slew

                        with patch.object(wave, 'edge', side_effect=delayed_crossing):
                            with self.assertRaisesRegex(ValueError, 'extended-cycle following-read'):
                                sweep.extended_read(contract, plan, wave)

    def test_following_read_updates_propagation_bounds_and_rejects_partial_samples(self):
        contract = self.members[0]
        for shift, bound in ((1.369, 'latest'), (-1.605, 'earliest')):
            with self.subTest(shift=shift):
                rows = []
                for word in (1, 2):
                    case = sweep.Case('read', 'ss', row=2, mode='bank', word=word)
                    evidence = read_evidence(contract, sweep.plan_for(contract, case))
                    if word == 2:
                        evidence['timing']['DOUT[0]'].update(neighbor_delay_ps=100. + shift,
                                                            neighbor_transition_ps=20. + shift)
                    rows.append(dict(case=asdict(case), piece=f'piece-{word}', evidence=evidence))
                for quantity, value in (('delay_ps', 100. + shift), ('transition_ps', 20. + shift)):
                    result = next(item for item in summarize(rows, contract)['propagation']
                                  if item['point'] == ('ss', 'DOUT[0]', 'rise', 20, 2, quantity))
                    self.assertEqual((result[bound]['value'], result[bound]['phase']), (value, 'neighbor'))
                    opposite = 'earliest' if bound == 'latest' else 'latest'
                    self.assertEqual(result[opposite]['phase'], 'target')
        for field, value in (('neighbor_edge', None), ('neighbor_delay_ps', None), ('neighbor_transition_ps', None),
                             ('neighbor_delay_ps', 0.), ('neighbor_transition_ps', -1.),
                             ('neighbor_transition_ps', float('inf')), ('neighbor_edge', 'steady')):
            with self.subTest(field=field, value=value):
                evidence = read_evidence(contract, sweep.plan_for(contract, case))
                evidence['timing']['DOUT[0]'][field] = value
                with self.assertRaisesRegex(ValueError, 'following-read propagation sample'):
                    summarize([dict(case=asdict(case), piece='test', evidence=evidence)], contract)

    def test_independent_replay_enforces_following_read_tolerances(self):
        contract = self.members[0]
        case = sweep.Case('read', 'ss', row=2, mode='bank', clock_ps=2, data_ps=2, load_ff=.25)
        plan, deck, _ = sweep.probe_plan(contract, case, None, independent=True)
        for history in (0, 1):
            _, rendered, _ = sweep.probe_plan(contract, replace(case, history=history), None, independent=True)
            for measure in ('ndelay', 'nslew'):
                self.assertEqual(rendered.count(f'.meas tran {measure}'), 0 if history else 2)
        self.assertIn('.meas tran ndelay0 TRIG v(node0) VAL=0.45 RISE=1 TD=5750p', deck)
        primary = dict(passed=True, evidence=read_evidence(contract, plan))
        for field, actual in (('neighbor_delay_ps', 100.5), ('neighbor_transition_ps', 20.5),
                              ('neighbor_edge', 'fall'), ('neighbor_delay_ps', None)):
            with self.subTest(field=field, actual=actual):
                replay = dict(passed=True, evidence=read_evidence(contract, plan))
                sweep.compare_replay(contract, primary, replay)
                replay['evidence']['timing']['DOUT[1]'][field] = actual
                with self.assertRaisesRegex(sweep.CaseRefusal, field):
                    sweep.compare_replay(contract, primary, replay)

    def test_family_inventory_counts_and_shards_are_deterministic_and_disjoint(self):
        for contract, total, groups, checks, cap, standby in zip(
                self.members, (9318, 9918), (255, 279), (1320, 1560), (336, 420), (12, 48), strict=True):
            with self.subTest(master=contract.data['master']):
                shards = sweep.inventory(contract)
                cases = [case for shard in shards.values() for case in shard]
                self.assertEqual((len(cases), len(shards), len({case.label for case in cases})), (total, groups, total))
                self.assertEqual(Counter(case.kind for case in cases),
                                 dict(read=5292, setup=checks, hold=checks, clock=1008, capacitance=cap,
                                      standby=standby, replay=30))
                self.assertEqual(encoded_inventory(shards), encoded_inventory(sweep.inventory(contract)))
                old = sweep.inventory(contract, split=False)
                parents = sweep.shard_parents(contract, shards, old)
                self.assertEqual(len(old), 27)
                for parent, members in old.items():
                    self.assertCountEqual(members, [case for name, group in shards.items() if parents[name] == parent
                                                    for case in group])
                for name, group in shards.items():
                    if name.startswith('write-'):
                        self.assertEqual(len(group), 20)
                        self.assertEqual(len({(c.corner, c.row, c.history, c.pin, c.mode) for c in group}), 1)
                    if name.startswith('clock-'):
                        self.assertEqual(len(group), 14)
                        self.assertEqual(len({(c.corner, c.row, c.pin, c.mode) for c in group}), 1)
                self.assertTrue(set(grid_cases(contract, shards)) <= set(cases))
                for corner in ('tt', 'ss', 'ff'):
                    for case in shards[f'replay-{corner}']:
                        target = sweep.replay_target(contract, case)
                        self.assertEqual(target.row, 7 if case.pin == 'read' else 0)
                        self.assertEqual(target.pin, '' if case.pin == 'read' else contract.port_bits['DIN'][0])
                        self.assertEqual(target in cases, case.mode == 'on-grid')

    def test_read_clock_capacitance_and_standby_plans_follow_the_selected_shape(self):
        slews = (2, 5, 10, 20, 40, 80, 160)
        loads = (.25, .5, 1, 2, 4, 8, 16)
        for contract, patterns in zip(self.members, ((1, 2), (5, 10)), strict=True):
            shards = sweep.inventory(contract)
            pins = contract.port_bits['DOUT']
            mask = (1 << len(pins)) - 1
            for corner in ('tt', 'ss', 'ff'):
                reads = shards[f'read-{corner}']
                self.assertEqual({(c.clock_ps, c.load_ff, c.row, c.history, c.word) for c in reads},
                                 set(product(slews, loads, (0, 7), (0, 1), patterns)))
                for case in reads:
                    plan = sweep.plan_for(contract, case)
                    self.assertEqual((plan.address, plan.neighbor), (case.row, 1 if case.row == 0 else 6))
                    self.assertEqual(plan.before ^ plan.after, mask)
                    self.assertEqual(plan.point.period_ps, 2000 if case.load_ff in (8, 16) else 1000)
                    self.assertCountEqual(observed_pins(contract, plan), ('CLK', *pins))
                grid_reads = {case for case in grid_cases(contract, shards)
                              if case.kind == 'read' and case.corner == corner}
                for mode, rows in (('', range(1, 7)), ('bank', range(8))):
                    for row in rows:
                        name = f'read-{corner}-r{row}-{mode or "adj"}'
                        added = shards[name]
                        walking = 1 << (row % len(pins))
                        words = (walking, mask ^ walking) if mode else patterns
                        expected = [
                            sweep.Case('read', corner, row, mode=mode, clock_ps=slew, data_ps=slew,
                                       load_ff=load, word=word)
                            for load, slew, word in product(loads, slews, words)
                        ]
                        self.assertEqual(added, expected)
                        self.assertEqual(grid_reads.intersection(added),
                                         {case for case in added if (case.clock_ps, case.load_ff)
                                          in {(160, 4), (20, 2), (20, 4), (40, 2), (40, 4)}})
                        for case in added:
                            plan = sweep.plan_for(contract, case)
                            self.assertEqual(plan.neighbor, row ^ (4 if mode else 1))
                            self.assertEqual((plan.before, plan.after, plan.neighbor_data),
                                             (case.word ^ mask, case.word, case.word ^ mask))
                highest = reads[-1]
                plan = sweep.plan_for(contract, highest)
                _, deck, _ = sweep.probe_plan(contract, highest, None)
                self.assertEqual([line.split()[-1] for line in deck.splitlines() if line.startswith('Cload')],
                                 ['16f'] * len(pins))
                row = dict(case=asdict(highest), piece='test', evidence=read_evidence(contract, plan))
                self.assertTrue(all(bound['beyond_maximum_load']
                                    for bound in summarize([row], contract)['propagation']))
                clocks = [case for name, cases in shards.items() if name.startswith(f'clock-{corner}-')
                          for case in cases]
                self.assertEqual({(c.row, c.history, c.pin, c.mode, c.clock_ps, c.load_ff) for c in clocks},
                    set(product((0, 7), (0, 1), contract.data['timing']['clock_limits'],
                                ('read/read', 'read/write', 'write/read', 'write/write'), slews, (4,))))
                for case in clocks:
                    plan = sweep.plan_for(contract, case, sweep.clock_range(case)[-1])
                    self.assertEqual((plan.cycles()[0][2], plan.cycles()[1][2]), patterns[::1 - 2 * case.history])
                power = shards[f'power-{corner}']
                inputs = ('CLK', 'CS', 'WE', *contract.port_bits['A'], *contract.port_bits['DIN'])
                self.assertEqual({(c.pin, c.direction, c.data_ps) for c in power if c.kind == 'capacitance'},
                                 set(product(inputs, ('rise', 'fall'), slews)))
                standby = [c for c in power if c.kind == 'standby']
                self.assertEqual([c.word for c in standby], list(range(mask + 1)))
                for case in standby:
                    plan = sweep.plan_for(contract, case)
                    self.assertEqual(plan.cycles(), tuple(('write', row, case.word) for row in range(8)))
                    self.assertTrue(all(t < plan.idle_start_ps or level == 0
                                        for t, level in sweep.power_waves(contract, plan)['CLK']))

    def test_every_constraint_switches_one_pin_and_has_distinguishable_legal_reads(self):
        offset = -17.
        for contract in self.members:
            for shard in sweep.inventory(contract).values():
                for case in shard:
                    if case.kind not in ('setup', 'hold'):
                        continue
                    plan = sweep.plan_for(contract, case, offset)
                    vectors = [sweep.vector(contract, plan.operation(level)) for level in range(2)]
                    self.assertEqual({pin for pin in vectors[0] if vectors[0][pin] != vectors[1][pin]}, {case.pin})
                    self.assertEqual([vector[case.pin] for vector in vectors], [0, 1])
                    self.assertNotEqual(plan.expected(0), plan.expected(1))
                    self.assertNotIn(plan.prime_word, (plan.before, plan.after))
                    if plan.alternate not in (plan.address, plan.neighbor):
                        self.assertEqual(plan.neighbor_data, plan.prime_word)
                    else:
                        self.assertNotEqual(plan.neighbor_data, plan.prime_word)
                    self.assertNotIn(plan.prime_row, plan.followup)
                    if case.pin.startswith('A['):
                        index = int(case.pin[2:-1])
                        self.assertEqual(case.row ^ plan.alternate, 1 << index)
                        self.assertIn(plan.alternate, plan.followup)
                        self.assertNotIn(plan.initial[plan.alternate], (plan.before, plan.prime_word))
                    points = sweep.probe_waves(contract, plan)[case.pin]
                    center = plan.probe_cycle * plan.point.period_ps + (-offset if case.kind == 'setup' else offset)
                    crossing = [(v0, v1) for (t0, v0), (t1, v1) in zip(points, points[1:])
                                if v0 != v1 and abs((t0 + t1) / 2 - center) < 1e-8]
                    self.assertEqual(crossing, [(0, 1) if case.direction == 'rise' else (1, 0)])

    def test_third_row_writes_reject_a_double_write_into_the_physical_neighbor(self):
        offset = -17.
        for contract in self.members:
            with self.subTest(master=contract.data['master']):
                pins = contract.port_bits['DOUT']

                def bounds(word):
                    return {pin: [float(bit)] * 2 for pin, bit in word_bits(pins, word).items()}

                cases = [case for shard in sweep.inventory(contract).values() for case in shard
                         if case.kind in ('setup', 'hold') and case.mode == 'write'
                         and case.pin in ('A[1]', 'A[2]')]
                self.assertEqual(len(cases), 480)
                for case in cases:
                    plan = sweep.plan_for(contract, case, offset)
                    self.assertNotIn(plan.alternate, (plan.address, plan.neighbor))
                    self.assertNotEqual(plan.neighbor_data, plan.after, case.label)
                    neighbor_cycle = plan.probe_cycle + 1 + plan.followup.index(plan.neighbor)
                    for level in (0, 1):
                        readback = {str(cycle): bounds(word) for cycle, word in
                                    enumerate(plan.expected(level), plan.probe_cycle - 1)}
                        evidence = dict(readback=readback, output_hold=bounds(plan.prime_word), offset_ps=offset)
                        self.assertIs(sweep.probe_verdict(contract, plan, evidence), level == plan.sampled)
                        readback[str(neighbor_cycle)] = bounds(plan.after)
                        with self.assertRaisesRegex(ValueError, 'Wrong target, neighbor or sentinel readback'):
                            sweep.probe_verdict(contract, plan, evidence)

    def test_four_bit_address_reads_fail_conservatively_for_wrong_settled_words(self):
        contract = self.members[-1]
        for pin, word in product(('A[1]', 'A[2]'), (0b0000, 0b0001)):
            with self.subTest(pin=pin, word=word):
                case = sweep.Case('setup', 'tt', pin=pin, mode='read', direction='fall')
                plan = sweep.plan_for(contract, case, 10.)
                self.assertEqual((plan.expected(0)[1], plan.expected(1)[1]), (0b0101, 0b1010))
                words = [plan.prime_word, word, *plan.expected(0)[2:]]
                self.assertIs(sweep.probe_verdict(contract, plan, write_probe_evidence(contract, plan, words)), False)

    def test_member_address_and_select_reads_fail_conservatively_for_midrail_probe(self):
        for contract in self.members:
            for pin, mode in sweep.pin_modes(contract):
                if mode != 'read':
                    continue
                with self.subTest(master=contract.data['master'], pin=pin):
                    case = sweep.Case('setup', 'tt', pin=pin, mode=mode, direction='fall')
                    plan = sweep.plan_for(contract, case, 10.)
                    self.assertEqual(plan.operation(0)[0], 'idle-read' if pin == 'CS' else 'read')
                    self.assertEqual(plan.operation(1)[0], 'read')
                    evidence = write_probe_evidence(contract, plan, plan.expected(plan.sampled))
                    evidence['readback'][str(plan.probe_cycle)]['DOUT[0]'] = [.3, .7]
                    self.assertIs(sweep.probe_verdict(contract, plan, evidence), False)

    def test_member_write_capable_probes_refuse_wrong_settled_and_midrail_outputs(self):
        for contract in self.members:
            for pin, mode in sweep.pin_modes(contract):
                if mode == 'read':
                    continue
                case = sweep.Case('setup', 'tt', pin=pin, mode=mode, direction='fall')
                plan = sweep.plan_for(contract, case, 10.)
                self.assertIn('write', (plan.operation(0)[0], plan.operation(1)[0]))
                legal = (plan.expected(0)[1], plan.expected(1)[1])
                # Zero is the expected write-hold word for four-bit DIN probes.
                wrong = next(word for word in range(3) if word not in legal)
                for sampled_level in (0, 1):
                    with self.subTest(master=contract.data['master'], pin=pin, mode=mode, level=sampled_level):
                        words = [plan.prime_word, wrong, *plan.expected(sampled_level)[2:]]
                        evidence = write_probe_evidence(contract, plan, words)
                        with self.assertRaisesRegex(ValueError, 'Wrong target, neighbor or sentinel readback'):
                            sweep.probe_verdict(contract, plan, evidence)
                        evidence['readback'][str(plan.probe_cycle)]['DOUT[0]'] = [.3, .7]
                        with self.assertRaises(sweep.UnsettledReadbackWord):
                            sweep.probe_verdict(contract, plan, evidence)

    def test_member_idle_read_match_still_requires_unchanged_output_hold(self):
        for contract in self.members:
            with self.subTest(master=contract.data['master']):
                case = sweep.Case('setup', 'tt', pin='CS', mode='read', direction='fall')
                plan = sweep.plan_for(contract, case, 10.)
                self.assertEqual(plan.operation(0)[0], 'idle-read')
                evidence = write_probe_evidence(contract, plan, plan.expected(0))
                self.assertIs(sweep.probe_verdict(contract, plan, evidence), True)
                evidence['output_hold']['DOUT[0]'] = [1. - (plan.prime_word & 1)] * 2
                evidence['offset_ps'] = None
                with self.assertRaisesRegex(ValueError, 'Output changed during a write or idle edge'):
                    sweep.probe_verdict(contract, plan, evidence)

    def test_missing_upper_data_or_high_address_transition_is_incomplete(self):
        contract = self.members[-1]
        modes = [entry for entry in sweep.pin_modes(contract) if entry[0] != 'DIN[3]']
        with patch.object(sweep, 'pin_modes', return_value=modes):
            with self.assertRaisesRegex(ValueError, r'Incomplete signed constraint coverage.*DIN\[3\]'):
                sweep.inventory(contract)
        shards = sweep.inventory(contract)
        damaged = {name: [c for c in cases if not (c.pin == 'A[2]' and c.direction == 'rise')]
                   for name, cases in shards.items()}
        with self.assertRaisesRegex(ValueError, r'Incomplete signed constraint coverage.*A\[2\].*rise'):
            sweep.verify_constraint_coverage(contract, damaged)
        item = MemberInputs(b'circuit', b'layout', b'loads', b'model', b'grid', b'tool', b'numbering')
        inputs = dict.fromkeys(('tt', 'ss', 'ff'), item)
        with self.assertRaisesRegex(ValueError, 'Missing or changed write pin/mode inventory'):
            verify_freeze(sweep.freeze(contract, inputs, shards), sweep.freeze(contract, inputs, damaged))

    def test_piece_reuse_refuses_a_different_master_or_rc_identity(self):
        base = Inputs(b'circuit', b'layout', b'loads', b'model', b'grid', b'tool')
        member = MemberInputs(**vars(base), numbering=b'numbering')
        experiments = []
        for contract, inputs in zip((self.legacy, *self.members), (base, member, member), strict=True):
            trial = sweep.Case('read', 'ss', word=sweep.checkerboards(contract)[0])
            plan, deck, _ = sweep.probe_plan(contract, trial, None)
            piece = make_piece(contract, plan, inputs, deck, read_evidence(contract, plan))
            self.assertTrue(verify_piece(contract, plan, inputs, deck, piece))
            experiments.append(((contract, plan, inputs, deck), piece))
            if isinstance(inputs, MemberInputs):
                self.assertIn('numbering', piece['key'])
                self.assertEqual(piece['key']['master'], sweep.digest(contract.data['master'].encode('ascii')))
                self.assertEqual(piece['key']['model_section'], sweep.digest(b'ss'))
                self.assertEqual(piece['key']['deck'], sweep.digest(deck.encode('ascii')))
                for field in ('numbering', 'loads'):
                    with self.assertRaisesRegex(ValueError, f'Stale {field} digest'):
                        verify_piece(contract, plan, replace(inputs, **{field: b'changed'}), deck, piece)
        for (first, piece), (other, different_piece) in combinations(experiments, 2):
            self.assertNotEqual(piece['id'], different_piece['id'])
            with self.assertRaisesRegex(ValueError, 'identities|Stale contract digest'):
                verify_piece(*other, piece)
            with self.assertRaisesRegex(ValueError, 'identities|Stale contract digest'):
                verify_piece(*first, different_piece)

    def test_selected_jobs_resume_and_collect_share_the_frozen_inventory(self):
        binary = 'a' * 64
        numberings = {}
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()), \
                patch('checks.mixed.check.ngspice_version', return_value='test'):
            root = Path(tmp)
            for contract, total, shard_count in zip(self.members, (9318, 9918), (255, 279), strict=True):
                master = contract.data['master']
                core, jobs, results = (root/master/part for part in ('core', 'jobs', 'results'))
                core.parent.mkdir()
                qualification = qualified_core(core, contract)
                options = ['--master', master, '--core', str(core), '--qualification', str(qualification)]
                job_args = [*options, '--out', str(jobs), '--results', str(results)]
                self.assertEqual(sweep.main(['jobs', *job_args]), 0)
                self.assertEqual(sweep.main(['list', *job_args]), 0)
                shards = sweep.inventory(contract)
                frozen = sweep.read_json(jobs/'freeze.json')
                listing = [line.split() for line in (jobs/'shards.txt').read_text().splitlines()]
                self.assertEqual([(line[1], int(line[2])) for line in listing],
                                 [(name, len(cases)) for name, cases in shards.items()])
                self.assertEqual(len(list(jobs.glob('*.job'))), shard_count)
                job = next(jobs.glob('*-read-tt.job')).read_text().splitlines()
                cmd = next(line.removeprefix('CMD=') for line in job if line.startswith('CMD='))
                run_args = shlex.split(cmd.split(' -m generators.sram.timing.sweep ', 1)[1])
                self.assertEqual(run_args[:3], ['run', '--master', master])
                self.assertEqual(run_args[run_args.index('--freeze') + 1], sweep.digest(sweep.canonical(frozen)))
                numbering = sweep.read_json(jobs/'rc-numbering.json')
                numberings[master] = numbering
                self.assertEqual(frozen['inputs']['tt']['numbering'], sweep.digest(sweep.canonical(numbering)))

                out = results/'read-tt'
                def qualify(argv, *, cwd, stdout, stderr, check):
                    self.assertEqual(argv[-1], master)
                    scratch = Path(argv[-2])
                    self.assertEqual(scratch.parent, out/'qualifications')
                    self.assertEqual(sweep.read_json(scratch/'rc-numbering.json'),
                                     sweep.read_json(jobs/'rc-numbering.json'))
                    for path in core.iterdir():
                        (scratch/path.name).write_bytes(path.read_bytes())
                    (scratch/'timing-nominal-rc.json').write_bytes((core/'nominal-rc.json').read_bytes())
                    sweep.atomic_json(scratch/'qualification-result.json',
                                      dict(sweep.read_json(qualification), ngspice_binary_sha256=binary))

                def transient(directory, name, *, timeout, mode, case, omp_thread_limit):
                    self.assertEqual((name, timeout, mode, omp_thread_limit),
                                     ('bench.cir', sweep.NGSPICE_TIMEOUT_S, 'sweep-primary', None))
                    self.assertIn(case, {entry.label for entry in shards['read-tt']})
                    (directory/'spice.log').write_text('completed\n')
                    sweep.atomic_json(directory/'resources.json', dict(exit_status=0))

                def measure(directory, selected, plan):
                    return True, read_evidence(selected, plan)

                with patch.object(sweep.subprocess, 'run', side_effect=qualify), \
                        patch.object(sweep, 'ngspice', side_effect=transient) as simulate, \
                        patch.object(sweep, 'measure', side_effect=measure):
                    self.assertEqual(sweep.main([*run_args, '--limit', '1']), 0)
                    self.assertEqual(sweep.main([*run_args, '--limit', '0']), 0)
                    self.assertEqual(simulate.call_count, 1)
                    self.assertEqual(sweep.read_json(out/'progress.json')['reused'], 1)
                    self.assertEqual(sweep.main(['collect', '--master', master, '--out', str(results),
                                                 '--freeze', str(jobs/'freeze.json')]), 1)
                collection = sweep.read_json(results/'collection.json')
                self.assertEqual((collection['completed_cases'], collection['expected_cases']), (1, total))
                self.assertEqual(collection['verified_decks'], 1)
                self.assertFalse(collection['complete'])
                collect_args = ['collect', *options, '--out', str(results), '--freeze', str(jobs/'freeze.json')]
                if contract is self.members[-1]:
                    saved_numbering = sweep.qualification_paths(out)[0].parent/'rc-numbering.json'
                    other_nodes = numberings[self.members[0].data['master']]['nodes']
                    self.assertNotEqual(other_nodes, numbering['nodes'])
                    sweep.atomic_json(saved_numbering, dict(numbering, nodes=other_nodes))
                    with patch.object(sweep, 'measure', side_effect=measure) as remeasure, \
                            self.assertRaisesRegex(ValueError, 'Stale routed-core RC numbering map'):
                        sweep.main(collect_args)
                    remeasure.assert_not_called()
                    self.assertEqual(sweep.read_json(results/'collection.json'),
                                     dict(complete=False, provisional=True, error='Stale routed-core RC numbering map'))
                    sweep.atomic_json(saved_numbering, numbering)
                frozen['inputs']['tt']['numbering'] = 'b' * 64
                sweep.atomic_json(jobs/'freeze.json', frozen)
                with self.assertRaisesRegex(ValueError, 'Stale numbering digest at tt'):
                    sweep.main(collect_args)
                self.assertFalse(sweep.read_json(results/'collection.json')['complete'])
