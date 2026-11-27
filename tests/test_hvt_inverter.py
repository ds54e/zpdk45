# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure checks for the matched inverter geometry, references and measurements."""
from dataclasses import replace
import math
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.common import CheckFailure
from checks.examples.hvt_inverter import check, measure
from examples.analog.hvt_inverter import bench, layout
from examples.analog.sim.netlist import load
from generators.pcells.contracts import load_contracts

PINS = ['VDD', 'VSS', 'IN', 'OUT']
QUANTITIES = ('leakage_in_0', 'leakage_in_1', 'tPHL', 'tPLH')


class InverterLayout(unittest.TestCase):
    def test_pair_differs_only_on_the_two_marker_layers(self):
        pair = layout.build_pair()
        svt, hvt = pair['svt'], pair['hvt']
        self.assertEqual(svt.pins, hvt.pins)
        self.assertEqual([pin[2] for pin in svt.pins], PINS)
        self.assertEqual(len(svt.taps), 2)
        self.assertEqual(svt.taps, hvt.taps)
        self.assertEqual(svt.labels, hvt.labels)
        self.assertEqual(len(svt.rectangles), len(hvt.rectangles))
        layers = layout.marker_layers()
        marker_pairs = [(a, b) for a, b in zip(svt.rectangles, hvt.rectangles) if a != b]
        self.assertEqual(len(marker_pairs), 2)
        for a, b in marker_pairs:
            self.assertEqual(layout.drawing(a), layers['svt'])
            self.assertEqual(layout.drawing(b), layers['hvt'])
            self.assertEqual(a, replace(b, layer=a.layer, datatype=a.datatype))
        swapped = layout.swap_nmos_marker(hvt)
        differences = [(a, b) for a, b in zip(swapped.rectangles, hvt.rectangles) if a != b]
        self.assertEqual(differences, [marker_pairs[0]])
        self.assertEqual(swapped.pins, hvt.pins)
        self.assertEqual(swapped.taps, hvt.taps)
        self.assertTrue(all(d['parameters']['L'] == 500 for d in load('inv')['devices']))

    def test_reference_classes_dimensions_and_connections(self):
        for family, suffix in (('svt', 'core'), ('hvt', 'hvt')):
            with self.subTest(family=family):
                cell = f'INV_{family.upper()}'
                cdl = (check.EXAMPLE/f'{cell.lower()}.cdl').read_text()
                self.assertEqual(check.port_order(cdl), PINS)
                spec = check.verify_circuit(cdl, cdl, cell)
                self.assertEqual(len(spec['devices']), 2)
                for device, polarity, rail, width in zip(spec['devices'],
                                                          ('nfet', 'pfet'), ('VSS', 'VDD'), (1000, 2000)):
                    self.assertEqual(device['device'], f'{polarity}_{suffix}')
                    self.assertEqual(device['parameters'], dict(W=width, L=50, NF=1, M=1))
                    self.assertEqual(device['terminals'], dict(D='OUT', G='IN', S=rail, B=rail))
                for changed in (
                        cdl.replace(f'nfet_{suffix}', 'nfet_core' if family == 'hvt' else 'nfet_hvt'),
                        cdl.replace('W=1u', 'W=1.5u'),
                        cdl.replace('L=50n', 'L=55n', 1),
                        cdl.replace('M=1', 'M=2', 1),
                        cdl.replace('MN OUT IN VSS VSS', 'MN VSS IN OUT VSS'),
                        cdl.replace('VSS VSS nfet', 'VSS VDD nfet'),
                        cdl.replace('OUT IN VDD VDD', 'OUT VSS VDD VDD')):
                    with self.assertRaisesRegex(AssertionError, 'differ from its reference'):
                        check.verify_circuit(changed, cdl, cell)

    def test_electrical_control_changes_only_the_wrappers(self):
        hvt = (' .subckt INV_HVT VDD VSS IN OUT\n'
               'X1 OUT IN VSS VSS nfet_hvt_x W=1u L=50n NF=1 M=1\n'
               'X2 OUT IN VDD VDD pfet_hvt_x W=2u L=50n NF=1 M=1\n'
               '.ends INV_HVT\n')
        actual = check.svt_substitution(hvt, load_contracts())
        self.assertEqual(actual, hvt.replace('_hvt_x ', '_core_x '))


class InverterBench(unittest.TestCase):
    def deck(self, analysis, *, repeat=False):
        text, meta = bench.deck({'INV_SVT': ''}, ['.lib zpdk45_mc.lib tt', '.lib zpdk45_hvt_x.lib tt'],
                                PINS, analysis, repeat=repeat)
        return text, meta['INV_SVT']

    def test_stimulus_and_independent_repeats(self):
        nominal = dict(reltol=1e-3, abstol=1e-12, vntol=1e-6, pivrel=1e-3, pivtol=1e-13)
        for analysis, vin, start, step in (('leakage_in_0', 0, 1, -0.125),
                                          ('leakage_in_1', 1, 0, 0.125)):
            deck, meta = self.deck(analysis)
            repeated, repeated_meta = self.deck(analysis, repeat=True)
            self.assertEqual(meta['points'], 1)
            self.assertEqual(repeated_meta['points'], 9)
            for text in (deck, repeated):
                options, = (line.split()[1:] for line in text.splitlines() if line.startswith('.options '))
                self.assertEqual({name: float(value) for name, value in
                                  (option.split('=') for option in options)}, nominal)
                self.assertIn(f'VIN IN VSS {vin:g}\n', text)
                self.assertIn('let supply1_a = -vdd1#branch\n', text)
                self.assertIn('CLOAD1 OUT1 VSS 5e-15\n', text)
            self.assertIn('op\n', deck)
            self.assertIn(f'dc VIN {start:g} {vin:g} {step:g}\n', repeated)
            self.assertNotIn('\nop\n', repeated)
        deck, meta = self.deck('delay')
        repeated, repeated_meta = self.deck('delay', repeat=True)
        self.assertEqual(repeated_meta['max_step_s']*2, meta['max_step_s'])
        self.assertIn('PULSE(0 1 5e-10 2e-11 2e-11 9.8e-10 2e-09)', deck)
        self.assertIn('.temp 27\n', deck)
        self.assertIn('VDD1 VDD1 VSS 1\n', deck)
        self.assertIn('tran 5e-12 2e-09 0 5e-12\n', deck)
        self.assertIn('tran 2.5e-12 2e-09 0 2.5e-12\n', repeated)
        self.assertNotIn('.options ', deck)
        self.assertNotIn('.options ', repeated)

    def test_control_drives_both_labels_with_independent_rails_and_loads(self):
        text, waveforms = bench.deck({'INV_SVT': '* 1', 'INV_HVT': '* 2'}, [], PINS, 'leakage_in_0')
        self.assertIn('XDUT1 VDD1 VSS IN OUT1 INV_SVT\n', text)
        self.assertIn('XDUT2 VDD2 VSS IN OUT2 INV_HVT\n', text)
        self.assertIn('CLOAD2 OUT2 VSS 5e-15\n', text)
        self.assertIn('let supply2_a = -vdd2#branch\n', text)
        self.assertEqual(waveforms['INV_SVT']['file'], 'wave1.dat')
        self.assertEqual(waveforms['INV_HVT']['file'], 'wave2.dat')

    def test_dc_rail_and_supply_current_validation(self):
        for analysis, row, expected in (
                ('leakage_in_0', '0 0 0.9 1e-9', {'leakage_in_0': 1e-9, 'voh_v': 0.9}),
                ('leakage_in_1', '0 1 0.1 2e-9', {'leakage_in_1': 2e-9, 'vol_v': 0.1})):
            _, meta = self.deck(analysis)
            header = ' '.join(meta['columns'])+'\n'
            self.assertEqual(measure.assess(header+row, meta), expected)
            with self.assertRaisesRegex(ValueError, 'positive inward'):
                measure.assess(header+row.rsplit(' ', 1)[0]+' -1e-9', meta)
            with self.assertRaisesRegex(ValueError, 'the limit'):
                measure.assess(header+('0 0 0.899 1e-9' if analysis.endswith('0') else '0 1 0.101 1e-9'), meta)

    def test_dc_repeat_uses_exact_final_rail_on_both_sweep_grids(self):
        for analysis, start, step, vout in (('leakage_in_0', 1, -0.125, 0.95),
                                            ('leakage_in_1', 0, 0.125, 0.05)):
            with self.subTest(analysis=analysis):
                _, meta = self.deck(analysis, repeat=True)
                header = ' '.join(meta['columns'])
                points = [f'{i*step:g} {start+i*step:g} {vout:g} {(i+1)*1e-9:g}' for i in range(9)]
                self.assertEqual(measure.assess('\n'.join([header, *points]), meta)[analysis], 9e-9)
                with self.assertRaisesRegex(ValueError, 'point_count'):
                    measure.assess('\n'.join([header, *points[:-1]]), meta)
                with self.assertRaisesRegex(ValueError, 'requested input'):
                    measure.assess('\n'.join([header, *points[:-1], points[-2]]), meta)
                with self.assertRaisesRegex(ValueError, 'DC sweep grid'):
                    measure.assess('\n'.join([header, points[0], points[0], *points[2:]]), meta)

    def test_delays_are_from_corresponding_midpoints(self):
        _, meta = self.deck('delay')

        def wave(offset_ps):
            def pulse(ps):
                return min(1, max(0, (ps-500)/20)) - min(1, max(0, (ps-1500)/20))
            rows = [f'{ps}e-12 {pulse(ps)} {1-pulse(ps-offset_ps)}' for ps in range(0, 2001, 5)]
            return '\n'.join([' '.join(meta['columns']), *rows])

        delays = measure.assess(wave(23), meta)
        self.assertAlmostEqual(delays['tPHL']*1e12, 23)
        self.assertAlmostEqual(delays['tPLH']*1e12, 23)
        with self.assertRaisesRegex(ValueError, 'positive'):
            measure.assess(wave(-5), meta)
        with self.assertRaisesRegex(ValueError, 'time grid'):
            measure.assess(wave(23), self.deck('delay', repeat=True)[1])
        with self.assertRaisesRegex(ValueError, 'rail-to-rail pulse'):
            measure.assess(wave(23).replace('505e-12 0.25', '505e-12 0.2'), meta)

    def test_each_quantity_has_its_own_strict_repeat_margin(self):
        svt = dict(zip(QUANTITIES, (10, 10, 10, 10)))
        hvt = dict(zip(QUANTITIES, (7, 6, 15, 16)))
        svt_repeat = dict(zip(QUANTITIES, (9, 8, 10, 13)))
        hvt_repeat = dict(zip(QUANTITIES, (7, 6, 17, 15)))
        rows, rejected = measure.compare(dict(svt=svt, hvt=hvt), dict(svt=svt_repeat, hvt=hvt_repeat))
        self.assertEqual([row['margin'] for row in rows.values()], [2, 4, 4, 6])
        self.assertEqual([row['improvement'] for row in rows.values()], [3, 4, 5, 6])
        self.assertEqual(rejected, ['leakage_in_1', 'tPLH'])
        for key, row in rows.items():
            self.assertEqual(row['units'], measure.UNITS[key])
            self.assertEqual(row['svt'], svt[key])
            self.assertEqual(row['hvt'], hvt[key])
            self.assertEqual(row['hvt_over_svt'], hvt[key]/svt[key])
        _, rejected = measure.compare(dict(svt=svt, hvt=svt), dict(svt=svt, hvt=svt))
        self.assertEqual(rejected, list(QUANTITIES))
        for invalid in (math.inf, math.nan, -1, 0):
            with self.assertRaisesRegex(ValueError, 'finite positive'):
                measure.compare(dict(svt=svt, hvt=dict(hvt, tPLH=invalid)),
                                dict(svt=svt_repeat, hvt=hvt_repeat))

    def test_all_states_required_for_each_circuit_and_repeat(self):
        with patch.multiple(bench, LEAKAGE={'leakage_in_0': 0}, ANALYSES=('leakage_in_0', 'delay')):
            compare = runpy.run_path(measure.__file__)['compare']
            for index, label in enumerate(('original', 'repeat')):
                for family in ('svt', 'hvt'):
                    for quantity in QUANTITIES:
                        with self.subTest(label=label, family=family, quantity=quantity):
                            readings = [{cell: dict.fromkeys(QUANTITIES, 1.0) for cell in ('svt', 'hvt')}
                                        for _ in range(2)]
                            del readings[index][family][quantity]
                            with self.assertRaisesRegex(ValueError, f'{family.upper()} {label}.*{quantity}'):
                                compare(*readings)

    def test_observed_sweep_margin_rejects_same_model_roundoff(self):
        svt = dict(zip(QUANTITIES, (1.5055529664544792e-8, 3.910607919504475e-8,
                                    9.362324304251328e-12, 9.190078884852371e-12)))
        hvt = dict(zip(QUANTITIES, (2.6241408655411358e-9, 5.060067213229974e-9,
                                    1.1045482592087087e-11, 1.127405743570246e-11)))
        svt_repeat = dict(zip(QUANTITIES, (1.5055200096574656e-8, 3.910607918657621e-8,
                                          9.372186721183618e-12, 9.273232509518974e-12)))
        hvt_repeat = dict(zip(QUANTITIES, (2.6241364962063807e-9, 5.060050280218565e-9,
                                          1.1130338729699774e-11, 1.1387885131771409e-11)))
        rows, rejected = measure.compare(dict(svt=svt, hvt=hvt),
                                         dict(svt=svt_repeat, hvt=hvt_repeat))
        second_label = dict(svt, leakage_in_1=3.910607919504469e-8)
        second_repeat = dict(svt_repeat, leakage_in_0=1.5055200097442017e-8,
                             leakage_in_1=3.9106079186576055e-8)
        control_rows, control_rejected = measure.compare(dict(svt=svt, hvt=second_label),
                                                         dict(svt=svt_repeat, hvt=second_repeat))
        self.assertEqual(rejected, [])
        self.assertEqual(rows['leakage_in_0']['margin'], 6.591359402730035e-13)
        self.assertEqual(rows['leakage_in_1']['margin'], 3.3866022817720096e-14)
        self.assertEqual(control_rejected, list(QUANTITIES))
        row = control_rows['leakage_in_1']
        self.assertEqual(row['improvement'], 5.955700410381799e-23)
        self.assertEqual(row['margin'], 1.693727081329699e-17)
        self.assertEqual(check.judge_electrical(rows, rejected, control_rows, control_rejected), [])


class InverterNativeDecisions(unittest.TestCase):
    def setUp(self):
        self.swap_status = 1
        self.public_calls = []
        self.simulations = []
        svt = [dict(zip(QUANTITIES, row)) for row in ((15e-9, 39e-9, 9.4e-12, 9.2e-12),
                                                     (15.01e-9, 39.01e-9, 9.5e-12, 9.3e-12))]
        hvt = [dict(zip(QUANTITIES, row)) for row in ((2.6e-9, 5.1e-9, 11e-12, 11.3e-12),
                                                     (2.61e-9, 5.11e-9, 11.1e-12, 11.4e-12))]
        self.runs = {'svt': {'INV_SVT': svt}, 'hvt': {'INV_HVT': hvt},
                     'same_svt_models': {'INV_SVT': svt, 'INV_HVT': [dict(row) for row in svt]}}
        self.enterContext(patch.object(check, 'Native'))
        self.enterContext(patch.object(check, 'tool_versions', return_value={}))
        self.enterContext(patch.object(layout, 'write_gds'))
        self.enterContext(patch.object(check, 'invoke', side_effect=self.public_tool))
        self.enterContext(patch.object(check, 'extracted_spice', side_effect=self.extraction))
        self.enterContext(patch.object(check, 'guarded_circuit', side_effect=self.guarded))
        self.enterContext(patch.object(check, 'sweep', side_effect=self.simulate))

    def public_tool(self, argv, work, label):
        self.public_calls.append(label)
        argv[argv.index('--report')+1].write_text('Stubbed report\n')
        if label.startswith('marker_swap') and label.endswith('-lvs'):
            expected = 'inv_hvt.cdl' if label == 'marker_swap-lvs' else 'marker_swap.cdl'
            self.assertEqual(argv[argv.index('--netlist')+1].name, expected)
        return SimpleNamespace(returncode=self.swap_status if label == 'marker_swap-lvs' else 0)

    def extraction(self, report, cell):
        cdl = (check.EXAMPLE/f'{cell.lower()}.cdl').read_text().replace('.SUBCKT', '.subckt')
        return cdl.replace(' nfet_hvt ', ' nfet_core ') if report.stem.startswith('marker_swap') else cdl

    def guarded(self, native, family, pins, spec, contracts):
        body = self.extraction(Path(family), spec['circuit'])
        return body.replace('\nM', '\nX').replace(' W=', '_x W='), []

    def simulate(self, work, circuits, pins, libraries, counts, native):
        self.simulations.append(work.name)
        self.assertEqual(circuits.keys(), self.runs[work.name].keys())
        if work.name == 'same_svt_models':
            for body in circuits.values():
                self.assertIn(' nfet_core_x ', body)
                self.assertIn(' pfet_core_x ', body)
        counts['benches_run'] += 6
        return self.runs[work.name]

    def run_check(self):
        with tempfile.TemporaryDirectory() as work:
            return check.run(work)

    def assert_controls_ran(self):
        self.assertEqual(self.public_calls[-3:],
                         ['marker_swap-drc', 'marker_swap-lvs', 'marker_swap_reclassified-lvs'])
        self.assertEqual(self.simulations, ['svt', 'hvt', 'same_svt_models'])

    def test_both_controls_run_and_count(self):
        result = self.run_check()
        self.assert_controls_ran()
        self.assertEqual(result['counts'], dict(drc_clean=2, lvs_matched=2, benches_run=18, negative_controls=2))
        control = result['measurements']['same_svt_models']
        self.assertEqual(control['rejected'], list(QUANTITIES))
        for row in control['comparison'].values():
            self.assertEqual(row['improvement'], 0)
            self.assertGreater(row['margin'], 0)

    def test_native_rejects_failed_electrical_comparison(self):
        self.runs['hvt']['INV_HVT'][0]['tPHL'] = 9.3e-12
        with self.assertRaisesRegex(CheckFailure, 'Insufficient electrical separation: tPHL'):
            self.run_check()
        self.assert_controls_ran()

    def test_native_rejects_one_control_quantity_that_passes(self):
        for row in self.runs['same_svt_models']['INV_HVT']:
            row['leakage_in_1'] -= 1e-9
        with self.assertRaisesRegex(CheckFailure, 'passed: leakage_in_1') as failure:
            self.run_check()
        self.assert_controls_ran()
        control = failure.exception.measurements['same_svt_models']
        self.assertEqual(control['rejected'], ['leakage_in_0', 'tPHL', 'tPLH'])
        row = control['comparison']['leakage_in_1']
        self.assertGreater(row['improvement'], row['margin'])

    def test_native_rejects_zero_dc_repeat_margin(self):
        quantity = 'leakage_in_0'
        for family in ('svt', 'hvt'):
            original, repeat = self.runs[family][f'INV_{family.upper()}']
            repeat[quantity] = original[quantity]
        with self.assertRaisesRegex(CheckFailure, 'Inverter comparison has a zero repeat margin for leakage_in_0'):
            self.run_check()
        self.assert_controls_ran()

    def test_native_rejects_zero_same_model_dc_margin(self):
        quantity = 'leakage_in_1'
        for original, repeat in self.runs['same_svt_models'].values():
            repeat[quantity] = original[quantity]
        with self.assertRaisesRegex(CheckFailure, 'Same-model control has a zero repeat margin for leakage_in_1'):
            self.run_check()
        self.assert_controls_ran()

    def test_native_rejects_a_missing_repeat_reading(self):
        del self.runs['hvt']['INV_HVT'][1]['leakage_in_1']
        with self.assertRaisesRegex(CheckFailure, 'HVT repeat is missing readings for leakage_in_1'):
            self.run_check()
        self.assert_controls_ran()

    def test_native_requires_exact_swap_mismatch_status(self):
        for code, exception, message in (
                (0, AssertionError, 'mismatch code 1'),
                (2, RuntimeError, 'could not run'),
                (3, AssertionError, 'mismatch code 1'),
                (-9, AssertionError, 'mismatch code 1')):
            with self.subTest(code=code):
                self.swap_status = code
                with self.assertRaisesRegex(exception, message):
                    self.run_check()
                self.assertEqual(self.public_calls[-2:], ['marker_swap-drc', 'marker_swap-lvs'])
