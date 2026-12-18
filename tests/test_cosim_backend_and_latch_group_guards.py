# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Explicit xspice fails closed; grouped latches validate and clip per output; bus-bit probes quote."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from tools import zpdk45_cosim as cosim

CALIBRATION = cosim.CellCalibration(2200, 1.5e-15, ((0, 0), (12e-12, 30e-6), (50e-12, 0)))
BENCH = ('Vsource s 0 1\nRs s dd 100\nVd d 0 PULSE(0 1 1n 0.1n 0.1n 3n 10n)\nVclk clk 0 1\n'
         'Rq0 q0 dd 10k\nRq1 q1 0 10k')
PROBES = dict(timing='v(q0)', supply='v(dd)', victim='v(q1)', kickback='i(vsource)', slew='v(d)')
ANALYSIS = cosim.Transient(1e-11, 8e-9, PROBES, 0.5, 1.0)


def latches(second_key='a', second_delay=1e-10):
    return [cosim.Latch('l0', 'a', 'd', 'clk', 'q0', 'dd', 1e-10),
            cosim.Latch('l1', second_key, 'd', 'clk', 'q1', 'dd', second_delay)]


class BackendAndLatchGroupTests(unittest.TestCase):
    def test_auto_and_ks1_select_bsource_without_modules(self):
        for backend in ('auto', 'bsource_ks1'):
            with self.subTest(backend=backend):
                self.assertEqual(cosim.compose('', {}, backend=backend, modules=()).backend, 'bsource_ks1')

    def test_explicit_xspice_requires_all_five_modules(self):
        with TemporaryDirectory() as work:
            paths = []
            for name, symbol in cosim.spice_io.PD_MODULES.items():
                path = Path(work, name)
                path.write_bytes(b'\x7fELF' + symbol + b'\x00')
                paths.append(path)
            for modules in ((), paths[:4], [*paths[:4], Path(work, 'missing', paths[4].name)]):
                with self.subTest(count=len(modules)), self.assertRaisesRegex(ValueError, 'all five PD'):
                    cosim.compose('', {}, backend='xspice', modules=modules)
            self.assertEqual(cosim.compose('', {}, backend='xspice', modules=paths).backend, 'xspice')
            self.assertEqual(cosim.compose('', {}, backend='auto', modules=paths[:4]).backend, 'bsource_ks1')

    def test_every_grouped_latch_delay_is_validated(self):
        for bad in (True, False, float('nan'), float('inf'), 0, -1.0, '1', None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cosim.compose(BENCH, {'a': CALIBRATION}, [
                    cosim.Latch('l0', 'a', 'd', 'clk', 'q0', 'dd', 1.0),
                    cosim.Latch('l1', 'a', 'd', 'clk', 'q1', 'dd', bad)])

    def test_rail_clipping_is_per_output(self):
        circuit = cosim.compose(BENCH, {'a': CALIBRATION, 'b': CALIBRATION}, latches())
        loads = [line for line in circuit.body.splitlines() if line.startswith('B_zco_l0_load')]
        self.assertEqual(len(loads), 1)
        self.assertEqual(loads[0].count('max(0,i('), 2)

    def test_probe_quoting_only_for_bus_bits(self):
        probes = dict(PROBES, victim='v(out[0])')
        analysis = cosim.Transient(1e-11, 8e-9, probes, 0.5, 1.0)
        self.assertEqual(analysis.vectors[2], 'v(out[0])')

    def test_live_rail_current_ignores_calibration_key_names(self):
        traces = []
        for key in ('a', 'b'):
            circuit = cosim.compose(BENCH, {'a': CALIBRATION, 'b': CALIBRATION}, latches(key))
            time, signals, _ = cosim._simulate(circuit, ANALYSIS, 'ngspice')
            traces.append(signals)
        # Aggregate clipping would drop the rail current to zero while q0 is pulled down.
        self.assertGreater(np.min(np.abs(traces[0]['kickback'])), 8e-5)
        for name in ('kickback', 'supply', 'timing', 'victim'):
            with self.subTest(signal=name):
                self.assertLess(np.max(np.abs(traces[0][name] - traces[1][name])), 1e-9)

    def test_live_bus_bit_probe(self):
        body = 'Vsource dd 0 1\nVout out[0] 0 PULSE(0 1 1n 1n 1n 2n 8n)\nRl out[0] 0 1k'
        probes = dict(PROBES, timing='v(dd)', victim='v(out[0])', slew='v(out[0])', kickback='i(vsource)')
        analysis = cosim.Transient(1e-10, 8e-9, probes, 0.5, 1.0)
        time, signals, _ = cosim._simulate(cosim.compose(body, {}), analysis, 'ngspice')
        victim = signals['victim']
        self.assertTrue(np.isfinite(victim).all())
        self.assertAlmostEqual(float(np.interp(3e-9, time, victim)), 1.0, places=6)
        self.assertAlmostEqual(float(np.interp(0.5e-9, time, victim)), 0.0, places=6)


    def test_read_table_bus_bit_header_control(self):
        vectors = ('v(out[0])', 'v(dd)')
        with TemporaryDirectory() as name:
            path = Path(name) / 'transient.dat'
            for header, ok in (('time "v(out[0])" v(dd)', True), ('time v(out[0]) v(dd)', True),
                               ('time v(dd) "v(out[0])"', False), ('time "v(out[0])"', False)):
                with self.subTest(header=header):
                    path.write_text(f'{header}\n0 1 2\n')
                    if ok:
                        self.assertEqual(cosim.spice_io.read_table(path, 'time', vectors).shape, (1, 3))
                    else:
                        with self.assertRaises(ValueError):
                            cosim.spice_io.read_table(path, 'time', vectors)
