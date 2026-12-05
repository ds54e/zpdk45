# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Geometry, scan stitching, and pinned native checks for utility cells."""
import sys

sys.dont_write_bytecode = True
from env.python_requirement import require_python
require_python()

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.digital.stdcells import architecture, gds, rail
from generators.digital.stdcells import generate as stdcells
from generators.klayout import netlist_ref
from generators.pcells.tapvia import Inputs, ROOT
from tools import v22_utility_cells as utility

PORTS = {
    'ANTENNA_X1': ('A', 'VDD', 'VSS'),
    'DECAP_X4': ('VDD', 'VSS'),
    'DECAP_X8': ('VDD', 'VSS'),
    'DLY1_X1': ('A', 'Y', 'VDD', 'VSS'),
    'ICG_X1': ('CK', 'E', 'TE', 'GCK', 'VDD', 'VSS'),
    'ICG_X2': ('CK', 'E', 'TE', 'GCK', 'VDD', 'VSS'),
}
PROFILES = ('full_140nm', 'mirrored_70nm')


class GeometryTests(unittest.TestCase):
    def test_grid_bounds_and_row_rail_profiles(self):
        inputs = Inputs()
        arch = architecture.load()
        site = arch['site_pitch_nm'] / inputs.dbu_nm
        height = arch['row_height_nm'] / inputs.dbu_nm
        m1 = inputs.layers['metal1']['gds_layer']
        via1 = inputs.layers['via1']['gds_layer']
        well_edges = {
            inputs.layers['pwell']['gds_layer']: (0, 520 / inputs.dbu_nm),
            inputs.layers['nwell']['gds_layer']: (995 / inputs.dbu_nm, height),
        }
        implants = {inputs.layers[layer]['gds_layer'] for layer in ('nimplant', 'pimplant')}
        cut_space = inputs.rule('VIA1.2')
        for profile in PROFILES:
            width = rail.profile_rail_width(profile)
            for name in PORTS:
                with self.subTest(profile=profile, cell=name):
                    cell = utility.build_utility_cell(name, rail_profile=profile)
                    self.assertEqual(cell.height, height)
                    self.assertEqual(cell.width % site, 0)
                    if name.startswith('DECAP'):
                        self.assertEqual(cell.width, site * int(name[-1]))
                        across_row = {r.layer for r in cell.rectangles if (r.x1, r.x2) == (0, cell.width)}
                        self.assertTrue(implants <= across_row)
                    for layer, edges in well_edges.items():
                        for side, boundary in (('x1', 0), ('x2', cell.width)):
                            self.assertEqual([(r.y1, r.y2) for r in cell.rectangles
                                              if r.layer == layer and getattr(r, side) == boundary], [edges])
                    for rect in cell.rectangles + cell.pins:
                        edges = rect.x1, rect.y1, rect.x2, rect.y2
                        self.assertTrue(all(isinstance(edge, int) and not edge % inputs.grid for edge in edges))
                        self.assertTrue(0 <= rect.x1 < rect.x2 <= cell.width)
                        self.assertTrue(0 <= rect.y1 < rect.y2 <= cell.height)
                        if rect.layer == via1:
                            seam_clearance = min(rect.y1, cell.height - rect.y2)
                            self.assertGreaterEqual(2 * seam_clearance, cut_space)
                    pins = [r for r in cell.pins if r.layer == m1 and r.x1 == 0]
                    self.assertEqual([(r.y1, r.y2) for r in pins], [(0, width), (height - width, height)])
                    for _, _, _, x, y in cell.labels:
                        self.assertEqual((x % inputs.grid, y % inputs.grid), (0, 0))
                    rebuilt = utility.build_utility_cell(name, rail_profile=profile)
                    self.assertEqual(gds.encode(cell), gds.encode(rebuilt))

    def test_cdl_ports_and_device_contracts(self):
        references = {}
        for name, ports in PORTS.items():
            with self.subTest(cell=name):
                full = utility.build_utility_cell(name)
                half = utility.build_utility_cell(name, rail_profile=PROFILES[1])
                self.assertEqual(full.cdl, half.cdl)
                self.assertEqual(full.ports, ports)
                self.assertEqual(full.cdl.splitlines()[0].split(), ['.subckt', name, *ports])
                spec, ignored = netlist_ref.parse(full.cdl, name)
                self.assertFalse(ignored)
                references[name] = spec['devices']

        antenna, = references['ANTENNA_X1']
        self.assertEqual(antenna['device'], 'dio_np')
        self.assertEqual(antenna['terminals'], {'A': 'VSS', 'K': 'A'})
        for name, expected_fingers in (('DECAP_X4', 3), ('DECAP_X8', 7)):
            devices = {dev['device']: dev for dev in references[name]}
            self.assertEqual(set(devices), {'nfet_core', 'pfet_core'})
            for device, bulk, gate in (('nfet_core', 'VSS', 'VDD'), ('pfet_core', 'VDD', 'VSS')):
                dev = devices[device]
                self.assertEqual(dev['terminals'], {'D': bulk, 'G': gate, 'S': bulk, 'B': bulk})
                self.assertEqual(dev['parameters']['NF'], expected_fingers)
        delay = references['DLY1_X1']
        self.assertEqual(len(delay), 8)
        inputs = Inputs()
        min_length = inputs.rule('POLY.1') * inputs.dbu_nm
        self.assertTrue(all(dev['parameters']['L'] > min_length for dev in delay))

        def output_widths(name):
            return {kind: sum(d['parameters']['W'] * d['parameters']['NF'] for d in references[name]
                              if d['device'] == kind and d['terminals']['D'] == 'GCK')
                    for kind in ('nfet_core', 'pfet_core')}

        x1 = output_widths('ICG_X1')
        self.assertTrue(all(width > 0 for width in x1.values()))
        self.assertEqual(output_widths('ICG_X2'), {kind: 2 * width for kind, width in x1.items()})

    def test_unknown_cell_and_profile_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'Unknown utility cell'):
            utility.build_utility_cell('INV_X1')
        with self.assertRaisesRegex(ValueError, 'Unknown rail profile'):
            utility.build_utility_cell('ANTENNA_X1', rail_profile='incorrect')


VERILOG = """module scan(SCAN_IN, SCAN_EN, SCAN_OUT, CLK, E, D0, D1, VSS);
input SCAN_IN, SCAN_EN, CLK, E, D0, D1, VSS;
output SCAN_OUT;
wire SCAN_OUT;
wire gated, intermediate_clk, link;
ICG_X2 second_gate (.CK(intermediate_clk), .E(E), .TE(SCAN_EN), .GCK(gated));
SDFF_X1 last (.D(D1), .SI(link), .SE(SCAN_EN), .CLK(gated), .Q(SCAN_OUT));
SDFF_X1 first (.D(D0), .SI(SCAN_IN), .SE(SCAN_EN), .CLK(gated), .Q(link));
ICG_X1 first_gate (CLK, E, SCAN_EN, intermediate_clk);
endmodule
"""

CDL = """* The instances are deliberately listed in reverse scan order.
.subckt scan scan_in scan_en scan_out clk e d0 d1 vdd vss
Xlast d1 link scan_en gated scan_out vdd vss sdff_x1
Xfirst d0 scan_in scan_en gated link vdd vss sdff_x1
Xgate clk e scan_en gated
+ vdd vss icg_x1
.ends scan
"""


class ScanTests(unittest.TestCase):
    def test_structural_verilog_chain_order(self):
        result = utility.verify_scan_chain(VERILOG)
        self.assertEqual(result, {'chain': ['first', 'last'], 'clock_gates': ['first_gate', 'second_gate']})
        self.assertEqual(utility.verify_scan_chain(VERILOG.replace('wire SCAN_OUT;', '/* comment */')), result)

    def test_positional_cdl_chain_order(self):
        self.assertEqual(utility.verify_scan_chain(CDL), {'chain': ['XFIRST', 'XLAST'], 'clock_gates': ['XGATE']})

    def test_required_scan_negative_controls(self):
        cases = (
            (VERILOG.replace('.SI(link)', '.SI()'), 'floating'),
            (VERILOG.replace('.TE(SCAN_EN)', '.TE(VSS)'), r'second_gate\.TE.*SCAN_EN'),
            (VERILOG.replace('CLK, E, SCAN_EN', 'CLK, E, VSS'), r'first_gate\.TE.*SCAN_EN'),
            (CDL.replace('Xlast d1 link', 'Xlast d1'), 'pin count'),
            (CDL.replace('Xgate clk e scan_en', 'Xgate clk e vss'), r'XGATE\.TE.*SCAN_EN'),
        )
        for bad, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(utility.ScanChainError, reason):
                utility.verify_scan_chain(bad)

    def test_refuses_unproven_connectivity(self):
        cases = (
            (VERILOG.replace('.SI(SCAN_IN)', '.SI(link)'), 'branches'),
            (VERILOG.replace('.SI(link)', '.SI(CLK)'), 'Broken scan chain'),
            (VERILOG.replace('.SE(SCAN_EN)', '.SE(VSS)'), r'\.SE.*SCAN_EN'),
            (VERILOG.replace('.Q(link)', '.Q(SCAN_OUT)'), 'conflicting driver'),
            (VERILOG.replace('CLK, E, SCAN_EN', 'gated, E, SCAN_EN'), 'Combinational feedback'),
            (VERILOG.replace('wire gated,', 'wire dangling, gated,').replace('.SI(link)', '.SI(dangling)'),
             'floats on dangling'),
            (VERILOG.replace('.SI(link)', '.SI(unbound)'), 'undeclared'),
            (VERILOG.replace('endmodule', 'assign SCAN_OUT = SCAN_IN;\nendmodule'), 'supported flat scan'),
            (CDL.replace('Xgate clk e', 'Xgate missing_clock e'), 'floats on MISSING_CLOCK'),
        )
        for bad, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(utility.ScanChainError, reason):
                utility.verify_scan_chain(bad)


class ReceiptTests(unittest.TestCase):
    def test_receipt_serialization_and_lvs_control_placement(self):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        physical = {'klayout': '0.30.7', 'profiles': {}}
        mismatch = {'match': False, 'message': 'LVS: mismatch'}
        electrical = {'ngspice': '44.2', 'cells': {}}
        shorted = {'refused': True, 'measurements': {'cap_f': 0.0}}
        with (TemporaryDirectory(prefix='utility-receipt-', dir=build) as temp,
              patch.object(utility, 'verify_utility_physical', return_value=physical | {'shorted_decap': mismatch}),
              patch.object(utility, 'verify_utility_electrical', return_value=electrical),
              patch.object(utility, '_verify_controls', return_value={'shorted_decap': shorted.copy()})):
            work = Path(temp) / 'utility-cells'
            expected = dict(schema_version=1, physical=physical, electrical=electrical,
                            scan={'chain': ['head', 'tail'], 'clock_gates': ['clock_gate']},
                            controls={'shorted_decap': shorted | {'lvs': mismatch}})
            self.assertEqual(utility.verify_utility(work), expected)
            self.assertEqual(json.loads((work / 'receipt.json').read_text(encoding='utf-8')), expected)


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'Fast mode runs without native EDA tools')
class LiveIntegrationTests(unittest.TestCase):
    def test_abutment_with_shipped_cells(self):
        import klayout.db as db

        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        neighbors = ('INV_X1', 'FILL_X1', 'NAND2_X1', 'SDFF_X1', 'BUF_X1', 'DFF_X1')
        with TemporaryDirectory(prefix='utility-abutment-', dir=build) as temp:
            work = Path(temp)
            native = utility._PhysicalChecks(work)
            for profile in PROFILES:
                with self.subTest(profile=profile):
                    case = work / profile
                    case.mkdir()
                    cells = {name: stdcells.build(name, rail_profile=profile) for name in neighbors}
                    cells.update({name: utility.build_utility_cell(name, rail_profile=profile) for name in PORTS})
                    layout = db.Layout()
                    for cell in cells.values():
                        path = case / f'{cell.name}.gds'
                        gds.write_gds(cell, path)
                        layout.read(str(path))
                    top = layout.create_cell('UTILITY_ABUTMENT')
                    for row, name in enumerate(PORTS):
                        x = 0
                        y = row * 2 * cells[name].height
                        # Place each utility cell on both sides of each shipped neighbor.
                        chain = [entry for neighbor in neighbors for entry in (neighbor, name)]
                        for entry in (*chain, neighbors[0]):
                            cell = cells[entry]
                            top.insert(db.CellInstArray(layout.cell(entry).cell_index(), db.Trans(x, y)))
                            x += cell.width
                    placement = case / 'rows.gds'
                    layout.write(str(placement))
                    result = native.drc(placement, case)
                    self.assertTrue(result['report_complete'])
                    self.assertEqual(result['non_density_errors'], 0, result['violations'])

    def test_mirrored_abutment_at_both_supply_rails(self):
        import klayout.db as db

        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        profile = 'mirrored_70nm'
        inv, tap = (stdcells.build(name, rail_profile=profile) for name in ('INV_X1', 'TAPCELL_X1'))
        utilities = [utility.build_utility_cell(name, rail_profile=profile) for name in PORTS]
        height = inv.height
        with TemporaryDirectory(prefix='utility-mirrored-abutment-', dir=build) as temp:
            work = Path(temp)
            native = utility._PhysicalChecks(work)
            layout = db.Layout()
            masters = {}
            for cell in (inv, tap, *utilities):
                path = work / f'{cell.name}.gds'
                gds.write_gds(cell, path)
                layout.read(str(path))
                masters[cell.name] = layout.cell(cell.name).cell_index()
            top = layout.create_cell('UTILITY_MIRRORED_ABUTMENT')
            # The MX row goes above for shared VDD and below for shared VSS.
            for supply, utility_y, mirrored_y in (('VDD', 0, 2 * height), ('VSS', height, height)):
                with self.subTest(supply=supply):
                    case = work / supply
                    case.mkdir()
                    x = 0
                    for cell in utilities:
                        top.insert(db.CellInstArray(masters[cell.name], db.Trans(x, utility_y)))
                        end = x + cell.width
                        while x < end:
                            top.insert(db.CellInstArray(masters[inv.name], db.Trans(db.Trans.M0, x, mirrored_y)))
                            x += inv.width
                            top.insert(db.CellInstArray(masters[tap.name], db.Trans(db.Trans.M0, x, mirrored_y)))
                            x += tap.width
                        x += 2 * inv.width
                    placement = case / 'rows.gds'
                    layout.write(str(placement))
                    result = native.drc(placement, case)
                    top.clear_insts()
                    self.assertTrue(result['report_complete'])
                    self.assertEqual(result['non_density_errors'], 0, result['violations'])

    def test_all_native_views_and_controls(self):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='utility-test-', dir=build) as temp:
            work = Path(temp) / 'utility-cells'
            with patch.object(utility.drc, 'report_complete', wraps=utility.drc.report_complete) as audited:
                result = utility.verify_utility(work)
            self.assertEqual(audited.call_count, 12)
            self.assertEqual(result, json.loads((work / 'receipt.json').read_text(encoding='utf-8')))
            self.assertEqual(set(result), {'schema_version', 'physical', 'electrical', 'scan', 'controls'})
            self.assertEqual(result['schema_version'], 1)
            self.assertEqual(result['scan'], {'chain': ['head', 'tail'], 'clock_gates': ['clock_gate']})

            physical = result['physical']
            self.assertRegex(physical['klayout'], r'^\d+\.\d+\.\d+$')
            self.assertEqual(set(physical['profiles']), set(PROFILES))
            for profile, cells in physical['profiles'].items():
                self.assertEqual(set(cells), PORTS.keys())
                for name, row in cells.items():
                    with self.subTest(profile=profile, cell=name):
                        case = work / 'physical' / profile / name
                        self.assertTrue((case / (name + '.gds')).stat().st_size)
                        self.assertTrue((case / (name + '.cdl')).stat().st_size)
                        self.assertTrue((case / 'drc.lyrdb').stat().st_size)
                        self.assertTrue((case / 'lvs.lvsdb').stat().st_size)
                        self.assertIs(row['drc']['report_complete'], True)
                        self.assertEqual(row['drc']['non_density_errors'], 0)
                        self.assertIs(row['lvs']['match'], True)
                        self.assertIn('LVS: match', row['lvs']['message'])

            electrical = result['electrical']
            self.assertEqual({key: value for key, value in electrical.items() if key != 'cells'},
                             dict(ngspice='44.2', corner='tt', supply_v=1.0, temperature_c=27,
                                  cap_frequency_hz=100_000_000, icg_load_ff=8, delay_load_ff=4))
            cells = electrical['cells']
            self.assertEqual(set(cells), PORTS.keys())
            diode_deck = (work / 'electrical' / 'ANTENNA_X1' / 'bench.cir').read_text(encoding='ascii')
            self.assertIn(f'.lib "{ROOT / "models/lib/zpdk45_passive.lib"}" typ', diode_deck.splitlines())
            self.assertNotIn('.subckt dio_np ', diode_deck.lower())
            junction = cells['ANTENNA_X1']
            self.assertLess(junction['reverse_at_1v_a'], 1e-9)
            self.assertGreater(junction['forward_at_minus_0p7v_a'], 1e-5)
            x4, x8 = (cells[name] for name in ('DECAP_X4', 'DECAP_X8'))
            self.assertGreater(x4['cap_f'], 0)
            self.assertGreater(x8['cap_f'], 1.8 * x4['cap_f'])
            for row in (x4, x8):
                self.assertLess(row['leakage_a'], 1e-5)
            delay = cells['DLY1_X1']
            for edge in ('rise', 'fall'):
                self.assertGreater(delay[f'{edge}_delay_ps'], max(100, 3 * delay[f'inv_on_input_{edge}_ps']))
            icg1, icg2 = (cells[name] for name in ('ICG_X1', 'ICG_X2'))
            for row in (icg1, icg2):
                self.assertLess(max(row['cycle_1_max_v'], row['cycle_2_max_v']), 0.05)
                self.assertGreater(min(row['cycle_3_min_v'], row['cycle_4_min_v']), 0.95)
                self.assertEqual(len(row['gck_rise_50_ns']), 2)
                self.assertEqual(len(row['gck_fall_50_ns']), 2)
            for edge in ('rise', 'fall'):
                self.assertLess(icg2[f'{edge}_transition_ps'], icg1[f'{edge}_transition_ps'])

            controls = result['controls']
            self.assertEqual(set(controls),
                             {'ungated_and_icg', 'shorted_decap', 'broken_scan_chain', 'missing_icg_te'})
            self.assertTrue(all(control['refused'] is True and control['reason'] for control in controls.values()))
            self.assertGreater(controls['ungated_and_icg']['measurements']['cycle_2_max_v'], 0.5)
            shorted = controls['shorted_decap']
            self.assertLess(abs(shorted['measurements']['cap_f']), x4['cap_f'] / 10)
            self.assertIs(shorted['lvs']['match'], False)
            self.assertIn('LVS: mismatch', shorted['lvs']['message'])
