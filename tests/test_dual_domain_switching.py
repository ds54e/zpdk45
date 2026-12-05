# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0

"""Pure-Python checks of the banked IO switching fixture and acceptance logic."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks.io import dual_domain_switching as switching
from generators.io.shifters import Device


class Fixtures(unittest.TestCase):
    def test_coverage_reports_model_scope_and_timing_caveat(self):
        self.assertIn(f"{switching.conditions()['temperature_C']} °C", switching.COVERAGE)
        self.assertIn('settled-DC thick-oxide model', switching.COVERAGE)
        self.assertIn('unqualified for timing sign-off', switching.COVERAGE)

    def test_bank_bindings_and_device_inventory(self):
        core, io = switching.CORE, switching.IO
        expected = {
            'IO_UP': ('A', core, 'Y', io, 4, 0),
            'IO_DOWN': ('A', io, 'Y', core, 2, 0),
            'IO_IN_IO': ('PAD', io, 'Y', core, 2, 2),
            'IO_OUT_IO': ('A', core, 'PAD', io, 4, 2),
            'IO_BIDIR_IO': ('A', core, 'PAD', io, 10, 2),
        }
        self.assertEqual(set(switching.CIRCUIT_NAMES), expected.keys())
        for name, signature in expected.items():
            with self.subTest(name=name):
                spec = switching.fixture(name)
                thin = [device for device in spec.devices if device.model in switching.THIN_MODELS]
                self.assertEqual((spec.source, spec.source_bank, spec.output, spec.output_bank,
                                  len(thin), len(spec.clamps)), signature)
                self.assertTrue(all('VDDIO' not in device.nets and 'VSSIO' not in device.nets
                                    for device in thin))
                switching.validate_loads(spec)
        bidir = switching.fixture('IO_BIDIR_IO')
        enable = next(device for device in bidir.devices if device.name == 'enable_MInputBarN')
        self.assertEqual(enable.nets[1:], ('OE', 'VSSC', 'VSSC'))

    def test_open_feedback_preserves_original_and_removes_only_the_cross_coupled_leg(self):
        original = switching.fixture('IO_UP')
        fault = switching.disconnect_feedback(original)
        missing, = set(original.devices) - set(fault.devices)
        self.assertEqual((missing.name, missing.nets[:2]), ('dut_MLatchP', ('Y', 'dut_LATCH_BAR')))
        self.assertEqual(len(fault.devices), len(original.devices) - 1)

    def test_bypass_changes_only_final_thin_gates(self):
        original = switching.fixture('IO_IN_IO')
        fault = switching.bypass_receiver(original)
        changed = set()
        for before, after in zip(original.devices, fault.devices, strict=True):
            if before != after:
                self.assertEqual(before.nets[1], 'read_SENSE')
                self.assertEqual(after, replace(before, nets=(before.nets[0], 'PAD', *before.nets[2:])))
                changed.add(after.name)
        self.assertEqual(changed, {'read_MRestoreN', 'read_MRestoreP'})
        self.assertEqual(fault.clamps, original.clamps)

    def test_out_of_band_and_nonfinite_loads_never_reach_deck_generation(self):
        original = switching.fixture('IO_OUT_IO')
        sim = switching.Simulation(None, None, None)
        for capacitance in (0, -1e-12, 4e-12, float('nan'), float('inf')):
            with self.subTest(capacitance=capacitance), patch.object(switching, 'make_deck') as deck:
                fault = replace(original, loads=(replace(original.loads[0], farads=capacitance),))
                with self.assertRaisesRegex(switching.LimitError, 'IO_OUT_IO PAD load') as caught:
                    sim.run(fault, None, (), (1,))
                self.assertEqual(caught.exception.criterion, 'load')
                deck.assert_not_called()

    def test_pulse_exercises_nominal_rails_and_input_acceptance_endpoints(self):
        sources = switching.data_sources(switching.fixture('IO_DOWN'))
        self.assertEqual(sources, ['VA A VSSIO PWL(0 0 10n 0 10.1n 1.8 90n 1.8 90.1n 0 '
                                   '170n 0 170.1n 1.44 250n 1.44 250.1n 0.36)'])


class Measurements(unittest.TestCase):
    def test_delays_use_both_local_midpoints_and_edges_use_output_domain(self):
        axis = list(range(9))
        drive = [0, 0.25, 0.75, 1, 1, 0.75, 0.25, 0, 0]
        out = [0, 0, 0.18, 0.9, 1.62, 1.8, 1.62, 0.9, 0]
        violations = []
        rise = switching.edge_timing(violations, 'up', axis, drive, out, 1.0, 1.8, (0, 4),
                                     rising=True, output_rising=True)
        fall = switching.edge_timing(violations, 'up', axis, drive, out, 1.0, 1.8, (4, 8),
                                     rising=False, output_rising=False)
        self.assertEqual(violations, [])
        self.assertAlmostEqual(rise['delay_ns'], 1.5)
        self.assertAlmostEqual(rise['edge_ns'], 2)
        self.assertAlmostEqual(fall['delay_ns'], 1.5)
        self.assertAlmostEqual(fall['edge_ns'], 1.8)

    def test_missing_or_repeated_crossing_fails(self):
        axis = list(range(6))
        drive = [0, 0, 1, 1, 1, 1]
        for out in ([0] * 6, [0, 0, 1, 0, 1, 1]):
            with self.subTest(out=out):
                violations = []
                timing = switching.edge_timing(violations, 'load', axis, drive, out, 1, 1, (0, 5),
                                               rising=True, output_rising=True)
                self.assertEqual(timing, {})
                self.assertIn('one rise crossing', violations[0]['diagnostic'])

    def test_midpoint_delay_survives_a_missing_ninety_percent_crossing(self):
        axis = [0, 1, 2, 3, 4]
        violations = []
        timing = switching.edge_timing(violations, 'load', axis, [0, 0, 1, 1, 1], [0, 0, 0.5, 0.8, 0.8],
                                       1, 1, (0, 4), rising=True, output_rising=True)
        self.assertEqual(timing, {'delay_ns': 0.5})
        self.assertIn('one rise crossing of 0.9', violations[0]['diagnostic'])

    def test_terminal_audit_measures_each_pair_through_interior_transient_samples(self):
        source = switching.fixture('IO_DOWN')
        devices = (Device('first', 'nfet_core', ('d', 'g', 's', 'b'), 90, 50),
                   Device('second', 'pfet_core', ('s', 'd', 'g', 'b'), 90, 50),
                   Device('thick', 'nfet_thkox', ('io_d', 'io_g', 'io_s', 'io_b'), 1000, 180))
        spec = replace(source, devices=devices)
        result = switching.audit_terminals(spec, [0, 0.01, 0.02], {
            'v(d)': [0, -0.2, 0], 'v(g)': [0.5, 1.1, 0.5], 'v(s)': [0.5, 0.5, 0.5],
        })
        self.assertEqual(result['samples'], 3)
        self.assertEqual(set(result['devices']), {'first', 'second'})
        first = result['devices']['first']['pairs']
        self.assertAlmostEqual(first['VGS']['max_abs_V'], 0.6)
        self.assertAlmostEqual(first['VDS']['max_abs_V'], 0.7)
        self.assertAlmostEqual(first['VGD']['max_abs_V'], 1.3)
        self.assertAlmostEqual(first['VGD']['time_ns'], 0.01)
        self.assertEqual([error['criterion'] for error in result['violations']], ['overdrive', 'overdrive'])
        self.assertIn('first |VGD| at 0.01 ns', result['violations'][0]['diagnostic'])
        self.assertIn('second |VGS| at 0.01 ns', result['violations'][1]['diagnostic'])

    def test_peak_uses_full_trace_and_static_uses_settled_samples_on_both_rails(self):
        readings = {'i(vvddc)': [0, -1.1e-3, -2e-6, 3e-6],
                    'i(vvddio)': [0, -5e-3, -6e-4, 7e-6]}
        violations = []
        rail = switching.supply_currents(violations, 'test', readings, (slice(2, 4),))
        self.assertEqual(rail['VDDC']['peak_abs_A'], 1.1e-3)
        self.assertEqual(rail['VDDC']['static_max_abs_A'], 3e-6)
        self.assertEqual(rail['VDDIO']['peak_abs_A'], 5e-3)
        self.assertEqual(rail['VDDIO']['static_max_abs_A'], 6e-4)
        self.assertIn('VDDC peak', violations[0]['diagnostic'])
        self.assertIn('VDDIO static', violations[1]['diagnostic'])

    def test_control_requires_the_expected_failure_criterion(self):
        bad = {'criterion': 'timing', 'diagnostic': 'expected message'}
        good = {'criterion': 'overdrive', 'diagnostic': 'expected message'}
        with self.assertRaisesRegex(ValueError, 'negative control did not report'):
            switching.expect_rejection('overdrive', 'expected message', lambda: [bad])
        self.assertEqual(switching.expect_rejection('overdrive', 'expected message', lambda: [bad, good]),
                         {'status': 'detected', **good})

    def test_bypassed_receiver_control_requires_overdrive_in_settled_windows(self):
        spec = switching.fixture('IO_IN_IO')
        fault = switching.bypass_receiver(spec)
        axis = [0, 10, 10.19, 85, 90, 170, 250, 330]
        traces = {'v(y)': [0] * len(axis), 'v(vssc)': [0] * len(axis), 'v(vddc)': [1] * len(axis),
                  'v(read_sense)': [1, 1, 1.2, 0.08, 0.08, 1, 0.1, 1],
                  'v(pad)': [0, 0, 1.8, 1.8, 1.8, 0, 1.44, 0.36]}
        label = 'IO_IN_IO read_MRestoreN |VGS|'
        baseline_audit = switching.audit_terminals(spec, axis, traces)
        self.assertIn(f'{label} at 10.19 ns: 1.2 V outside [0, 1.1] V',
                      [item['diagnostic'] for item in baseline_audit['violations']])

        sim = switching.Simulation(None, None, None)
        with patch.object(sim, 'run', return_value=(axis, traces, baseline_audit)) as run:
            with self.assertRaisesRegex(ValueError, 'negative control did not report'):
                switching.expect_rejection('overdrive', label,
                                           lambda: switching.measure_overdrive(sim, spec, None))
            run.return_value = (axis, traces, switching.audit_terminals(fault, axis, traces))
            detected = switching.expect_rejection('overdrive', label,
                                                    lambda: switching.measure_overdrive(sim, fault, None))
        self.assertEqual(detected['diagnostic'], f'{label} at 90 ns: 1.8 V outside [0, 1.1] V')


class Inputs(unittest.TestCase):
    def test_waveform_requires_full_finite_time_grid_and_vector_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            wave = Path(directory)/'tran.dat'
            wave.write_text('time v(a)\n0 0\n1e-11 0\n2e-11 1\n')
            axis, traces = switching.read_waveform(wave, ('v(a)',), 0.02)
            self.assertEqual(len(axis), 3)
            self.assertEqual(traces, {'v(a)': [0, 0, 1]})
            for text, diagnostic in (
                ('time v(b)\n0 0\n2e-11 1\n', 'vector header'),
                ('time v(a)\n0 0\n2e-11 nan\n', 'nonfinite'),
                ('time v(a)\n0 0\n1e-11 1\n', 'time grid'),
                ('time v(a)\n0 0\n1e-11 1\n1e-11 0\n2e-11 1\n', 'time grid'),
                ('time v(a)\n0 0\n3e-11 1\n', 'time grid'),
            ):
                with self.subTest(text=text):
                    wave.write_text(text)
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        switching.read_waveform(wave, ('v(a)',), 0.02)

    def test_stages_verified_models(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, pdk, work = (base/name for name in ('source', 'kit', 'work'))
            for tree in (root, pdk):
                (tree/'tech').mkdir(parents=True)
                (tree/'tech/kit.json').write_text('{"version": "1.4"}')
            models = pdk/'libs.tech/ngspice'
            models.mkdir(parents=True)
            (root/'models/lib').mkdir(parents=True)
            for filename, section in switching.LIBRARIES:
                model = f'{filename} {section}'.encode()
                (models/filename).write_bytes(model)
                (root/'models/lib'/filename).write_bytes(model)
            thkox = switching.THKOX_MODEL
            installed_thkox = (models/thkox).read_bytes()
            ac13 = root/'models/fit/thkox/ac13'/thkox
            ac13.parent.mkdir(parents=True)
            source = switching.ROOT/'models/fit/thkox/ac13'/thkox
            ac13.write_bytes(source.read_bytes())

            version, staged, digests = switching.stage_models(pdk, work, root)
            self.assertEqual(version, '1.4')
            self.assertEqual(digests.keys(), {name for name, _ in switching.LIBRARIES})
            for name, digest in digests.items():
                self.assertEqual(digest, sha256((staged/name).read_bytes()).hexdigest())
            self.assertEqual((staged/thkox).read_bytes(), ac13.read_bytes())
            self.assertEqual(digests[thkox], switching.THKOX_AC13_SHA256)
            self.assertEqual((models/thkox).read_bytes(), installed_thkox)

            _, dc_models, _ = switching.stage_models(pdk, base/'dc', root, thkox_ac13=False)
            self.assertEqual((dc_models/thkox).read_bytes(), installed_thkox)

            ac13.write_bytes(b'changed')
            rejected = base/'rejected'
            with self.assertRaisesRegex(ValueError, 'SHA-256 differs'):
                switching.stage_models(pdk, rejected, root)
            self.assertFalse((rejected/'libs.tech/ngspice'/thkox).exists())
            ac13.write_bytes(source.read_bytes())

            name, _ = switching.LIBRARIES[0]
            (models/name).write_text('changed')
            with self.assertRaisesRegex(AssertionError, 'Installed kit file differs from source'):
                switching.stage_models(pdk, work, root)
            (pdk/'tech/kit.json').write_text('{"version": "1.1"}')
            with self.assertRaisesRegex(ValueError, 'differs from selected kit'):
                switching.stage_models(pdk, work, root)
