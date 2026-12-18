# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Live AC checks for the three-terminal passives and diode continuation."""

from fractions import Fraction
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.common import single_thread_env
from checks.lvs.devices import dio_oracle, mom_fixtures, mom_oracle
from checks.lvs.devices.oracle import inputs
from checks.models.varactor.measure import distributed_bridge_ac
from generators.klayout import pdk, release
from generators.pcells.tapvia import Rectangle
from generators.pcells.zpdk45_pcells import _mom_section, cap_mom_v40, res_poly_hr
from generators.pex import complete_order
from generators.pex.generate import CORNER_SOURCE, install_corners
from models.passive.generate import Inputs, junctions, render
from tools.strict_io import parse_strict_json


PCELL_MODULE = 'generators/pcells/zpdk45_pcells.py'
ROOT = Path(__file__).resolve().parents[1]
LEGACY = (5, 5)
DISTRIBUTED = (6, 0)
MOM_LOSS_FLOOR_OHM = 8.261


class ACRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        env = single_thread_env()
        version = subprocess.run(['ngspice', '--version'], env=env, check=True,
                                 capture_output=True, text=True).stdout
        if not re.search(r'\bngspice-44\.2\b', version):
            raise RuntimeError('The passive AC regression requires ngspice 44.2')
        cls.kits = {}
        for selected in (LEGACY, DISTRIBUTED):
            root = cls.work / '.'.join(map(str, selected))
            projection = release.Projection(selected=selected)
            pdk.install_inputs(root, projection)
            install_corners(root, selected=selected, owner=projection.ownership.files[CORNER_SOURCE])
            cls.kits[selected] = root

    def ac(self, circuit, frequency, **probes):
        work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.work)))
        commands = []
        columns = []
        for name, expression in probes.items():
            for part in ('real', 'imag'):
                column = f'{name}_{part}'
                commands.append(f'let {column} = {part}({expression})')
                columns.append(column)
        deck = '\n'.join(('Passive AC regression', '.temp 27', circuit, '.control',
                          'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
                          f'ac lin 1 {frequency} {frequency}', *commands,
                          'wrdata ac.dat ' + ' '.join(columns), 'quit', '.endc', '.end', ''))
        run = subprocess.run(['ngspice', '-n', '-b'], input=deck, cwd=work,
                             env=single_thread_env(), capture_output=True, text=True, timeout=30)
        log = run.stdout + run.stderr
        self.assertEqual(run.returncode, 0, log)
        self.assertNotRegex(log, r'(?im)\b(?:error|fatal|aborted)\b')
        header, row = (work/'ac.dat').read_text().splitlines()
        self.assertEqual(header.split(), ['frequency', *columns])
        hz, *data = map(float, row.split())
        self.assertEqual(hz, frequency)
        self.assertEqual(len(data), len(columns))
        self.assertTrue(all(map(math.isfinite, data)))
        return {name: complex(real, imag) for name, real, imag in zip(probes, data[::2], data[1::2])}

    def test_installed_projection_and_standalone_models(self):
        for selected in ((4, 0), (4, 5), (5, 0), LEGACY):
            with self.subTest(selected=selected):
                source = release.installed_text(PCELL_MODULE, selected)
                self.assertNotIn('def _mom_finger_charges', source)
                self.assertNotIn('distributed=kit_version', source)
        root = self.kits[DISTRIBUTED]
        self.assertEqual((root/PCELL_MODULE).read_text(), release.installed_text(PCELL_MODULE, DISTRIBUTED))
        script = """from pathlib import Path
import sys
root = Path.cwd()
sys.path.insert(0, str(root))
from generators.pcells.zpdk45_pcells import cap_mom_v40, res_poly_hr
assert 'C_a a sub' in res_poly_hr(W=100, L=200000, root=root).spice()
assert cap_mom_v40(fingers=2, L=8000, root=root).model.esr_ohm > 0
from generators.pex import complete_order
assert Path(complete_order.__file__).is_relative_to(root)
"""
        run = subprocess.run([sys.executable, '-I', '-B', '-c', script], cwd=root,
                             env=single_thread_env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_resistor_differential_and_common_mode(self):
        frequency = 10000
        omega = math.tau * frequency
        fixture = ('X_diff a b 0 res_poly_hr\nVa a 0 ac 0.5\nVb b 0 ac 0.5 180\n'
                   'X_common cm cm 0 res_poly_hr\nVcm cm 0 ac 1\n')
        for selected in (LEGACY, DISTRIBUTED):
            with self.subTest(selected=selected):
                resistor = res_poly_hr(W=100, L=200000, root=self.kits[selected])
                currents = self.ac(resistor.spice() + fixture, frequency,
                                   differential='(i(Vb)-i(Va))/2', common='-i(Vcm)')
                differential, common = currents['differential'], currents['common']
                self.assertAlmostEqual(differential.real * 3e6, 1, places=12)
                self.assertAlmostEqual(common.imag / omega * 1e15, 14.20, delta=0.001)
                ratio = differential.imag / common.imag
                if selected == DISTRIBUTED:
                    self.assertAlmostEqual(ratio, 1/12, delta=0.05/12)
                else:
                    self.assertAlmostEqual(ratio, 0, places=10)

    def mom_admittance(self, selected, bottom, top, fingers, frequency):
        mom = cap_mom_v40(bottom=bottom, top=top, fingers=fingers, L=50000, root=self.kits[selected])
        fixture = 'X_mom cm cm 0 cap_mom_v40\nVcm cm 0 ac 1\n'
        return self.ac(mom.spice() + fixture, frequency, common='-i(Vcm)')['common']

    def test_full_mom_array_common_mode_capacitance(self):
        _mom_section.cache_clear()
        for count in (8, 12, 64, 96, 127, 128):
            with self.subTest(fingers=count):
                with patch.object(complete_order, 'splu', wraps=complete_order.splu) as factor:
                    short = self.mom_admittance(DISTRIBUTED, 'metal3', 4, count, 10**6).imag
                    self.assertEqual(factor.call_count, 1)
                    tall = self.mom_admittance(DISTRIBUTED, 'metal3', 5, count, 10**6).imag
                    self.assertEqual(factor.call_count, 2)
                self.assertGreaterEqual(tall, short)
        short, tall = (self.mom_admittance(LEGACY, 'metal3', top, 128, 10**6).imag for top in (4, 5))
        self.assertLess(tall, short)

    def test_mom_common_mode_esr_exceeds_finger_loss(self):
        for selected in (LEGACY, DISTRIBUTED):
            with self.subTest(selected=selected):
                impedance = 1 / self.mom_admittance(selected, 'metal1', 2, 8, 10**8)
                if selected == DISTRIBUTED:
                    self.assertGreaterEqual(impedance.real, MOM_LOSS_FLOOR_OHM)
                else:
                    self.assertLess(impedance.real, MOM_LOSS_FLOOR_OHM)

    def test_varactor_distributed_gate_bridge_attenuation(self):
        library = ROOT/'models/lib/zpdk45_varactor.lib'
        stack_path = ROOT/'tech/stack.json'
        stack = parse_strict_json(stack_path.read_bytes(), 'tech/stack.json')
        poly = next(row for row in stack['rows'] if row['name'] == 'poly')
        expected_ohms = poly['sheet_res_ohm_sq']['value'] * 215 / 75
        # Use the same version-checked ngspice as the other passive AC tests.
        with patch('checks.models.varactor.measure.simulator', return_value=shutil.which('ngspice')):
            single, large = (
                distributed_bridge_ac(self.work/f'varactor-{nf}', library, 'tt', 27,
                                      dict(W=20000, L=20000, NF=nf))
                for nf in (1, 64)
            )
        self.assertAlmostEqual(single['effective_ratio'], 1.0, places=12)
        self.assertEqual(large['bridge_length_nm'], 215)
        self.assertEqual(large['bridge_width_nm'], 75)
        self.assertAlmostEqual(large['bridge_resistance_ohm'], expected_ohms, places=12)
        self.assertGreater(large['effective_ratio'], 0.3)
        self.assertLess(large['effective_ratio'], 0.6)

    def test_diode_legacy_forward_continuation_and_bsim4_parity(self):
        library = ROOT/'models/lib/zpdk45.lib'
        frequency = 10**6
        for selected in (LEGACY, DISTRIBUTED):
            passive = render(ROOT, kit_version=selected).split('.lib typ\n', 1)[1].split('.endl typ', 1)[0]
            for diode, mos, pins, polarity in (('dio_np', 'nfet_core', 'd 0', 1),
                                              ('dio_pn', 'pfet_core', '0 d', -1)):
                for bias in (-1, -0.5, 0, 0.4995):
                    with self.subTest(selected=selected, diode=diode, bias=bias):
                        # The native source junction has 2 um² area and 6 um
                        # STI perimeter. BSIM4's default permod subtracts the
                        # 1 um gate width from the supplied source perimeter.
                        # The matched blank subtracts any gate-edge and body
                        # contributions unrelated to that area and perimeter.
                        circuit = '\n'.join((passive, f'.lib "{library}" tt',
                                             f'X_diode {pins} {diode} W=1000 L=2000',
                                             f'M_ref 0 0 0 ref {mos} W=1u L=1u as=2e-12 ps=7e-6 ad=0 pd=0',
                                             f'M_blank 0 0 0 blank {mos} W=1u L=1u as=0 ps=1e-6 ad=0 pd=0',
                                             *(f'V_{node} {node} 0 dc {polarity*bias} ac 1'
                                               for node in ('d', 'ref', 'blank'))))
                        currents = self.ac(circuit, frequency, diode='-i(V_d)',
                                           bsim='i(V_blank)-i(V_ref)')
                        self.assertGreater(currents['bsim'].imag, 0)
                        ratio = currents['diode'].imag / currents['bsim'].imag
                        if selected == LEGACY and bias > 0:
                            self.assertAlmostEqual(ratio, 1.1225, delta=0.001)
                        else:
                            self.assertAlmostEqual(ratio, 1, places=12)


class PassiveBoundaryRegression(unittest.TestCase):
    overlaps = (('corner', 0, 0), ('edge', 0, 5), ('area', 5, 5))

    def setUp(self):
        self.layers, _, _ = inputs()

    def rect(self, layer, bounds):
        return Rectangle(*self.layers[layer], *bounds)

    def test_diode_contact_requires_overlap_on_both_layers(self):
        junction = (0, 0, 2000, 4000)
        tap = (3000, 0, 3200, 200)
        fixed = [self.rect(layer, bounds) for layer, bounds in
                 (('active', junction), ('nimplant', junction),
                  ('active', tap), ('pimplant', tap), ('contact', tap),
                  ('metal1', tap), ('pwell', (-100, -100, 3300, 4100)))]
        for layer in ('active', 'metal1'):
            for kind, dx, dy in self.overlaps:
                with self.subTest(layer=layer, overlap=kind):
                    probe = (-30, -30, dx, dy)
                    cut, pad = ((probe, (-30, -30, -10, -10)) if layer == 'active'
                                else (junction, probe))
                    shapes = fixed + [self.rect('contact', cut), self.rect('metal1', pad)]
                    row, = dio_oracle.extracted(shapes, [('metal1', 'A', 3100, 100),
                                                         ('metal1', 'K', -20, -20)])
                    expected = 'K' if kind == 'area' else 'UNLABELLED'
                    self.assertEqual(row['terminals'], {'A': 'A', 'K': expected})

    def test_diode_wells_join_along_an_edge(self):
        junction = (0, 0, 2000, 4000)
        tap = (2000, 4000, 2200, 4200)
        fixed = [self.rect(layer, bounds) for layer, bounds in
                 (('active', junction), ('nimplant', junction), ('pwell', junction),
                  ('active', tap), ('pimplant', tap), ('contact', tap), ('metal1', tap))]
        labels = [('metal1', 'A', 2100, 4100)]
        for tap_well_bottom, expected in ((4000, 'UNLABELLED'), (3900, 'A')):
            with self.subTest(tap_well_bottom=tap_well_bottom):
                tap_well = self.rect('pwell', (2000, tap_well_bottom, 2200, 4200))
                row, = dio_oracle.extracted(fixed + [tap_well], labels)
                self.assertEqual(row['terminals'], {'A': expected, 'K': 'UNLABELLED'})

    def test_mom_via_requires_overlap_on_both_layers(self):
        case = mom_fixtures.single(top=2, fingers=2)
        for layer, other in (('metal1', 'metal2'), ('metal2', 'metal1')):
            x, y = min((r.x1, r.y1) for r in case['shapes']
                       if (r.layer, r.datatype) == self.layers[layer])
            extension = self.rect(layer, (x-100, y, x, y+50))
            x -= 100
            pad = self.rect(other, (x-30, y-30, x-10, y-10))
            labels = [(other, 'X0A', x-20, y-20), case['labels'][1]]
            for kind, dx, dy in self.overlaps:
                with self.subTest(layer=layer, overlap=kind):
                    via = self.rect('via1', (x-30, y-30, x+dx, y+dy))
                    row, = mom_oracle.extracted(case['shapes'] + [extension, pad, via], labels)
                    expected = 'X0A' if kind == 'area' else 'UNLABELLED'
                    self.assertEqual(row['terminals'], {'A': expected, 'B': 'X0B'})

    def test_mom_same_layer_pad_requires_an_edge_or_overlap(self):
        case = mom_fixtures.single(top=2, fingers=2)
        x, y = min((r.x1, r.y1) for r in case['shapes']
                   if (r.layer, r.datatype) == self.layers['metal1'])
        labels = [('metal1', 'X0A', x-20, y-20), case['labels'][1]]
        for kind, dx, dy in self.overlaps:
            with self.subTest(overlap=kind):
                pad = self.rect('metal1', (x-30, y-30, x+dx, y+dy))
                row, = mom_oracle.extracted(case['shapes'] + [pad], labels)
                expected = 'UNLABELLED' if kind == 'corner' else 'X0A'
                self.assertEqual(row['terminals'], {'A': expected, 'B': 'X0B'})

    def test_junction_model_parameters_are_scoped_and_validated(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'models.lib'
        card = (
            '.model nfet_core.1 nmos (tnom=27 cjd=1 cjswd=1\n'
            '  * ) tnom=999\n'
            '+ extra=(1 + (2)) jswd=0 jsd=0\n'
            '+ ) tnom=998\n'
            '.param cjd=997\n'
            '.model pfet_core.1 pmos (tnom=28 cjd=2 cjswd=2)\n'
            '* tnom=996\n'
        )
        path.write_text(card)
        self.assertEqual(junctions(path), {
            'dio_np': dict(tnom=27, cjd=1, cjswd=1, jswd=0, jsd=0),
            'dio_pn': dict(tnom=28, cjd=2, cjswd=2),
        })
        for original, invalid in (('jswd=0', 'jswd=-1'), ('jsd=0', 'jsd=inf'),
                                  ('jswd=0', 'jswd=NaN'),
                                  ('tnom=27', 'tnom=0'), ('cjd=1', 'cjd=0'),
                                  ('cjswd=1', 'cjswd=1 mjd=0')):
            with self.subTest(invalid=invalid):
                path.write_text(card.replace(original, invalid))
                with self.assertRaisesRegex(ValueError, 'invalid junction quantity'):
                    junctions(path)
        path.write_text(card.replace('+ ) tnom=998\n.param cjd=997',
                                     '.param cjd=997 )'))
        with self.assertRaisesRegex(ValueError, 'unbalanced junction model parameter block'):
            junctions(path)

    def test_mom_top_accepts_and_normalizes_integral_values(self):
        data = Inputs()
        for top in (3, 3.0, Fraction(3, 1), Fraction(5, 2), 2.5, True):
            with self.subTest(top=top, kind=type(top)):
                params = dict(bottom='metal1', top=top, fingers=2, L=1000)
                if type(top) in (int, Fraction) and top == 3:
                    validated = data.validate('cap_mom', params)
                    self.assertIs(type(validated['top']), int)
                    self.assertEqual(validated['top'], 3)
                    self.assertIs(params['top'], top)
                else:
                    with self.assertRaises(ValueError):
                        data.validate('cap_mom', params)

    def test_mom_capacitance_accepts_bench_geometry(self):
        data = Inputs()
        geometry = dict(bottom='metal1', fingers=2.0, L=1000.0)
        self.assertEqual(data.capacitance(top=3.0, **geometry), data.capacitance(top=3, **geometry))
        with self.assertRaises(ValueError):
            data.capacitance(top=2.5, **geometry)

    def test_junction_model_ignores_inline_comments(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'models.lib'
        for marker in ('$', ';', '//'):
            with self.subTest(marker=marker):
                path.write_text(f'.model nfet_core.1 nmos (tnom=27 {marker} tnom=999\n'
                                f'+ cjd=1e-3 {marker} cjd=999 )\n'
                                '+ cjswd=2e-10\n'
                                '+ )\n'
                                '.model pfet_core.1 pmos (tnom=28 cjd=2e-3 cjswd=1e-10)\n')
                self.assertEqual(junctions(path)['dio_np'], dict(tnom=27, cjd=1e-3, cjswd=2e-10))

    def test_junction_model_accepts_blank_lines_and_bare_close(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'models.lib'
        header = '.model nfet_core.1 nmos (tnom=27 cjswd=2e-10\n'
        continuation = '+ cjd=1e-3\n'
        pfet = '.model pfet_core.1 pmos (tnom=28 cjd=2e-3 cjswd=1e-10)\n'
        for gap, close in ((' \t\n', '+ )\n'), ('', ' ) \n'),
                           ('\n', ' ) ; cjd=999\n'), ('', ' ) tnom=999\n+ cjd=999\n')):
            with self.subTest(gap=gap, close=close):
                path.write_text(header + gap + continuation + close + pfet)
                self.assertEqual(junctions(path)['dio_np'], dict(tnom=27, cjd=1e-3, cjswd=2e-10))
        for boundary in ('.param cjd=999', '.model other nmos (cjd=999)'):
            with self.subTest(boundary=boundary):
                path.write_text(header + continuation + f'\n{boundary}\n)\n' + pfet)
                with self.assertRaisesRegex(ValueError, 'unbalanced junction model parameter block'):
                    junctions(path)
