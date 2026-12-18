# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the mirrored rail abstracts and DC and transient supply gates."""
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.digital.stdcells import euler_v2
from tools import mirrored_flow_ir_em as flow, noise_transient_ir as noise, utility_cells as utility


def macro_pin(lef, macro, pin):
    macro_body = lef.split(f'MACRO {macro}\n', 1)[1].split(f'\nEND {macro}\n', 1)[0]
    return macro_body.split(f'  PIN {pin}\n', 1)[1].split(f'\n  END {pin}\n', 1)[0]


def geometry_tokens(block):
    return [Decimal(word) if word[0].isdigit() else word for word in block.split()]


class MirroredGridTests(unittest.TestCase):
    def setUp(self):
        self.inputs = flow.Inputs()
        self.plan = flow.layout_plan(self.inputs)
        self.work = Path(self.enterContext(TemporaryDirectory()))

    def test_default_and_undersized_metal2_straps(self):
        with patch.object(flow, 'kit_version', return_value=(6, 0)):
            grid = flow.power_grid(self.plan, self.inputs)
            nominal = flow.check_ir_em_grid(self.work, self.plan, grid)
            self.assertEqual(nominal['ngspice_version'], '44.2')
            self.assertTrue(nominal['passed'])
            self.assertTrue(nominal['m2_gated'])
            layers = {row.get('layer'): row for row in self.inputs.stack}
            t1, t2 = (layers[m]['thickness_nm']['value'] for m in ('metal1', 'metal2'))
            self.assertAlmostEqual(nominal['limits'][flow.M2_DENSITY],
                                   nominal['limits']['max_m1_current_density_ma_per_um'] * t2 / t1)
            self.assertLessEqual(nominal[flow.M2_DENSITY], 1.0769)
            wide = self.work / 'three-cuts-at-15'
            wide.mkdir()
            grid = flow.power_grid(self.plan, self.inputs, strap_pitch_um=15, cuts_per_intersection=3)
            result = flow.check_ir_em_grid(wide, self.plan, grid)
            self.assertTrue(result['m2_gated'])
            self.assertTrue(result['passed'], result['violations'])
            for pitch, density in ((12.0, 2.5455), (15.0, 3.1223)):
                with self.subTest(pitch=pitch):
                    work = self.work / str(pitch)
                    work.mkdir()
                    grid = flow.power_grid(self.plan, self.inputs, strap_pitch_um=pitch, cuts_per_intersection=1)
                    narrow = flow.check_ir_em_grid(work, self.plan, grid)
                    self.assertFalse(narrow['passed'])
                    self.assertEqual(narrow['reason'], 'em_limit_exceeded')
                    self.assertIn(flow.M2_DENSITY, narrow['violations'])
                    self.assertAlmostEqual(narrow[flow.M2_DENSITY], density, delta=.01)

    def test_legacy_defaults_and_missing_metal2_measurement(self):
        with patch.object(flow, 'kit_version', return_value=(5, 5)):
            with self.assertRaisesRegex(ValueError, 'Via1 cut count'):
                flow.power_grid(self.plan, self.inputs, cuts_per_intersection=None)
            grid = flow.power_grid(self.plan, self.inputs)
            self.assertEqual(grid.cuts_per_intersection, 1)
            nominal = flow.check_ir_em_grid(self.work, self.plan, grid)
            self.assertFalse(nominal['m2_gated'])
            self.assertTrue(nominal['passed'])
            self.assertNotIn(flow.M2_DENSITY, nominal['limits'])
            self.assertGreater(nominal[flow.M2_DENSITY], 2.5)
        with patch.object(flow, 'kit_version', return_value=(6, 1)):
            nominal.pop(flow.M2_DENSITY)
            with self.assertRaisesRegex(ValueError, flow.M2_DENSITY):
                flow.limit_violations(nominal)

    def test_lef_keeps_pin_directions_antenna_areas_and_abutting_rails(self):
        logic = {name: flow.stdcells.build(name, rail_profile=flow.SITE)
                 for name in ('NAND2_X1', 'DFF_X1', 'MUX2_X1')}
        utilities = {name: utility.build_utility_cell(name, rail_profile=flow.SITE) for name in utility.CELL_NAMES}
        adder = euler_v2.place('FA_X1').cell
        plan = replace(self.plan, cells={**self.plan.cells, **logic, **utilities, adder.name: adder})
        with patch.object(flow, 'kit_version', return_value=(6, 0)):
            lef = flow.mirrored_lef(plan)
        legacy = flow.cell_lef.generate(logic.values())
        antenna = re.compile(r'^    ANTENNA.*$', re.M)
        for master, inputs, output in (('NAND2_X1', ('A', 'B'), 'Y'), ('DFF_X1', ('D', 'CLK'), 'Q'),
                                       ('MUX2_X1', ('A', 'B', 'S'), 'Y')):
            for pin in (*inputs, output):
                with self.subTest(master=master, pin=pin):
                    body = macro_pin(lef, master, pin)
                    self.assertIn(f'DIRECTION {"OUTPUT" if pin == output else "INPUT"} ;', body)
                    self.assertEqual(antenna.findall(body), antenna.findall(macro_pin(legacy, master, pin)))
        pins, masks, _ = euler_v2.audit_geometry(adder)
        published = euler_v2.lef_text(adder, pins, masks)
        for pin, direction in (('A', 'INPUT'), ('B', 'INPUT'), ('CI', 'INPUT'), ('S', 'OUTPUT'), ('CO', 'OUTPUT')):
            with self.subTest(master=adder.name, pin=pin):
                body = macro_pin(lef, adder.name, pin)
                self.assertIn(f'DIRECTION {direction} ;', body)
                self.assertIn('LAYER metal2 ;', body)
                self.assertEqual(geometry_tokens(body), geometry_tokens(macro_pin(published, adder.name, pin)))
        actual_obs, expected_obs = (geometry_tokens(text.split('MACRO FA_X1\n')[1]
                                                    .split('  OBS\n')[1].split('END FA_X1')[0])
                                    for text in (lef, published))
        self.assertEqual(actual_obs, expected_obs)
        for master in plan.cells:
            for net, use in (('VDD', 'POWER'), ('VSS', 'GROUND')):
                with self.subTest(master=master, rail=net):
                    body = macro_pin(lef, master, net)
                    self.assertIn(f'USE {use} ;', body)
                    self.assertIn('SHAPE ABUTMENT ;', body)
        diode = macro_pin(lef, 'ANTENNA_X1', 'A')
        self.assertIn('DIRECTION INPUT ;', diode)
        self.assertRegex(diode, r'ANTENNADIFFAREA [\d.]+ ;')
        self.assertIn('DIRECTION OUTPUT ;', macro_pin(lef, 'ICG_X1', 'GCK'))
        self.assertIn('CLASS CORE WELLTAP ;', lef)
        self.assertIn('CLASS CORE SPACER ;', lef)

    def test_empty_load_and_invalid_metal2_measurements(self):
        grid = flow.power_grid(self.plan, self.inputs)
        with self.assertRaisesRegex(ValueError, 'at least one active load'):
            flow.mesh(replace(self.plan, rows=((),) * len(self.plan.rows)), grid)
        with patch.object(flow, 'kit_version', return_value=(6, 0)):
            limits = flow.grid_limits()
            metrics = {**limits, 'worst_vdd_drop_mv': 0, 'worst_vss_bounce_mv': 0}
            self.assertEqual(flow.limit_violations(metrics), [])
            metrics[flow.M2_DENSITY] = math.nextafter(limits[flow.M2_DENSITY], math.inf)
            self.assertEqual(flow.limit_violations(metrics), [flow.M2_DENSITY])
            for value in (float('nan'), float('inf'), -1, None):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, flow.M2_DENSITY):
                    flow.limit_violations({**metrics, flow.M2_DENSITY: value})


class PackageTransientTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))

    def test_legacy_path_omits_package_file(self):
        with patch.object(flow, 'kit_version', return_value=(5, 5)), patch.object(
                noise, 'kit_version', return_value=(5, 5)), patch.object(noise, '_package_feed') as package:
            self.assertIsNone(noise._transient_fixture().package)
            self.assertNotIn('tech/package.json', noise._input_digests())
            package.assert_not_called()

    def test_invalid_package_profile_is_refused(self):
        package = json.loads(noise.PACKAGE.read_bytes())
        package['profiles']['nominal']['l_nh'] = 0
        path = self.work / 'package.json'
        path.write_text(json.dumps(package), encoding='utf-8')
        with patch.object(noise, 'PACKAGE', path), self.assertRaisesRegex(ValueError, r'nominal.l_nh'):
            noise._package_feed()
        for value in (float('nan'), float('inf')):
            with self.subTest(value=value):
                package['profiles']['nominal']['l_nh'] = value
                path.write_text(json.dumps(package), encoding='utf-8')
                with patch.object(noise, 'PACKAGE', path), self.assertRaisesRegex(ValueError, 'non-finite'):
                    noise._package_feed()

    def test_invalid_tables_and_failed_simulation_leave_no_waveforms(self):
        path = self.work / 'input.dat'
        for data, grid in (('', None), ('0 nan\n', None), ('0 inf\n', None),
                           ('0 1\n0 2\n', None), ('0 1\n1e-15 2\n', (0, 0))):
            with self.subTest(data=data, grid=grid), self.assertRaises(ValueError):
                path.write_text('time v(out)\n' + data, encoding='ascii')
                noise._table(path, 'time', ('v(out)',), grid=grid)
        path.unlink()

        def malformed_run(_, args, work, **kwargs):
            if args == ['--version']:
                return 'ngspice-44.2'
            (work / 'transient.dat').touch()
            (work / 'wave.raw').touch()
            return ''

        with patch.object(noise._Spice, '_run', malformed_run):
            with self.assertRaisesRegex(ValueError, 'invalid vector'):
                noise.run_transient_ir_suite(self.work)
        self.assertFalse(list(self.work.rglob('*.dat')))
        self.assertFalse(list(self.work.rglob('*.raw')))

    def test_rlc_and_local_inputs_with_live_mesh_control(self):
        raw = noise.PACKAGE.read_bytes()
        run = noise._Spice._run

        def warning_free(spice, args, work, **kwargs):
            log = run(spice, args, work, **kwargs)
            self.assertEqual(re.findall(r'(?im)^[ \t]*warning\b.*$', log), [])
            return log

        with patch.object(flow, 'kit_version', return_value=(6, 0)), patch.object(
                noise, 'kit_version', return_value=(6, 0)), patch.object(noise._Spice, '_run', warning_free):
            result = noise.run_transient_ir_suite(self.work)
            package = result['package']
            digest = sha256(raw).hexdigest()
            self.assertEqual(package['sha256'], digest)
            self.assertEqual(noise._input_digests()['tech/package.json'], digest)
            self.assertEqual(package['topology'], 'series_rl_die_shunt_c')
            self.assertEqual(package['profile'], 'nominal')
            params = json.loads(raw)['profiles']['nominal']
            for key in ('r_ohm', 'l_nh', 'c_pf'):
                self.assertEqual(package[key], params[key])
            nominal = result['scenarios']['staggered_with_decap']
            deck = (self.work / 'staggered_with_decap/bench.cir').read_text(encoding='utf-8').splitlines()
            elements = (
                f'Rfeedvdd src pkg_vdd {params["r_ohm"]}', f'Rfeedvss vss pkg_vss {params["r_ohm"]}',
                f'Lfeedvdd pkg_vdd vdd {params["l_nh"]}n', f'Lfeedvss pkg_vss ret {params["l_nh"]}n',
                f'Cfeed vdd vss {params["c_pf"]}p',
            )
            for element in elements:
                self.assertIn(element, deck)
            inputs = [line.split(maxsplit=3) for line in deck if line.startswith('Vin')]
            self.assertEqual([(source, gate, ret) for source, gate, ret, _ in inputs],
                             [(f'Vin{i}', f'in{i}', vss) for i, (_, vss) in enumerate(result['cluster_rail_nodes'])])
            self.assertGreater(nominal['peak_total_droop_mv'], 0)
            self.assertGreater(nominal['peak_on_die_mesh_drop_mv'], 0)
            self.assertLess(nominal['peak_on_die_mesh_drop_mv'], result['on_die_mesh_drop_limit_mv'])
            self.assertGreater(result['stop_ns'], result['charge_reference_ns'])
            self.assertGreater(nominal['integrated_supply_charge_c'], nominal['total_supply_charge_c'])
            with patch.object(noise, '_transient_case', wraps=noise._transient_case) as transient:
                control = noise._run_control('excessive_pdn_resistance', self.work)
            self.assertEqual(transient.call_args.kwargs['mesh_multiplier'], 6)
            self.assertEqual((control['status'], control['gate']), (1, 'dynamic_ir_limit'))
            self.assertIn('On-die mesh drop', control['detail'])
        self.assertFalse(list(self.work.rglob('*.dat')))
        self.assertFalse(list(self.work.rglob('*.raw')))


class ReceiptSourceBindingTests(unittest.TestCase):
    """The noise receipt binds this module's own bytes, so an edit would reject every sealed receipt."""
    SOURCE = 'tools/noise_transient_ir.py'
    SOURCE_SHA256 = '4966a6e8b36ac7c972d1abce7a1e2108d4ba23cc6ca4a4bbb293fb255357393f'

    def test_receipt_bound_source_digest_is_unchanged(self):
        self.assertEqual(noise._input_digests()[self.SOURCE], self.SOURCE_SHA256)
        self.assertEqual(sha256(Path(noise.__file__).read_bytes()).hexdigest(), self.SOURCE_SHA256)

    def test_replay_refuses_changed_source_digest_but_accepts_current_inputs(self):
        inputs = noise._input_digests()
        measured = dict(schema_version=noise.SCHEMA, simulator={}, input_sha256=inputs,
                        noise={}, transient_ir={}, controls={})
        with TemporaryDirectory() as directory, patch.object(noise, '_measure', return_value=measured):
            receipt = Path(directory) / 'receipt'
            self.assertEqual(noise.main(['capture', '--out', str(receipt)]), 0)
            self.assertEqual(noise.main(['verify', '--receipt', str(receipt)]), 0)
            changed = dict(inputs, **{self.SOURCE: '0' * 64})
            with patch.object(noise, '_input_digests', return_value=changed):
                self.assertEqual(noise.main(['verify', '--receipt', str(receipt)]), 1)
