# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Geometry, fail-closed readback and native mirrored-row closure."""
import sys

sys.dont_write_bytecode = True
from env.python_requirement import require_python
require_python()

from decimal import Decimal
from itertools import pairwise
import json
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import v22_mirrored_flow_ir_em as flow


# Each limit is a "project value". See docs/limits.md for the absence of foundry electromigration qualification.
PROJECT_LIMITS = {'total_ir_drop_pct': 2.5, 'max_m1_current_density_ma_per_um': 1.0, 'max_via1_current_ma': 0.25}


class GeometryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = flow.Inputs()
        cls.plan = flow.layout_plan(cls.inputs)

    def test_end_macro_and_periodic_taps_follow_the_rule(self):
        for reach in (self.plan.reach, self.plan.reach * 3 // 4):
            with self.subTest(reach=reach):
                rules = [{**rule, 'value': int(reach * self.inputs.dbu_nm)} if rule['id'] == flow.TAP_RULE else rule
                         for rule in self.inputs.rules]
                with patch.object(self.inputs, 'rules', rules):
                    plan = flow.layout_plan(self.inputs)
                self.assertEqual(len(plan.rows), 4)
                tap_width = plan.cells[flow.TAP].width
                active_width = plan.cells[flow.ACTIVE].width
                for row_index, row in enumerate(plan.rows):
                    taps = [entry.x for entry in row if entry.master == flow.TAP]
                    self.assertGreaterEqual(len(taps), 4)
                    self.assertEqual(taps[0], 0)
                    self.assertEqual(taps[-1] + tap_width, plan.width)
                    self.assertIn(plan.macro_edge, taps[1:-1])
                    self.assertTrue(all(0 < b - a <= reach for a, b in pairwise(taps) if b != plan.macro_edge))
                    self.assertTrue(all(entry.row == row_index for entry in row))
                    self.assertTrue(all(entry.x + plan.cells[entry.master].width == next_entry.x
                                        for entry, next_entry in pairwise(row)))
                    active = [entry.x for entry in row if entry.master == flow.ACTIVE]
                    self.assertTrue(all(x + active_width < plan.macro_edge for x in active))
                    for x in active:
                        self.assertTrue(any(max(abs(x - tap), abs(x + active_width - tap))**2 + plan.height**2
                                            <= reach**2 for tap in taps))
                    edge = taps.index(plan.macro_edge)
                    self.assertGreater(active[-1] + active_width // 2 - (taps[edge - 1] + tap_width), reach)
                    self.assertGreater(taps[edge + 1] - (active[-1] + active_width), reach)
                if reach < self.plan.reach:
                    self.assertLess(plan.macro_edge, self.plan.macro_edge)
        self.assertEqual(self.plan.reach, self.inputs.rule('PRJ.WELL.TAP.1'))

    def test_mirrored_site_and_exact_power_pin_rectangles(self):
        lef = flow.mirrored_lef(self.plan)
        site = re.search(r'^SITE mirrored_70nm\n(.*?)^END mirrored_70nm$', lef, re.M | re.S)[1]
        self.assertIn('SYMMETRY X Y ;', site)
        self.assertEqual(self.lef_size(site), (Decimal('.19'), Decimal('1.4')))
        self.assertEqual(set(re.findall(r'^MACRO (\w+)$', lef, re.M)), self.plan.cells.keys())
        for name, cell in self.plan.cells.items():
            with self.subTest(master=name):
                width = cell.width * self.plan.dbu_um
                macro = re.search(rf'^MACRO {name}\n(.*?)^END {name}$', lef, re.M | re.S)[1]
                self.assertEqual(self.lef_size(macro), (width, Decimal('1.4')))
                self.assertIn('  SITE mirrored_70nm ;', macro)
                self.assertIn('  SYMMETRY X Y ;', macro)
                for net, use, low, high in (('VSS', 'GROUND', '0', '.070'),
                                            ('VDD', 'POWER', '1.330', '1.400')):
                    pin = re.search(rf'^  PIN {net}\n(.*?)^  END {net}$', macro, re.M | re.S)[1]
                    self.assertIn(f'    USE {use} ;', pin)
                    (rect,) = re.findall(r'RECT ([^;]+);', pin)
                    self.assertEqual(tuple(map(Decimal, rect.split())), (0, Decimal(low), width, Decimal(high)))

    def lef_size(self, body):
        return tuple(map(Decimal, re.search(r'  SIZE (\S+) BY (\S+) ;', body).groups()))

    def test_high_corner_rail_strap_and_per_cut_resistances(self):
        plan = self.plan
        grid = flow.power_grid(plan, self.inputs, strap_pitch_um=6.0, cuts_per_intersection=2)
        segments, loads, _, values = flow.mesh(plan, grid)
        self.assertEqual(values, dict(metal1=Decimal('.418'), metal2=Decimal('.275'), via1=Decimal('6.9')))
        self.assertEqual(plan.outer_rail * plan.dbu_um, Decimal('.070'))
        self.assertEqual(plan.shared_rail * plan.dbu_um, Decimal('.140'))
        outer_ohms_per_um = float(values['metal1'] / (plan.outer_rail * plan.dbu_um))
        shared_ohms_per_um = float(values['metal1'] / (plan.shared_rail * plan.dbu_um))
        self.assertEqual(outer_ohms_per_um, 2 * shared_ohms_per_um)

        branches = [entry for entry in segments if entry.layer == 'metal1']
        self.assertEqual({entry.rail_index for entry in branches}, set(range(5)))
        for branch in branches:
            first, second = [int(node.split('_')[1]) for node in (branch.first, branch.second)]
            length_um = (second - first) * float(plan.dbu_um)
            per_um = outer_ohms_per_um if branch.rail_index in (0, 4) else shared_ohms_per_um
            self.assertAlmostEqual(branch.ohms, length_um * per_um)
        for column, strap in enumerate(grid.straps):
            taps = [entry for entry in segments if entry.layer == 'via1' and entry.first.startswith(f'strap{column}_')]
            self.assertEqual(len(taps), 2 * flow.RAIL_NETS.count(strap.net))
            self.assertTrue(all(entry.ohms == 6.9 for entry in taps))
            self.assertEqual({int(entry.second.split('_')[1]) for entry in taps}, set(strap.cut_xs))
            branches = [entry for entry in segments if entry.layer == 'metal2'
                        and entry.second.startswith(f'strap{column}_')]
            y = plan.top
            for branch in branches:
                next_y = grid.rail_ys[int(branch.second.split('_')[1])]
                self.assertAlmostEqual(branch.ohms, .275 * (y - next_y) / (strap.right - strap.left))
                y = next_y
        self.assertEqual(len(loads), sum(entry.master == flow.ACTIVE for row in plan.rows for entry in row))

    def test_nonphysical_grid_configuration_is_refused(self):
        for options in (dict(strap_pitch_um=float('nan')), dict(strap_pitch_um=True),
                        dict(strap_pitch_um=0), dict(strap_pitch_um=5.0001), dict(strap_pitch_um=0.1),
                        dict(strap_pitch_um=100), dict(strap_pitch_um=1e300),
                        dict(cuts_per_intersection=0), dict(cuts_per_intersection=True),
                        dict(cuts_per_intersection=1.5), dict(cuts_per_intersection=1000)):
            with self.subTest(options=options), self.assertRaises(ValueError):
                flow.power_grid(self.plan, self.inputs, **options)


class MeasurementTests(unittest.TestCase):
    def test_ir_and_em_limits_are_inclusive_and_validate_measurements(self):
        at_limit = {**PROJECT_LIMITS, 'worst_vdd_drop_mv': 12.5, 'worst_vss_bounce_mv': 12.5}
        self.assertEqual(flow.limit_violations(at_limit), [])
        self.assertEqual(flow.limit_violations({**at_limit, 'peak_m2_density_ma_per_um': 100}), [])
        for name, limit in PROJECT_LIMITS.items():
            with self.subTest(metric=name):
                self.assertEqual(flow.limit_violations({**at_limit, name: limit - 1e-8}), [])
                self.assertEqual(flow.limit_violations({**at_limit, name: limit + 1e-8}), [name])
        for name in at_limit:
            for bad in (float('nan'), float('inf'), True, -0.01, '0', None):
                with self.subTest(metric=name, value=bad), self.assertRaisesRegex(ValueError, name):
                    flow.limit_violations({**at_limit, name: bad})
            with self.subTest(missing=name), self.assertRaisesRegex(ValueError, name):
                flow.limit_violations({key: value for key, value in at_limit.items() if key != name})

    def test_operating_point_must_cover_every_node_once(self):
        nodes = {'rail', 'vdd', 'vss'}
        lines = 'vdd rail vdd vss\n1 0.99 1 0\n'
        self.assertEqual(flow.read_voltages(lines, nodes), dict(rail=.99, vdd=1, vss=0))
        for bad in (lines + '1 0.98 1 0\n', lines.replace('rail', 'vss'), lines.replace('rail ', '', 1),
                    lines.replace('rail', 'surface'), lines.replace('0.99', 'NaN'), lines.replace('0.99', 'True'),
                    lines.replace('0.99 ', ''), lines.replace('1 0.99', '0 0.99')):
            with self.subTest(readback=bad), self.assertRaises(ValueError):
                flow.read_voltages(bad, nodes)

    def test_metrics_refuse_missing_or_invalid_nodes(self):
        inputs = flow.Inputs()
        plan = flow.layout_plan(inputs)
        segments, _, rail_nodes, _ = flow.mesh(plan, flow.power_grid(plan, inputs))
        voltages = {node: 0.0 for branch in segments for node in (branch.first, branch.second)}
        voltages['vdd'] = 1.0
        target = rail_nodes[0][0]
        for bad in (float('nan'), float('inf'), True):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                flow.grid_metrics(plan, segments, rail_nodes, {**voltages, target: bad})
        del voltages[target]
        with self.assertRaisesRegex(ValueError, 'incomplete operating-point voltages'):
            flow.grid_metrics(plan, segments, rail_nodes, voltages)


class LiveClosureTests(unittest.TestCase):
    @unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'Requires live KLayout and ngspice')
    def test_native_closure_and_all_negative_controls(self):
        build = flow.ROOT/'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='test-mirrored-ir-em-', dir=build) as temp:
            work = Path(temp)/'closure'
            result = flow.run_closure(work)
            self.assertTrue(result['passed'])
            self.assertEqual(result['drc']['non_density_errors'], 0)
            self.assertEqual(result['drc']['markers'][flow.TAP_RULE], 0)
            self.assertEqual(result['lvs']['status'], 0)
            self.assertTrue(result['lvs']['message'].startswith('LVS: match'))
            self.assertEqual(result['lvs']['rail_short'], 0)
            self.assertEqual(result['sram'], dict(default_cells=54,
                members=['ZPDK45_SRAM_4X2', 'ZPDK45_SRAM_8X2', 'ZPDK45_SRAM_8X4']))

            ir_em = result['ir_em']
            self.assertEqual(ir_em['ngspice_version'], '44.2')
            self.assertEqual(ir_em['strap_pitch_um'], flow.DEFAULT_PITCH_UM)
            for name, limit in PROJECT_LIMITS.items():
                self.assertLessEqual(ir_em[name], limit)
            inputs = flow.Inputs()
            plan = flow.layout_plan(inputs)
            strap = flow.power_grid(plan, inputs).straps[0]
            strap_width_um = float((strap.right - strap.left) * plan.dbu_um)
            self.assertGreater(ir_em['peak_m2_density_ma_per_um'], 0)
            self.assertAlmostEqual(ir_em['peak_m2_density_ma_per_um'], ir_em['max_m2_current_ma'] / strap_width_um)
            for group, width in (('outer', .07), ('shared', .14)):
                self.assertEqual(ir_em['rails'][group]['rail_width_um'], width)
                self.assertGreater(ir_em['rails'][group]['max_m1_current_density_ma_per_um'], 0)
                self.assertGreater(ir_em['rails'][group]['max_via1_current_ma'], 0)
            self.assert_receipt(work, ir_em)

            controls = result['controls']
            self.assertEqual({name: case['reason'] for name, case in controls.items()}, {
                'missing_vertical_straps': 'ir_drop_exceeded',
                'overloaded_outer_rail_em': 'em_limit_exceeded',
                'missing_macro_edge_tap': 'PRJ.WELL.TAP.1',
                'unflipped_row_seam': 'rail_polarity_collision',
            })
            self.assertTrue(all(case['passed'] is False for case in controls.values()))
            stranded, overloaded = controls[flow.MISSING_STRAPS], controls[flow.OVERLOAD]
            self.assertEqual(stranded['strap_pairs'], 1)
            self.assertGreater(stranded['total_ir_drop_pct'], PROJECT_LIMITS['total_ir_drop_pct'])
            m1_metric = 'max_m1_current_density_ma_per_um'
            self.assertGreater(overloaded['rails']['outer'][m1_metric], PROJECT_LIMITS[m1_metric])
            self.assertGreater(overloaded['max_via1_current_ma'], PROJECT_LIMITS['max_via1_current_ma'])
            self.assertLessEqual(overloaded['total_ir_drop_pct'], PROJECT_LIMITS['total_ir_drop_pct'])
            self.assert_receipt(work/flow.MISSING_STRAPS, stranded)
            self.assert_receipt(work/flow.OVERLOAD, overloaded)
            self.assertGreater(controls[flow.MISSING_TAP]['markers'], 0)
            self.assertEqual(controls[flow.MISSING_TAP]['affected_rows'], [0, 1, 2, 3])
            self.assertEqual(controls[flow.UNFLIPPED]['seams'], [1, 2])
            self.assertEqual(controls[flow.UNFLIPPED]['lvs']['status'], 1)
            layout = json.loads((work/'row-placement.json').read_text(encoding='utf-8'))
            self.assertEqual([row['orientation'] for row in layout['rows']], ['R0', 'MX', 'R0', 'MX'])
            removed = json.loads((work/flow.MISSING_TAP/'row-placement.json').read_text(encoding='utf-8'))
            self.assert_single_tap_column_removed(layout, removed, plan.cells)

    def assert_single_tap_column_removed(self, layout, removed, cells):
        self.assertEqual(layout | {'rows': []}, removed | {'rows': []})
        edge = layout['macro_halo_dbu'][0]
        end = edge + cells[flow.TAP].width
        for nominal, control in zip(layout['rows'], removed['rows'], strict=True):
            with self.subTest(row=nominal['y_dbu']):
                self.assertEqual(nominal | {'placements': []}, control | {'placements': []})
                placed, changed = nominal['placements'], control['placements']
                self.assertEqual([entry for entry in placed if edge <= entry['x_dbu'] < end],
                                 [dict(master=flow.TAP, x_dbu=edge)])
                self.assertEqual(sum(entry['master'] == flow.TAP for entry in changed),
                                 sum(entry['master'] == flow.TAP for entry in placed) - 1)
                self.assertEqual([entry for entry in placed if not edge <= entry['x_dbu'] < end],
                                 [entry for entry in changed if not edge <= entry['x_dbu'] < end])
                x = edge
                for entry in changed:
                    if edge <= entry['x_dbu'] < end:
                        self.assertTrue(entry['master'].startswith('FILL_'))
                        self.assertEqual(entry['x_dbu'], x)
                        x += cells[entry['master']].width
                self.assertEqual(x, end)

    def assert_receipt(self, directory, result):
        path = directory/'ir-em-receipt.json'
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        receipt = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(receipt, result)
        self.assertEqual(receipt['limits_basis'], 'project value')
        self.assertEqual(receipt['limits'], PROJECT_LIMITS)
        self.assertIs(receipt['m2_gated'], False)
