# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""measure_levers grid and bounds, the tail Vgs clamp, signed vds headroom and the zero-AC guard."""
from pathlib import Path
import math, re, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

from examples.analog.bundle_sizing import replay
from generators.analog import sizing
from models.fit import gm_id_lut as lut
from tests.test_gmid5d_size import BUNDLE, SPEC, Checks, ROOT
from tools.strict_io import parse_strict_json

GRID = 5e-9
LOW = {'w': 90e-9, 'l': 50e-9}  # device contract minima (devices/nfet_core.json, pfet_core.json)
METRICS = {'gain_db', 'gbw_hz', 'pm_deg', 'headroom_v'}


def on_grid(value):
    return abs(value / GRID - round(value / GRID)) < 1e-6


class Levers(unittest.TestCase):
    def circuit(self, role='pair', **dims):
        case = parse_strict_json((BUNDLE / 'nominal.json').read_bytes(), 'nominal')
        return case['circuit'] | {role: case['circuit'][role] | dims}

    def perturbed(self, circuit, base=None):
        """Every circuit measure_levers simulates, with a dummy base and result when base is None."""
        seen = []
        dummy = {'gain_db': 30.0, 'gbw_hz': 1e7, 'pm_deg': 80.0, 'headroom_v': .1, 'devices': {'m5': {'id': 1e-5}}}
        def spy(changed, *args):
            seen.append(changed)
            return replay.simulate(changed, *args) if base else dummy | {'gbw_hz': 1.1e7}
        with mock.patch.object(sizing, 'simulate', side_effect=spy):
            levers = sizing.measure_levers(circuit, base or dummy, 'tt', lut.LIBRARY)
        return levers, seen

    def test_boundary_widths_snap_and_step_back(self):
        for width, expected in ((16.665e-6, 20.0e-6), (18e-6, 14.4e-6), (20e-6, 16.0e-6), (7.795e-6, 9.355e-6)):
            with self.subTest(width=width):
                levers, seen = self.perturbed(self.circuit(w=width))
                changed = next(item['pair']['w'] for item in seen if item['pair']['w'] != width)
                self.assertAlmostEqual(changed, expected, delta=1e-12)
                step = (changed - width) / width  # The signed step divides the slope: gbw rose 10 % per dummy run.
                self.assertAlmostEqual(levers['W_pair']['gbw_hz']['sensitivity'], 1e6 / step, delta=1e-3)
                self.assertEqual(levers['W_pair']['gbw_hz']['direction'], 'up' if changed > width else 'down')
                self.assertEqual({*levers['W_pair']}, METRICS)
                for item in seen:
                    for role in ('pair', 'load', 'tail'):
                        self.assertTrue(all(on_grid(item[role][key]) and LOW[key] <= item[role][key] <= 20e-6
                                            for key in 'wl'), item[role])

    def probes(self, role, key, value):
        """The values measure_levers simulates for one dimension of one device, other than the base."""
        _, seen = self.perturbed(self.circuit(role, **{key: value}))
        return [item[role][key] for item in seen if item[role][key] != value]

    def test_each_dimension_keeps_its_own_contract_minimum(self):
        """Widths start at 90 nm and lengths at 50 nm in the device contracts: no 90 nm floor on length."""
        for model in ('nfet_core', 'pfet_core', 'nfet_hvt', 'pfet_hvt'):
            self.assertEqual(sizing._limits(model), {'W': (90, 20000), 'L': (50, 20000)}, model)
        for role in ('pair', 'load', 'tail'):
            for base, expected in ((50, 60), (55, 65), (60, 70), (65, 80), (70, 85)):
                with self.subTest(role=role, length_nm=base):
                    (got,) = self.probes(role, 'l', base * 1e-9)
                    self.assertAlmostEqual(got * 1e9, expected, delta=1e-6)
            with self.subTest(role=role, width='minimum'):
                (got,) = self.probes(role, 'w', 90e-9)
                self.assertAlmostEqual(got * 1e9, 110, delta=1e-6)  # 108 nm snaps to 110 nm
            for key in 'wl':  # At the upper bound both dimensions step back, never beyond the contract.
                with self.subTest(role=role, key=key, bound='maximum'):
                    (got,) = self.probes(role, key, 20e-6)
                    self.assertAlmostEqual(got, 16e-6, delta=1e-12)

    def test_upper_bound_decision_follows_the_snapped_candidate(self):
        for key, base, expected in (('w', 16.668e-6, 20.0e-6), ('l', 16.668e-6, 20.0e-6),
                                    ('w', 16.67e-6, 13.335e-6), ('l', 16.67e-6, 13.335e-6)):
            with self.subTest(key=key, base=base):
                (got,) = self.probes('pair', key, base)  # 16.668 * 1.2 = 20.0016 um snaps to the legal 20.000 um
                self.assertAlmostEqual(got, expected, delta=1e-12)

    def test_unsupported_model_is_refused(self):
        for model in ('nfet_thkox', '*', '../nfet_core'):
            with self.assertRaises(ValueError):
                sizing._limits(model)

    def test_live_ngspice_length_levers_use_the_requested_step(self):
        for role, nm in (('pair', 50), ('load', 50), ('tail', 70)):
            with self.subTest(role=role, length_nm=nm):
                circuit = self.circuit(role, l=nm * 1e-9)
                base = replay.simulate(circuit, lut.LIBRARY)
                levers, seen = self.perturbed(circuit, base)
                (changed,) = [item[role]['l'] for item in seen if item[role]['l'] != nm * 1e-9]
                expected = round(nm * 1.2 / 5) * 5
                self.assertAlmostEqual(changed * 1e9, expected, delta=1e-6)
                after = replay.simulate(circuit | {role: circuit[role] | {'l': expected * 1e-9}}, lut.LIBRARY)
                exact = (after['gain_db'] - base['gain_db']) / (expected / nm - 1)
                self.assertAlmostEqual(levers[f'L_{role}']['gain_db']['sensitivity'], exact, delta=1e-6 * abs(exact))

    def test_live_ngspice_pair_width_18um(self):
        circuit = self.circuit(w=18e-6)
        base = replay.simulate(circuit, lut.LIBRARY)
        levers, seen = self.perturbed(circuit, base)
        self.assertEqual({*levers} - {'I_tail'}, {f'{k}_{r}' for k in 'WL' for r in ('pair', 'load', 'tail')})
        self.assertEqual(len(seen), 7)
        for name, lever in levers.items():
            self.assertIsNotNone(lever, name); self.assertEqual({*lever}, METRICS, name)
        self.assertAlmostEqual(next(item['pair']['w'] for item in seen if item['pair']['w'] != 18e-6), 14.4e-6, delta=1e-12)
        for item in seen:
            for role in ('pair', 'load', 'tail'):
                for key in 'wl':
                    self.assertTrue(on_grid(item[role][key]) and item[role][key] <= 20e-6, (role, key))
        smaller = replay.simulate(next(item for item in seen if item['pair']['w'] != 18e-6), lut.LIBRARY)
        exact = (smaller['gain_db'] - base['gain_db']) / (14.4 / 18 - 1)  # Backward step, signed derivative.
        self.assertAlmostEqual(levers['W_pair']['gain_db']['sensitivity'], exact, delta=1e-9 * abs(exact))


class TailClamp(Checks, unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tables = {family: self.synthetic(family) for family in ('nfet_core', 'pfet_core')}

    def test_tail_sweep_stops_at_the_table_axis(self):
        n, p = self.tables['nfet_core'], self.tables['pfet_core']
        spans, real = [], sizing._solve
        canned = {'vgs_v': .5, 'vds_v': .3, 'vdsat_v': .1, 'w': 1e-6, 'l': 2e-7}  # Load and pair, to reach the tail.
        def spy(table, l, current, target, bias, span, *args):
            spans.append(span); return canned if len(spans) < 3 else real(table, l, current, target, bias, span, *args)
        spec = SPEC | {'vdd': 1.25}
        self.assertLess(n.axes[2][-1], spec['vdd'])
        with mock.patch.object(sizing, '_solve', spy):
            try:
                sizing._candidate(spec, n, p, {'pair': 3e-7, 'load': 3e-7, 'tail': 2e-7},
                                  {'pair': 14, 'load': 12, 'tail': 14})
            except sizing._Refused:
                pass
        self.assertEqual(len(spans), 3, spans)
        self.assertEqual(spans[2], (0.2, n.axes[2][-1]))


class Replay(unittest.TestCase):
    def test_ngspice_prints_vds_in_device_polarity(self):
        """The sign convention replay.simulate relies on: a reverse-biased device prints a negative vds."""
        deck = (f'rev\n.lib "{lut.LIBRARY.resolve()}" tt\nvdd vdd 0 1.0\nvd d 0 -0.3\nvg g 0 0.8\nvp dp 0 1.3\n'
                'vgp gp 0 0.2\nvp2 dp2 0 0.5\nmn d g 0 0 nfet_core w=1e-6 l=2e-7\n'
                'mp dp gp vdd vdd pfet_core w=1e-6 l=2e-7\nmp2 dp2 gp vdd vdd pfet_core w=1e-6 l=2e-7\n'
                '.control\nop\nprint @mn[vds] @mp[vds] @mp2[vds]\nquit\n.endc\n.end\n')
        with tempfile.TemporaryDirectory() as work:
            Path(work, 'a.cir').write_text(deck)
            run = subprocess.run(['ngspice', '-n', '-Dno_spinit', '-b', 'a.cir'], cwd=work, capture_output=True,
                                 text=True, timeout=30)
        got = dict(re.findall(r'@(\w+)\[vds\] = (\S+)', run.stdout))
        self.assertLess(float(got['mn']), 0); self.assertLess(float(got['mp']), 0); self.assertGreater(float(got['mp2']), 0)

    def test_reverse_bias_gives_negative_headroom(self):
        circuit = parse_strict_json((BUNDLE / 'nominal.json').read_bytes(), 'nominal')['circuit']
        for reversed_device in ('m1', 'm3'):  # One NMOS, one PMOS: printed vds is already signed per device.
            lines = []
            for name in replay.DEVICES:
                vds = -0.3 if name == reversed_device else 0.5
                lines += [f'@{name}[{key}] = {value}' for key, value in
                          (('id', 1e-5), ('gm', 1e-4), ('vds', vds), ('vdsat', 0.1), ('vgs', 0.5))]
            def fake(args, **kwargs):
                if '--version' in args:
                    return subprocess.CompletedProcess(args, 0, 'ngspice-44.2', '')
                Path(kwargs['cwd'], 'ac.txt').write_text('1 100 0\n1e11 0.1 0\n')
                return subprocess.CompletedProcess(args, 0, '\n'.join(lines), '')
            with mock.patch.object(replay.subprocess, 'run', fake):
                measured = replay.simulate(circuit, lut.LIBRARY)
            self.assertAlmostEqual(measured['headroom_v'], -0.4, places=12, msg=reversed_device)
            self.assertLess(measured['devices'][reversed_device]['vds'], 0)

    def test_zero_ac_response_gives_no_metrics(self):
        for points in ([(1.0, 0j), (10.0, 0j)], [(1.0, complex('nan')), (10.0, 1j)]):
            self.assertEqual(replay._response(points), {'gain_db': None, 'gbw_hz': None, 'pm_deg': None})
        self.assertTrue(replay.judge({'gain_db': None, 'gbw_hz': None, 'pm_deg': None, 'headroom_v': 1.0},
                                     {'gain_db_min': 1, 'gbw_hz_min': 1, 'pm_deg_min': 1, 'headroom_v_min': 0}))
        self.assertAlmostEqual(replay._response([(1.0, 10 + 0j), (10.0, 0.5 + 0j)])['gain_db'], 20.0)

    def test_dead_or_non_finite_point_beside_the_crossing_raises_value_error(self):
        # zprobe's lut_size turns a ValueError here into RuntimeError('AC response unusable'); never ZeroDivisionError.
        for points in ([(1.0, 10 + 0j), (10.0, 0j)], [(1.0, 10 + 0j), (10.0, complex('nan'))],
                       [(1.0, 10 + 0j), (10.0, complex('inf'))], [(1.0, 10 + 0j), (10.0, 5 + 0j), (100.0, 0j)],
                       [(0.0, 10 + 0j), (10.0, 0.5 + 0j)]):
            with self.subTest(points=points):
                with self.assertRaises(ValueError) as caught: replay._response(points)
                self.assertNotIsInstance(caught.exception, ZeroDivisionError)
        self.assertEqual(replay._response([(1.0, 0j), (10.0, 0j)]), {'gain_db': None, 'gbw_hz': None, 'pm_deg': None})
        crossing = replay._response([(1.0, 10 + 0j), (10.0, 0.5 + 0j)])
        self.assertAlmostEqual(crossing['gbw_hz'], 10 ** (math.log(10) / math.log(20)), places=6)

    def test_manifest_matches_and_stale_manifest_is_refused(self):
        manifest = parse_strict_json((BUNDLE / 'manifest.json').read_bytes(), 'manifest')
        import hashlib
        self.assertEqual(manifest['files']['replay.py'], hashlib.sha256((BUNDLE / 'replay.py').read_bytes()).hexdigest())
        with tempfile.TemporaryDirectory() as outer:
            work = Path(outer, 'a/b'); shutil.copytree(BUNDLE, work / 'bundle_sizing', ignore=shutil.ignore_patterns('__pycache__'))
            for name in ('env/python_requirement.py', 'models/lib/v40/zpdk45_v40_corner.lib'):
                (work / 'build/pdk' / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / name, work / 'build/pdk' / name)
            run = lambda: subprocess.run([sys.executable, '-I', 'bundle_sizing/replay.py', '--pdk', 'build/pdk'],
                                         cwd=work, capture_output=True, text=True, timeout=90)
            good = run(); self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
            verdicts = {line.split()[0]: parse_strict_json(line.split(' ', 1)[1].encode(), 'receipt')['verdict'] for line in good.stdout.splitlines()}
            self.assertEqual(verdicts, {'nominal': 'PASS', 'fault': 'FAIL', 'repaired': 'PASS'})
            with (work / 'bundle_sizing/replay.py').open('a') as stream: stream.write('# tampered\n')
            bad = run()
            self.assertEqual(bad.returncode, 2); self.assertIn('replay.py differs from the bundle manifest', bad.stderr)

