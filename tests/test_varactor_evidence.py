# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent limits, charge derivatives and refusal controls for MOS evidence."""
from dataclasses import replace
import math
import random
import unittest

from models.passive.moscap import Capacitor, EPS_SI, Q, from_cards
from models.passive.varactor_evidence import compare, relative_error


class MosCapEvidenceTests(unittest.TestCase):
    def test_flatband_debye_limit_and_zero_charge(self):
        for temperature in (-40, 27, 125):
            cap = from_cards(temperature)
            row = cap.point(cap.flatband_v)
            debye_length = math.sqrt(EPS_SI*cap.vt/(Q*cap.doping_m3))
            expected = 1/(1/cap.cox_f_m2+debye_length/EPS_SI)
            self.assertEqual(row['gate_charge_c_m2'], 0)
            self.assertAlmostEqual(row['capacitance_f_m2']/expected, 1, places=13)

    def test_charge_derivative_voltage_residual_and_monotonicity(self):
        rng = random.Random(45031)  # Project test seed.
        for temperature in (-40, 27, 125):
            cap = from_cards(temperature)
            voltages = sorted([-1, 0, 1, cap.flatband_v, cap.flatband_v-1e-8,
                               cap.flatband_v+1e-8, *[rng.uniform(-1, 1) for _ in range(50)]])
            previous = 0
            for voltage in voltages:
                with self.subTest(temperature=temperature, voltage=voltage):
                    row = cap.point(voltage)
                    c = row['capacitance_f_m2']
                    self.assertGreater(c, previous)
                    self.assertLess(c, cap.cox_f_m2)
                    previous = c
                    self.assertAlmostEqual(voltage, cap.flatband_v+row['surface_potential_v']+
                                           row['gate_charge_c_m2']/cap.cox_f_m2, places=12)
                    step = 1e-6
                    finite_difference = (cap.point(voltage+step)['gate_charge_c_m2']-
                                         cap.point(voltage-step)['gate_charge_c_m2'])/(2*step)
                    self.assertLess(abs(c/finite_difference-1), 1e-7)

    def test_accumulation_and_deep_depletion_limits_with_controls(self):
        cap = from_cards()
        self.assertGreater(cap.point(100)['capacitance_f_m2']/cap.cox_f_m2, .99)
        deep = cap.point(-100)
        depletion_width = math.sqrt(2*EPS_SI*abs(deep['surface_potential_v'])/(Q*cap.doping_m3))
        expected = 1/(1/cap.cox_f_m2+depletion_width/EPS_SI)
        self.assertLess(abs(deep['capacitance_f_m2']/expected-1), .001)
        # Wrong voltage sign fails the required accumulation-above-depletion ordering.
        self.assertGreater(cap.point(1)['capacitance_f_m2'], cap.point(-1)['capacitance_f_m2'])
        reversed_curve = [cap.point(-v)['capacitance_f_m2'] for v in (-1, 1)]
        self.assertFalse(reversed_curve[1] > reversed_curve[0])
        doubled_oxide = replace(cap, cox_f_m2=cap.cox_f_m2/2)
        self.assertGreater(relative_error(doubled_oxide.point(100)['capacitance_f_m2'],
                                         cap.cox_f_m2), .1)

    def test_noninverted_disagreement_is_not_hidden_by_inversion(self):
        rows = [dict(gate_v=v, threshold_magnitude_v=.4, relative_error=e)
                for v, e in ((-1, 2), (-.2, .01), (0, .02), (1, .03))]
        self.assertTrue(compare(rows)['passed'])
        rows[2]['relative_error'] = .11
        self.assertFalse(compare(rows)['passed'])
        self.assertEqual(compare(rows)['worst']['gate_v'], 0)
        self.assertEqual(compare(rows)['exceeding_stop_threshold'], 1)
        with self.assertRaises(ValueError):
            compare(rows[:1])

    def test_invalid_inputs_and_capacitance_sign_are_refused(self):
        for value in (float('nan'), float('inf'), -1, 0):
            for field in ('doping_m3', 'cox_f_m2', 'temperature_k'):
                with self.subTest(value=value, field=field), self.assertRaises(ValueError):
                    replace(from_cards(), **{field: value})
            with self.assertRaises(ValueError):
                relative_error(value, 1)
        for value in (float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                from_cards().point(value)
        with self.assertRaises(ValueError):
            Capacitor(1, 1, float('nan'), 300)


class AlignedMosCapTests(unittest.TestCase):
    def test_k1_density_and_pplus_work_function(self):
        from models.passive.moscap import cards
        from models.passive.moscap_alignment import NI_27_M3, candidate
        well = cards()['pfet_core']
        for oxide in ('toxe', 'toxp'):
            cap = candidate(oxide, 'k1')
            self.assertAlmostEqual(math.sqrt(2*EPS_SI*Q*cap.doping_m3)/cap.cox_f_m2,
                                   well['k1'], places=14)
            phi_gate = cap.vt*math.log(cap.gate_doping_m3/NI_27_M3)
            phi_well = cap.vt*math.log(cap.doping_m3/NI_27_M3)
            self.assertAlmostEqual(cap.flatband_v, phi_gate+phi_well, places=14)
            direct = candidate(oxide, 'ndep')
            self.assertEqual(direct.doping_m3, well['ndep']*1e6)
            self.assertEqual(cap.gate_doping_m3, well['ngate']*1e6)
        with self.assertRaises(ValueError):
            candidate('other', 'k1')

    def test_poly_poisson_voltage_and_charge_derivative(self):
        from models.passive.moscap_alignment import candidate
        rng = random.Random(45032)  # Project numerical test seed.
        for oxide in ('toxe', 'toxp'):
            for doping in ('ndep', 'k1'):
                for gate_type in ('p', 'n'):
                    cap = replace(candidate(oxide, doping), gate_type=gate_type)
                    for psi in (-.5, -.1, 0, .01, .1, *[rng.uniform(-.5, .1) for _ in range(5)]):
                        point = cap.at_surface(psi)
                        charge = point['gate_charge_c_m2']
                        drop = point['gate_drop_v']
                        width = abs(charge)/(Q*cap.gate_doping_m3)
                        depleted = charge < 0 if gate_type == 'p' else charge > 0
                        expected = math.copysign(Q*cap.gate_doping_m3*width**2/(2*EPS_SI), charge) if depleted else 0
                        self.assertAlmostEqual(drop, expected, places=13)
                        self.assertAlmostEqual(point['voltage_v'], cap.flatband_v+psi+
                                               charge/cap.cox_f_m2+drop, places=13)
                        v = point['voltage_v']
                        actual = cap.point(v)
                        self.assertFalse(actual['inversion_clamped'])
                        self.assertAlmostEqual(actual['surface_potential_v'], psi, places=12)
                        h = 1e-6
                        numerical = (cap.point(v+h)['gate_charge_c_m2']-
                                     cap.point(v-h)['gate_charge_c_m2'])/(2*h)
                        self.assertLess(abs(numerical/point['capacitance_f_m2']-1), 1e-6)

    def test_equilibrium_hf_clamp_and_invalid_inputs(self):
        from models.passive.moscap_alignment import candidate
        for oxide in ('toxe', 'toxp'):
            for doping in ('ndep', 'k1'):
                cap = candidate(oxide, doping)
                onset = cap.at_surface(cap.inversion_psi)
                for dv in (0, -.01, -1, -10):
                    row = cap.point(onset['voltage_v']+dv)
                    self.assertTrue(row['inversion_clamped'])
                    self.assertEqual(row['surface_potential_v'], cap.inversion_psi)
                    self.assertEqual(row['capacitance_f_m2'], onset['capacitance_f_m2'])
                self.assertFalse(cap.point(onset['voltage_v']+1e-6)['inversion_clamped'])
        for field in ('gate_doping_m3', 'intrinsic_m3'):
            for value in (-1, 0, math.inf, math.nan):
                with self.assertRaises(ValueError):
                    replace(cap, **{field: value})
        with self.assertRaises(ValueError):
            replace(cap, gate_type='other')
        with self.assertRaises(ValueError):
            cap.point(math.nan)

    def test_alignment_recovers_shift_and_cannot_hide_shape_error(self):
        from models.passive.moscap_alignment import align, candidate
        original = candidate('toxp', 'k1')
        shifted = replace(original, flatband_v=.61)
        rows = [dict(gate_v=v, pmos_cgg_f_m2=shifted.point(v)['capacitance_f_m2'])
                for v in (-.3, 0, .2, .4, .5, .6, .7, .8, 1)]
        recovered, result = align(original, rows)
        self.assertAlmostEqual(recovered.flatband_v, shifted.flatband_v, places=10)
        self.assertLess(result['worst_relative_error'], 1e-10)
        # Inconsistent curves at the same voltage cannot be fixed by ANY shift.
        bad = [dict(gate_v=.5, pmos_cgg_f_m2=rows[4]['pmos_cgg_f_m2']*scale)
               for scale in (1, 2)]
        _, result = align(original, bad)
        self.assertGreater(result['worst_relative_error'], .1)
        self.assertAlmostEqual(result['min_signed_relative_error'],
                               -result['max_signed_relative_error'], places=10)
        # The minimax solution must be at least as good as nearby shifts.
        for delta in (-.01, .01):
            other = replace(original, flatband_v=result['flatband_aligned_v']+delta)
            error = max(relative_error(row['pmos_cgg_f_m2'], other.point(row['gate_v'])['capacitance_f_m2'])
                        for row in bad)
            self.assertGreaterEqual(error, result['worst_relative_error'])
        with self.assertRaises(ValueError):
            align(original, [])
        with self.assertRaises(ValueError):
            align(original, [dict(gate_v=0, pmos_cgg_f_m2=-1)])

    def test_monotone_impossibility_bound_and_control(self):
        from models.passive.moscap_alignment import monotone_error_bound
        good = [dict(gate_v=v, pmos_cgg_f_m2=c) for v, c in ((-1, 1), (0, 2), (1, 3))]
        self.assertEqual(monotone_error_bound(good)['lower_bound'], 0)
        # A 3-to-1 fall forces at least 50% error even with an arbitrary shift.
        bad = [dict(gate_v=v, pmos_cgg_f_m2=c) for v, c in ((-1, 3), (0, 1), (1, 4))]
        result = monotone_error_bound(bad)
        self.assertEqual(result['lower_bound'], .5)
        self.assertEqual((result['earlier_bias_v'], result['later_bias_v']), (-1, 0))
        self.assertGreater(result['lower_bound'], .1)
        with self.assertRaises(ValueError):
            monotone_error_bound([])
