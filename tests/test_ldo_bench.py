# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Synthetic boundary and input controls for the common regulator bench."""
from decimal import Decimal
import math
import re
import unittest

from checks.examples.ldo import measure
from examples.analog.ldo import bench

SPEC = bench.load_spec()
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
