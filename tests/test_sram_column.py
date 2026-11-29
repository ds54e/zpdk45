# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Column loading, coverage and waveform judgements without ngspice."""

from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.common import CheckFailure
from checks.mixed import execution
from checks.sram.column import check
from checks.sram.column.measure import control_detected, measure
from examples.sram.column.bench import NODES, OPERATIONS, PERIOD_PS, stimulus
from examples.sram.column.circuit import LineLoad, bitlines, column


def ideal_samples():
    # Independent, rail-level trace for the three opposite-data patterns.
    time = list(range(0, 9601, 5))
    nodes = {name: [] for name in NODES}
    storage = {0: 0, 3: 0}
    for t in time:
        cycle = min(t // 800, 11)
        phase = t - cycle*800
        row = (0, 3, 0, 3)[cycle % 4]
        read = cycle % 4 >= 2
        word = ((0, 1), (1, 0), (0, 1))[cycle // 4]
        value = word[row == 3]
        sample = dict.fromkeys(NODES, 0)
        sample['pre_b'] = int(not (read and 25 <= phase <= 255))
        sample[f'wl{row}'] = int(300 <= phase <= 600)
        sample['sense'] = int(read and 405 <= phase <= 585)
        if not read and 240 <= phase <= 660:
            sample[f'wr{value}'] = 1
            if phase >= 300:
                storage[row] = value
        for site in (0, 3):
            sample[f'q{site}'] = storage[site]
            sample[f'qb{site}'] = 1 - storage[site]
        for tap in ('', '0', '3'):
            sample['bl'+tap] = value if phase >= 300 else 1
            sample['blb'+tap] = 1-value if phase >= 300 else 1
        sample['out'], sample['out_b'] = (value, 1-value) if sample['sense'] else (1, 1)
        for name in nodes:
            nodes[name].append(sample[name])
    return time, nodes


def modified_samples(*changes):
    time, nodes = ideal_samples()
    for cycle, phase, node, value in changes:
        nodes[node][(cycle*PERIOD_PS + phase)//5] = value
    return time, nodes


FAULT_SAMPLES = {
    'short': [(2, 400, 'blb', .001)],
    'missing_precharge': [(2, 240, 'pre_b', 1), (2, 285, 'bl', 0)],
    'unselected_wordline': [(5, 455, 'wl0', 1), (5, 455, 'q0', 0)],
}


class ColumnTests(unittest.TestCase):
    def test_line_sections_and_device_taps(self):
        load = LineLoad(3, .5, 4, .1)
        self.assertEqual(load.segments_um, (2, 3, 3, 3, 2))
        elements = [line.split() for line in bitlines(load)]
        for line in ('bl', 'blb'):
            resistors = [r for r in elements if r[0].startswith('R'+line+'_')]
            self.assertEqual([(r[1], r[2]) for r in resistors],
                             list(zip([line, line+'0', line+'1', line+'2', line+'3'],
                                      [line+'0', line+'1', line+'2', line+'3', line+'_end'])))
            self.assertAlmostEqual(sum(float(r[3]) for r in resistors), 52)
            caps = [c for c in elements if c[0].startswith('C'+line+'_')]
            self.assertEqual(len(caps), 10)
            self.assertAlmostEqual(sum(float(c[3].removesuffix('f')) for c in caps), 1.3)
        devices = column(load)
        self.assertIn('Xnear bl0 blb0 wl0 vdd 0 q0 qb0 site', devices)
        self.assertIn('Xfar bl3 blb3 wl3 vdd 0 q3 qb3 site', devices)
        for row in (1, 2):
            for line in ('bl', 'blb'):
                off, = [d.split() for d in devices if d.startswith(f'Xoff_{line}{row} ')]
                self.assertEqual(off[2:6], ['0', f'{line}{row}', '0', 'nfet_core_x'])

    def test_history_and_both_reversal_directions(self):
        rows = measure(*ideal_samples(), 1)
        self.assertEqual(len(rows), len(OPERATIONS))
        self.assertFalse([r for r in rows if r['errors']])
        for row, bits in [(0, [0, 1, 0]), (3, [1, 0, 1])]:
            writes = [r for r in rows if r['row'] == row and r['operation'] == 'write']
            self.assertEqual([r['previous'] for r in writes[1:]], bits[:-1])
            self.assertEqual([r['final'] for r in writes], bits)
            self.assertEqual([r['sensed'] for r in rows if r['row'] == row
                              and r['operation'] == 'read'], bits)
        for fault in ('short', 'missing_precharge', 'unselected_wordline'):
            self.assertFalse(control_detected(fault, rows))
        with self.assertRaises(ValueError):
            stimulus(1, 'unknown')

    def test_read_needs_both_line_taps_and_both_output_rails(self):
        time, nodes = ideal_samples()
        nodes['blb3'][(2*PERIOD_PS+400)//5] = .049
        nodes['out_b'][(2*PERIOD_PS+550)//5] = .79
        row = measure(time, nodes, 1)[2]
        self.assertEqual(row['errors'], ['row tap differential', 'sense output'])

    def test_measurement_rules_reject_each_waveform_defect(self):
        cases = (
            ('selected wordline low', [(2, 455, 'wl0', 0)]),
            ('wrong prior state', [(4, 0, 'q0', .3)]),
            ('stored bit after release', [(0, 800, 'q0', .3)]),
            ('read upset', [(2, 455, 'q0', 1)]),
            ('sense enable mistimed', [(2, 400, 'sense', 1)]),
            ('sense enable mistimed', [(2, 550, 'sense', 0)]),
            ('precharge still active', [(2, 455, 'pre_b', 0)]),
            ('write driver active during read', [(2, 455, 'wr0', 1)]),
            ('write driver active during read', [(2, 455, 'wr1', 1)]),
            ('bitlines not precharged', [(2, 285, 'bl', .79), (2, 285, 'blb', .79)]),
            ('bitlines not precharged', [(2, 285, 'bl', .90)]),
        )
        for error, changes in cases:
            cycle = changes[0][0]
            with self.subTest(error=error, changes=changes):
                rows = measure(*modified_samples(*changes), 1)
                self.assertEqual(rows[cycle]['errors'], [error])

    def test_faults_need_their_physical_signature(self):
        time, nodes = ideal_samples()
        base = 2*800
        nodes['blb'][(base+400)//5] = .001
        rows = measure(time, nodes, 1)
        self.assertTrue(control_detected('short', rows))
        self.assertFalse(control_detected('missing_precharge', rows))
        nodes['pre_b'][(base+240)//5] = 1
        rows = measure(time, nodes, 1)
        self.assertFalse(control_detected('missing_precharge', rows))
        nodes['bl'][(base+285)//5] = 0
        rows = measure(time, nodes, 1)
        self.assertTrue(control_detected('missing_precharge', rows))
        self.assertFalse(control_detected('short', rows))

    def test_unselected_transient_upset_and_stuck_wordline(self):
        time, nodes = ideal_samples()
        sample = (5*800+455)//5
        nodes['wl0'][sample] = 1
        rows = measure(time, nodes, 1)
        self.assertFalse(control_detected('unselected_wordline', rows))
        nodes['q0'][sample] = 0
        rows = measure(time, nodes, 1)
        self.assertTrue(control_detected('unselected_wordline', rows))
        self.assertEqual(rows[5]['errors'], ['unselected wordline high', 'unselected storage disturbed'])
        rows[0]['errors'].append('earlier failure')
        self.assertFalse(control_detected('unselected_wordline', rows))

    def test_controls_refuse_partial_or_wrong_signatures(self):
        cases = (
            ('short', 2, [(2, 400, 'bl', 1), (2, 400, 'blb', 0)], 'sense differential'),
            ('missing_precharge', 2, [(2, 240, 'pre_b', 1)], 'precharge pulse missing'),
            ('missing_precharge', 2, [(2, 285, 'bl', 0)], 'bitlines not precharged'),
            ('unselected_wordline', 5, [(5, 455, 'wl0', 1)], 'unselected wordline high'),
            ('unselected_wordline', 5, [(5, 455, 'q0', 0)], 'unselected storage disturbed'),
        )
        for fault, cycle, changes, error in cases:
            with self.subTest(fault=fault, changes=changes):
                rows = measure(*modified_samples(*changes), 1)
                self.assertEqual(rows[cycle]['errors'], [error])
                self.assertFalse(control_detected(fault, rows))

    def test_short_needs_the_measurement_error_and_precharged_bitlines(self):
        changes = FAULT_SAMPLES['short']
        rows = measure(*modified_samples(*changes, (2, 285, 'bl', 0)), 1)
        self.assertEqual(rows[2]['errors'], ['bitlines not precharged', 'sense differential'])
        self.assertFalse(control_detected('short', rows))

        rows = measure(*modified_samples(*changes), 1)
        rows[2]['errors'].remove('sense differential')
        self.assertFalse(control_detected('short', rows))

    def test_controls_need_the_injected_operation(self):
        for fault, cycle in (('short', 2), ('missing_precharge', 2), ('unselected_wordline', 5)):
            with self.subTest(fault=fault):
                rows = measure(*modified_samples(*FAULT_SAMPLES[fault]), 1)
                self.assertTrue(control_detected(fault, rows))
                self.assertFalse(control_detected(fault, rows[:cycle]))
                rows[cycle]['row'] = 3 - rows[cycle]['row']
                self.assertFalse(control_detected(fault, rows))


class ColumnRunTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.version_probe = self.enterContext(patch.object(execution, 'run_process',
            return_value=CompletedProcess(['ngspice', '--version'], 0, stdout='ngspice-44.2')))

        def simulated_waveforms(work, spice, corner, fault=None):
            vdd = check.CORNERS[corner][0]
            time, nodes = modified_samples(*FAULT_SAMPLES.get(fault, ()))
            return time, {node: [vdd*v for v in volts] for node, volts in nodes.items()}

        self.enterContext(patch.object(check, 'waveforms', side_effect=simulated_waveforms))

    def test_run_reports_measured_coverage(self):
        result = check.run(self.work)
        self.assertEqual(result['counts'], dict(corners=3, reads=18, negative_controls=3))
        self.assertEqual(set(result['measurements']['controls']), set(FAULT_SAMPLES))
        self.assertEqual(self.version_probe.call_args.kwargs['timeout'], check.VERSION_HANG_GUARD_S)

    def test_run_requires_each_corner(self):
        for missing in ('tt', 'ss', 'ff'):
            with self.subTest(missing=missing):
                corners = {name: values for name, values in check.CORNERS.items() if name != missing}
                with patch.object(check, 'CORNERS', corners):
                    with self.assertRaisesRegex(CheckFailure, 'expected corners') as caught:
                        check.run(self.work)
                self.assertEqual(caught.exception.counts['corners'], 2)

    def test_run_requires_all_twelve_operations(self):
        with patch('checks.sram.column.measure.OPERATIONS', OPERATIONS[:10]):
            with self.assertRaisesRegex(CheckFailure, 'expected 12 operations, measured 10') as caught:
                check.run(self.work)
        self.assertEqual(caught.exception.counts['reads'], 12)

    def test_run_requires_the_write_read_history(self):
        def reordered(*args):
            rows = measure(*args)
            rows[-2:] = rows[-2:][::-1]
            return rows

        with patch.object(check, 'measure', side_effect=reordered):
            with self.assertRaisesRegex(CheckFailure, 'incorrect write/read history'):
                check.run(self.work)

    def test_run_requires_eighteen_measured_readbacks(self):
        def one_missing_readback(time, nodes, vdd):
            rows = measure(time, nodes, vdd)
            if vdd == 1:
                del rows[2]['sensed']
            return rows

        with patch.object(check, 'measure', side_effect=one_missing_readback):
            with self.assertRaisesRegex(CheckFailure, 'expected 18 readbacks, measured 17') as caught:
                check.run(self.work)
        self.assertEqual(caught.exception.counts['reads'], 17)

    def test_run_requires_each_reversal_direction_on_each_row(self):
        def one_missing_reversal(time, nodes, vdd):
            rows = measure(time, nodes, vdd)
            if vdd == .9:
                rows[cycle]['previous'] = rows[cycle]['final']
            return rows

        for cycle, row in ((4, 0), (5, 3), (8, 0), (9, 3)):
            with self.subTest(cycle=cycle, row=row):
                with patch.object(check, 'measure', side_effect=one_missing_reversal):
                    with self.assertRaisesRegex(CheckFailure, f'ss row {row}: missing write reversal direction'):
                        check.run(self.work)

    def test_run_requires_each_control_name(self):
        for missing in FAULT_SAMPLES:
            with self.subTest(missing=missing):
                faults = tuple(name for name in FAULT_SAMPLES if name != missing)
                with patch.object(check, 'FAULTS', faults):
                    with self.assertRaisesRegex(CheckFailure, 'expected controls') as caught:
                        check.run(self.work)
                self.assertEqual(caught.exception.counts['negative_controls'], 2)
                self.assertEqual(set(caught.exception.measurements['controls']), set(faults))

    def test_run_records_a_control_only_after_detection(self):
        with patch.dict(FAULT_SAMPLES, short=()):
            with self.assertRaisesRegex(CheckFailure, 'short did not produce the intended failure') as caught:
                check.run(self.work)
        self.assertEqual(caught.exception.counts['negative_controls'], 2)
        self.assertEqual(set(caught.exception.measurements['controls']),
                         {'missing_precharge', 'unselected_wordline'})
