# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Physical invariants and fail-closed inputs of the derived varactor."""
from copy import deepcopy
from dataclasses import replace
import math
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.models.varactor import measure
from models.passive import varactor as v
from models.passive.moscap import cards


class VaractorPhysicsTests(unittest.TestCase):
    def test_card_mapping_temperature_and_corner_direction(self):
        values = cards()
        for temperature in (-40, 27, 125):
            base = v.capacitor(temperature)
            self.assertEqual(base.doping_m3, values['pfet_core']['ndep']*1e6)
            self.assertEqual(base.gate_doping_m3, values['nfet_core']['ngate']*1e6)
            self.assertAlmostEqual(base.cox_f_m2, v.EPS0*values['pfet_core']['epsrox']/values['pfet_core']['toxp'])
            self.assertAlmostEqual(base.flatband_v, -base.vt*math.log(base.gate_doping_m3/base.doping_m3))
            for corner, shift in v.corner_shifts().items():
                shifted = v.capacitor(temperature, corner)
                self.assertAlmostEqual(shifted.flatband_v-base.flatband_v, shift)
                for voltage in (-2, -.5, 0, .5, 1):
                    self.assertAlmostEqual(base.point(voltage)['capacitance_f_m2'],
                                           shifted.point(voltage+shift)['capacitance_f_m2'])
        self.assertEqual(v.intrinsic(300.15), v.NI_27_M3)
        self.assertLess(v.intrinsic(233.15), v.intrinsic(300.15))
        self.assertGreater(v.intrinsic(398.15), v.intrinsic(300.15))

    def test_charge_derivative_including_inversion(self):
        rng = random.Random(4531)  # Project reproducible test seed.
        for temperature in (-40, 27, 125, *[rng.uniform(-40,125) for _ in range(5)]):
            for corner in v.corner_shifts():
                cap = v.capacitor(temperature, corner)
                onset = cap.at_surface(cap.inversion_psi)
                biases = [-2, 1, cap.flatband_v, onset['voltage_v']]
                biases += [rng.uniform(-2,1) for _ in range(15)]
                for voltage in biases:
                    delta = 1e-6
                    derivative = (v.charge_density(cap, voltage+delta)-v.charge_density(cap, voltage-delta))/(2*delta)
                    expected = cap.point(voltage)['capacitance_f_m2']
                    self.assertLess(abs(derivative/expected-1), 2e-5)
                self.assertEqual(cap.point(-2)['capacitance_f_m2'], onset['capacitance_f_m2'])
                self.assertNotEqual(v.charge_density(cap, -2), onset['gate_charge_c_m2'])

    def test_depletion_and_oxide_controls(self):
        cap = v.capacitor()
        self.assertLess(cap.point(-1)['capacitance_f_m2'],cap.point(0)['capacitance_f_m2'])
        # n+ gate depletion can make C fall in strong accumulation. Never assert
        # the monotonic p+ comparison invariant for the n+ varactor.
        depleted = cap.point(1)['capacitance_f_m2']
        ideal_gate = replace(cap, gate_doping_m3=1e40).point(1)['capacitance_f_m2']
        self.assertLess(depleted, ideal_gate)
        self.assertLess(ideal_gate,cap.cox_f_m2)
        wrong_sign = cap.point(1)['capacitance_f_m2']
        expected = cap.point(-1)['capacitance_f_m2']
        self.assertGreater(abs(wrong_sign/expected-1), .1)
        doubled = replace(cap, cox_f_m2=cap.cox_f_m2/2).point(1)['capacitance_f_m2']
        self.assertGreater(abs(doubled/depleted-1), .1)

    def test_complete_geometry_domain_and_refusals(self):
        import itertools
        bounds = v.geometry_bounds()
        rng = random.Random(4531)
        axes = [[b['min'], (b['min']+b['max'])//(2*b['grid'])*b['grid'], b['max']] for b in bounds.values()]
        points = [dict(zip(bounds, point)) for point in itertools.product(*axes)]
        points += [{k:rng.randint(int(b['min']/b['grid']),int(b['max']/b['grid']))*b['grid'] for k,b in bounds.items()} for _ in range(30)]
        for p in points:
            self.assertEqual(v.validate_geometry(p), p)
        good = dict(W=1000,L=1000,NF=1)
        for k,b in bounds.items():
            for value in (b['min']-b['grid'],b['max']+b['grid'],b['min']+b['grid']/2,True,float('nan'),float('inf')):
                with self.assertRaises(ValueError):v.validate_geometry({**good,k:value})
            missing = dict(good); missing.pop(k)
            with self.assertRaises(ValueError):v.validate_geometry(missing)
        with self.assertRaises(ValueError):v.validate_geometry({**good,'M':1})
        for temperature in (-40.01,125.01,float('nan')):
            with self.assertRaises(ValueError):v.capacitor(temperature)
        with self.assertRaises(ValueError):v.capacitor(corner='unknown')


class VaractorMeasurementTests(unittest.TestCase):
    library = v.ROOT/'models/lib/zpdk45_varactor.lib'
    params = dict(W=1000, L=1000, NF=1)

    def test_ac_requires_both_terminal_current_vectors(self):
        expected = 'frequency imag(i(Vg)) imag(i(Vw))'
        data = f'\n{v.FREQUENCY} -1e-6 1e-6\n'
        with (TemporaryDirectory() as directory,
              patch.object(measure, '_invoke', side_effect=lambda out, _: (out, ''))):
            out = Path(directory)
            path = out/'sample-0.dat'
            path.write_text(expected + data)
            rows = measure.ac(out, self.library, 'tt', 27, self.params, [0])
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['voltage_v'], 0)
            self.assertAlmostEqual(rows[0]['capacitance_f'] * 2 * math.pi * v.FREQUENCY / 1e-6, 1)

            for observed in ('frequency imag(i(Vg)) substitute', 'frequency imag(i(Vw)) imag(i(Vg))'):
                with self.subTest(header=observed):
                    path.write_text(observed + data)
                    with self.assertRaisesRegex(AssertionError, 'vector mismatch') as error:
                        measure.ac(out, self.library, 'tt', 27, self.params, [0])
                    self.assertIn(path.name, str(error.exception))
                    self.assertIn(expected, str(error.exception))
                    self.assertIn(observed, str(error.exception))

    transient_vectors = 'time i(Vg) i(Vw) v(g,nw)'
    transient_data = (
        '\n1e-6 1e-6 -1e-6 0\n'
        '1.25e-6 -1e-6 1e-6 0.2\n'
        '1.5e-6 1e-6 -1e-6 0\n'
        '1.75e-6 -1e-6 1e-6 -0.2\n'
        '2e-6 1e-6 -1e-6 0\n'
        '2.25e-6 -1e-6 1e-6 0.2\n'
        '2.5e-6 1e-6 -1e-6 0\n'
        '2.75e-6 -1e-6 1e-6 -0.2\n'
        '3e-6 1e-6 -1e-6 0\n'
        '3.25e-6 -1e-6 1e-6 0.2\n'
        '3.5e-6 1e-6 -1e-6 0\n'
        '3.75e-6 -1e-6 1e-6 -0.2\n'
        '4e-6 1e-6 -1e-6 0\n'
    )

    def test_transient_requires_differential_voltage_vector(self):
        expected = self.transient_vectors
        observed = 'time i(Vg) i(Vw) v(nw)'
        data = self.transient_data
        with (TemporaryDirectory() as directory,
              patch.object(measure, '_invoke', side_effect=lambda out, _: (out, ''))):
            out = Path(directory)
            path = out/'transient.dat'
            path.write_text(expected + data)
            cycles = measure.transient(out, self.library, 'tt', 27, self.params)
            self.assertEqual([cycle['cycle'] for cycle in cycles], [1, 2, 3])
            for cycle in cycles:
                self.assertEqual(cycle['relative_error'], 0)
                self.assertAlmostEqual(cycle['absolute_transferred_charge_c'] / 1e-12, 1)

            path.write_text(observed + data)
            with self.assertRaisesRegex(AssertionError, 'vector mismatch') as error:
                measure.transient(out, self.library, 'tt', 27, self.params)
            self.assertIn(path.name, str(error.exception))
            self.assertIn(expected, str(error.exception))
            self.assertIn(observed, str(error.exception))

            for missing, sign in (('positive', 1), ('negative', -1)):
                with self.subTest(missing=missing):
                    rows = []
                    for line in data.strip().splitlines():
                        time, gate, well, voltage = line.split()
                        if 2e-6 < float(time) < 3e-6 and sign * float(voltage) > 0:
                            voltage = '0'
                        rows.append(f'{time} {gate} {well} {voltage}\n')
                    path.write_text(expected + '\n' + ''.join(rows))
                    with self.assertRaisesRegex(AssertionError, f'^cycle 2 missing {missing} swing'):
                        measure.transient(out, self.library, 'tt', 27, self.params)

    def test_transient_requires_strictly_increasing_time(self):
        rows = self.transient_data.strip().splitlines()
        startup = '0 1e-6 -1e-6 0'
        # The fifth and sixth rows are at 2.00 and 2.25 microseconds.
        cases = (
            ('duplicate', rows[:6] + [rows[5]] + rows[6:], 'samples 6 and 7 (2.25e-06 s, 2.25e-06 s)'),
            ('backward', rows[:6] + rows[4:6] + rows[6:], 'samples 6 and 7 (2.25e-06 s, 2e-06 s)'),
            ('startup duplicate', [startup, startup] + rows, 'samples 1 and 2 (0.0 s, 0.0 s)'),
        )
        with (TemporaryDirectory() as directory,
              patch.object(measure, '_invoke', side_effect=lambda out, _: (out, ''))):
            out = Path(directory)
            path = out/'transient.dat'
            for fault, edited_rows, samples in cases:
                with self.subTest(fault=fault):
                    path.write_text('\n'.join([self.transient_vectors, *edited_rows]) + '\n')
                    with self.assertRaisesRegex(
                        AssertionError, '^transient time must be strictly increasing'
                    ) as error:
                        measure.transient(out, self.library, 'tt', 27, self.params)
                    self.assertIn(samples, str(error.exception))


class VaractorLibraryTests(unittest.TestCase):
    def test_observation_allows_roundoff_and_detects_real_changes(self):
        import json
        from checks.models.varactor.check import require_observation, OBSERVATION_RELATIVE_ALLOWANCE
        stored=json.loads((v.ROOT/'models/passive/varactor_observation.json').read_text())
        require_observation(stored,stored)
        changed=deepcopy(stored)
        changed['corners']['tt']['worst']['pmos_cgg_f_m2'] *= 1+OBSERVATION_RELATIVE_ALLOWANCE/2
        require_observation(changed,stored)
        for value in (stored['corners']['tt']['worst']['pmos_cgg_f_m2']*1.01,float('nan'),float('inf')):
            changed['corners']['tt']['worst']['pmos_cgg_f_m2']=value
            with self.assertRaisesRegex(AssertionError,'stale pMOS observation'):
                require_observation(changed,stored)
        for edit in (lambda c:c['library_sha256'].__setitem__('zpdk45.lib','changed'),
                     lambda c:c['corners']['tt'].__setitem__('points',139),
                     lambda c:c.pop('statement')):
            changed=deepcopy(stored);edit(changed)
            with self.assertRaisesRegex(AssertionError,'stale pMOS observation'):
                require_observation(changed,stored)

    def test_shared_samples_do_not_import_check_implementation(self):
        import ast
        from checks.models.varactor.samples import samples
        from checks.models.varactor import check
        from checks.lvs.devices import var_fixtures
        self.assertIs(check.samples,samples)
        self.assertEqual(var_fixtures.positive_cases()[0]['reference']['devices'][0]['parameters'],samples()[0])
        self.assertEqual(len(samples()),39)
        for path in ('checks/models/varactor/samples.py','checks/lvs/devices/var_fixtures.py'):
            imports=[n.module for n in ast.walk(ast.parse((v.ROOT/path).read_text())) if isinstance(n,ast.ImportFrom)]
            self.assertNotIn('checks.models.varactor.check',imports)

    def test_independent_flatband_and_shipped_card_spot_values(self):
        import re
        # Independent numerical anchors: do not derive the expected values
        # through the generator's card reader or work-function formula.
        self.assertAlmostEqual(v.capacitor(27,'tt').flatband_v,-.0868,places=4)
        self.assertAlmostEqual(v.capacitor(27,'ff').flatband_v,-.0593,places=4)
        text=(v.ROOT/'models/lib/zpdk45_varactor.lib').read_text()
        oxide,well,gate=map(float,re.search(
            r'Card inputs: pMOS TOXP=(\S+) m, NDEP=(\S+) /cm\^3; nMOS NGATE=(\S+) /cm\^3',text).groups())
        self.assertEqual((oxide,well,gate),(1.5e-9,1.540323686792457e18,4.415358303825694e19))
        for section in re.findall(r'(?ms)^\.lib \w+\n(.*?)^\.endl',text):
            cox,nd,ng=map(float,re.search(r'_cox=(\S+) _nd=(\S+) _ng=(\S+)',section).groups())
            self.assertAlmostEqual(cox,.023020888313,places=12)
            self.assertLess(abs(nd/1.540323686792457e24-1),1e-15)
            self.assertLess(abs(ng/4.415358303825694e25-1),1e-15)

    def test_reproducible_library_and_input_identity_controls(self):
        import json
        from models.passive.varactor_generate import render
        self.assertEqual(render(),(v.ROOT/'models/lib/zpdk45_varactor.lib').read_text())
        record=v.cf_record()
        with patch.object(v,'identities',return_value={**record['library_sha256'],'zpdk45.lib':'wrong'}):
            with self.assertRaisesRegex(ValueError,'stale'):v.cf_record()
        self.assertGreater(v.edge_coefficient(),2*record['value_f_m'])
        # Check the shipped interface, not an independently copied range table.
        from generators.symbols.generate import library_interfaces
        sections=library_interfaces(v.ROOT/'models/lib/zpdk45_varactor.lib')
        contract=json.loads((v.ROOT/'devices/var_nmos.json').read_text())
        self.assertEqual(set(sections),set(v.corner_shifts()))
        for section in sections.values():
            self.assertEqual(section['subckts']['var_nmos']['pins'],[t['name'].lower() for t in contract['terminals']])
            self.assertEqual(set(section['subckts']['var_nmos']['parameters']),{k.lower() for k in contract['parameters']})
