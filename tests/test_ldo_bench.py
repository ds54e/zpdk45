# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Synthetic boundary and input controls for the common regulator bench."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.examples.ldo import measure
from examples.analog import schematic
from examples.analog.ldo import bench
from generators.klayout import release

SPEC = bench.load_spec()
DUT = """.subckt REGULATOR VIN VSS VREF IBIAS VOUT FB
RBIAS IBIAS VSS 1k
.ends REGULATOR
"""
BUILD = bench.ROOT/'build'
DC_LOADS = (5e-6, 25e-6, 50e-6)
DC_VIN = (.90, .95, 1.00)
DROP = bench.Acquisition('dropout', 50e-6)
TRAN = bench.Acquisition('transient')
AC_LOW = bench.Acquisition('ac', 5e-6)
AC_HIGH = bench.Acquisition('ac', 50e-6)


def table(axis, columns, rows):
    return ' '.join([axis, *columns]) + '\n' + ''.join(
        ' '.join(map(str, row))+'\n' for row in rows)


def dc_row(axis, vin, load, *, out=.75, iq=12e-6, ref_a=1e-6):
    bias = 5e-6
    supply = sum(map(lambda v: Decimal(str(v)), (iq, load, -bias, -ref_a)))
    return (axis, vin, 0, .75, .01, out, out, supply, 0, ref_a, bias, load, 4e-12)


def dc_table(load, outputs=(.75, .75, .75), *, iq=12e-6):
    return table('v-sweep', bench.DC_VECTORS,
                 [dc_row(v, v, load, out=out, iq=iq) for v, out in zip(DC_VIN, outputs)])


def dropout_table(output=lambda _: .75):
    axis = [(1000-i*5)/1000 for i in range(51)]
    return table('v-sweep', bench.DC_VECTORS,
                 [dc_row(v, v, 50e-6, out=output(v)) for v in axis])


def step_table(outputs=None, *, adaptive=False):
    outputs = outputs or {}
    # Time coordinates are expressed here in ns, independently of the deck.
    times_ns = list(range(0, 25001, 10))
    if adaptive:
        times_ns[500:502] = [4997, 5004, 5010]
    rows = []
    for t in times_ns:
        rise = max(0, min(100, t-5000))
        fall = max(0, min(100, t-15000))
        load = (5+45*(rise-fall)/100)/1e6
        rows.append(dc_row(t/1e9, .95, load, out=outputs.get(t, .75)))
    return table('time', bench.DC_VECTORS, rows)


def loop_trace(load, *, angle=-100, magnitude=None, ratio=None):
    def default_ratio(i):
        gain = 10**((80.5-i)/40) if magnitude is None else magnitude(i)
        phase = math.radians(angle * min(i/40, 1))
        return gain*complex(math.cos(phase), math.sin(phase))

    rows = []
    for i in range(181):
        value = (ratio or default_ratio)(i)
        fb = 1/(1+value)
        out = fb-1
        rows.append((10**(i/20), out.real, out.imag, fb.real, fb.imag))
    return measure.Trace(table('frequency', bench.AC_VECTORS, rows),
                         table('op_index', bench.DC_VECTORS, [dc_row(0, .95, load)]))


def good_traces():
    return {
        **{bench.Acquisition('dc', load): measure.Trace(dc_table(load)) for load in DC_LOADS},
        DROP: measure.Trace(dropout_table()),
        TRAN: measure.Trace(step_table()),
        AC_LOW: loop_trace(5e-6),
        AC_HIGH: loop_trace(50e-6),
    }


def set_field(text, name, row, value):
    lines = text.splitlines()
    index = lines[0].split().index(name)
    fields = lines[row+1].split()
    fields[index] = str(value)
    lines[row+1] = ' '.join(fields)
    return '\n'.join(lines)+'\n'


class SpecificationTests(unittest.TestCase):
    def test_versioned_keys_units_and_values(self):
        BUILD.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=BUILD) as work:
            path = Path(work)/'spec.json'
            original = bench.SPEC_PATH.read_text()
            for pattern, replacement, reason in [
                ('"vss_v": 0,', '"vss_v": 0, "vss_v": 0,', 'duplicate key: vss_v'),
                ('"basis": "project values",', '', 'missing spec keys'),
                ('"vss_v": 0,', '"vss_v": 0, "extra": 0,', 'unexpected or missing spec keys'),
                ('"voltage": "V"', '"voltage": "mV"', r'units\.voltage'),
                ('"vss_v": 0', '"vss_v": false', r'interface\.vss_v'),
                ('"schema_version": 1', '"schema_version": 1.0', r'spec\.schema_version'),
                ('"vref_v": 0.750', '"vref_v": NaN', r'interface\.vref_v'),
                ('"vref_v": 0.750', '"vref_v": 1e999', r'interface\.vref_v'),
                ('"accuracy_v": 0.015', '"accuracy_v": 0.016', r'dc\.accuracy_v'),
                ('"corner": "tt"', '"corner": "fs"', r'cases\[0\]\.corner'),
                ('"routed_rc": "typ"', '"routed_rc": "nominal"', r'cases\[0\]\.routed_rc'),
            ]:
                with self.subTest(pattern=pattern, replacement=replacement):
                    self.assertIn(pattern, original)
                    path.write_text(original.replace(pattern, replacement, 1))
                    with self.assertRaisesRegex(ValueError, reason):
                        bench.load_spec(path)

    def test_case_and_deck(self):
        for corner, temp, rc in [('tt', 27, 'typ'), ('ss', 125, 'high'), ('ff', -40, 'low')]:
            typ = bench.select_case(SPEC, 'schematic', corner, temp)
            ext = bench.select_case(SPEC, 'extracted', corner, temp, rc)
            library = bench.ROOT/'models/lib'
            for acquisition in bench.acquisitions(SPEC):
                with self.subTest(corner=corner, acquisition=acquisition):
                    text = bench.deck(SPEC, typ, acquisition, DUT, 'REGULATOR', library, 'test')
                    self.assertEqual(text, bench.deck(SPEC, ext, acquisition, DUT,
                                                     'REGULATOR', library, 'test'))
                    self.assertIn(f'.temp {temp}\n', text)
                    for name, section in schematic.selectors(corner):
                        self.assertIn(f'.lib "{library}/{name}" {section}', text)
                    self.assertIn('XDUT vin vss vref ibias vout fb REGULATOR', text)
                    self.assertIn('RESR vout cap 1\nCOUT cap vss 1e-10', text)
                    self.assertIn('IEXT vss bias_source 5e-06', text)
                    self.assertIn('set numdgt=17', text)
                    self.assertIn('let load_a = i(vload)', text)
                    if acquisition == DROP:
                        self.assertIn('dc VVIN 1.0 0.75 -0.005', text)
                    if acquisition == TRAN:
                        self.assertIn('tran 1e-08 2.5e-05 0 1e-08', text)
                        self.assertIn('5e-06 5e-06 5.1e-06 5e-05 1.5e-05 5e-05 1.51e-05 5e-06', text)
                    if acquisition.kind == 'ac':
                        self.assertIn('VFB fb vout DC 0 AC 1', text)
                        self.assertIn('op\nlet op_index = 0', text)
                        self.assertIn('ac dec 20 1 1000000000.0', text)
        for view, corner, temp, rc, reason in [
            ('schematic', 'unknown', 27, None, 'corner/temperature'),
            ('schematic', 'tt', 125, None, 'corner/temperature'),
            ('extracted', 'ff', -40, None, 'routed RC'),
            ('extracted', 'ss', 125, 'typ', 'routed RC'),
        ]:
            with self.subTest(corner=corner, temp=temp, rc=rc):
                with self.assertRaisesRegex(ValueError, reason):
                    bench.select_case(SPEC, view, corner, temp, rc)
        with self.assertRaisesRegex(ValueError, 'pin order'):
            bench.deck(SPEC, typ, DROP, DUT.replace('VOUT FB', 'FB VOUT'),
                       'REGULATOR', library, 'test')
        with self.assertRaisesRegex(ValueError, 'unsupported DUT card'):
            bench.deck(SPEC, typ, DROP, DUT.replace('RBIAS', '.temp 27\nRBIAS'),
                       'REGULATOR', library, 'test')


class ScoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.traces = good_traces()

    def assess(self, changes=None):
        return measure.assess(SPEC, self.traces | (changes or {}))

    def test_complete_case_and_dropout_endpoint_bound(self):
        result = self.assess()
        self.assertEqual(result.failed_checks, ())
        self.assertEqual(result.measured['dropout'], dict(headroom_v=0, tested_upper_bound=True,
                                                         vin_v=.75, vout_v=.75))
        self.assertAlmostEqual(result.measured['ac'][5e-6]['unity_gain_hz'], 10**(80.5/20), places=8)
        self.assertAlmostEqual(result.measured['ac'][50e-6]['phase_margin_deg'], 80)
        self.assertEqual(result.measured['transient']['recovery_s'], [0, 0])

    def test_dc_accuracy_line_load_and_current_bounds(self):
        def assess_dc(output, iq=12e-6):
            return self.assess({
                bench.Acquisition('dc', load): measure.Trace(
                    dc_table(load, tuple(output(v, load) for v in DC_VIN), iq=iq))
                for load in DC_LOADS
            }).failed_checks

        for voltage, expected in [
            (.734999, ('dc_accuracy',)), (.735, ()), (.735001, ()),
            (.764999, ()), (.765, ()), (.765001, ('dc_accuracy',)),
        ]:
            with self.subTest(voltage=voltage):
                self.assertEqual(assess_dc(lambda *_: voltage), expected)
        for metric, values, output in [
            ('line_span', (.754999, .755, .755001), lambda vin, load, hi: hi if vin == 1 else .745),
            ('load_span', (.756999, .757, .757001), lambda vin, load, hi: hi if load == 50e-6 else .742),
        ]:
            with self.subTest(metric=metric):
                for value, faults in zip(values, ((), (), (metric,)), strict=True):
                    self.assertEqual(assess_dc(lambda v, i: output(v, i, value)), faults)
        for current, fails in [(-1e-12, True), (0, False), (1e-12, False),
                               (29.999999e-6, False), (30e-6, False), (30.000001e-6, True)]:
            with self.subTest(current=current):
                self.assertEqual(assess_dc(lambda *_: .75, iq=current),
                                 ('quiescent_current',) if fails else ())

    def test_dropout_last_sample_headroom_initial_and_reentry(self):
        for vout, headroom, faults in [(.740001, .149999, ()), (.74, .15, ()),
                                      (.739999, .150001, ('dropout_headroom',))]:
            with self.subTest(vout=vout):
                def output(vin):
                    return .75 if vin > .89 else vout if vin == .89 else .734
                result = self.assess({DROP: measure.Trace(dropout_table(output))})
                self.assertEqual(result.failed_checks, faults)
                self.assertEqual(result.measured['dropout'], dict(headroom_v=headroom, tested_upper_bound=False,
                                                                 vin_v=.89, vout_v=vout))
        for first in (.734999, .765001):
            result = self.assess({DROP: measure.Trace(dropout_table(lambda v: first if v == 1 else .75))})
            self.assertEqual(result.failed_checks, ('dropout_initial_regulation',))
        result = self.assess({DROP: measure.Trace(dropout_table(lambda v: .735 if v != .76 else .734))})
        self.assertEqual(result.failed_checks, ('dropout_reentry',))
        self.assertEqual(result.measured['dropout']['vout_v'], .735)

    def test_excursion_bounds_and_adaptive_samples(self):
        self.assertEqual(self.assess({TRAN: measure.Trace(step_table(adaptive=True))}).failed_checks, ())
        for value, fails in [(.674999, True), (.675, False), (.675001, False),
                             (.824999, False), (.825, False), (.825001, True)]:
            with self.subTest(value=value):
                result = self.assess({TRAN: measure.Trace(step_table({5120: value}))})
                self.assertEqual(result.failed_checks, ('transient_excursion',) if fails else ())

    def test_recovery_bounds_and_late_ringing(self):
        for deadline, edge in [(10100, 'rise'), (20100, 'fall')]:
            for target, side in [(.735, .734), (.765, .766)]:
                with self.subTest(edge=edge, target=target):
                    for offset in (-10, 0, 10):
                        settle = deadline+offset
                        output = {settle-10: side, settle: target}
                        score = self.assess({TRAN: measure.Trace(step_table(output))})
                        self.assertEqual(score.failed_checks,
                                         (f'transient_{edge}_recovery',) if offset > 0 else ())
                        delay = score.measured['transient']['recovery_s'][edge == 'fall']
                        self.assertEqual(delay, (5000+offset)/1e9)
        result = self.assess({TRAN: measure.Trace(step_table({0: .766}))})
        self.assertEqual(result.failed_checks, ('transient_initial_regulation',))
        result = self.assess({TRAN: measure.Trace(step_table({5110: .78, 14900: .766, 25000: .826}))})
        self.assertEqual(result.failed_checks, ('transient_excursion', 'transient_rise_recovery',
                                                'transient_fall_recovery'))
        self.assertIsNone(result.measured['transient']['recovery_s'][1])

    def test_ac_phase_margin_and_unwrap(self):
        for margin, fails in [(45.001, False), (45, False), (44.999, True), (-45, True)]:
            with self.subTest(margin=margin):
                result = self.assess({AC_LOW: loop_trace(5e-6, angle=margin-180)})
                self.assertEqual(result.failed_checks, ('ac_phase_margin',) if fails else ())
                self.assertAlmostEqual(result.measured['ac'][5e-6]['phase_margin_deg'], margin, places=10)

    def test_ac_gain_crossings_and_wrong_sign(self):
        default = self.traces[AC_LOW]
        for low_gain, fails in [(.9999, True), (1, True), (1.0001, False)]:
            fb = 1/(1+low_gain)
            text = set_field(default.wave, 'fb_real', 0, fb)
            text = set_field(text, 'vout_real', 0, fb-1)
            score = self.assess({AC_LOW: replace(default, wave=text)})
            self.assertEqual('ac_low_frequency_gain' in score.failed_checks, fails)
        self.assertEqual(self.assess({AC_LOW: loop_trace(5e-6, magnitude=lambda _: 2)}).failed_checks,
                         ('ac_unity_crossing',))
        double = self.assess({AC_LOW: loop_trace(5e-6, magnitude=lambda i: 2 if i < 60 or 90 < i < 110 else .5)})
        self.assertEqual(double.failed_checks, ('ac_unity_crossing',))

        def wrong_sign(i):
            angle = math.pi*max(1-i/50, 0)
            return 10**((80.5-i)/40)*complex(math.cos(angle), math.sin(angle))
        score = self.assess({AC_LOW: loop_trace(5e-6, ratio=wrong_sign)})
        self.assertEqual(score.failed_checks, ('ac_feedback_sign',))
        self.assertGreater(score.measured['ac'][5e-6]['phase_margin_deg'], 45)

    def test_named_waveform_drives_and_axis_refusals(self):
        acq = bench.Acquisition('dc', 5e-6)
        dc = self.traces[acq].wave
        for column, value, error in [
            ('bias_a', -5e-6, 'bias_a'), ('load_a', -5e-6, 'load_a'), ('load_a', 0, 'load_a'),
            ('vin_v', .91, 'vin_v'), ('vss_v', .001, 'vss_v'), ('vref_v', .751, 'vref_v'),
            ('fb_v', .751, 'fb_v'), ('v-sweep', .91, 'dc_axis'),
            ('fb_a', 'nan', 'waveform_nonfinite'), ('vin_a', 'inf', 'waveform_nonfinite'),
        ]:
            with self.subTest(column=column, value=value):
                with self.assertRaisesRegex(ValueError, error):
                    self.assess({acq: measure.Trace(set_field(dc, column, 0, value))})
        with self.assertRaisesRegex(ValueError, 'waveform_header'):
            self.assess({acq: measure.Trace(dc.replace('bias_a', 'wrong_name', 1))})
        lines = dc.splitlines(keepends=True)
        lines[1] = ' '.join(lines[1].split()[:-1])+'\n'
        with self.assertRaisesRegex(ValueError, 'waveform_columns'):
            self.assess({acq: measure.Trace(''.join(lines))})
        with self.assertRaisesRegex(ValueError, 'point_count'):
            self.assess({acq: measure.Trace('\n'.join(dc.splitlines()[:-1]))})
        with self.assertRaisesRegex(ValueError, 'acquisition_inventory'):
            measure.assess(SPEC, {key: trace for key, trace in self.traces.items() if key != acq})

    def test_ac_and_transient_input_refusals(self):
        ac = self.traces[AC_LOW]
        tran = self.traces[TRAN].wave
        for acquisition, trace, reason in [
            (AC_LOW, replace(ac, operating_point=None), 'missing_ac_operating_point'),
            (AC_LOW, replace(ac, operating_point=set_field(ac.operating_point, 'load_a', 0, 50e-6)), 'load_a'),
            (AC_LOW, replace(ac, wave=set_field(ac.wave, 'frequency', 180, 9e8)), 'ac_axis'),
            (AC_LOW, replace(ac, wave=set_field(ac.wave, 'fb_real', 0, .9)), 'ac_fb_injection_real'),
            (AC_LOW, replace(ac, wave=set_field(ac.wave, 'fb_imag', 0, .1)), 'ac_fb_injection_imag'),
            (AC_LOW, replace(ac, wave='\n'.join(ac.wave.splitlines()[:-1])), 'point_count'),
            (TRAN, measure.Trace(set_field(tran, 'time', 500, 4.99e-6)), 'transient_time_step'),
            (TRAN, measure.Trace(set_field(tran, 'time', 500, 4.98e-6)), 'transient_time_step'),
            (TRAN, measure.Trace(set_field(tran, 'time', 500, 'NaN')), 'waveform_nonfinite'),
            (TRAN, measure.Trace(set_field(tran, 'load_a', 505, 5e-6)), 'load_a'),
            (TRAN, measure.Trace('\n'.join(tran.splitlines()[:-1])), 'transient_endpoints'),
            (TRAN, measure.Trace('\n'.join(tran.splitlines()[:500]+tran.splitlines()[501:])), 'transient_time_step'),
        ]:
            with self.subTest(acquisition=acquisition, reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    self.assess({acquisition: trace})

    def test_matched_bands_and_absolute_failures_in_each_view(self):
        nominal = self.assess()
        left, right = [], []
        for corner, temp, rc in [('tt', 27, 'typ'), ('ss', 125, 'high'), ('ff', -40, 'low')]:
            left.append(measure.CaseRun(bench.select_case(SPEC, 'schematic', corner, temp),
                                        nominal, BUILD, {}))
            right.append(measure.CaseRun(bench.select_case(SPEC, 'extracted', corner, temp, rc),
                                         nominal, BUILD, {}))
        self.assertEqual(measure.compare_views(left, right).failed_checks, ())
        for delta, voltage, failures in [
            (9.999, .759999, ()), (10, .76, ()),
            (10.001, .760001, ('ss/125/matched_dc', 'ss/125/matched_phase_margin/5e-06')),
        ]:
            with self.subTest(delta=delta, voltage=voltage):
                schematic = deepcopy(nominal.measured)
                schematic['ac'][5e-6]['phase_margin_deg'] = 80
                extracted = deepcopy(nominal.measured)
                extracted['ac'][5e-6]['phase_margin_deg'] = 80+delta
                extracted['dc']['vout_v'][0][0] = voltage
                left[1] = replace(left[1], score=measure.Score(schematic, ()))
                right[1] = replace(right[1], score=measure.Score(extracted, ()))
                self.assertEqual(measure.compare_views(left, right).failed_checks, failures)
        dc = bench.Acquisition('dc', 25e-6)
        absolute = self.assess({dc: measure.Trace(dc_table(25e-6, (.77, .77, .77)))})
        left[0] = replace(left[0], score=absolute)
        right[2] = replace(right[2], score=absolute)
        faults = measure.compare_views(left, right).failed_checks
        self.assertIn('tt/27/schematic/dc_accuracy', faults)
        self.assertIn('ff/-40/extracted/dc_accuracy', faults)
        with self.assertRaisesRegex(ValueError, 'missing extracted condition'):
            measure.compare_views(left, right[:-1])
        with self.assertRaisesRegex(ValueError, 'duplicate schematic'):
            measure.compare_views(left+[left[0]], right)


def fake_log(token, rows=(3,), version='44.2', temperature=27):
    plots = ''.join(f'Doing analysis at TEMP = {temperature} and TNOM = 27\nNo. of Data Rows : {n}\n'
                    for n in rows)
    return f'Circuit: ldo_batch {token.lower()}\n{plots}LDO_COMPLETE {token}\nngspice-{version} done\n'


class BatchTests(unittest.TestCase):
    def test_failed_or_stale_batch_log_cannot_validate_tables(self):
        log = fake_log('run_test')
        self.assertEqual(measure._batch_log(0, log, 'run_test', 27, '44.2', 1), (3,))
        # A transient log can print the voltage of a node with this name.
        node_log = log.replace('No. of Data Rows', 'xdut.ignored                         0.75\nNo. of Data Rows')
        self.assertEqual(measure._batch_log(0, node_log, 'run_test', 27, '44.2', 1), (3,))
        dropped_resistor = "Warning: 'r.xdut.rleak vin vss ' is not a valid resistor instance line, ignored!"
        dropped_probe = '.probe i(rmissing) will be ignored'
        for status, output, reason in [
            (1, log, 'ngspice_exit_status'),
            (0, 'Error: bad model\n'+log, 'ngspice_native_error'),
            (0, 'Warning: singular matrix\n'+log, 'ngspice_native_error'),
            (0, dropped_resistor+'\n'+log, 'ngspice_ignored_line: '+re.escape(dropped_resistor)),
            (0, 'Warning: Could not find the instance line for rmissing,\n   '+dropped_probe+'\n'+log,
             'ngspice_ignored_line: '+re.escape(dropped_probe)),
            (0, fake_log('run_other'), 'ngspice_batch_completion'),
            (0, fake_log('run_test', version='44.20'), 'ngspice_batch_completion'),
            (0, fake_log('run_test', temperature=125), 'ngspice_temperature'),
            (0, fake_log('run_test', rows=()), 'ngspice_temperature'),
            (0, fake_log('run_test', rows=(0,)), 'ngspice_analysis_count'),
        ]:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    measure._batch_log(status, output, 'run_test', 27, '44.2', 1)

    def test_batch_runner_uses_fresh_directory_and_requires_success_and_complete_tables(self):
        traces = good_traces()
        acquisitions = bench.acquisitions(SPEC)
        calls = []
        mode = 'pass'

        def fake_ngspice(argv, *, cwd, **_):
            if argv[1:] == ['--version']:
                version = '43.2' if mode == 'wrong_version' else '44.2'
                return SimpleNamespace(returncode=0, stdout=f'** ngspice-{version} : fixture\n')
            self.assertEqual(argv[1:], ['-n', '-b', 'bench.cir'])
            self.assertFalse((cwd/'wave.dat').exists())
            calls.append(cwd)
            token = (cwd/'bench.cir').read_text().splitlines()[0].split()[-1]
            position = int(cwd.name.partition('_')[0])
            trace = traces[acquisitions[position]]
            count = len(trace.wave.splitlines())-1
            if mode != 'missing':
                (cwd/'wave.dat').write_text(trace.wave if mode != 'truncated' else trace.wave[:-30])
            if trace.operating_point:
                (cwd/'op.dat').write_text(trace.operating_point)
            log = fake_log(token, rows=(1, count) if trace.operating_point else (count,))
            if mode == 'error':
                log = 'Error: ngspice could not finish\n'+log
            return SimpleNamespace(returncode=0, stdout=log)

        BUILD.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=BUILD) as work, patch.object(
                measure.subprocess, 'run', side_effect=fake_ngspice):
            def run():
                return measure.run_case(DUT, 'REGULATOR', view='schematic', corner='tt',
                                        temperature_c=27, build=work)
            first, second = run(), run()
            self.assertNotEqual(first.directory, second.directory)
            self.assertEqual(len(set(calls)), 14)
            self.assertEqual(first.score.failed_checks, ())
            self.assertEqual(first.wall_seconds.keys(), set(acquisitions))
            self.assertTrue((first.directory/'0_dc/wall_seconds.txt').is_file())
            for mode, reason in [('error', 'ngspice_native_error'),
                                 ('truncated', 'ngspice_table_count'),
                                 ('missing', 'ngspice_missing_table'),
                                 ('wrong_version', 'ngspice_version')]:
                with self.subTest(mode=mode):
                    with self.assertRaisesRegex(ValueError, reason):
                        run()


class ReleaseTests(unittest.TestCase):
    def test_regulator_bench_install_and_downgrade(self):
        product = ('examples/analog/ldo/bench.py', 'checks/examples/ldo/spec.json',
                   'checks/examples/ldo/measure.py')
        owners = release.checkout_ownership()
        for name in (*product, 'tests/test_ldo_bench.py'):
            self.assertEqual(owners.files[name], '1.4')
            self.assertFalse(owners.includes(name, (1, 3)))
            self.assertTrue(owners.includes(name, (1, 4)))

        BUILD.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=BUILD) as work:
            source = Path(work)/'source'
            shutil.copytree(bench.ROOT, source, ignore=shutil.ignore_patterns(
                '.*', 'build', 'logs', 'reviews', '__pycache__', '*.pyc'))
            kit = source/'build/pdk'
            marker = source/'tech/kit.json'
            config = dict(json.loads(marker.read_text()), selectable_versions=['1.3', '1.5'])

            def install(version):
                marker.write_text(json.dumps(config | {'version': version}))
                result = subprocess.run(['make', 'pdk', f'PYTHON={sys.executable}'], cwd=source,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            install('1.5')
            self.assertEqual(release.kit_version(kit/'tech'), (1, 5))
            for name in product:
                self.assertEqual((kit/name).read_bytes(), (bench.ROOT/name).read_bytes())
            probe = subprocess.run([sys.executable, '-B', '-c',
                                    'from checks.examples.ldo import measure; '
                                    'assert measure.bench.load_spec()["schema_version"] == 1'],
                                   cwd=kit, capture_output=True, text=True)
            self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
            install('1.3')
            self.assertEqual(release.kit_version(kit/'tech'), (1, 3))
            for name in product:
                self.assertFalse((kit/name).exists(), name)
            probe = ('from pathlib import Path\n'
                     'from checks.examples.ldo.views.check import relocate\n'
                     'relocate(Path("build/pdk"), Path("build"))\n')
            for selected in ('1.3', '1.5'):
                with self.subTest(selected=selected):
                    marker.write_text(json.dumps(config | {'version': selected}))
                    result = subprocess.run([sys.executable, '-B', '-c', probe], cwd=source,
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1, result.stdout+result.stderr)
                    self.assertIn('ValueError: select and install kit 1.4 or later', result.stderr)
