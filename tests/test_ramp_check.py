# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the ramp structure, testbench vectors and waveforms without EDA tools."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.common import ROOT
from checks.digital.ramp import check, functional
from checks.digital.ramp.functional import (
    BUSY, CONVERSIONS, QUIET, WaveformMismatch, check_waveform, sample, stimulus,
)


SOURCE = ROOT/'examples/digital/ramp_ctrl/ramp_ctrl.v'
FAULT_NAMES = ('comparator-bypass', 'data-not-held', 'done-stuck-low', 'overflow')
HOLD_LOG = 'HOLD_PROTECTED_NET reset_sample\nHOLD_PROTECTED_NET cmp_sample\n'


def flop(d, q):
    return dict(type='DFF_X1', connections={'CLK': [2], 'D': [d], 'Q': [q]},
                port_directions={'CLK': 'input', 'D': 'input', 'Q': 'output'})


def synthesised_ramp():
    return dict(
        ports={name: dict(bits=[bit], direction='input')
               for name, bit in (('clk', 2), ('rst_n', 3), ('cmp', 4))},
        netnames={name: dict(bits=[bit]) for name, bit in
                  (('reset_sample', 5), ('running', 6), ('cmp_sample', 7), ('cmp_sync', 8))},
        cells={'reset_first': flop(3, 5), 'reset_second': flop(5, 6),
               'cmp_first': flop(4, 7), 'cmp_second': flop(7, 8)},
    )


class RampCheckTests(unittest.TestCase):
    def test_run_protects_both_synchronizer_nets(self):
        with patch.object(check, 'run_example') as routed:
            check.run(None)
        self.assertEqual(routed.call_args.kwargs, {'hold_dont_touch': ('reset_sample', 'cmp_sample')})

    def test_check_requires_the_protected_nets_and_both_direct_chains(self):
        synth = synthesised_ramp()
        flow = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(check, 'verify', return_value=({}, {})))

        def controls(log, circuit):
            (flow/'hold-repair.log').write_text(log)
            (flow/'synth.json').write_text(json.dumps({'modules': {'ramp_ctrl': circuit}}))
            counts = {}
            check.check_controls(flow, SimpleNamespace(out=flow), None, 'ramp_ctrl',
                                 SOURCE, None, counts, {})
            return counts

        counts = controls(HOLD_LOG, synth)
        self.assertEqual(counts['hold_protected_nets'], ['reset_sample', 'cmp_sample'])
        self.assertTrue(counts['synchronizer_second_driver_refused'])
        for log in (HOLD_LOG.splitlines()[0], HOLD_LOG + 'HOLD_PROTECTED_NET start\n',
                    HOLD_LOG.replace('cmp_sample', 'reset_sample')):
            with self.subTest(log=log), self.assertRaisesRegex(AssertionError, 'hold protection'):
                controls(log, synth)

        for name, raw, inter in (('reset', 3, 5), ('cmp', 4, 7)):
            broken = deepcopy(synth)
            broken['cells'][name + '_second']['connections']['D'] = [9]
            with self.subTest(chain=name), self.assertRaisesRegex(AssertionError, 'must load only'):
                controls(HOLD_LOG, broken)
            for bit in (raw, inter):
                branched = deepcopy(synth)
                branched['cells']['extra'] = flop(bit, 9)
                with self.subTest(chain=name, extra_load=bit), self.assertRaisesRegex(
                        AssertionError, 'must load only'):
                    controls(HOLD_LOG, branched)
            wrong_type = deepcopy(synth)
            wrong_type['cells'][name + '_first']['type'] = 'BUF_X1'
            with self.subTest(chain=name), self.assertRaisesRegex(AssertionError, 'connect directly'):
                controls(HOLD_LOG, wrong_type)

    def test_synchronizer_flip_flop_pins_match_the_scalar_nets(self):
        self.assertEqual(check.require_synchronizers(HOLD_LOG, synthesised_ramp()),
                         ['reset_sample', 'cmp_sample'])
        # Keep bit 4 on D so the malformed pin still counts as the sole load.
        for pin, bits in (('D', [4, 9]), ('Q', [9]), ('CLK', [9])):
            broken = synthesised_ramp()
            broken['cells']['cmp_first']['connections'][pin] = bits
            with self.subTest(pin=pin), self.assertRaisesRegex(
                    AssertionError, 'cmp must connect directly'):
                check.require_synchronizers(HOLD_LOG, broken)

    def test_synchronizer_first_stage_cannot_drive_an_output(self):
        broken = synthesised_ramp()
        broken['ports']['sample_output'] = dict(bits=[7], direction='output')
        with self.assertRaisesRegex(AssertionError, 'cmp_sample must load only'):
            check.require_synchronizers(HOLD_LOG, broken)

    def test_each_synchronizer_stage_rejects_a_second_q_driver(self):
        for name in ('reset_sample', 'running', 'cmp_sample', 'cmp_sync'):
            with self.subTest(net=name):
                broken = synthesised_ramp()
                bit, = broken['netnames'][name]['bits']
                broken['netnames']['alias'] = dict(bits=[bit])
                broken['cells']['extra_driver'] = flop('0', bit)
                with self.assertRaisesRegex(AssertionError, rf'{name} .*extra_driver\.Q'):
                    check.require_synchronizers(HOLD_LOG, broken)

    def test_synchronizer_stage_rejects_another_output_pin_on_the_same_cell(self):
        broken = synthesised_ramp()
        cell = broken['cells']['cmp_first']
        cell['connections']['QN'] = [7]
        cell['port_directions']['QN'] = 'output'
        with self.assertRaisesRegex(AssertionError, r'cmp_sample .*cmp_first\.QN'):
            check.require_synchronizers(HOLD_LOG, broken)

    def test_synchronizer_second_stage_allows_consumers(self):
        synth = synthesised_ramp()
        for name, bit, consumer_q in (('running', 6, 9), ('cmp_sync', 8, 10)):
            synth['ports'][name] = dict(bits=[bit], direction='output')
            synth['cells'][name + '_consumer'] = flop(bit, consumer_q)
        self.assertEqual(check.require_synchronizers(HOLD_LOG, synth), ['reset_sample', 'cmp_sample'])

    def test_each_named_fault_changes_the_real_rtl(self):
        self.assertEqual(set(functional.FAULTS), set(FAULT_NAMES))
        original = SOURCE.read_text()
        for fault in FAULT_NAMES:
            with self.subTest(fault=fault):
                self.assertNotEqual(functional.faulty_source(SOURCE, fault), original)

    def test_fault_rejects_missing_or_duplicated_edit_site(self):
        source = Path(self.enterContext(tempfile.TemporaryDirectory()))/'ramp_ctrl.v'
        original = SOURCE.read_text()
        for altered in (original.replace("count == 4'd14", "count == 4'd13"), original + original):
            source.write_text(altered)
            with self.assertRaisesRegex(AssertionError, 'Cannot apply overflow'):
                functional.faulty_source(source, 'overflow')


class RampWaveformTests(unittest.TestCase):
    def test_comparator_is_driven_on_both_sides_of_the_sampling_edge(self):
        pins, placements = stimulus()
        starts = {case.name: start for case, start in placements}
        for name, phase in (('low-phase', -1), ('high-phase', 1), ('sample-edge', 0)):
            start = starts[name]
            edge = sample(start + 4, phase)
            with self.subTest(case=name):
                self.assertEqual(pins[sample(start)], (1, 1, 0))
                self.assertEqual((pins[edge-1][2], pins[edge][2]), (0, 1))
                self.assertEqual((edge >> 1) & 1, int(phase >= 0))

    def test_stimulus_drives_boundary_codes_and_a_start_during_a_ramp(self):
        pins, placements = stimulus()
        cases = {case.name: (case, start) for case, start in placements}
        for name, end, code in (('already-high', 1, 0), ('before-start-pulse', 1, 0),
                                ('code-14', 15, 14), ('no-trip', 15, 15)):
            with self.subTest(case=name):
                case, start = cases[name]
                self.assertEqual(pins[sample(start)][:2], (1, 1))
                self.assertEqual(case.outcomes, ((end, code),))
        _, start = cases['already-high']
        self.assertEqual([pins[sample(start + offset)][2] for offset in (-2, -1, 0, 1)], [1] * 4)
        _, start = cases['before-start-pulse']
        self.assertEqual([pins[sample(start + offset)][2] for offset in (-3, -2, -1, 0)], [0, 1, 0, 0])
        _, start = cases['code-14']
        edge = sample(start + 13, -1)
        self.assertEqual((pins[edge-1][2], pins[edge][2]), (0, 1))
        _, start = cases['no-trip']
        self.assertFalse(any(cmp for _, _, cmp in pins[sample(start):sample(start + 16)]))
        case, start = cases['low-phase']
        self.assertEqual(case.outcomes, ((6, 5),))
        self.assertEqual([pins[sample(start + offset)][1] for offset in range(4)], [1, 0, 1, 0])

    def test_stimulus_resets_during_a_ramp_and_converts_after_reset(self):
        pins, placements = stimulus()
        cases = {case.name: (case, start) for case, start in placements}
        reset_case, start = cases['reset-during-ramp']
        self.assertEqual(reset_case.outcomes, ((6, None),))
        self.assertEqual([pins[sample(start + offset)][0] for offset in range(8)],
                         [1, 1, 1, 1, 0, 0, 0, 1])
        self.assertEqual(pins[sample(start)][1], 1)
        case, next_start = cases['after-reset']
        self.assertGreaterEqual(next_start, start + 9)
        self.assertEqual(pins[sample(next_start)], (1, 1, 0))
        self.assertEqual(pins[sample(next_start + 4, -1)][2], 1)
        self.assertEqual(case.outcomes, ((6, 5),))

    def test_outputs_must_be_quiet_after_initial_reset(self):
        case = next(case for case in CONVERSIONS if case.name == 'already-high')
        start = 4
        trace = [QUIET] * sample(start) + [BUSY] * 4 + [(0, 0, 1)] * 4
        check_waveform(trace, [(case, start)])
        trace[sample(2)] = (0, 1, 0)
        with self.assertRaisesRegex(WaveformMismatch, 'Initial reset'):
            check_waveform(trace, [(case, start)])

    def test_coincident_edge_requires_a_consistent_completion_cycle_and_code(self):
        case = next(case for case in CONVERSIONS if case.name == 'sample-edge')
        start = 4
        for cycle, code in ((6, 5), (7, 6), (6, 6), (7, 5)):
            trace = [QUIET] * sample(start) + [BUSY] * (4 * cycle) + [(0, code, 1)] * 12
            with self.subTest(cycle=cycle, code=code):
                if cycle == code + 1:
                    results, _ = check_waveform(trace, [(case, start)])
                    self.assertEqual(results[case.name], dict(end_cycle=cycle, code=code))
                else:
                    with self.assertRaisesRegex(WaveformMismatch, 'sample-edge at cycle'):
                        check_waveform(trace, [(case, start)])

    def test_valid_code_and_done_must_hold_on_both_clock_phases(self):
        case = next(case for case in CONVERSIONS if case.name == 'no-trip')
        start = 4
        trace = [QUIET] * sample(start) + [BUSY] * 60 + [(0, 15, 1)] * 12
        check_waveform(trace, [(case, start)])
        for bad in ((0, 0, 1), (0, 15, 0), (1, 15, 1)):
            broken = trace.copy()
            broken[sample(start + 16, 1)] = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(
                    WaveformMismatch, 'no-trip at cycle 16, step 1'):
                check_waveform(broken, [(case, start)])


class RampVerificationTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.netlist = self.out/'synth.v'
        self.library = self.out/'cells.v'
        self.pins, self.placements = stimulus()
        self.trace = [QUIET] * len(self.pins)
        stops = [sample(start) for _, start in self.placements[1:]] + [len(self.trace)]
        for (case, start), stop in zip(self.placements, stops, strict=True):
            cycle, code = case.outcomes[0]
            begin, end = sample(start), sample(start + cycle)
            self.trace[begin:end] = [BUSY] * (end - begin)
            self.trace[end:stop] = [QUIET if code is None else (0, code, 1)] * (stop - end)
        self.stage = self.enterContext(patch.object(functional.Runner, 'stage'))
        self.enterContext(patch.object(functional, 'executable', return_value='yosys'))
        self.enterContext(patch.object(functional, 'read_trace', side_effect=self.simulation_trace))

    def simulation_trace(self, path, _pins):
        trace = self.trace.copy()
        if path.stem in FAULT_NAMES:
            _, start = self.placements[0]
            trace[sample(start)] = QUIET
        return trace

    def verify(self):
        return functional.verify(self.out, 'ramp_ctrl', SOURCE, self.netlist, self.library, 1)

    def test_verify_compares_mapped_outputs_and_runs_the_equivalence_proof(self):
        with patch.object(functional, 'compare_mapped', wraps=functional.compare_mapped) as compare:
            counts, controls = self.verify()
        _, fixed = check_waveform(self.trace, self.placements)
        compare.assert_called_once_with(fixed, fixed)
        proof = self.out/'functional/equivalence.ys'
        self.stage.assert_any_call('equivalence', ['yosys', '-s', proof], [proof])
        self.assertIn(f'read_verilog "{self.library}" "{self.netlist}"', proof.read_text())
        self.assertIn('equiv_status -assert', proof.read_text().splitlines())
        self.assertTrue(counts['mapped_verilog_equivalence'])
        self.assertEqual(set(controls), set(FAULT_NAMES))

    def test_verify_checks_the_mapped_waveform_even_at_the_coincident_edge(self):
        def bad_mapped_sample(path, pins):
            trace = self.simulation_trace(path, pins)
            if path.stem == 'mapped':
                start = next(start for case, start in self.placements if case.name == 'sample-edge')
                trace[sample(start + 6)] = (0, 6, 1)
            return trace

        with patch.object(functional, 'read_trace', side_effect=bad_mapped_sample):
            with self.assertRaisesRegex(WaveformMismatch, 'sample-edge at cycle 6'):
                self.verify()
