# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise member read bounds and qualification guards with synthetic data."""
from collections import Counter
from dataclasses import asdict
from itertools import product
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.sram.timing import check, samples
from generators.sram.contract import resolve_member
from generators.sram.timing.replay_evidence import grid_neighbors
from generators.sram.timing.stimulus import ports_by_role
from generators.sram.timing.sweep import Case, GRID, max_load_ff, replay_target


MEMBERS = ('ZPDK45_SRAM_8X2', 'ZPDK45_SRAM_8X4')
LEGACY = 'ZPDK45_SRAM_4X2'
NO_NEIGHBOR = dict(neighbor_edge=None, neighbor_delay_ps=None, neighbor_transition_ps=None)


def timing(edge, delay, transition, **neighbor):
    return dict(edge=edge, delay_ps=delay, transition_ps=transition, **neighbor)


def read_row(case, pins):
    return dict(case=asdict(case), evidence=dict(timing=pins), piece=case.label)


def between_grid_rows(contract, *, corner='tt', **changes):
    replay = Case('replay', corner, pin='read', mode='between-grid')
    target = replay_target(contract, replay)
    slews = grid_neighbors(target.clock_ps, GRID.slews_ps)
    loads = grid_neighbors(target.load_ff, tuple(load for load in GRID.loads_ff if load <= max_load_ff(contract)))
    outputs = contract.port_bits['DOUT']
    expected, rows = Counter(), []
    for index, (slew, load) in enumerate(product(slews, loads)):
        expected[corner, slew, load] += 1
        case = Case('read', corner, clock_ps=slew, load_ff=load)
        rows.append(read_row(case, {pin: timing('rise', 500 + index, 20 + index, neighbor_edge='fall',
                                               neighbor_delay_ps=530 + index, neighbor_transition_ps=30 + index)
                                    for pin in outputs}))
    bits = {pin: timing('rise', 500, 23, neighbor_edge='fall',
                        neighbor_delay_ps=533, neighbor_transition_ps=30) for pin in outputs}
    bits[outputs[-1]].update(changes)
    return replay, [*rows, read_row(replay, bits)], expected


def between_grid(contract, **changes):
    replay, rows, expected = between_grid_rows(contract, **changes)
    return replay, samples.verify_replays(rows, samples.summarize(rows, contract), contract, expected, {})


def reduction_rows(contract, **neighbor):
    pin = contract.port_bits['DOUT'][-1]
    direction = 'fall' if contract.data['bits_per_word'] == 2 else 'rise'
    opposite = 'rise' if direction == 'fall' else 'fall'
    slew, load = GRID.slews_ps[0], GRID.loads_ff[0]
    rows = [
        read_row(Case('read', 'tt', clock_ps=slew, load_ff=load),
                 {pin: timing(opposite, 570, 40, **neighbor)}),
        read_row(Case('read', 'tt', history=1, clock_ps=slew, load_ff=load),
                 {pin: timing(direction, 531 if direction == 'fall' else 615, 29, **NO_NEIGHBOR)}),
    ]
    rows.extend(dict(case=asdict(Case('standby', corner)), evidence=dict(standby_ua=1, leakage_uw=1))
                for corner in check.CORNERS)
    return rows


class MemberReplayEnvelope(unittest.TestCase):
    def test_member_edges_use_their_own_four_corners(self):
        for master in MEMBERS:
            contract = resolve_member(master)
            for changes in ({}, NO_NEIGHBOR):
                with self.subTest(master=master, changes=changes):
                    replay, (verified, refused) = between_grid(contract, **changes)
                    self.assertEqual(verified, [replay.label])
                    self.assertEqual(refused, [])

    def test_member_neighbor_delay_and_transition_outside_are_refused(self):
        for master in MEMBERS:
            contract = resolve_member(master)
            for quantity, value, bounds in (('delay_ps', 533.5, '[530, 533]'),
                                            ('transition_ps', 29.5, '[30, 33]')):
                with self.subTest(master=master, quantity=quantity):
                    _, (verified, refused) = between_grid(contract, **{f'neighbor_{quantity}': value})
                    self.assertEqual(verified, [])
                    pin = contract.port_bits['DOUT'][-1]
                    self.assertEqual([row['reason'] for row in refused],
                                     [f'Between-grid neighbor {pin} {quantity} outside {bounds} ps'])

    def test_member_malformed_neighbors_are_refused(self):
        for master in MEMBERS:
            contract = resolve_member(master)
            for changes in (dict(neighbor_delay_ps=None), dict(neighbor_edge='invalid')):
                with self.subTest(master=master, changes=changes):
                    _, (verified, refused) = between_grid(contract, **changes)
                    self.assertEqual(verified, [])
                    self.assertEqual([row['reason'] for row in refused],
                                     ['Corrupted following-read propagation sample'])

    def test_missing_neighbor_bound_refuses_only_the_affected_replay(self):
        for master in MEMBERS:
            with self.subTest(master=master):
                contract = resolve_member(master)
                bad, bad_rows, bad_reads = between_grid_rows(contract)
                good, good_rows, good_reads = between_grid_rows(contract, corner='ff')
                rows = bad_rows + good_rows
                bounds = samples.summarize(rows, contract)
                pin = contract.port_bits['DOUT'][-1]
                missing = next(entry for entry in bounds['propagation']
                               if entry['point'][:3] == ('tt', pin, 'fall') and entry['point'][-1] == 'delay_ps')
                bounds['propagation'].remove(missing)
                verified, refused = samples.verify_replays(rows, bounds, contract, bad_reads + good_reads, {})
                self.assertEqual(verified, [good.label])
                self.assertEqual(refused, [dict(shard='replay-tt', case=bad.label,
                                                reason=f'Between-grid neighbor: missing propagation bound at '
                                                       f'{missing["point"]}')])

    def test_legacy_checks_target_only(self):
        contract = resolve_member(LEGACY)
        replay, outcome = between_grid(contract, neighbor_delay_ps=None, neighbor_edge='invalid')
        self.assertEqual(outcome, ([replay.label], []))
        _, (verified, refused) = between_grid(contract, delay_ps=503.5)
        self.assertEqual(verified, [])
        pin = contract.port_bits['DOUT'][-1]
        self.assertEqual([row['reason'] for row in refused],
                         [f'Between-grid {pin} delay_ps outside [500, 503] ps'])


class MemberSampleReduction(unittest.TestCase):
    def assert_matches_summary(self, rows, contract):
        reduced = check._reduce_samples(rows, contract)
        bounds = samples.summarize(rows, contract)['propagation']
        for view, side in (('min', 'earliest'), ('max', 'latest')):
            actual = reduced['tt'][view].propagation
            expected = {}
            for bound in bounds:
                _, pin, edge, slew, load, quantity = bound['point']
                arc = check.Arc(pin, 'CLK', 'rising_edge', 'CS & !WE')
                table = f'cell_{edge}' if quantity == 'delay_ps' else f'{edge}_transition'
                expected[arc, table, slew, load] = bound[side]['value'] / 1000
            self.assertEqual(actual.keys(), expected.keys())
            for key, value in expected.items():
                self.assertAlmostEqual(actual[key], value, delta=1e-12)
        return reduced['tt']

    def test_member_neighbor_supplies_earliest_and_latest_values(self):
        for master, direction, delay, transition, view in (
                (MEMBERS[0], 'fall', 536.392, 31.25, 'max'),
                (MEMBERS[1], 'rise', 600.752, 27.75, 'min')):
            with self.subTest(master=master):
                contract = resolve_member(master)
                rows = reduction_rows(contract, neighbor_edge=direction, neighbor_delay_ps=delay,
                                      neighbor_transition_ps=transition)
                reduced = self.assert_matches_summary(rows, contract)[view].propagation
                arc = check.Arc(contract.port_bits['DOUT'][-1], 'CLK', 'rising_edge', 'CS & !WE')
                point = GRID.slews_ps[0], GRID.loads_ff[0]
                self.assertEqual(reduced[arc, f'cell_{direction}', *point], delay / 1000)
                self.assertEqual(reduced[arc, f'{direction}_transition', *point], transition / 1000)

    def test_member_malformed_neighbors_raise_value_error(self):
        for master in MEMBERS:
            contract = resolve_member(master)
            for fields in (dict(neighbor_edge='fall', neighbor_transition_ps=30),
                           dict(neighbor_edge='invalid', neighbor_delay_ps=530, neighbor_transition_ps=30)):
                with self.subTest(master=master, fields=fields):
                    with self.assertRaisesRegex(ValueError, 'Corrupted following-read propagation sample'):
                        check._reduce_samples(reduction_rows(contract, **fields), contract)

    def test_member_rejects_read_receipts_with_an_unknown_output(self):
        for master in MEMBERS:
            with self.subTest(master=master):
                contract = resolve_member(master)
                rows = reduction_rows(contract, neighbor_edge='fall', neighbor_delay_ps=530,
                                      neighbor_transition_ps=30)
                bits = rows[0]['evidence']['timing']
                bits['DOUT[99]'] = bits.pop(contract.port_bits['DOUT'][-1])
                with self.assertRaisesRegex(ValueError, r'unexpected read sample.*DOUT\[99\]'):
                    check._reduce_samples(rows, contract)

    def test_member_checks_table_inventory_for_both_read_cycles(self):
        contract = resolve_member(MEMBERS[0])
        rows = reduction_rows(contract, neighbor_edge='fall', neighbor_delay_ps=530, neighbor_transition_ps=30)
        pin = contract.port_bits['DOUT'][-1]
        arc = check.Arc(pin, 'CLK', 'rising_edge', 'CS & !WE')
        inventory = check.arc_tables(contract)
        for table in inventory[arc]:
            with self.subTest(table=table):
                restricted = {**inventory, arc: tuple(kind for kind in inventory[arc] if kind != table)}
                with (patch.object(check, 'arc_tables', return_value=restricted),
                      self.assertRaisesRegex(ValueError, rf'unexpected read sample.*{table}')):
                    check._reduce_samples(rows, contract)

    def test_legacy_reduction_ignores_neighbor_fields(self):
        contract = resolve_member(LEGACY)
        original = self.assert_matches_summary(reduction_rows(contract), contract)
        extra = self.assert_matches_summary(reduction_rows(contract, neighbor_edge='invalid'), contract)
        self.assertEqual(original, extra)


class MemberQualification(unittest.TestCase):
    def test_probe_covers_all_bus_bits(self):
        for master, width in zip(MEMBERS, (2, 4), strict=True):
            with self.subTest(master=master):
                contract = resolve_member(master)
                probe = check.probe_netlist(contract)
                address = ports_by_role(contract)['word_address']['name']
                self.assertEqual(set(probe.launches),
                                 {f'{address}[{i}]' for i in range(3)} | {f'DIN[{i}]' for i in range(width)})
                self.assertEqual(set(probe.captures), {f'DOUT[{i}]' for i in range(width)})
                for bus, bits in ((address, 3), ('DIN', width), ('DOUT', width)):
                    self.assertIn(f'wire [{bits - 1}:0] {bus};', probe.source)

    def test_rejects_legacy_and_unknown_masters_before_loading_liberty(self):
        for master, reason in ((LEGACY, 'requires a version 2 contract'), ('unknown', 'Unknown SRAM master')):
            with self.subTest(master=master), self.assertRaisesRegex(ValueError, reason):
                check.qualify_member_timing(None, None, master, None)

    def test_member_probe_rejects_warnings_and_bad_reports(self):
        contract = resolve_member(MEMBERS[0])
        probe = check.probe_netlist(contract)
        _, paths, checks = check._queries(contract, probe, report_margins=True)
        path_reports = [f'PATH {label} {int(found)}\n' for label, found in paths.items()]
        constraints = {'min': {}, 'max': {}}
        margins = []
        for label, (view, arc, table) in checks.items():
            value = -0.011 if view == 'min' else 0.042
            constraints[view][arc, table] = value
            margins.append(f'MARGIN\t{label}\tdut/{arc.pin}\t{arc.timing_type.split("_")[0]}\t{value}\n')
        clock_reports = ('Pin: dut/CLK\n  0.247 required pulse width (high)\n'
                         'Pin: dut/CLK\n  0.375 required pulse width (low)\n'
                         'Pin: dut/CLK\n -0.711 min period\n')
        limits = dict(min_pulse_width_high=0.247, min_pulse_width_low=0.375, minimum_period=0.711)
        stdout = ''.join(path_reports + margins) + clock_reports
        result = SimpleNamespace(returncode=0, stdout=stdout, stderr='')
        work = Path(self.enterContext(TemporaryDirectory()))
        with patch.object(check, 'command', return_value=result):
            def run_probe():
                return check._probe_timing(work, 'member', '', contract, probe, tool='sta',
                                           constraints=constraints, limits=limits)

            self.assertEqual(run_probe()[:2], ({}, len(paths)))
            for code in (1294, 1216):
                with self.subTest(warning=code), self.assertRaisesRegex(ValueError, 'sta diagnostic in member.log'):
                    result.stderr = f'Warning: {code} member.lib line 42, pin not found\n'
                    run_probe()
            result.stderr = ''
            for bad_report, reason in (
                    (stdout.removeprefix(path_reports[0]), 'incomplete or duplicate OpenSTA path reports'),
                    (stdout + path_reports[0], 'incomplete or duplicate OpenSTA path reports'),
                    (stdout.replace('Pin: dut/CLK\n -0.711 min period\n', ''), 'OpenSTA clock limits differ'),
                    (stdout + clock_reports, 'duplicate min_pulse_width_high report'),
                    (stdout.replace('-0.711', '-0.712'), 'minimum_period: expected 0.711 ns'),
                    (stdout.replace(margins[0], ''), 'OpenSTA constraint reports differ'),
                    (stdout + margins[0], 'duplicate OpenSTA constraint report'),
                    (stdout.replace(margins[0], margins[0].replace('dut/', 'other/')), 'OpenSTA reported other/'),
                    (stdout.replace('-0.011', '0.011'), 'expected -0.011 ns')):
                with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                    result.stdout = bad_report
                    run_probe()

    def test_member_controls_mutate_spaced_predicates_and_require_four_differences(self):
        contract = resolve_member(MEMBERS[0])
        probe = check.probe_netlist(contract)
        bit = next(iter(probe.captures))
        modes = {mode['name']: mode['when'] for mode in contract.data['modes']}
        work = Path(self.enterContext(TemporaryDirectory()))
        files = check.emit_pair(check.fixture(contract, 'tt', 'min'), check.fixture(contract, 'tt', 'max'),
                                contract=contract)
        pair = tuple(work / name for name in files)
        for path, text, spacing in zip(pair, files.values(), ('  : ', '\t:\t'), strict=True):
            path.write_text(text.replace('when :', f'when{spacing}'), encoding='ascii')
        self.assertFalse((work / 'record.json').exists())

        expected = {}
        for name, mode, outcome in (('missing-read', 'read', 'missing'), ('write-output', 'write', 'unexpected')):
            labels = [f'{mode} output {bit} {view}_{edge} rise'
                      for view, edge in product(('min', 'max'), ('rise', 'fall'))]
            expected[name] = {label: f'{outcome} path: {label}' for label in labels}

        def run_sta(_work, name, _std, faults, _contract, _probe):
            predicates = [] if name == 'missing-read' else [modes['read'], modes['write']]
            for path in faults:
                _, _, output = path.read_text(encoding='ascii').partition(f'pin ("{bit}")')
                output = output.partition('\n      pin ')[0]
                self.assertEqual(re.findall(r'\bwhen\s*:\s*"([^"]+)"', output), predicates)
            return expected[name], 160

        with patch.object(check, '_run_sta', side_effect=run_sta):
            controls = check._check_controls(work, (), pair, contract, probe)
        self.assertEqual(controls, {name: list(differences.values()) for name, differences in expected.items()})

        for failed in expected:
            responses = [({} if name == failed else differences, 160) for name, differences in expected.items()]
            with (self.subTest(control=failed), patch.object(check, '_run_sta', side_effect=responses),
                  self.assertRaisesRegex(ValueError, rf'{failed}: expected four')):
                check._check_controls(work, (), pair, contract, probe)

    def test_replay_count_uses_an_explicit_exception(self):
        replay = dict(counts=dict(replay_decks=29))
        for options, count in (({}, 30), ({'expected_replays': 31}, 31)):
            with self.subTest(expected=count), self.assertRaisesRegex(ValueError, f'Expected {count} fresh'):
                check._timing_result(None, {}, replay, **options)

    def test_replay_count_accepts_caller_supplied_total(self):
        replay = dict(counts=dict(replay_decks=31), tool_versions={}, worst_abs_differences_ps={},
                      replay_process_budget=1, replay_wall_seconds=0)
        with patch.object(check, 'command', return_value=SimpleNamespace(stdout='version')):
            result = check._timing_result(Path('.'), {}, replay, expected_replays=31)
        self.assertEqual(result['counts']['replay_decks'], 31)
