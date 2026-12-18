# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the installed diode projection against native BSIM4 junctions."""
from itertools import product
import math
from pathlib import Path
import random
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.io import spice as io_spice
from generators.io import views as io_views
from generators.klayout import pdk, release
from generators.symbols import schematic
from models.passive import generate

ROOT = Path(__file__).resolve().parents[1]
PASSIVE = Path('models/lib/zpdk45_passive.lib')
CORE = ROOT / 'models/lib/zpdk45.lib'
DEVICES = {'dio_np': 'nfet_core', 'dio_pn': 'pfet_core'}
TEMPERATURES = (-40, 27, 125)
LEGACY_BIASES = (0.5, -1.0)
DC_BIASES = (0.5, 0.8, 1.0, -1.0, -1.8)


def simulate(library, circuit, commands=(), *, temperature=27):
    with TemporaryDirectory() as work:
        (Path(work) / 'passive.lib').write_text(library, encoding='ascii')
        # A tiny gmin exposes the reverse saturation current even at -40 C.
        deck = ['Diode junction comparison', '.lib passive.lib typ', f'.lib "{CORE}" tt',
                '.options gmin=1e-30', f'.temp {temperature}', *circuit,
                '.control', 'set numdgt=17', *commands, 'quit', '.endc', '.end', '']
        (Path(work) / 'probe.cir').write_text('\n'.join(deck), encoding='ascii')
        return subprocess.run(['ngspice', '-n', '-Dno_spinit', '-b', 'probe.cir'], cwd=work,
                              text=True, capture_output=True, timeout=30)


def print_values(expressions):
    return [*(f'let {name} = {expr}' for name, expr in expressions.items()),
            'print ' + ' '.join(expressions)]


def diode_branch(tag, device, width, length, *, bias=0.5):
    return [f'V{tag} {tag} 0 {bias} ac 1',
            f'X{tag} {tag} 0 {device} W={width} L={length}']


class DiodeMOSJunctionParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.legacy = (ROOT / PASSIVE).read_bytes()
        cls.projected = generate.render(kit_version=(6, 0))

    def values(self, result, names):
        log = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, log)
        self.assertNotRegex(log, r'(?im)^\s*(warning|error|fatal)\b|\baborted\b')
        names = tuple(names)
        self.assertTrue(names, 'No measurements requested')
        parsed = dict(re.findall(r'^([a-z][a-z_0-9]*) = (\S+)$', result.stdout, re.M))
        values = {}
        for name in names:
            self.assertIn(name, parsed, log)
            real, _, imaginary = parsed[name].partition(',')
            real, imaginary = float(real), float(imaginary or 0)
            self.assertTrue(math.isfinite(real) and math.isfinite(imaginary), log)
            self.assertEqual(imaginary, 0, log)
            values[name] = real
        return values

    def assert_ratio(self, measured, reference, tolerance=0.005):
        self.assertNotEqual(reference, 0)
        self.assertLessEqual(abs(measured / reference - 1), tolerance,
                             f'{measured:.17g} / {reference:.17g}')

    def test_measurements_require_finite_samples(self):
        for names, output in (((), ''), (('current',), ''),
                              (('current',), 'current = nan\n'),
                              (('current',), 'current = 1e999\n'),
                              (('current',), 'current = 1,-inf\n')):
            with self.subTest(names=names, output=output), self.assertRaises(AssertionError):
                self.values(subprocess.CompletedProcess([], 0, output, ''), names)

    def test_legacy_bytes_and_installed_projections(self):
        for selected in (None, (4, 5), (5, 0), (5, 5), (5, 9)):
            with self.subTest(render=selected):
                self.assertEqual(generate.render(kit_version=selected).encode('ascii'), self.legacy)
        self.assertNotEqual(self.projected.encode('ascii'), self.legacy)
        self.assertEqual(generate.render(kit_version=(6, 1)), self.projected)
        with TemporaryDirectory() as work:
            installed = Path(work)
            for selected in ((4, 5), (6, 0), (5, 5)):
                with self.subTest(install=selected):
                    schematic.install(installed, selected=selected)
                    pdk.install_release_assets(installed, selected=selected)
                    expected = generate.render(kit_version=selected).encode('ascii')
                    self.assertEqual((installed / PASSIVE).read_bytes(), expected)
                    self.assertEqual((installed / 'libs.tech/ngspice' / PASSIVE.name).read_bytes(), expected)

    def test_installed_io_clamps(self):
        for selected in ((4, 5), (6, 0)):
            with self.subTest(install=selected), TemporaryDirectory() as work:
                installed = Path(work) / 'kit'
                pdk.install_inputs(installed, release.Projection(selected=selected))
                schematic.install(installed, selected=selected)
                library = io_views.install(installed)
                result = io_spice.characterize(Path(work) / 'logic-spice', installed, library)
                self.assertEqual(tuple(result['corners']), io_spice.CORNERS)
                for key in ('weak_clamp_below', 'weak_clamp_above',
                            'weak_bidir_clamp_below', 'weak_out_clamp_above'):
                    self.assertIn('clamp current', result['controls'][key])

    def comparison(self, library, device, temperature, size=10, biases=DC_BIASES):
        mos = DEVICES[device]
        sign = -1 if device == 'dio_np' else 1
        circuit = []
        commands = ['op']
        dc, ac = {}, {}
        for index, bias in enumerate((*biases, 0)):
            tag = f'dio{index}'
            circuit += diode_branch(tag, device, size * 1000, size * 1000, bias=bias)
            # The core's default permod subtracts the 10 um gate edge from PD.
            # Subtract a second core's response to remove that gate edge and
            # isolate the diode area and STI perimeter in both DC and AC.
            for prefix, ad, pd in (('ref', f'{size**2}p', f'{4*size + 10}u'), ('edge', '0', '10u')):
                node = f'{prefix}{index}'
                circuit += [f'V{node} {node} 0 {sign * bias} ac 1',
                            f'M{node} {node} 0 0 0 {mos} W=10u L=10u ad={ad} pd={pd} as=0 ps=0']
            if bias:
                dc[f'i_dio{index}'] = f'-i(v{tag})'
                dc[f'i_ref{index}'] = f'@mref{index}[ibd] - @medge{index}[ibd]'
            else:
                ac[f'c_dio{index}'] = f'-imag(i(v{tag}))/(2*pi*frequency)'
                ac[f'c_ref{index}'] = f'-imag(i(vref{index}) - i(vedge{index}))/(2*pi*frequency)'
        commands += print_values(dc) + ['ac lin 1 1meg 1meg'] + print_values(ac)
        return self.values(simulate(library, circuit, commands, temperature=temperature), dc.keys() | ac.keys())

    def test_core_junction_temperature_parity(self):
        for device in DEVICES:
            for size in (2, 10):
                caps = []
                with self.subTest(device=device, size=size):
                    for temperature in TEMPERATURES:
                        with self.subTest(temperature=temperature):
                            values = self.comparison(self.projected, device, temperature, size)
                            for index, bias in enumerate(DC_BIASES):
                                with self.subTest(bias=bias):
                                    self.assert_ratio(values[f'i_dio{index}'], values[f'i_ref{index}'])
                            cap = values[f'c_dio{len(DC_BIASES)}']
                            self.assert_ratio(cap, values[f'c_ref{len(DC_BIASES)}'])
                            caps.append(cap)
                    for cap in caps:
                        self.assert_ratio(cap, caps[0], 1e-8)

    def test_only_drain_junction_contributes(self):
        resized = self.projected.replace('junction W=1u L=1u ', 'junction W=2u L=3u ')
        self.assertNotEqual(resized, self.projected)
        zero = ('vds', 'vgs', 'id', 'igs', 'igd', 'igb', 'igcs', 'igcd', 'cgso', 'cgdo', 'cgg', 'capbs')
        observables = {name: f'@m.xdio.m_junction[{name}]' for name in (*zero, 'ibd', 'capbd')}
        observables['terminal'] = '-i(vdio)'
        for device, temperature, bias in product(DEVICES, TEMPERATURES, DC_BIASES):
            with self.subTest(device=device, temperature=temperature, bias=bias):
                circuit = diode_branch('dio', device, 10000, 10000, bias=bias)
                commands = ['op', *print_values(observables)]
                measurements = []
                for library in (self.projected, resized):
                    values = self.values(simulate(library, circuit, commands, temperature=temperature),
                                         observables)
                    self.assertEqual({name: values[name] for name in zero}, dict.fromkeys(zero, 0))
                    self.assert_ratio(values['terminal'], values['ibd'], 1e-8)
                    measurements.append((values['ibd'], values['capbd']))
                self.assertEqual(*measurements)

    def test_legacy_temperature_split(self):
        for device in DEVICES:
            for temperature, expected in ((-40, 2.40), (125, 0.41)):
                with self.subTest(device=device, temperature=temperature):
                    values = self.comparison(self.legacy.decode('ascii'), device, temperature,
                                             biases=LEGACY_BIASES)
                    for index, _ in enumerate(LEGACY_BIASES):
                        ratio = values[f'i_dio{index}'] / values[f'i_ref{index}']
                        self.assertAlmostEqual(ratio, expected, delta=0.01)

    def measure_geometry(self, library, device, geometries, bias):
        circuit = []
        dc, ac = {}, {}
        for index, (width, length) in enumerate(geometries):
            tag = f'dio{index}'
            circuit += diode_branch(tag, device, width, length, bias=bias)
            dc[f'i_{tag}'] = f'-i(v{tag})'
            ac[f'c_{tag}'] = f'-imag(i(v{tag}))/(2*pi*frequency)'
        commands = ['op', *print_values(dc), 'ac lin 1 1meg 1meg', *print_values(ac)]
        return self.values(simulate(library, circuit, commands), dc.keys() | ac.keys())

    def test_area_and_perimeter_scaling(self):
        geometries = ((200, 800), (400, 400), (400, 600))
        # The core cards have zero sidewall saturation density. Enable a
        # test-only density to measure the perimeter term independently.
        junctions = generate.junctions(CORE)
        for fields in junctions.values():
            fields['jswd'] = 2e-10
        with patch.object(generate, 'junctions', return_value=junctions):
            sidewall = generate.render(kit_version=(6, 0))
        for device in DEVICES:
            # At +1 V these geometries can reach the per-junction knee.
            # The core comparison covers that bias directly.
            for bias in (0.5, 0.8, -1.0, -1.8):
                with self.subTest(device=device, bias=bias):
                    area = self.measure_geometry(self.projected, device, geometries, bias)
                    both = self.measure_geometry(sidewall, device, geometries, bias)
                    sidewall_currents = [both[f'i_dio{index}'] - area[f'i_dio{index}']
                                         for index in range(len(geometries))]
                    self.assert_ratio(area['i_dio1'], area['i_dio0'], 1e-8)
                    self.assert_ratio(area['i_dio2'], area['i_dio0'] * 1.5, 1e-8)
                    self.assert_ratio(sidewall_currents[1], sidewall_currents[0] * 0.8, 1e-8)
                    self.assert_ratio(sidewall_currents[2], sidewall_currents[0], 1e-8)

    def test_rotated_and_boundary_geometry(self):
        rng = random.Random(45)
        for device in DEVICES:
            bounds = generate.Inputs().bounds(device)
            samples = [(200, 50000), (39840, 100000), (115, 117.5)]
            for _ in range(3):
                samples.append(tuple(
                    float(rng.randint(int(b['min'] / b['grid']), int(b['max'] / b['grid'])) * b['grid'])
                    for b in bounds.values()
                ))
            for width, length in samples:
                for bias in (0.5, -1.0):
                    with self.subTest(device=device, width=width, length=length, bias=bias):
                        values = self.measure_geometry(self.projected, device,
                                                       ((width, length), (length, width)), bias)
                        for prop in ('i', 'c'):
                            self.assert_ratio(values[f'{prop}_dio1'], values[f'{prop}_dio0'], 0.0001)

    def test_contract_refuses_invalid_geometry(self):
        invalid = ((50000, 50000), (100002.5, 200), (200, 100002.5),
                   (112.5, 200), (200, 112.5), (200, 116), (116, 200))
        for device in DEVICES:
            for width, length in invalid:
                with self.subTest(device=device, width=width, length=length):
                    self.assert_refused(self.projected, device, width, length)
            with self.subTest(device=device, legacy=True):
                self.assert_refused(self.legacy.decode('ascii'), device, 50000, 200)

    def assert_refused(self, library, device, width, length):
        result = simulate(library, diode_branch('dio', device, width, length), ('op',))
        log = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, log)
        self.assertRegex(log, r'(?i)\b(?:ad|area)\s*=\s*-?nan\b')
