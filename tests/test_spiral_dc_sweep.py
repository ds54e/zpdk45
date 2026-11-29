# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the schematic spiral DC verdict on simulated file acquisition."""
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires release 1.2')
class SpiralDCSweepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.schematic.check import Native
        from generators.symbols.testbench import all_benches

        cls.native_type = Native
        cls.coils = {}
        for deck, meta in all_benches():
            section, geometry = meta['section'], meta['geometry_label']
            if meta['contract'] == 'ind_spiral':
                cls.coils[section, geometry] = deck, meta
            if meta['contract'] == 'res_poly' and (section, geometry) == ('typ', 'default'):
                cls.resistor = deck, meta
        cls.default_coil = cls.coils['typ', 'default']
        cls.nominal = cls.default_coil[1]['response_bound']['nominal']

    def setUp(self):
        build = Path(__file__).resolve().parents[1]/'build'
        build.mkdir(exist_ok=True)
        self.native = self.native_type.__new__(self.native_type)
        self.native.work = Path(self.enterContext(TemporaryDirectory(dir=build)))

    def acquire(self, case, value, label='simulation'):
        deck, meta = case
        spec = meta['sweeps'][0]
        start, _, step = spec['grid_v']
        nominal = meta['response_bound']['nominal']
        lines = [spec['axis'] + ' value_out']
        for index in range(spec['points']):
            voltage = start + index*step
            lines.append(f'{voltage:.17g} {value(index, voltage, nominal):.17g}')

        def invoke(tool, args, directory, log):
            self.assertEqual((tool, args, log), ('ngspice', ['-b', 'bench.cir'], 'ngspice'))
            self.assertEqual((directory/'bench.cir').read_text(), deck)
            (directory/spec['file']).write_text('\n'.join(lines) + '\n')
            return CompletedProcess(args, 0, 'No. of Data Rows : 101\n', '')

        with patch.object(self.native, 'invoke', side_effect=invoke) as simulator:
            reasons, _ = self.native.simulate(deck, meta, label)
            simulator.assert_called_once()
        return reasons

    def test_linear_coils_pass(self):
        for (section, geometry), case in self.coils.items():
            with self.subTest(section=section, geometry=geometry):
                self.assertEqual(self.acquire(case, lambda i, v, n: v*n,
                                              label=f'{section}-{geometry}'), [])

    def test_half_current_at_mid_sweep(self):
        reasons = self.acquire(self.default_coil, lambda i, v, n: v*n/2 if i == 50 else v*n)
        self.assertEqual(reasons, ['ind_spiral typ default sample 50 at 0.5 V: '
                                   f'expected {self.nominal/2:.12g} A, observed {self.nominal/4:.12g} A'])

    def test_zero_voltage_uses_absolute_tolerance(self):
        self.assertEqual(self.acquire(self.default_coil, lambda i, v, n: v*n if i else 5e-11,
                                      label='within-tolerance'), [])
        reasons = self.acquire(self.default_coil, lambda i, v, n: v*n if i else 1e-9)
        self.assertEqual(reasons, ['ind_spiral typ default sample 0 at 0 V: '
                                   'expected 0 A, observed 1e-09 A'])

    def test_double_gain_inside_endpoint_bound(self):
        reasons = self.acquire(self.default_coil, lambda i, v, n: 2*v*n)
        self.assertEqual(len(reasons), 100)
        self.assertEqual(reasons[-1], 'ind_spiral typ default sample 100 at 1 V: '
                         f'expected {self.nominal:.12g} A, observed {2*self.nominal:.12g} A')

    def test_flat_current_at_nominal_endpoint(self):
        reasons = self.acquire(self.default_coil, lambda i, v, n: n)
        self.assertEqual(len(reasons), 100)
        self.assertEqual(reasons[50], 'ind_spiral typ default sample 50 at 0.5 V: '
                         f'expected {self.nominal/2:.12g} A, observed {self.nominal:.12g} A')

    def test_generic_bound_is_checked_first(self):
        reasons = self.acquire(self.default_coil, lambda i, v, n: 20*n if i == 100 else v*n/2)
        self.assertEqual(reasons, ['response_bound'])

    def test_non_spiral_retains_generic_verdict(self):
        self.assertEqual(self.acquire(self.resistor, lambda i, v, n: n), [])
