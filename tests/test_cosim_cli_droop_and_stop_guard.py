# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the co-simulation CLI and packet API with ngspice 44.2."""
from dataclasses import replace
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import numpy as np

from tools import zpdk45_cosim as cosim


ROOT = Path(__file__).resolve().parents[1]
TIMING = 'Vt t 0 PULSE(0 1 10p 10p 10p 50p 1n)\nRt t 0 1k'
ANALYSIS = dict(step=1e-12, stop=200e-12, threshold=0.5, nominal_vdd=1.0,
                probes=dict(timing='v(t)', supply='v(dd)', victim='v(t)',
                            kickback='i(vdd)', slew='v(t)'))
CALIBRATION = dict(r_drv=1000, c_in=0, i_vdd=[[0, 0], [12e-12, 30e-6], [50e-12, 0]])
CHARGE_C = 0.75e-15
FITTING_PACKETS = (50e-12, 150e-12)
LATE_PACKETS = (180e-12, 400e-12)
STOP_ERROR = 'Switching-current packet extends beyond transient stop'


def supply_spec(peak, *, aligned=False):
    body = TIMING + '\nRdd dd 0 1k\nVdd dd 0 '
    early = f'PWL(0 1 100p 1 110p {peak} 120p 1)'
    late = f'PWL(0 1 150p 1 160p {peak} 170p 1)'
    return dict(victim=body + early, flat=body + (early if aligned else late), analysis=ANALYSIS)


def packet_spec(at):
    body = TIMING + '\nVdd dd 0 1\nVsense dd load 0'
    analysis = dict(ANALYSIS, probes=dict(ANALYSIS['probes'], kickback='i(vsense)'))
    return dict(victim=body, flat=body, analysis=analysis, cells={'load': CALIBRATION},
                events=[dict(cell='load', at=at, supply='load')])


class CosimCliDroopAndStopGuard(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def cli(self, command, spec, *args):
        spec_path = self.work / 'spec.json'
        spec_path.write_text(json.dumps(spec), encoding='utf-8')
        return subprocess.run([sys.executable, str(ROOT / 'tools/zpdk45_cosim.py'),
                               command, str(spec_path), *args],
                              capture_output=True, text=True, timeout=30)

    def payload(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def assert_charge(self, charge):
        self.assertTrue(math.isclose(charge, CHARGE_C, rel_tol=0.01), charge)

    def test_timing_plateau_equivalence(self):
        probes = dict(ANALYSIS['probes'], timing='v(q)', slew='v(q)', victim='v(q)')
        analysis = cosim.Transient(**dict(ANALYSIS, step=2e-12, stop=400e-12, probes=probes))
        deck = 'Vdd dd 0 1\nVq q 0 PWL(0 {} 100p 0 200p 0.5 240p 0.5 300p {} 400p {})'
        flat = deck.format(0, 1, 1)
        circuit = cosim.compose(flat, {})
        ledger, _ = cosim.equivalence(circuit, flat, analysis)
        self.assertEqual(ledger.timing_s, 0.0)
        _, signals = cosim.run(circuit, analysis, ledger)
        self.assertEqual(signals['timing'][-1], 1.0)
        for levels in ((0, 0, 0), (0.5, 1, 1), (0, 1, 0.5)):
            with self.subTest(levels=levels):
                circuit = cosim.compose(deck.format(*levels), {})
                with self.assertRaisesRegex(ValueError, 'Closed-loop and flat SPICE have different timing edges'):
                    cosim.equivalence(circuit, flat, analysis)

    def test_threshold_crossings(self):
        for levels, directions, times in (
            ([1, 0.5, 0.5, 1], [], []),
            ([1, 0.5, 0.5, 0], [False], [1.5]),
            ([0, 0.5, 1], [True], [1.0]),
            ([0.5, 0.5, 0, 0.5, 0.5], [], []),
            ([0.499, 0.499, 0], [], []),
            ([0.499, 0.501, 0.499], [True, False], [0.5, 1.5]),
            ([0, 0.5, 0.5, 1, 0], [True, False], [1.5, 3.5]),
        ):
            with self.subTest(levels=levels):
                edges, crossings = cosim._crossings(np.arange(len(levels), dtype=float), np.array(levels), 0.5)
                np.testing.assert_array_equal(edges, np.array(directions, dtype=bool), strict=True)
                np.testing.assert_array_equal(crossings, np.array(times, dtype=float), strict=True)

    def test_shifted_droop(self):
        ledger = self.payload(self.cli('equivalence', supply_spec(0.9)))
        self.assertGreaterEqual(ledger['droop_v'], 0.095)

    def test_aligned_droop(self):
        result = self.cli('equivalence', supply_spec(0.9, aligned=True))
        ledger = self.payload(result)
        self.assertEqual(ledger['droop_v'], 0.0)
        self.assertEqual(result.stderr, '')
        self.assertNotIn('diagnostic', ledger)

    def test_shifted_overshoot(self):
        for peak, nominal in ((1.2, 1.0), (0.9, 1.2)):
            with self.subTest(peak=peak, nominal=nominal):
                spec = dict(supply_spec(peak), analysis=dict(ANALYSIS, nominal_vdd=nominal))
                result = self.cli('equivalence', spec)
                ledger = self.payload(result)
                self.assertIn('UserWarning: bsource_ks1 delay scaling is clamped above 1.1 V', result.stderr)
                self.assertEqual(ledger['diagnostic'], 'bsource_ks1_delay_clamped')
                self.assertGreaterEqual(ledger['droop_v'], 0.095)

    def test_shifted_overshoot_at_calibrated_ceiling(self):
        for peak, nominal in ((1.1, 1.0), (0.9, 1.1)):
            with self.subTest(peak=peak, nominal=nominal):
                spec = dict(supply_spec(peak), analysis=dict(ANALYSIS, nominal_vdd=nominal))
                result = self.cli('equivalence', spec)
                ledger = self.payload(result)
                self.assertNotIn('clamped', result.stderr)
                self.assertNotIn('diagnostic', ledger)
                self.assertGreaterEqual(ledger['droop_v'], 0.095)

    def test_xspice_latch_delay_warning(self):
        modules = []
        for name, symbol in cosim.spice_io.PD_MODULES.items():
            path = self.work / name
            path.write_bytes(b'\x7fELF' + symbol + b'\x00')
            modules.append(path)
        latch = cosim.Latch('latch', 'load', 'd', 'clk', 'q', 'dd', 10e-12)
        with self.assertWarnsRegex(UserWarning, 'xspice latch propagation delay'):
            cosim.compose(TIMING, {'load': cosim.CellCalibration(**CALIBRATION)},
                          iter((latch,)), backend='xspice', modules=modules)

    def test_packets_that_fit_python_api(self):
        calibration = cosim.CellCalibration(**CALIBRATION)
        for at in FITTING_PACKETS:
            with self.subTest(at=at):
                spec = packet_spec(at)
                event = cosim.Packet(**spec['events'][0])
                analysis = cosim.Transient(**spec['analysis'])
                _, charge = cosim.charge_packet(0, event, calibration, stop=analysis.stop)
                self.assert_charge(charge)
                circuit = cosim.compose(spec['victim'], {event.cell: calibration},
                                        events=[event], stop=analysis.stop)
                self.assertEqual(circuit.packet_stop_s, at + calibration.i_vdd[-1][0])
                ledger, _ = cosim.equivalence(circuit, spec['flat'], analysis)
                time, signals = cosim.run(circuit, analysis, ledger)
                self.assert_charge(np.trapezoid(signals['kickback'], time))

    def test_packets_that_fit_cli(self):
        ledger_path = self.work / 'ledger.json'
        for at in FITTING_PACKETS:
            with self.subTest(at=at):
                spec = packet_spec(at)
                ledger = self.payload(self.cli('equivalence', spec))
                ledger_path.write_text(json.dumps(ledger), encoding='utf-8')
                signals = self.payload(self.cli('run', spec, '--ledger', str(ledger_path)))
                self.assert_charge(np.trapezoid(signals['kickback'], signals['time']))

    def test_late_packets_python_api(self):
        calibration = cosim.CellCalibration(**CALIBRATION)
        for at in LATE_PACKETS:
            with self.subTest(at=at):
                spec = packet_spec(at)
                event = cosim.Packet(**spec['events'][0])
                cells = {event.cell: calibration}
                analysis = cosim.Transient(**spec['analysis'])
                with self.assertRaisesRegex(ValueError, STOP_ERROR):
                    cosim.charge_packet(0, event, calibration, stop=analysis.stop)
                with self.assertRaisesRegex(ValueError, STOP_ERROR):
                    cosim.compose(spec['victim'], cells, events=[event], stop=analysis.stop)

                circuit = cosim.compose(spec['victim'], cells, events=[event])
                ledger, _ = cosim.equivalence(circuit, spec['flat'], replace(analysis, stop=500e-12))
                ledger = replace(ledger, observation_sha256=analysis.fingerprint())
                missing_spice = self.work / 'missing-ngspice'
                with self.assertRaisesRegex(ValueError, STOP_ERROR):
                    cosim.equivalence(circuit, spec['flat'], analysis, spice=missing_spice)
                with self.assertRaisesRegex(ValueError, STOP_ERROR):
                    cosim.run(circuit, analysis, ledger, spice=missing_spice)

    def test_late_packets_cli(self):
        for at in LATE_PACKETS:
            for command, args in (('equivalence', ()),
                                  ('run', ('--ledger', str(self.work / 'missing-ledger.json')))):
                with self.subTest(at=at, command=command):
                    result = self.cli(command, packet_spec(at), *args)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stderr.strip(), STOP_ERROR)
                    self.assertEqual(result.stdout, '')

    def test_compose_tracks_latest_knot_from_event_iterator(self):
        spec = packet_spec(150e-12)
        later = cosim.Packet(**spec['events'][0])
        earlier = replace(later, at=50e-12)
        cells = {later.cell: cosim.CellCalibration(**CALIBRATION)}
        circuit = cosim.compose(spec['victim'], cells, events=iter((later, earlier)))
        self.assertEqual(circuit.packet_stop_s, ANALYSIS['stop'])
