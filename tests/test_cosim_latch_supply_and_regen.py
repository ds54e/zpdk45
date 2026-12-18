# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""bsource_ks1 latch supply scaling to 1.10 V and closed-latch regeneration (live ngspice)."""
from pathlib import Path
import unittest
import warnings

import numpy as np

from generators.klayout.manifest import executable
from tests.test_v40_m3_cosim_rff import CALIBRATION, FLAT_LATCH, latch_bench
from tools import zpdk45_cosim as co
from tools import zpdk45_mc as mc

PROBES = dict(timing='v(q0)', supply='v(dd)', victim='v(d)', kickback='i(vdd)', slew='v(q0)')
LATCH = [co.Latch('a', 'l', 'd', 'clk', 'q0', 'dd', 9e-12)]
INVERTER = ('Cq0 q0 0 2f\nVamm dd vi 0\nMn out q0 0 0 nfet_core w=180n l=50n\n'
            'Mp out q0 vi dd pfet_core w=720n l=50n\nCout out 0 1f\n')


def spice():
    return str(Path(executable('ngspice')))


def models():
    return ''.join(card for card, _ in mc._models('tt').values())


def simulate(body, stop, step=.25e-12, flat=False, strip_regen=False, probes=None):
    if flat:
        circuit = co.Circuit('\n'.join((body, FLAT_LATCH, 'Bclkb clkb 0 V={v(dd)-v(clk)}',
                                        'X0 d clk clkb q0 dd latch')), 'flat')
    else:
        circuit = co.compose(body, {'l': CALIBRATION}, LATCH)
        if strip_regen:  # Negative control: remove the closed-latch feedback term.
            assert '3*v(_zco_a_state)' in circuit.body
            circuit = co.Circuit(circuit.body.replace('3*v(_zco_a_state)', '0*v(_zco_a_state)'), circuit.backend)
    analysis = co.Transient(step, stop, probes or dict(PROBES, victim='v(out)', kickback='i(vamm)'), .5, 1)
    return co._simulate(circuit, analysis, spice())[:2]


def delays(vdd, flat):
    """D-to-Q delays of a rise and a fall for a supply given as a SPICE source value."""
    body = (models() + f'Vdd dd 0 {vdd}\nBclk clk 0 V={{v(dd)}}\nBdata d 0 V={{v(in)*v(dd)}}\n'
            'Vin in 0 PWL(0 0 100p 0 110p 1 220p 1 230p 0 520p 0 530p 1)\n'
            'Cq0 q0 0 2f\n')
    time, wave = simulate(body, 700e-12, flat=flat, probes=PROBES)
    d, q = (co._crossings(time, wave[name] - .5 * wave['supply'], 0)[1][::2] for name in ('victim', 'timing'))
    return q - d


def aperture(rise, clock_close=600e-12, supply='1', extra=''):
    return (models() + f'Vdd dd 0 {supply}\nVclk clk 0 PWL(0 1 {clock_close:.6g} 1 {clock_close + 60e-12:.6g} 0)\n'
            f'Vd d 0 PWL(0 0 595p 0 {595 + rise:.6g}p 1)\n' + INVERTER + extra)


class LatchSupplyScalingTests(unittest.TestCase):
    def test_delay_ratio_tracks_flat_latch_from_1v10_to_0v70(self):
        # Rise delay at constant supplies, relative to 1.00 V.
        ratios = {}
        for vdd in (1.10, .85, .70):
            ratios[vdd] = [delays(vdd, flat)[0] / delays(1.0, flat)[0] for flat in (False, True)]
        print(f'live reduced/flat delay ratio vs 1.00 V: {ratios}', flush=True)
        for vdd, (reduced, flat) in ratios.items():
            self.assertLess(abs(reduced - flat), .025, vdd)
        self.assertLess(ratios[1.10][1], 1)  # The flat latch really speeds up.
        self.assertLess(ratios[1.10][0], .93)  # So does the reduced latch.

    def test_droop_from_1v10_to_1v00_slows_like_flat_latch(self):
        droop = 'PWL(0 1.1 270p 1.1 420p 1)'
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            result = [delays(droop, flat) for flat in (False, True)]
        self.assertEqual([w for w in caught if 'clamped' in str(w.message)], [])
        reduced, flat = (late[1] / late[0] for late in result)
        print(f'live 1.10 -> 1.00 V droop slowdown: reduced {reduced:.4f}x, flat {flat:.4f}x', flush=True)
        self.assertGreater(reduced, 1.05)
        self.assertLess(abs(reduced - flat), .02)

    def test_delay_function_is_positive_continuous_and_monotonic(self):
        body = co.compose('', {'l': CALIBRATION}, LATCH).body
        self.assertIn('.func zco_delay(dd) {zco_delay_drop(max(-.1,1-dd))}', body)
        drop = lambda x: 1 + 1.18 * x + (-5.2 if x < 0 else 10) * x * x
        grid = np.linspace(1.3, -.2, 1501)  # 1 - dd, i.e. supplies 0.70 V .. 1.10 V and beyond
        values = np.array([drop(max(-.1, x)) for x in grid[::-1]])
        self.assertTrue(np.all(values > 0) and np.all(np.diff(values) >= 0))
        self.assertAlmostEqual(drop(0), 1)
        self.assertGreater(drop(1), 1)  # a collapsed supply stays finite and positive

    def test_collapsed_supply_stays_finite(self):
        for floor in ('0', '1m'):
            body = (models() + f'Vdd dd 0 PWL(0 1 100p 1 200p {floor} 500p {floor})\nBclk clk 0 V={{v(dd)}}\n'
                    'Vd d 0 PWL(0 0 50p 0 60p 1)\nCq0 q0 0 2f\n')
            time, wave = simulate(body, 600e-12, probes=PROBES)
            self.assertTrue(all(np.all(np.isfinite(column)) for column in wave.values()), floor)

    def test_clamp_diagnostic_only_above_1v10(self):
        body = co.compose('Vdd dd 0 1\n', {'l': CALIBRATION}, LATCH)
        for nominal, peak, clamped in ((1.0, 1.0, False), (1.10, 1.10, False), (1.10, 1.10 + 1e-7, False),
                                       (1.15, 1.15, True), (1.20, 1.20, True), (1.0, 1.2, True)):
            with self.subTest(nominal=nominal, peak=peak), warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter('always')
                diagnostic = co._delay_diagnostic(body, nominal, peak, stacklevel=2)
            self.assertEqual(diagnostic, 'bsource_ks1_delay_clamped' if clamped else None)
            self.assertEqual(len(caught), int(clamped))

    def test_1v20_supply_runs_and_emits_clamp_diagnostic(self):
        reduced = delays('1.2', False)
        self.assertTrue(np.all(np.isfinite(reduced)) and np.all(reduced > 0))
        self.assertAlmostEqual(reduced[0], delays('1.1', False)[0], delta=1e-13)  # clamped at 1.10 V
        with self.assertWarnsRegex(UserWarning, 'clamped above 1.1 V'):
            self.assertEqual(co._delay_diagnostic(co.compose('', {}, LATCH[:0]), 1.2, 1.2, stacklevel=2),
                             'bsource_ks1_delay_clamped')


class ClosedLatchRegenerationTests(unittest.TestCase):
    def window(self, time, wave, lo=1e-9, hi=2e-9):
        mask = (time >= lo) & (time <= hi)
        return wave['timing'][mask], float(np.mean(wave['kickback'][mask]))

    def test_near_aperture_capture_settles_to_rail_without_crowbar_current(self):
        # CLK falls at 600 ps and D rises at 595 ps; the 60 ps D ramp captures a mid-rail level.
        body = aperture(60)
        time, wave = simulate(body, 2.2e-9, 1e-12, strip_regen=True)
        frozen, crowbar = self.window(time, wave)
        print(f'live without regeneration: Q {frozen.min():.4f}..{frozen.max():.4f} V, '
              f'inverter {abs(crowbar) * 1e6:.2f} uA', flush=True)
        self.assertTrue(.3 < frozen.min() and frozen.max() < .6 and abs(crowbar) > 5e-6)  # negative control
        time, wave = simulate(body, 2.2e-9, 1e-12)
        settled, current = self.window(time, wave)
        print(f'live with regeneration: Q {settled.min():.5f}..{settled.max():.5f} V, '
              f'inverter {abs(current) * 1e6:.4f} uA', flush=True)
        self.assertTrue(np.all(np.minimum(abs(settled), abs(1 - settled)) < .01))
        self.assertLess(abs(current), .1e-6)

    def test_mid_levels_resolve_monotonically_to_opposite_rails(self):
        # D at .492 and .508 V holds the open latch at ~.42 and ~.58; the clock then closes.
        for level, rail in ((.492, 0.), (.508, 1.)):
            body = (models() + f'Vdd dd 0 1\nVclk clk 0 PWL(0 1 500p 1 520p 0)\nVd d 0 {level}\n' + INVERTER)
            time, wave = simulate(body, 1.2e-9, 1e-12)
            held = wave['timing'][(time > 400e-12) & (time < 500e-12)].mean()
            _, frozen = simulate(body, 1.2e-9, 1e-12, strip_regen=True)
            self.assertLess(abs(frozen['timing'][-1] - held), .01, 'negative control must hold the level')
            self.assertLess(abs(held - (.42 if rail == 0 else .58)), .05)
            after = wave['timing'][time > 520e-12]
            self.assertTrue(np.all(np.diff(after) * (1 if rail else -1) >= -1e-4))  # monotonic
            settled = wave['timing'][time > 720e-12]  # within 200 ps of clock closure
            self.assertLess(np.max(abs(settled - rail)), .005, level)

    def test_rail_states_do_not_drift_in_a_2_ms_hold(self):
        for level, rail in ((0, 0.), (1, 1.)):
            body = (models() + f'Vdd dd 0 1\nVclk clk 0 PWL(0 1 2u 1 2.01u 0)\nVd d 0 PWL(0 {level} 1u {level})\n' + INVERTER)
            time, wave = simulate(body, 2e-3, 1e-6)
            self.assertLess(abs(wave['timing'][-1] - rail), 1e-4)
            self.assertLess(abs(wave['timing'][-1] - np.interp(3e-6, time, wave['timing'])), 1e-6)

    def test_settled_levels_match_flat_latch(self):
        for rise, level in ((5, 1.), (80, 0.)):
            body = aperture(rise)
            ours = simulate(body, 2.2e-9, 1e-12)[1]['timing'][-1]
            flat = simulate(body, 2.2e-9, 1e-12, flat=True)[1]['timing'][-1]
            self.assertLess(abs(ours - flat), .01)
            self.assertLess(abs(ours - level), .01)



class RegenerationCurrentBoundTests(unittest.TestCase):
    """The closed-latch feedback current is finite and restoring on both sides of the storage node."""
    STATE = '_zco_a_state'
    LEVELS = (0, .5, 1, -1e-4, 1.0001, -.01, 1.01, -.1, 1.1, -1, 2, -10, 11, -100, 101)

    def closed(self):
        return co.compose('Vdd dd 0 1\nVclk clk 0 0\nVd d 0 1\nCq q0 0 2f', {'l': CALIBRATION}, LATCH,
                          backend='bsource_ks1')

    def run_circuit(self, extra, stop, probes):
        circuit = self.closed()
        circuit = co.Circuit(circuit.body + '\n' + extra, circuit.backend)
        base = dict(timing=f'v({self.STATE})', victim='v(q0)', supply='v(dd)', kickback='i(vdd)', slew='v(clk)')
        return co._simulate(circuit, co.Transient(.1e-12, stop, dict(base, **probes), .5, 1), spice())[:2]

    def forced_currents(self):
        # A fixed voltage leaves the capacitor at zero dV/dt, so the source current is the feedback current.
        out = {}
        for level in self.LEVELS:
            time, wave = self.run_circuit(f'Vtest {self.STATE} 0 {level}', 10e-12, dict(kickback='i(vtest)'))
            out[level] = float(wave['kickback'][-1])
        return out

    def test_forced_current_is_bounded_and_restoring_outside_both_rails(self):
        current = self.forced_currents()
        peak = 1e-15 / LATCH[0].delay_s / .83  # conductance at the fastest calibrated scale
        for level in (0, .5, 1):
            self.assertLess(abs(current[level]), 1e-15, level)
        for level, amps in current.items():
            self.assertLessEqual(abs(amps), peak * 1.001, level)  # bounded, even at -100 V and 101 V
        for low, high in ((-1e-4, 1.0001), (-.01, 1.01), (-.1, 1.1), (-1, 2), (-10, 11), (-100, 101)):
            self.assertGreater(current[low], 0, low)  # restoring: pushes up from below 0
            self.assertLess(current[high], 0, high)  # restoring: pushes down from above 1
        self.assertAlmostEqual(current[-100], current[101] * -1, delta=1e-9)

    def test_negative_control_without_saturation_is_unbounded(self):
        body = self.closed().body
        self.assertIn(f'zco_sat(3*v({self.STATE})', body)
        raw = co.Circuit(body.replace(f'zco_sat(3*v({self.STATE})*(1-v({self.STATE}))*(2*v({self.STATE})-1))',
                                      f'(3*v({self.STATE})*(1-v({self.STATE}))*(2*v({self.STATE})-1))'),
                         'bsource_ks1')
        analysis = co.Transient(.1e-12, 10e-12, dict(timing=f'v({self.STATE})', victim='v(q0)', supply='v(dd)',
                                                     kickback='i(vtest)', slew='v(clk)'), .5, 1)
        fixture = co.Circuit(raw.body + f'\nVtest {self.STATE} 0 -10', raw.backend)
        amps = float(co._simulate(fixture, analysis, spice())[1]['kickback'][-1])
        self.assertGreater(amps, 1e-2)  # the control really exhibits the cubic

    def test_overshoot_releases_back_to_rails(self):
        for start, rail in ((-1e-4, 0.), (1.0001, 1.), (-.1, 0.), (1.1, 1.), (.425, 0.), (.575, 1.)):
            time, wave = self.run_circuit(f'.ic v({self.STATE})={start}', 200e-12, {})
            self.assertAlmostEqual(wave['timing'][0], start, delta=1e-9)
            self.assertLess(abs(wave['timing'][-1] - rail), 1e-3, start)
            self.assertLess(abs(wave['victim'][-1] - rail), 1e-2, start)


class VictimFunctionShadowTests(unittest.TestCase):
    """A victim .func of a built-in name must not change the closed-latch feedback."""
    STATE = RegenerationCurrentBoundTests.STATE

    def run_deck(self, name, level=None, stop=1e-9):
        victim = (f'Vdd dd 0 1\nVclk clk 0 0\nVd d 0 1\nCq q0 0 2f\n.func {name}(x) {{x+0.25}}\n'
                  f'Bshadow vs 0 V={{{name}(0)}}')
        circuit = co.compose(victim, {'l': CALIBRATION}, LATCH, backend='bsource_ks1')
        if level is not None:
            circuit = co.Circuit(circuit.body + f'\nVtest {self.STATE} 0 {level}', circuit.backend)
        probes = dict(timing=f'v({self.STATE})', victim='v(vs)', supply='v(dd)', kickback='i(vtest)' if level
                      is not None else 'i(vdd)', slew='v(q0)')
        time, wave = co._simulate(circuit, co.Transient(.1e-12, stop, probes, .5, 1), spice())[:2]
        return circuit, wave

    def test_sat_helper_is_reserved_and_operator_only(self):
        with self.assertRaises(ValueError):
            co.compose('Vdd dd 0 1\n.func zco_sat(x) {x}', {'l': CALIBRATION}, LATCH, backend='bsource_ks1')
        circuit = co.compose('Vdd dd 0 1\nVclk clk 0 0\nVd d 0 1', {'l': CALIBRATION}, LATCH, backend='bsource_ks1')
        self.assertIn('.func zco_sat(u) {u/(1+(u<0?-u:u))}', circuit.body)
        self.assertNotIn('tanh', circuit.body)

    def test_victim_tanh_does_not_disturb_closed_latch(self):
        bound = 1e-15 / LATCH[0].delay_s / .83 * 1.001
        results = {}
        for name in ('tanh', 'victim_tanh'):
            circuit, wave = self.run_deck(name)
            self.assertAlmostEqual(wave['victim'][-1], .25, delta=1e-9, msg=name)  # victim helper still works
            self.assertLess(abs(wave['timing'][-1]), 1e-6, name)  # closed latch stays at 0 V at 1 ns
            circuit, forced = self.run_deck(name, level=-10, stop=10e-12)
            self.assertAlmostEqual(forced['victim'][-1], .25, delta=1e-9, msg=name)
            results[name] = float(forced['kickback'][-1])
            self.assertGreater(results[name], 0, name)  # restoring
            self.assertLessEqual(abs(results[name]), bound, name)  # bounded by the conductance scale
        self.assertAlmostEqual(results['tanh'], results['victim_tanh'], delta=1e-12)

    def test_negative_control_built_in_tanh_is_shadowed(self):
        circuit, _ = self.run_deck('tanh', level=-10, stop=10e-12)
        old = circuit.body.replace(': zco_sat(', ': tanh(')
        self.assertNotEqual(old, circuit.body)
        probes = dict(timing=f'v({self.STATE})', victim='v(vs)', supply='v(dd)', kickback='i(vtest)', slew='v(q0)')
        analysis = co.Transient(.1e-12, 10e-12, probes, .5, 1)
        amps = float(co._simulate(co.Circuit(old, circuit.backend), analysis, spice())[1]['kickback'][-1])
        self.assertGreater(amps, 1e-2)  # a shadowed tanh is unbounded; zco_sat stays below 111.2 uA
