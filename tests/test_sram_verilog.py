# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast checks for SRAM views, the scoreboard and the core replay handoff."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from checks import run_all
from checks.common import write_json
from checks.sram.core import check as producer
from checks.sram.core import bench
from checks.sram.functional import check
from checks.sram.functional.check import (
    CORE_RECEIPT, check_ports, decode_corner, load_core_replay, record_core_export,
)
from checks.sram.functional.scoreboard import (
    Access, Sample, TraceMismatch, compare_replay, compare_trace, expected_trace, replay_samples, stimulus,
)
from generators.sram.contract import CONTRACT_PATH, load_contract, member_names, resolve_member
from generators.sram.verilog import render, write
from tests.hvt_fit_fixture import FixtureHang, run_thread_fixture, wait_for_event

# Keep the event guards. Their enclosing replay test took 0.012 s.
REPLAY_EVENT_SECONDS = 5
# The busy-machine replay fixture took up to 0.135 s through teardown. Keep the 2 s startup floor.
REPLAY_FIXTURE_SECONDS = 2


class MemberReplayTests(unittest.TestCase):
    def test_swapped_trace_control_reports_exchange_after_earlier_mismatch(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        accesses = [Access(True, True, 0, 1), Access(True, False, 0, 0),
                    Access(True, True, 4, 2), Access(True, False, 4, 0)]
        levels = [[bench.edge_levels(op, 8, 2).get(pin) for pin in contract.terminals] for op in accesses]
        export = dict(period_ps=bench.PERIOD_PS, clock_rise_ps=bench.RISE, clock_fall_ps=bench.FALL,
                      normalized_sources=bench.sources(accesses, 1, words=8, bits=2),
                      sampled_pin_levels=levels)
        history = list(replay_samples(contract, export))
        expected = expected_trace(history, 8, 2, 1)
        measured = ['xx', '00', '01', '10']
        with patch.object(check, 'simulate', return_value=expected):
            mismatch = check.swapped_trace_control(None, contract, history, measured, contract.port_bits['DOUT'])
        self.assertIn('tt transistor versus scoreboard: Cycle 3 (settled, read, address 4)', mismatch)
        self.assertIn('DOUT[1], DOUT[0] expected 10, got 01', mismatch)
        self.assertEqual(measured, ['xx', '00', '01', '10'])

    def test_source_replay_observes_upper_address_and_all_output_lanes(self):
        contract = resolve_member('ZPDK45_SRAM_8X4')
        accesses = [Access(True, True, 3, 1), Access(True, True, 7, 8),
                    Access(True, False, 7, 0), Access(False, True, 7, 0),
                    Access(True, False, 3, 0)]
        levels = [[bench.edge_levels(op, 8, 4).get(pin) for pin in contract.terminals] for op in accesses]
        export = dict(period_ps=bench.PERIOD_PS, clock_rise_ps=bench.RISE, clock_fall_ps=bench.FALL,
                      normalized_sources=bench.sources(accesses, 1, words=8, bits=4),
                      sampled_pin_levels=levels)
        history = list(replay_samples(contract, export))
        self.assertEqual([s.access for s in history if s.phase == 'sample edge'], accesses)
        expected = expected_trace(history, 8, 4, 1)
        self.assertEqual([word for sample, word in zip(history, expected, strict=True) if sample.phase == 'settled'],
                         ['xxxx', 'xxxx', '1000', '1000', '0001'])
        measured = ['xxxx', 'xxxx', '1000', '1000', '0001']
        with patch.object(check, 'simulate', return_value=expected):
            self.assertRegex(check.swapped_trace_control(None, contract, history, measured, contract.port_bits['DOUT']),
                             r'Cycle 2 .*address 7.*DOUT\[3\], DOUT\[2\] expected 1000, got 0100')
        levels[2][3] = 0
        with self.assertRaisesRegex(ValueError, 'Cycle 2: waveform differs from ordered edge pins'):
            list(replay_samples(contract, export))


class VerilogTests(unittest.TestCase):
    def setUp(self):
        self.contract = load_contract()

    def assert_interface(self, source, contract, *, blackbox):
        declarations = re.search(r'^module (\w+)\(\n(.*?)\n\);', source, re.M | re.S)
        self.assertIsNotNone(declarations)
        self.assertEqual(declarations[1], contract.data['master'])
        ports = contract.data['ports_in_order']
        lines = declarations[2].split(',\n')
        self.assertEqual(len(lines), len(ports))
        for line, port in zip(lines, ports, strict=True):
            decl = re.fullmatch(r'  (input|inout|output)( reg)?(?: \[(\d+):(\d+)\])? (\w+)', line)
            self.assertIsNotNone(decl, line)
            self.assertEqual((decl[1], decl[5]), (port['direction'], port['name']))
            self.assertEqual(bool(decl[2]), port['direction'] == 'output' and not blackbox)
            packed = None if decl[3] is None else (int(decl[3]), int(decl[4]))
            self.assertEqual(packed, port.get('range'))
        self.assertEqual('(* blackbox *)' in source, blackbox)
        if blackbox:
            self.assertEqual(source[declarations.end():].strip(), 'endmodule')

    def test_writes_both_views_with_the_same_contract_identity(self):
        directory = Path(self.enterContext(TemporaryDirectory())) / 'views'
        behavior, stub = write(directory)
        self.assertNotEqual(behavior, stub)
        for blackbox, path in ((False, behavior), (True, stub)):
            with self.subTest(blackbox=blackbox):
                self.assertEqual(path.parent, directory)
                source = path.read_text()
                self.assert_interface(source, self.contract, blackbox=blackbox)
                self.assertIn(self.contract.sha256, source)
                self.assertNotRegex(source, r'\binitial\b|\breg\b[^;\n]*=')

    def test_named_members_write_matching_verilog_views(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        for master in member_names():
            with self.subTest(master=master):
                contract = resolve_member(master)
                behavior, stub = write(directory, contract)
                self.assertEqual((behavior.name, stub.name), (f'{master}.v', f'{master}_blackbox.v'))
                for path, blackbox in ((behavior, False), (stub, True)):
                    source = path.read_text()
                    self.assert_interface(source, contract, blackbox=blackbox)
                    self.assertIn(contract.sha256, source)
                    self.assertNotRegex(source, r'\binitial\b|\breg\b[^;\n]*=')
                width = contract.data['bits_per_word']
                words = contract.data['words']
                self.assertIn(f'reg [{width - 1}:0] stored_words [0:{words - 1}];', behavior.read_text())

    def test_refuses_to_render_or_write_an_unlisted_shape(self):
        directory = Path(self.enterContext(TemporaryDirectory())) / 'invalid'
        member = resolve_member('ZPDK45_SRAM_8X2')
        invalid = replace(member, data=dict(member.data, master='ZPDK45_SRAM_8X3', bits_per_word=3))
        with self.assertRaisesRegex(ValueError, 'Unsupported SRAM shape'):
            render(invalid)
        with self.assertRaisesRegex(ValueError, 'Unsupported SRAM shape'):
            write(directory, invalid)
        self.assertFalse(directory.exists())

    def test_refuses_to_render_or_write_inconsistent_contract_fields(self):
        directory = Path(self.enterContext(TemporaryDirectory())) / 'invalid'
        member = resolve_member('ZPDK45_SRAM_8X2')
        clock, select, enable, address, *remaining = member.data['ports_in_order']
        controls = (
            ('swapped controls', replace(member, data=dict(member.data, ports_in_order=(
                clock, enable, select, address, *remaining))), 'data differs'),
            ('reversed bus', replace(member, data=dict(member.data, ports_in_order=(
                clock, select, enable, dict(address, range=(0, 2)), *remaining))), 'data differs'),
            ('changed raw bytes', replace(member, raw=member.raw + b' '), 'SHA-256 differs'),
            ('changed digest', replace(member, sha256='0' * 64), 'SHA-256 differs'),
            ('reversed scalar bus', replace(member, port_bits=dict(
                member.port_bits, A=member.port_bits['A'][::-1])), 'scalar ports differ'),
            ('reordered terminals', replace(member, terminals=member.terminals[::-1]), 'scalar ports differ'),
        )
        for label, invalid, error in controls:
            with self.subTest(label=label):
                for blackbox in (False, True):
                    with self.assertRaisesRegex(ValueError, error):
                        render(invalid, blackbox=blackbox)
                with self.assertRaisesRegex(ValueError, error):
                    write(directory, invalid)
                self.assertFalse(directory.exists())

    def test_renamed_reordered_contract_drives_both_views_and_sampling(self):
        data = json.loads(CONTRACT_PATH.read_bytes())
        renamed = {data['master']: 'RENAMED_MACRO', **{
            port['name']: f'new_{port["role"]}' for port in data['ports_in_order']
        }}
        raw = re.sub(r'\b\w+\b', lambda match: renamed.get(match[0], match[0]), json.dumps(data))
        data = json.loads(raw)
        data['ports_in_order'].reverse()
        pins = {port['role']: port for port in data['ports_in_order']}
        select = pins['select']['name']
        write_enable = pins['write_enable']['name']
        pins['select']['active'] = pins['write_enable']['active'] = 0
        conditions = {'idle': select, 'write': f'!{select} & !{write_enable}',
                      'read': f'!{select} & {write_enable}'}
        for mode in data['modes']:
            mode['when'] = conditions[mode['name']]
        data['sample']['edge'] = 'falling'
        for arc in data['timing']['propagation']:
            arc['type'] = 'falling_edge'
        data['timing']['input_check_types'] = ['setup_falling', 'hold_falling']
        path = Path(self.enterContext(TemporaryDirectory())) / 'macro.json'
        path.write_text(json.dumps(data))
        contract = load_contract(path)

        behavior = render(contract)
        self.assert_interface(behavior, contract, blackbox=False)
        self.assert_interface(render(contract, blackbox=True), contract, blackbox=True)
        self.assertIn(f'@(negedge {pins["clock"]["name"]})', behavior)
        for name in (select, write_enable):
            self.assertIn(f"if ({name} == 1'b0)", behavior)
        address = pins['word_address']['name']
        write_data = pins['write_data']['name']
        read_data = pins['read_data']['name']
        self.assertIn(f'[{address}] <= {write_data};', behavior)
        self.assertRegex(behavior, rf'{read_data} <= \w+\[{address}\];')

    def test_port_oracle_refuses_shape_order_and_direction_faults(self):
        actual = {}
        bit = 2
        for port in self.contract.data['ports_in_order']:
            width = port['width']
            actual[port['name']] = dict(direction=port['direction'], bits=list(range(bit, bit + width)))
            bit += width
        check_ports(actual, self.contract)
        by_role = {port['role']: port['name'] for port in self.contract.data['ports_in_order']}
        address, output, select = (by_role[role] for role in ('word_address', 'read_data', 'select'))
        controls = (
            ({name: pin for name, pin in actual.items() if name != select}, f'Missing port.*{select}'),
            (dict(reversed(actual.items())), 'Port order'),
            (dict(actual, **{output: dict(actual[output], direction='input')}), f'{output}:.*direction'),
            (dict(actual, **{address: dict(actual[address], bits=[bit])}), f'{address}:.*width'),
            (dict(actual, **{address: dict(actual[address], upto=1)}), f'{address}:.*range'),
            (dict(actual, **{address: dict(actual[address], offset=1)}), f'{address}:.*range'),
        )
        for fault, error in controls:
            with self.subTest(error=error), self.assertRaisesRegex(AssertionError, error):
                check_ports(fault, self.contract)

    def test_instance_oracle_refuses_wrong_master_width_and_lane_order(self):
        contract = resolve_member('ZPDK45_SRAM_8X4')
        actual = {}
        bit = 2
        for port in contract.data['ports_in_order']:
            width = port['width']
            actual[port['name']] = dict(direction=port['direction'], bits=list(range(bit, bit + width)))
            bit += width
        connections = {name: pin['bits'] for name, pin in actual.items()}
        cell = dict(type=contract.data['master'], connections=connections,
                    port_directions={name: pin['direction'] for name, pin in actual.items()})
        check._check_instance(cell, actual, contract)
        reversed_din = list(reversed(connections['DIN']))
        controls = (
            (dict(cell, type='ZPDK45_SRAM_8X2'), 'Expected instance of ZPDK45_SRAM_8X4'),
            (dict(cell, connections=dict(connections, A=connections['A'][:-1])), 'A: caller instance width'),
            (dict(cell, connections=dict(connections, DIN=reversed_din)), r'differs at DIN\[0\]'),
        )
        for fault, error in controls:
            with self.subTest(error=error), self.assertRaisesRegex(AssertionError, error):
                check._check_instance(fault, actual, contract)


class ScoreboardTests(unittest.TestCase):
    def test_original_observation_sequence(self):
        samples = tuple(stimulus(4, 2, 1))
        expected = ['xx']
        for word in 'xx xx 00 xx xx xx xx 11 01 00 10 10 11 11 11 11 11 11 11 11 00 10 11 01'.split():
            expected.extend((expected[-1], word, word, word))
        self.assertEqual(len(samples), 97)
        self.assertEqual(expected_trace(samples, 4, 2, 1), expected)

    def test_eight_word_stimulus_checks_all_addresses_and_data_lanes(self):
        for width, low, high in ((2, '01', '10'), (4, '0101', '1010')):
            with self.subTest(width=width):
                samples = tuple(stimulus(8, width, 1))
                trace = expected_trace(samples, 8, width, 1)
                self.assertEqual((samples[0].phase, trace[0]), ('startup', 'x' * width))
                row_limit, data_limit = 8, 1 << width
                for sample in samples:
                    self.assertIn(sample.access.address, range(row_limit))
                    self.assertIn(sample.access.data, range(data_limit))
                for index in range(1, len(samples), 4):
                    setup, edge, changed, opposite = samples[index:index + 4]
                    self.assertEqual(tuple(sample.clock for sample in (setup, edge, changed, opposite)), (0, 1, 1, 0))
                    self.assertEqual(setup.access, edge.access)
                    self.assertEqual(changed.access, opposite.access)
                    self.assertNotEqual(edge.access.address, changed.access.address)
                    self.assertNotEqual(edge.access.data, changed.access.data)
                    self.assertEqual(trace[index], trace[index - 1])
                    self.assertEqual(trace[index + 1:index + 4], [trace[index + 1]] * 3)
                edges = [(sample.access, output) for sample, output in zip(samples, trace, strict=True)
                         if sample.phase == 'sample edge']
                controls = {(access.selected, access.writing) for access, _ in edges}
                self.assertEqual(controls, {(False, False), (False, True), (True, False), (True, True)})
                self.assertEqual([output for _, output in edges[:4]], ['x' * width] * 2 + [low, 'x' * width])
                for offset, first, second in ((4, low, high), (9, high, low)):
                    pair = edges[offset:offset + 5]
                    self.assertEqual([(access.mode, access.address) for access, _ in pair],
                                     [('write', 0), ('write', 4), ('read', 0), ('read', 4), ('read', 0)])
                    self.assertEqual([access.data for access, _ in pair[:2]], [int(first, 2), int(second, 2)])
                    self.assertEqual([output for _, output in pair[2:]], [first, second, first])
                sweeps = []
                for start in (-48, -32, -16):
                    block = edges[start:][:16]
                    writes = [access for access, _ in block[:8]]
                    reads = block[8:]
                    self.assertEqual([(access.mode, access.address) for access in writes],
                                     [('write', row) for row in range(8)])
                    self.assertEqual([(access.mode, access.address) for access, _ in reads],
                                     [('read', row) for row in range(7, -1, -1)])
                    by_address = [int(output, 2) for _, output in reversed(reads)]
                    self.assertEqual(by_address, [access.data for access in writes])
                    sweeps.append(by_address)
                separating, first, second = sweeps
                for row in range(4):
                    self.assertNotEqual(separating[row], separating[7 - row])
                    for words in (first, second):
                        self.assertEqual(words[row] ^ words[row + 4], data_limit - 1)
                for a, b in zip(first, second, strict=True):
                    self.assertEqual(a ^ b, data_limit - 1)
                self.assertEqual(len(set(zip(*sweeps, strict=True))), row_limit)

    def test_refuses_unlisted_stimulus_and_scoreboard_dimensions(self):
        with self.assertRaisesRegex(ValueError, 'Unsupported SRAM shape'):
            tuple(stimulus(8, 3, 1))
        with self.assertRaisesRegex(ValueError, 'Unsupported SRAM shape'):
            expected_trace((), 8, 3, 1)

    def test_clocked_storage_and_output_hold(self):
        for level in (0, 1):
            with self.subTest(sample_level=level):
                idle = Access(False, True, 0, 0)
                read_zero = Access(True, False, 0, 0)
                read_one = Access(True, False, 1, 0)
                write_zero = Access(True, True, 0, 1)
                write_one = Access(True, True, 1, 2)
                sequence = (
                    (False, idle), (True, read_zero), (False, write_zero), (True, write_zero),
                    (False, read_zero), (True, read_zero), (True, read_one),
                    (False, read_one), (False, write_one), (True, write_one),
                    (False, idle), (True, idle), (False, read_zero), (True, read_zero),
                    (False, read_one), (True, read_one),
                )
                samples = [Sample(i, 'test', level if edge else 1 - level, access)
                           for i, (edge, access) in enumerate(sequence)]
                self.assertEqual(expected_trace(samples, 4, 2, level),
                                 ['xx'] * 5 + ['01'] * 10 + ['10'])

    def test_trace_mismatch_names_the_cycle_and_bits(self):
        contract = load_contract()
        output = next(port['name'] for port in contract.data['ports_in_order'] if port['role'] == 'read_data')
        bits = contract.port_bits[output]
        samples = tuple(stimulus(4, 2, 1))
        expected = expected_trace(samples, 4, 2, 1)
        compare_trace(samples, expected, expected, bits)
        actual = expected.copy()
        actual[0] = 'zz'
        with self.assertRaises(TraceMismatch) as fault:
            compare_trace(samples, expected, actual, bits)
        self.assertIn('Cycle 0 (startup', str(fault.exception))
        self.assertIn(f'{bits[0]}, {bits[1]} expected xx, got zz', str(fault.exception))


class CoreReplayTests(unittest.TestCase):
    def setUp(self):
        self.contract = load_contract()
        self.build = Path(self.enterContext(TemporaryDirectory()))
        self.core = self.build / 'sram/core'
        self.result = self.core.with_suffix('.json')
        self.receipt = self.core.with_name('functional') / CORE_RECEIPT
        self.started = self.build.stat().st_mtime_ns
        self.corners = ('tt', 'ss', 'ff', 'fs', 'sf')
        # CS, WE, A[1:0], DIN[1:0] at the edge, followed by observed DOUT.
        edges = [([1, 1, 1, 0, 0, 1], [1, 1]),     # Write 01 to row 2.
                 ([1, 0, 1, 0, 0, 0], [0, 1]),     # Immediate known read.
                 ([1, 0, 0, 1, 0, 0], [None, 0]),  # Read unwritten row 1.
                 ([1, 0, 1, 0, 0, 0], [0, 1]),     # Read back row 2.
                 ([0, 1, 1, 0, 0, 1], [0, 1]),     # Disabled write must hold.
                 ([1, 0, 1, 0, 0, 0], [0, 1]),
                 ([1, 0, 0, 1, 0, 0], [None, 1])]  # Unwritten read replaces known DOUT.
        self.pins = [[1, *inputs, None, None, 1, 0] for inputs, _ in edges]
        self.trace = [dict(cycle=i, sampled_inputs=inputs, measured_dout=dout, errors=[], expected_dout=3)
                      for i, (inputs, dout) in enumerate(edges)]
        # A short independent PWL fixture. DIN changes twice while CLK is high.
        nodes = ('clk', 'cs', 'we', 'a1', 'a0', 'd1', 'd0')
        waves = [['0p 0'] for _ in nodes]
        previous = [0] * len(nodes)
        for cycle, (inputs, _) in enumerate(edges):
            flipped = [0, 0, *(1 - v for v in inputs[2:])]
            for offset, levels in ((10, [0, *inputs]), (30, [1, *inputs]), (45, [1, *flipped]),
                                   (65, [1, *flipped[:-1], inputs[-1]]),
                                   (80, [0, *flipped[:-1], inputs[-1]]), (90, [0] * len(nodes))):
                t = cycle * 100 + offset
                for wave, old, new in zip(waves, previous, levels, strict=True):
                    if old != new:
                        wave.extend((f'{t - 1}p {old}', f'{t + 1}p {new}'))
                previous = levels
        self.export = dict(contract_sha256=self.contract.sha256, terminals=self.contract.terminals,
                           period_ps=100, clock_rise_ps=30, clock_fall_ps=80,
                           normalized_sources=[f'V{n} {n} 0 PWL({" ".join(w)})'
                                               for n, w in zip(nodes, waves, strict=True)],
                           sampled_pin_levels=self.pins)
        self.publish()

    def publish(self):
        write_json(self.core / 'stimulus.json', self.export)
        for corner in self.corners:
            write_json(self.core / f'{corner}-trace.json', self.trace)
        digests = {p.name: sha256(p.read_bytes()).hexdigest() for p in self.core.glob('*.json')}
        write_json(self.result, dict(name='sram/core', status='pass', measurements=dict(
            contract_sha256=self.contract.sha256, export_sha256=digests,
            corner_traces={corner: dict(cycles=len(self.trace), failed_cycles=0) for corner in self.corners})))

    def record(self):
        record_core_export(self.core, self.result, self.receipt, self.started)

    def load(self):
        return load_core_replay(self.core, self.result, self.receipt, self.contract)

    def test_receipt_replays_all_corners_from_edge_pins_and_masks_only_contract_x(self):
        self.record()
        histories = self.load()
        self.assertEqual(tuple(histories), self.corners)
        for corner, (samples, measured) in histories.items():
            with self.subTest(corner=corner):
                edges = [s for s in samples if s.phase == 'sample edge']
                self.assertEqual(edges[0].access, Access(True, True, 2, 1))
                self.assertEqual(edges[4].access, Access(False, True, 2, 1))
                first = [s for s in samples if s.cycle == 0]
                self.assertEqual([s.exported_pins for s in first], [
                    '000000010', '011100110', '111100110', '100011010',
                    '100011110', '000011110', '000000010', '000000010'])
                expected = expected_trace(samples, 4, 2, 1)
                self.assertEqual([v for v, s in zip(expected, samples) if s.phase == 'settled'],
                                 ['xx', '01', 'xx', '01', '01', '01', 'xx'])
                self.assertEqual(measured, ['11', '01', 'x0', '01', '01', '01', 'x1'])
                output = self.contract.port_bits['DOUT']
                self.assertEqual(compare_replay(samples, expected, expected, measured, output, corner), 8)

    def test_mismatch_reports_corner_cycle_and_bit_for_each_view(self):
        self.record()
        samples, measured = self.load()['sf']
        expected = expected_trace(samples, 4, 2, 1)
        rtl = expected.copy()
        rtl[next(i for i, s in enumerate(samples) if s.phase == 'settled')] = 'x1'
        with self.assertRaisesRegex(TraceMismatch, r'sf Verilog.*Cycle 0.*DOUT\[0\] expected xx, got x1'):
            compare_replay(samples, expected, rtl, measured, ('DOUT[1]', 'DOUT[0]'), 'sf')
        for output in ('x1', '11'):
            with self.subTest(output=output):
                measured[3] = output
                with self.assertRaisesRegex(TraceMismatch, r'sf transistor.*Cycle 3.*DOUT\[1\] expected 01'):
                    compare_replay(samples, expected, expected, measured, ('DOUT[1]', 'DOUT[0]'), 'sf')

    def test_known_physical_read_cannot_become_rtl_x_at_replay_entry(self):
        self.record()
        self.assertEqual(self.load()['ss'][1][1], '01')
        simulated = []

        def simulate(view, contract, samples, label):
            simulated.append(label)
            # Observations at period ends, independent of the scoreboard.
            settled = ['xx', '01', 'xx', '01', '01', '01', 'xx']
            if label == 'replay-ss':
                settled[1] = 'xx'
            return [settled[s.cycle] if s.phase == 'settled' else 'xx' for s in samples]

        with patch.object(check, 'simulate', simulate), \
                patch.object(check, 'elaborate', side_effect=AssertionError('Fault escaped replay')), \
                self.assertRaisesRegex(TraceMismatch, r'ss Verilog versus scoreboard: Cycle 1 '
                                       r'.*DOUT\[1\], DOUT\[0\] expected 01, got xx'):
            check.run(self.receipt.parent)
        self.assertEqual(simulated, ['replay-tt', 'replay-ss'])

    def test_vcd_pins_refuse_inverted_address_even_when_used_for_every_access(self):
        self.record()
        samples, _ = self.load()['tt']
        encode = check.input_vectors

        def invert_address(ports, sample):
            return tuple(f'{int(value, 2) ^ 1:02b}' if p['role'] == 'word_address' and sample.access.selected
                         else value
                         for p, value in zip(ports, encode(ports, sample), strict=True))

        def observed_rows(wave, tick, signals):
            self.assertEqual(signals, ('step', 'observed', 'dut.CLK', 'dut.CS', 'dut.WE', 'dut.A',
                                       'dut.DIN', 'dut.VDD', 'dut.VSS'))
            source = (self.build / 'replay-tt-stimulus.v').read_text()
            vectors = re.findall(r"= 7'b([01]{7});", source)
            return [(f'{i:b}', 'xx', v[0], v[1], v[2], v[3:5], v[5:], '1', '0')
                    for i, v in enumerate(vectors)]

        with patch.object(check, 'input_vectors', invert_address), patch.object(check, 'yosys'), \
                patch.object(check, 'rising_samples', observed_rows), self.assertRaisesRegex(
                    AssertionError, r'cycle 0, sample 1: A\[0\] expected 0, got 1'):
            check.simulate(self.build / 'behavior.v', self.contract, samples, 'replay-tt')

    def test_refuses_missing_receipt_digest_and_export(self):
        with self.assertRaisesRegex(FileNotFoundError, 'Missing SRAM core export core-export.json'):
            self.load()
        self.record()
        receipt = json.loads(self.receipt.read_bytes())
        del receipt['files']['sf-trace.json']
        write_json(self.receipt, receipt)
        with self.assertRaisesRegex(ValueError, 'receipt differs from producer digests'):
            self.load()
        self.record()
        (self.core / 'ff-trace.json').unlink()
        with self.assertRaisesRegex(FileNotFoundError, 'Missing SRAM core export ff-trace.json'):
            self.load()

    def test_refuses_changed_trace_stimulus_and_core_result_bytes(self):
        self.record()
        for path in (self.core / 'fs-trace.json', self.core / 'stimulus.json', self.result):
            with self.subTest(file=path.name):
                original = path.read_bytes()
                path.write_bytes(original[:-1] + b' ')
                self.assertEqual(json.loads(original), json.loads(path.read_bytes()))
                with self.assertRaisesRegex(ValueError, f'{re.escape(path.name)}: SHA-256 mismatch'):
                    self.load()
                path.write_bytes(original)

    def test_member_replay_requires_the_matching_check_and_extraction(self):
        contract = resolve_member('ZPDK45_SRAM_4X2')
        name = producer.electrical_work(contract.data['master'])
        result = json.loads(self.result.read_bytes())
        result['name'] = name
        extraction = self.core/'extraction.json'
        write_json(extraction, {'contract': contract.sha256})
        raw = extraction.read_bytes()
        options = dict(contract=contract, check_name=name)

        def record():
            write_json(self.result, result)
            record_core_export(self.core, self.result, self.receipt, self.started, **options)

        def load():
            return load_core_replay(self.core, self.result, self.receipt, **options)

        with self.assertRaisesRegex(ValueError, 'missing its extraction digest'):
            record()
        result['measurements']['extraction_sha256'] = sha256(raw).hexdigest()
        record()
        self.assertEqual(tuple(load()), self.corners)

        receipt = json.loads(self.receipt.read_bytes())
        write_json(self.receipt, receipt | {'check_name': producer.electrical_work('ZPDK45_SRAM_8X2')})
        with self.assertRaisesRegex(ValueError, 'receipt names a different check'):
            load()
        write_json(self.receipt, receipt)

        write_json(extraction, {'contract': resolve_member('ZPDK45_SRAM_8X2').sha256})
        with self.assertRaisesRegex(ValueError, r'extraction\.json: SHA-256 mismatch'):
            load()
        result['measurements']['extraction_sha256'] = sha256(extraction.read_bytes()).hexdigest()
        record()
        with self.assertRaisesRegex(ValueError, 'trace extraction: contract SHA-256 mismatch'):
            load()

    def test_swapped_transistor_lanes_go_through_corner_replay(self):
        self.record()
        history, measured = self.load()['tt']
        bits = self.contract.port_bits['DOUT']
        expected = expected_trace(history, 4, 2, 1)
        with patch.object(check, 'simulate', return_value=expected) as simulate:
            mismatch = check.swapped_trace_control(Path('behavior.v'), self.contract, history, measured, bits)
        simulate.assert_called_once_with(Path('behavior.v'), self.contract, history, 'replay-swapped-lanes')
        self.assertIn('tt transistor versus scoreboard: Cycle 1 (settled, read, address 2)', mismatch)
        self.assertIn('DOUT[1], DOUT[0] expected 01, got 10', mismatch)
        self.assertEqual(measured[1], '01')

    def test_refuses_stale_contract_and_preexisting_artifacts(self):
        self.record()
        receipt = json.loads(self.receipt.read_bytes())
        receipt['contract_sha256'] = '0' * 64
        write_json(self.receipt, receipt)
        with self.assertRaisesRegex(ValueError, 'Stale SRAM core export receipt: contract SHA-256 mismatch'):
            self.load()
        path = self.core / 'ff-trace.json'
        os.utime(path, ns=(0, 0))
        with self.assertRaisesRegex(ValueError, 'ff-trace.json: predates the core run'):
            self.record()

    def test_refuses_truncated_reordered_and_inconsistent_cycles(self):
        for trace, error in (
            (self.trace[:-1], 'expected 7 exported cycles'),
            ([self.trace[1], self.trace[0], *self.trace[2:]], 'cycle 0: unordered'),
            ([dict(self.trace[0], sampled_inputs=[1, 1, 0, 0, 1, 0]), *self.trace[1:]],
             'cycle 0: measured edge pins differ'),
            ([dict(self.trace[0], measured_dout=[1]), *self.trace[1:]],
             'cycle 0: invalid settled transistor DOUT'),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                decode_corner(self.contract, 'tt', 7, self.pins, trace)

    def test_registered_core_failure_invalidates_the_old_receipt_before_replay(self):
        self.record()
        called = []

        def fail(name, jobs, store):
            called.append(name)
            self.assertFalse(self.receipt.exists())
            return dict(name=name, status='fail')

        checks = dict.fromkeys(('sram/core', 'sram/functional'))
        seconds = {'sram/core': 2, 'sram/functional': 1}
        with patch.object(run_all, 'BUILD', self.build), patch.object(run_all, 'run_one', side_effect=fail), \
                patch.object(run_all, 'CHECKS', checks), patch.object(run_all, 'TYPICAL_SECONDS', seconds):
            with patch.object(check, 'record_core_export') as record:
                run_all.run_checks(2, 1)
                record.assert_not_called()
        self.assertEqual(called, ['sram/core', 'sram/functional'])

    def test_producer_records_the_bytes_written_even_if_a_trace_changes_before_return(self):
        trace = self.core / 'tt-trace.json'
        data = self.trace
        expected = trace.read_bytes()

        def emit(work, contract, aliases):
            producer.bench.write_json(work / 'stimulus.json', self.export)
            for corner in self.corners:
                producer.bench.write_json(work / f'{corner}-trace.json', data)
            self.assertEqual(trace.read_bytes(), expected)
            trace.write_bytes(expected[:-1] + b' ')
            return {}, {}, []

        with patch.object(producer.bench, 'traces', emit):
            _, _, _, digests = producer.traces_with_digests(self.core, self.contract, {})
        self.assertEqual(digests['tt-trace.json'], sha256(expected).hexdigest())
        self.assertEqual(digests, json.loads(self.result.read_bytes())['measurements']['export_sha256'])
        self.record()
        with self.assertRaisesRegex(ValueError, 'tt-trace.json: SHA-256 mismatch'):
            self.load()

    def test_missing_producer_digest_cannot_be_reconstructed_at_handoff(self):
        result = json.loads(self.result.read_bytes())
        del result['measurements']['export_sha256']['stimulus.json']
        write_json(self.result, result)
        with self.assertRaisesRegex(ValueError, 'core result is missing valid trace or stimulus digests'):
            self.record()

    def test_rejects_waveform_with_wrong_edge_address(self):
        self.pins[0][4] ^= 1
        self.trace[0]['sampled_inputs'][3] ^= 1
        self.publish()
        self.record()
        with self.assertRaisesRegex(ValueError, 'Cycle 0: waveform differs from ordered edge pins'):
            self.load()

    def test_replay_controls_reject_mislabeled_faults(self):
        bits = self.contract.port_bits['DOUT']
        views = dict.fromkeys(('address-alias', 'swapped-read-bits', 'select-dropped-high'))

        def mismatch(cycle, observed, source):
            sample = Sample(cycle, 'settled', 0, Access(False, False, 0, 0))
            return TraceMismatch(sample, cycle, '01', observed, bits, label=f'tt {source} versus scoreboard')

        alias = mismatch(9, '00', 'Verilog')
        swap = mismatch(1, '10', 'Verilog')
        for name, faults in (('address-alias', [swap]), ('swapped-read-bits', [alias, alias]),
                             ('address-alias', [mismatch(9, '00', 'transistor')])):
            with self.subTest(name=name, faults=faults), patch.object(check, 'replay_corner', side_effect=faults), \
                    self.assertRaisesRegex(AssertionError, f'{name}: unexpected mismatch'):
                check.replay_controls(views, None, self.contract, (), ['xx', '01'], bits)

    def test_registered_replay_waits_for_a_delayed_successful_export(self):
        run_thread_fixture(self.assert_delayed_export, 'SRAM producer and consumer',
                           REPLAY_FIXTURE_SECONDS)
        self.assertEqual(tuple(self.load()), self.corners)

    def assert_delayed_export(self):
        # Release the producer when the replay thread waits on its future. If
        # the wait is removed, entering the consumer releases it instead.
        from threading import current_thread
        scheduler = current_thread()
        producer_running = Event()
        consumer_arrived = Event()
        self.record()
        start_ns = self.started

        class Pool(ThreadPoolExecutor):
            def submit(pool, function, name, *args):
                future = super().submit(function, name, *args)
                if name == 'sram/core':
                    get_result = future.result

                    def wait_for_producer():
                        if current_thread() is not scheduler:
                            consumer_arrived.set()
                        return get_result()

                    future.result = wait_for_producer
                return future

        def run(name, jobs, store):
            nonlocal start_ns
            if name == 'sram/core':
                self.assertFalse(self.receipt.exists())
                producer_running.set()
                wait_for_event(consumer_arrived, 'SRAM producer waiting for replay consumer', REPLAY_EVENT_SECONDS)
                self.publish()
                # A timestamp taken after the producer finishes is too late.
                start_ns = self.result.stat().st_mtime_ns + 1
            else:
                try:
                    wait_for_event(producer_running, 'SRAM replay consumer waiting for producer',
                                   REPLAY_EVENT_SECONDS)
                    self.assertEqual(tuple(self.load()), self.corners)
                finally:
                    consumer_arrived.set()
            return dict(name=name, status='pass')

        with patch.object(run_all, 'BUILD', self.build), patch.object(run_all, 'run_one', run), \
                patch.object(run_all, 'CHECKS', dict.fromkeys(('sram/core', 'sram/functional'))), \
                patch.object(run_all.time, 'time_ns', side_effect=lambda: start_ns), \
                patch.object(run_all, 'ThreadPoolExecutor', Pool):
            rows = run_all.run_checks(2, 1)
        self.assertEqual([row['status'] for row in rows], ['pass', 'pass'])

    def test_producer_and_consumer_waits_report_missing_signals(self):
        self.assertEqual(REPLAY_EVENT_SECONDS, 5)
        self.assertEqual(REPLAY_FIXTURE_SECONDS, 2)
        actual_wait = wait_for_event
        for operation in ('SRAM producer waiting for replay consumer',
                          'SRAM replay consumer waiting for producer'):
            with self.subTest(operation=operation):
                def withhold(event, label, timeout):
                    if label == operation:
                        return actual_wait(Event(), label, .05)
                    return actual_wait(event, label, timeout)

                with (patch(__name__ + '.wait_for_event', new=withhold),
                      self.assertRaisesRegex(FixtureHang, operation + ' hung')):
                    self.test_registered_replay_waits_for_a_delayed_successful_export()
                self.assertEqual(self.receipt.exists(), operation.startswith('SRAM replay consumer'))

    def test_replay_requires_an_already_submitted_producer(self):
        self.record()
        for order in (['sram/functional'], ['sram/functional', 'sram/core']):
            with self.subTest(order=order), patch.object(run_all, 'BUILD', self.build), \
                    patch.object(run_all, 'check_order', return_value=order), \
                    patch.object(run_all, 'run_one', return_value={'status': 'fail'}) as run:
                replay = run_all.run_checks(2, 1)[0]
                self.assertEqual(replay['status'], 'could not run')
                self.assertIn('sram/core to be submitted first', replay['error'])
                self.assertNotIn('sram/functional', [call.args[0] for call in run.call_args_list])
