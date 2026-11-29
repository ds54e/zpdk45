# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Converter pin map, mapped sampling stages and conversion timing."""
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from checks.digital.paths.spice import Trace
from checks.mixed import check, converter
from checks.mixed.measurement import assess, expected, logic
from examples.analog.sim import netlist
from generators.io.cells import SPECS
from models.fit.limits import converter_lines


VIN = .625


def waveform(code=5, done_edge=6, *, drop_done=False, base=converter.RAMP_BASE_V,
             slope=converter.SLOPE_V_NS, step=converter.STEP_PS):
    period, start = converter.PERIOD_PS, converter.START_PS
    ramp_start = start + 600
    ramp_stop = start + done_edge*period
    cmp_trip = ramp_start + 1000*(VIN-base)/slope + 500
    fields = ['core_clk', 'core_input', 'cmp', 'vramp', 'controller_vdd', 'controller_vss',
              *converter.OUTPUTS]
    rows = []
    for t in (*range(0, converter.END_PS, step), converter.END_PS):
        cycle = (t-start) // period
        clk = int(converter.FIRST_PS <= t < converter.END_PS
                  and (t-converter.FIRST_PS) % period < period/2)
        ramp = base + max(0, min(t, ramp_stop)-ramp_start)*slope/1000
        cmp = int(t >= cmp_trip)
        done = int(cycle >= done_edge)
        data = code if done else 0
        if drop_done and cycle >= done_edge+1:
            done = 0
        enabled = min(1, max(0, .5+(t-ramp_start)/20)) if t < ramp_stop else 0
        rows.append((t, clk, VIN, cmp, ramp, 1., 0., enabled, done,
                     *((data >> i) & 1 for i in range(4))))
    return Trace(rows, fields)


class ConverterTests(unittest.TestCase):
    def test_pad_and_block_terminals(self):
        design = converter.connections()
        pads = design['pins']
        groups = {'IO_VDD': ('vdd',), 'IO_VSS': ('vss',), 'IO_ANA': ('vin', 'vramp', 'ibias'),
                  'IO_IN': ('clk', 'rst_n', 'start'), 'IO_OUT': converter.OUTPUTS}
        self.assertEqual({p for names in groups.values() for p in names}, set(pads))
        self.assertEqual(len(set(p['instance'] for p in pads.values())), len(pads))
        comparator = design['blocks']['comparator']['nets']
        self.assertEqual(set(comparator), set(netlist.load('comparator')['pins']))
        controller = design['blocks']['controller']['nets']
        self.assertEqual(controller['cmp'], comparator['CMP'])
        for master, names in groups.items():
            for pin in names:
                pad = pads[pin]
                with self.subTest(pin=pin):
                    self.assertEqual((pad['cell'], pad['plate']), (master, SPECS[master][2]))
                    self.assertIn(pad['plate'], pad['nets'])
                    for rail in ('VDD', 'VSS'):
                        self.assertEqual(pad['nets'][rail], comparator[rail])
                    if master == 'IO_ANA':
                        self.assertEqual(pad['nets']['ANA'], comparator[pin.upper()])
                    if master in ('IO_IN', 'IO_OUT'):
                        port = f'data[{pin[-1]}]' if pin.startswith('data') else pin
                        self.assertEqual(pad['nets']['Y' if master == 'IO_IN' else 'A'],
                                         controller[port])
        converter.verify_supplies(design)
        for rail in ('VDD', 'VSS'):
            with self.subTest(rail=rail):
                design = converter.connections()
                design['blocks']['controller']['nets'][rail] = 'open'
                with self.assertRaisesRegex(AssertionError, 'disconnected'):
                    converter.verify_supplies(design)

    def test_mapped_cdl_uses_installed_order_and_bypasses_only_second_d(self):
        module = {'ports': {pin: {'bits': [i]} for i, pin in enumerate(('clk', 'cmp', 'out'), 2)},
                  'netnames': {'cmp_sample': {'bits': [8]}, 'cmp_sync': {'bits': [4]}},
                  'cells': {name: {'type': 'DFF_X1', 'connections': {'CLK': [2], 'D': [d], 'Q': [q]}}
                            for name, d, q in [('a', 3, 8), ('b', 8, 4)]}}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root/'cdl').mkdir()
            (root/'cdl/zpdk45_std.cdl').write_text('.subckt DFF_X1 Q VSS CLK D VDD\n.ends DFF_X1\n')
            normal, counts = converter.controller_cdl(root, root, module, False)
            bypass, _ = converter.controller_cdl(root, root, module, True)
        wire = 'N'+'bit8'.encode().hex()
        self.assertEqual(counts, {'DFF_X1': 2})
        self.assertIn(f'X61 {wire} VSS clk cmp VDD DFF_X1', normal)
        self.assertIn(f'X62 out VSS clk {wire} VDD DFF_X1', normal)
        self.assertEqual(normal.replace(f'clk {wire} VDD', 'clk cmp VDD'), bypass)
        self.assertEqual(module['cells']['b']['connections']['D'], [8])

    def test_codes_and_completion_edges(self):
        period = converter.PERIOD_PS
        edges = [i*period for i in range(18)]
        equality = 4*period-1000
        for offset, codes in ((-41, {5: 6}), (-40, {5: 6, 6: 7}), (0, {5: 6, 6: 7}),
                              (10, {5: 6, 6: 7}), (11, {6: 7})):
            with self.subTest(offset=offset):
                self.assertEqual(expected(edges, equality, equality, 4*period+offset), codes)
        self.assertEqual(expected(edges, 4*period+1, 4*period+1, 4*period+5), {6: 7})
        self.assertEqual(expected(edges, 13*period-500, 13*period-500, 13*period+1), {14: 15, 15: 15})
        self.assertEqual(expected(edges, 14*period+1, 14*period+1, 14*period+500), {15: 15})
        for trip in (4*period-1, 5*period):
            with self.assertRaisesRegex(AssertionError, 'within one clock period'):
                expected(edges, 4*period, 4*period, trip)
        with self.assertRaisesRegex(AssertionError, 'by more than one code'):
            expected(edges, 4*period-1, 4*period+50, 5*period+11)
        self.assertEqual([logic(v) for v in (.1, .2, .8, .95)], [0, 0, 1, 1])
        with self.assertRaisesRegex(AssertionError, 'Unsettled'):
            logic(.5)

    def test_pad_waveform_rejects_early_done_wrong_code_and_lost_hold(self):
        row = assess(waveform(), VIN)
        self.assertEqual((row['code'], row['done_edge'], row['expected_codes']), (5, 6, [5]))
        for code, edge in ((4, 6), (5, 5)):
            with self.subTest(code=code, edge=edge), self.assertRaisesRegex(AssertionError, 'Wrong code'):
                assess(waveform(code, edge), VIN)
        with self.assertRaisesRegex(AssertionError, 'did not hold'):
            assess(waveform(drop_done=True), VIN)

    def test_wrong_slope_rejected_even_with_matching_code(self):
        for factor, code in ((1.5, 4), (2, 3)):
            with self.subTest(factor=factor):
                trace = waveform(code, code+1, slope=converter.SLOPE_V_NS * factor)
                with self.assertRaisesRegex(AssertionError, 'Incorrect ramp crossing time'):
                    assess(trace, VIN)

    def test_crossing_tolerance_rejects_five_percent_slope_error(self):
        trace = waveform(slope=converter.SLOPE_V_NS * 1.05)
        with self.assertRaisesRegex(AssertionError, 'Incorrect ramp crossing time'):
            assess(trace, VIN)

    def test_wrong_base_rejected(self):
        with self.assertRaisesRegex(AssertionError, 'Incorrect idle ramp base'):
            assess(waveform(base=converter.RAMP_BASE_V+.01), VIN)

    def test_step_limit_rejects_excessive_gap(self):
        self.assertLessEqual(converter.STEP_PS, 10)
        with self.assertRaisesRegex(AssertionError, 'Maximum transient step exceeded'):
            assess(waveform(step=converter.STEP_PS+1), VIN)

    def test_input_sweep_includes_both_ends_and_stays_in_range(self):
        points = set(converter.INPUTS_V)
        self.assertGreaterEqual(len(points), 5)
        self.assertEqual(len(points), len(converter.INPUTS_V))
        self.assertTrue({converter.LO, converter.HI} <= points)
        self.assertTrue(all(converter.LO <= vin <= converter.HI for vin in points))

    def test_wrong_ngspice_versions_refused_before_synthesis(self):
        for version in ('43', '44.2.1'):
            probe = CompletedProcess([], 0, stdout=f'** ngspice-{version} : Circuit level simulation program',
                                     stderr='')
            with self.subTest(version=version), tempfile.TemporaryDirectory() as temporary:
                with (patch.object(check, 'timed_command', return_value=probe) as command,
                      patch.object(check, 'command') as synthesis):
                    with self.assertRaisesRegex(ValueError, 'Tool version mismatch'):
                        check.run(Path(temporary))
                    command.assert_called_once()
                    synthesis.assert_not_called()
                    self.assertEqual(command.call_args.args[0][1:], ['--version'])
                    self.assertEqual(command.call_args.kwargs['timeout'], check.VERSION_HANG_GUARD_S)

    def test_unidentifiable_ngspice_versions_refused_before_synthesis(self):
        for stdout, stderr in (('Circuit level simulation program\n', ''),
                               ('** ngspice-44.2 : Circuit level simulation program\n',
                                '** ngspice-43 : Circuit level simulation program\n')):
            probe = CompletedProcess([], 0, stdout=stdout, stderr=stderr)
            with self.subTest(stdout=stdout, stderr=stderr), tempfile.TemporaryDirectory() as temporary:
                with (patch.object(check, 'timed_command', return_value=probe) as command,
                      patch.object(check, 'command') as synthesis):
                    with self.assertRaisesRegex(ValueError, 'Could not identify the ngspice version'):
                        check.run(Path(temporary))
                    command.assert_called_once()
                    synthesis.assert_not_called()
                    self.assertEqual(command.call_args.args[0][1:], ['--version'])
                    self.assertEqual(command.call_args.kwargs['timeout'], check.VERSION_HANG_GUARD_S)

    def test_limits_read_bench_constants(self):
        with patch.multiple(converter, LO=.51, HI=.98, SUPPLY_V=1.03, TEMPERATURE_C=31, PAD_LOAD_PF=3.2):
            text = ' '.join(converter_lines())
        for value in ('0.51 to 0.98 V', 'ideal shared 1.03 V', '31 °C', '3.2 pF'):
            with self.subTest(value=value):
                self.assertIn(value, text)

    def test_limits_read_slope_clock_and_timeout_region(self):
        with patch.multiple(converter, SLOPE_V_NS=.017, PERIOD_PS=3200, TIMEOUT_REGION_V=.89):
            text = ' '.join(converter_lines())
        for phrase in ('ramp slope of 17 mV/ns', 'one 3.2 ns clock',
                       'timeout region starts at about 0.89 V'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)
