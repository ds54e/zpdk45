# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Geometry, measurement, and pinned native checks for the predictive PNP reference."""
import sys

sys.dont_write_bytecode = True
from env.python_requirement import require_python
require_python()

from contextlib import redirect_stdout
import io
import json
import math
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import v30_pnp_bandgap as pnp


class PnpLayoutTests(unittest.TestCase):
    def test_unit_and_array_shapes_on_manufacturing_grid(self):
        for builder, cell_name in ((pnp.build_pnp_unit, pnp.UNIT), (pnp.build_pnp_1to8_common_centroid, pnp.ARRAY)):
            with self.subTest(cell=cell_name):
                layout = builder()
                tech = pnp.Inputs()
                self.assertEqual(layout.dbu, float(tech.dbu_nm / 1000))
                self.assertEqual(layout.top_cell().name, cell_name)
                for cell in layout.each_cell():
                    for layer in layout.layer_indices():
                        for shape in cell.shapes(layer).each():
                            coordinates = ((shape.text.x, shape.text.y) if shape.is_text() else
                                           (shape.box.left, shape.box.bottom, shape.box.right, shape.box.top))
                            self.assertTrue(all(value % tech.grid == 0 for value in coordinates))
                    for instance in cell.each_inst():
                        self.assertEqual(instance.trans.disp.x % tech.grid, 0)
                        self.assertEqual(instance.trans.disp.y % tech.grid, 0)

    def test_common_centroid_and_parallel_terminals(self):
        unit = pnp.check_pnp_layout(pnp.build_pnp_unit())
        array = pnp.check_pnp_layout(pnp.build_pnp_1to8_common_centroid())
        self.assertEqual(unit['emitter_area_nm2'], 4_000_000)
        self.assertEqual(array['e1_area_nm2'], unit['emitter_area_nm2'])
        self.assertEqual(array['e2_area_nm2'], 8 * unit['emitter_area_nm2'])
        self.assertEqual(array['emitter_area_ratio'], 8.0)
        self.assertEqual(array['centroid_delta_nm'], [0.0, 0.0])

    def test_missing_via_leaves_a_disconnected_emitter(self):
        layout = pnp.build_pnp_1to8_common_centroid()
        geometry = pnp.PnpGeometry()
        vias = layout.top_cell().shapes(geometry.layer('via1', layout=layout))
        via = next(shape for shape in vias.each() if shape.box.center().x == geometry.pitch
                   and shape.box.center().y == 0)
        via.delete()
        with self.assertRaisesRegex(ValueError, 'unlabelled conductor'):
            pnp.check_pnp_layout(layout)


class BandgapMeasurementTests(unittest.TestCase):
    def test_thermal_voltage_and_provenance(self):
        self.assertAlmostEqual(pnp.ideal_delta_vbe(27), 0.053784601, places=9)
        self.assertAlmostEqual(pnp.ideal_delta_vbe(125) / pnp.ideal_delta_vbe(-40), 398.15 / 233.15)
        self.assertIn('project value: standalone predictive Gummel-Poon test model', pnp.PNP_MODEL)
        self.assertIn('.model zpdk45_pnp_vsub_test pnp', pnp.PNP_MODEL)
        self.assertIn('eg=1.17 xti=3.0 nf=1.0 tnom=27', pnp.PNP_MODEL)
        self.assertIn('is=1e-16 bf=10 vaf=50 rb=50 re=5 rc=20', pnp.PNP_MODEL)
        self.assertIn('.lib "zpdk45_passive.lib" typ', pnp.bandgap_deck('typ', 1.8))
        self.assertNotIn('pfet_thkox', pnp.bandgap_deck('typ', 1.8))

    def test_emitter_bias_and_disabled_startup_topologies(self):
        for control in (None, *pnp.CONTROLS[:4]):
            with self.subTest(control=control):
                deck = pnp.bandgap_deck('typ', pnp.VDD, control)
                self.assertNotRegex(deck, r'(?im)^\s*Bbias[12]\b')
        unity = pnp.bandgap_deck('typ', pnp.VDD, 'unity_area_ratio_1to1')
        self.assertIn('Q2 0 0 e2 zpdk45_pnp_vsub_test m=1', unity.splitlines())
        ctat = pnp.bandgap_deck('typ', pnp.VDD, 'uncompensated_ctat_only')
        self.assertIn('Xr_ctat vdd e1 res_poly', ctat)
        self.assertIn('Q1 0 0 e1 zpdk45_pnp_vsub_test m=1', ctat)
        self.assertNotRegex(ctat, r'(?im)^\s*(?:(?:Q2|Xr1|Bota)\b|Xr2_)')

        enabled = pnp.bandgap_deck('typ', pnp.VDD, transient=True)
        disabled = pnp.bandgap_deck('typ', pnp.VDD, 'disabled_startup_zero_state', transient=True)
        self.assertIn('Vdd vdd 0 PWL(0 0 100u 1.8)', enabled)
        self.assertIn('.ic v(amp)=0 v(timer)=0', enabled)
        self.assertNotIn('.nodeset', enabled)
        self.assertIn('Bstartup vdd kick I={0}', disabled)
        self.assertEqual([line for line in enabled.splitlines() if not line.startswith('Bstartup ')],
                         [line for line in disabled.splitlines() if not line.startswith('Bstartup ')])

    def test_temperature_limits_and_parabolic_peak(self):
        curve = [{'temperature_c': temp, 'v_bg': 1.2 - 1e-6 * (temp - 25)**2,
                  'delta_v_be': pnp.ideal_delta_vbe(temp)} for temp in pnp.TEMPERATURES]
        metrics = pnp.temperature_metrics(curve)
        self.assertAlmostEqual(metrics['peak_temperature_c'], 25)
        self.assertAlmostEqual(metrics['tc_ppm_per_c'], 0.01 / (165 * (1.2 - 4e-6)) * 1e6)
        self.assertEqual(pnp.temperature_failures(metrics), [])
        limits = {'v_bg_27c': 1.15, 'tc_ppm_per_c': 60, 'peak_temperature_c': 60,
                  'max_delta_v_be_relative_error': 0.03}
        self.assertEqual(pnp.temperature_failures(limits), [])
        failures = pnp.temperature_failures(dict(limits, v_bg_27c=1.25001, tc_ppm_per_c=60.01,
                                                 peak_temperature_c=None, max_delta_v_be_relative_error=0.031))
        self.assertCountEqual(failures, ['nominal_voltage', 'temperature_coefficient', 'zero_tc_peak', 'delta_v_be'])
        with self.assertRaisesRegex(ValueError, 'Incomplete temperature sweep'):
            pnp.temperature_metrics(curve[1:])

    def test_line_regulation_uses_worst_adjacent_interval(self):
        supplies = pnp.SUPPLIES
        metrics = pnp.line_metrics(supplies, [1.2 + 0.004 * (supply - 1.8) for supply in supplies])
        self.assertAlmostEqual(metrics['max_mv_per_v'], 4)
        self.assertTrue(pnp.line_passes(metrics))
        metrics = pnp.line_metrics(supplies, [1.2, 1.2, 1.201, 1.2, 1.2])
        self.assertFalse(pnp.line_passes(metrics))
        self.assertFalse(pnp.line_passes(pnp.line_metrics(supplies, [0.0] * len(supplies))))
        with self.assertRaisesRegex(ValueError, 'Incomplete line regulation'):
            pnp.line_metrics(supplies[1:], [1.2] * 4)

    def test_startup_settling_requires_remaining_in_band(self):
        trace = [(0.0, 0.0, 0.0), (0.0001, 1.8, 1.2), (0.0003, 1.8, 1.215),
                 (0.0004, 1.8, 1.2), (0.002, 1.8, 1.199)]
        metrics = pnp.startup_metrics(trace, 1.2)
        self.assertEqual(metrics['settling_time_s'], 0.0004)
        self.assertTrue(pnp.startup_passes(metrics))
        self.assertFalse(pnp.startup_passes(pnp.startup_metrics([(t, vdd, 0.0) for t, vdd, _ in trace], 1.2)))
        self.assertFalse(pnp.startup_passes(pnp.startup_metrics([*trace[:-1], (0.002, 1.8, 1.18)], 1.2)))
        with self.assertRaisesRegex(ValueError, 'did not start at zero'):
            pnp.startup_metrics([(t, 1.8, v) for t, _, v in trace], 1.2)

    def test_atomic_bundle_preserves_old_generation_on_second_layout_write_failure(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / 'work'
            work.mkdir()
            layouts = [f'{cell}.gds' for cell in (pnp.UNIT, pnp.ARRAY)]
            for name in layouts:
                (work / name).write_bytes(f'old {name}'.encode())
            out = root / 'out'
            pnp.publish(out, work, {'status': 'old'})
            originals = {path.name: path.read_bytes() for path in out.iterdir()}
            self.assertEqual(set(originals), {*layouts, pnp.RECEIPT})
            for name in layouts:
                (work / name).write_bytes(f'new {name}'.encode())
            open_path = Path.open

            def refuse_second_layout(path, mode):
                if path.name == layouts[1] and mode == 'wb':
                    self.assertEqual((path.parent / layouts[0]).read_bytes(), f'new {layouts[0]}'.encode())
                    raise OSError('planted second GDS write failure')
                return open_path(path, mode)

            for target in (out, root / 'fresh'):
                with self.subTest(target=target.name), patch.object(Path, 'open', refuse_second_layout):
                    with self.assertRaisesRegex(OSError, 'planted second GDS write failure'):
                        pnp.publish(target, work, {'status': 'new'})
            with self.assertRaises(OSError):
                pnp.publish(out, work, {'status': 'new'})
            self.assertEqual({path.name: path.read_bytes() for path in out.iterdir()}, originals)
            self.assertEqual(set(root.iterdir()), {out, work})


class PnpBandgapIntegration(unittest.TestCase):
    def test_pinned_live_klayout_and_ngspice(self):
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('requires pinned KLayout and ngspice')
        with TemporaryDirectory() as directory:
            scratch = Path(directory)
            out = scratch / 'results'
            with patch('tempfile.tempdir', directory), patch.object(
                pnp, 'report_complete', wraps=pnp.report_complete,
            ) as complete, redirect_stdout(io.StringIO()):
                self.assertEqual(pnp.main(['--out', str(out)]), 0)
                self.assertEqual(complete.call_count, 3)
            self.assertEqual(list(scratch.iterdir()), [out])
            self.assertEqual({path.name for path in out.iterdir()},
                             {pnp.RECEIPT, f'{pnp.UNIT}.gds', f'{pnp.ARRAY}.gds'})
            receipt = out / pnp.RECEIPT
            self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o644)
            data = json.loads(receipt.read_text())

        self.assertEqual(data['status'], 'PASS')
        self.assertEqual(data['ngspice_version'], '44.2')
        self.assertEqual(data['pnp_model_provenance'], 'project value')
        for layout in data['layouts'].values():
            self.assertEqual(layout['drc']['version'], '0.30.7')
            self.assertTrue(layout['drc']['report_complete'])
            self.assertEqual(layout['drc']['non_density_errors'], 0)
            self.assertTrue(layout['exact_gds_round_trip'])
        array = data['layouts'][pnp.ARRAY]['geometry']
        self.assertEqual(array['emitter_area_ratio'], 8.0)
        self.assertEqual(array['centroid_delta_nm'], [0.0, 0.0])

        temperature = data['temperature']
        self.assertEqual([row['temperature_c'] for row in temperature['curve']], list(pnp.TEMPERATURES))
        self.assertEqual(pnp.temperature_failures(temperature), [])
        self.assertTrue(pnp.line_passes(data['line_regulation']))
        self.assertTrue(pnp.startup_passes(data['startup']))
        self.assertGreater(data['startup']['peak_startup_current_a'], 0)
        corners = data['resistor_corners']
        self.assertLess(corners['max_v_bg_relative_shift'], 0.005)
        self.assertLess(corners['max_resistor_ratio_relative_error'], 1e-8)
        self.assertEqual(set(corners['corners']), set(pnp.CORNERS))
        for corner in corners['corners'].values():
            for resistor in ('r1', 'r2'):
                coefficients = corner[f'{resistor}_coefficients']
                self.assertTrue(math.isclose(coefficients['tc1_per_c'], 0.001, rel_tol=1e-8))
                self.assertTrue(math.isclose(coefficients['tc2_per_c2'], 1e-6, rel_tol=1e-8))

        controls = data['negative_controls']
        self.assertEqual(set(controls), set(pnp.CONTROLS))
        self.assertTrue(all(result['status'] == 'REFUSED' for result in controls.values()))
        wrong = controls['wrong_polarity_feedback']
        self.assertLess(min(abs(wrong['ota_v_27c']), abs(wrong['ota_v_27c'] - pnp.VDD)), 1e-3)
        unity = controls['unity_area_ratio_1to1']
        self.assertEqual(unity['failed_checks'], ['nominal_voltage'])
        self.assertFalse(pnp.voltage_passes(unity['v_bg_27c']))
        self.assertLess(abs(unity['v_bg_27c']), 1e-3)
        self.assertLess(abs(unity['delta_v_be_27c']), 1e-3)
        self.assertLess(unity['max_abs_v_bg'], 1e-3)
        self.assertLess(unity['max_abs_delta_v_be'], 1e-3)

        ctat = controls['uncompensated_ctat_only']
        self.assertCountEqual(ctat['failed_checks'], ['nominal_voltage', 'temperature_coefficient'])
        self.assertFalse(pnp.voltage_passes(ctat['v_bg_27c']))
        self.assertFalse(pnp.temperature_coefficient_passes(ctat['tc_ppm_per_c']))
        self.assertTrue(0.65 <= ctat['v_bg_27c'] <= 0.75)
        self.assertGreaterEqual(ctat['tc_ppm_per_c'], 2000)
        curve = ctat['curve']
        self.assertEqual([row['temperature_c'] for row in curve], list(pnp.TEMPERATURES))
        for row in curve:
            self.assertGreater(row['emitter_current_a'], 0)
            self.assertTrue(0 < row['v_bg'] < pnp.VDD)
        for cold, hot in zip(curve[:-1], curve[1:], strict=True):
            slope = (hot['v_bg'] - cold['v_bg']) * 1000 / (hot['temperature_c'] - cold['temperature_c'])
            self.assertTrue(-2.5 <= slope <= -1.5)

        disabled = controls['disabled_startup_zero_state']
        self.assertFalse(pnp.startup_passes(disabled))
        self.assertIsNone(disabled['settling_time_s'])
        self.assertLess(disabled['max_abs_v_bg'], 1e-3)
        self.assertEqual(disabled['peak_startup_current_a'], 0)
        drc = controls['drc_pnp_fault']['drc']
        self.assertTrue(drc['report_complete'])
        self.assertGreater(drc['counts']['ACTIVE.2'], 0)
