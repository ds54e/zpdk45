# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify Euler pin access, platform utility abstracts and Liberty PEX scope."""
from fractions import Fraction
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import klayout.db as db

from generators.digital.liberty import bench, config
from generators.digital.liberty.characterize import release as liberty_release
from generators.digital.liberty.run import Simulator
from generators.digital.platform import routing
from generators.digital.rcx import geometry
from generators.digital.stdcells import euler_v2 as euler, gds, generate, lef, rail
from generators.klayout.manifest import executable
from generators.klayout.pdk import install_release_assets
from generators.pcells.tapvia import Inputs, ROOT
from tools import utility_cells


def lef_masks(block, scale):
    records = []
    for line in block.splitlines():
        words = line.split()
        if words and words[0] == 'LAYER':
            layer = words[1]
        elif words and words[0] == 'RECT':
            records.append((layer, *(int(Fraction(value) * scale) for value in words[1:-1])))
    return records


class LibertyContractTests(unittest.TestCase):
    def test_shipped_final_receipt_requires_exact_compatible_sources(self):
        directory = ROOT / 'liberty'
        receipt = liberty_release.published_final(directory)
        self.assertEqual(liberty_release.verify_final(directory, receipt), receipt)
        for source in ('config.py', 'characterize/release.py', 'characterize/shipped_inputs.py'):
            inputs = liberty_release.common_inputs('final')
            inputs['files']['generators/digital/liberty/' + source] = '0' * 64
            with self.subTest(source=source), patch.object(liberty_release, 'common_inputs', return_value=inputs):
                with self.assertRaisesRegex(ValueError, 'Final release inputs or selection changed'):
                    liberty_release.verify_final(directory, receipt)

    def test_full_adder_contract(self):
        spec = config._contract('FA_X1')
        self.assertEqual(spec['inputs'], ['A', 'B', 'CI'])
        self.assertEqual(spec['output'], ('S', 'CO'))
        self.assertEqual(set(spec['function']), {'S', 'CO'})
        self.assertEqual({(arc['target'], arc['source']) for arc in spec['arcs']},
                         {(target, pin) for target in spec['output'] for pin in spec['inputs']})
        for arc in spec['arcs']:
            with self.subTest(target=arc['target'], source=arc['source'], side=arc['side']):
                ones = sum(arc['side'].values())
                self.assertEqual(arc['positive'], arc['target'] == 'CO' or ones % 2 == 0)
                if arc['target'] == 'CO':
                    self.assertEqual(ones, 1)

    def test_resettable_scan_and_clock_buffer_contracts(self):
        scan = config._contract('SDFFR_X1')
        self.assertEqual(scan['inputs'], ['D', 'SI', 'SE', 'CLK', 'RN'])
        self.assertEqual(scan['output'], 'Q')
        self.assertEqual(scan['scan'], ['D', 'SI', 'SE'])
        self.assertEqual(scan['clear'], '!RN')
        self.assertEqual({arc['timing'] for arc in scan['measurements']},
                         {'rising_edge', 'setup_rising', 'hold_rising',
                          'clear', 'recovery_rising', 'removal_rising'})
        for arc in scan['measurements']:
            if arc['measurement'] in ('clock', 'capture'):
                self.assertEqual(config.scan_stimulus(scan, arc)[1]['RN'], 1)
        buf = config._contract('CLKBUF_X4')
        self.assertEqual((buf['inputs'], buf['output'], buf['function']), (['A'], 'Y', '(A)'))
        self.assertTrue(buf['arcs'][0]['positive'])

    def test_manifest_projects_diffusion_geometry_starting_at_release_6(self):
        path = Path('liberty/v40/assembly_manifest.json')
        baseline = (ROOT / path).read_bytes()
        out = Path(self.enterContext(TemporaryDirectory()))
        install_release_assets(out, selected=(6, 0))
        record = json.loads((out / path).read_bytes())
        self.assertEqual(record['cell_netlist_parasitics'], 'euler_v2_diffusion_geometry_cdl')
        ownership = record['parasitic_ownership']
        self.assertEqual(ownership['mos_diffusion_geometry_in_liberty'], ['AS', 'AD', 'PS', 'PD'])
        self.assertIs(ownership['private_internal_cell_wire_capacitance_in_liberty'], False)
        self.assertEqual(ownership['private_internal_cell_wire_capacitance_deferred_until_release'], '7.0')
        self.assertIs(ownership['route_external_in_spef'], True)
        self.assertNotIn('cell_internal_pex_in_liberty', ownership)
        original = json.loads(baseline)
        self.assertEqual({**record, 'parasitic_ownership': original['parasitic_ownership']}, original)
        for selected in ((4, 0), (4, 5), (5, 0), (5, 5)):
            with self.subTest(selected=selected):
                install_release_assets(out, selected=selected)
                self.assertEqual((out / path).read_bytes(), baseline)

    def test_private_wire_capacitance_increases_and2_delay(self):
        name = 'AND2_X1'
        placed = euler.place(name)
        raw = euler.cdl_text(name, placed.columns, placed.centers, kit_version=(6, 0))
        transistors = [line.split() for line in raw.splitlines() if line.startswith('M')]
        self.assertTrue(any('Z' in terminals[1:4] for terminals in transistors))
        self.assertNotIn('Z', euler.source_cell(name).ports)
        self.assertTrue(all(line.startswith(('M', '*', '.subckt ', '.ends ')) for line in raw.splitlines()))
        work = Path(self.enterContext(TemporaryDirectory()))
        specs = config.contracts((name,))
        sim = Simulator(work, specs, 'tt', executable('ngspice'))
        arc = next(arc for arc in specs[name]['arcs'] if arc['source'] == 'A')
        deck = bench.logic_deck(name, arc, True, 40, 4, specs)
        cdl = work / (name + '.cdl')
        cdl.write_text(config.corner_cdl(raw, 'tt'))
        base = sim.timing(deck, True, label='diffusion')
        # Plant a 1 fF capacitor on the private NAND-to-inverter connection.
        cdl.write_text(config.corner_cdl(raw.replace('.ends ', 'Cprivate Z VSS 1f\n.ends '), 'tt'))
        slower = sim.timing(deck, True, label='private-wire')
        self.assertGreater(slower['delay'], base['delay'])


class PhysicalContractTests(unittest.TestCase):
    def test_euler_tap_and_filler_site(self):
        for name in ('TAPCELL_X1', *euler.FILLERS):
            with self.subTest(name=name):
                abstract = euler.lef_text(euler.utility_cell(name), {}, {})
                self.assertIn('SITE mirrored_70nm\n  CLASS CORE ;\n  SYMMETRY X Y ;', abstract)
                self.assertIn('  SITE mirrored_70nm ;', abstract)
                kind = 'WELLTAP' if name == 'TAPCELL_X1' else 'SPACER'
                self.assertIn(f'MACRO {name}\n  CLASS CORE {kind} ;', abstract)
                self.assertEqual(set(geometry.lef_ports(abstract)[name]), {'VDD', 'VSS'})

    def placed_inverter(self, cell):
        work = Path(self.enterContext(TemporaryDirectory()))
        path = work / 'inverter.gds'
        gds.write_gds(cell, path)
        layout = db.Layout()
        layout.read(str(path))
        master = layout.cell(cell.name)
        top = layout.create_cell('top')
        transform = geometry.cell_transform(db, 'MX', 380, 5600)
        top.insert(db.CellInstArray(master.cell_index(), transform))
        return layout, master, top, transform

    def test_transformed_metal2_pin_and_foreign_master_contact(self):
        cell = euler.place('INV_X1').cell
        pins, masks, _ = euler.audit_geometry(cell)
        inputs = Inputs()
        layout, master, top, transform = self.placed_inverter(cell)
        nets, regions = {}, {}
        for pin, bounds in pins.items():
            layer = euler.pin_layer(pin)
            use = {'VDD': ('pg', 'B'), 'VSS': ('pg', 'B'), 'Y': ('signal', 'O')}
            kind, direction = use.get(pin, ('signal', 'I'))
            access = db.Box(*bounds).transformed(transform)
            records = [(layer, access.left, access.bottom, access.right, access.top)]
            nets[pin] = geometry.Net(kind, pins={'u0/' + pin: (direction, records)})
            regions[pin] = geometry.mask_regions(records, db)
        route = geometry.Route('top', int(1000 / inputs.dbu_nm), {'u0': (cell.name, 'MX', 380, 5600)}, nets)

        def verify(metal):
            geometry.verify_accesses(layout, top, {cell.name: master}, inputs.layers, route, metal, db)

        self.assertEqual(set(regions['A']), {'metal2'})
        verify(regions)
        for layer in ('metal1', 'metal2'):
            drawing = geometry.mask_regions([(layer, *box) for box in masks[layer]], db)[layer]
            if layer == 'metal2':
                owned = drawing.interacting(db.Region(db.Box(*pins['A'])))
                verify({**regions, 'A': {layer: owned.transformed(transform)}})
                drawing -= owned
            for name, bounds in pins.items():
                if euler.pin_layer(name) == layer:
                    drawing -= db.Region(db.Box(*bounds))
            self.assertFalse(drawing.is_empty())
            wrong = {**regions['A'], layer: drawing.transformed(transform) + regions['A'].get(layer, db.Region())}
            with self.subTest(layer=layer), self.assertRaisesRegex(ValueError, 'unowned master metal.*' + layer):
                verify({**regions, 'A': wrong})

        metal2 = inputs.layers['metal2']
        markers = master.shapes(layout.find_layer(metal2['gds_layer'], metal2['purposes']['pin']))
        marker = next(shape for shape in markers.each() if shape.box == db.Box(*pins['A']))
        marker.delete()
        with self.assertRaisesRegex(ValueError, 'GDS pin: u0/A'):
            verify(regions)

    def test_transformed_legacy_metal1_pin_requires_full_component(self):
        cell = generate.build('INV_X1')
        inputs = Inputs()
        scale = int(1000 / inputs.dbu_nm)
        layout, master, top, transform = self.placed_inverter(cell)
        pin = re.search(r'(?ms)^  PIN Y\n(.*?)^  END Y$', lef.generate((cell,)))[1]
        records = []
        for layer, *bounds in lef_masks(pin, scale):
            access = db.Box(*bounds).transformed(transform)
            records.append((layer, access.left, access.bottom, access.right, access.top))
        net = geometry.Net('signal', pins={'u0/Y': ('O', records)})
        route = geometry.Route('top', scale, {'u0': (cell.name, 'MX', 380, 5600)}, {'Y': net})

        def verify(accesses):
            regions = {'Y': geometry.mask_regions(accesses, db)}
            geometry.verify_accesses(layout, top, {cell.name: master}, inputs.layers, route, regions, db)

        verify(records)
        metal1 = inputs.layers['metal1']
        markers = master.shapes(layout.find_layer(metal1['gds_layer'], metal1['purposes']['pin']))
        point, = [db.Point(x, y) for _, _, label, x, y in cell.labels if label == 'Y']
        marker, = [shape.box.transformed(transform) for shape in markers.each() if shape.box.contains(point)]
        truncated = [('metal1', marker.left, marker.bottom, marker.right, marker.top)]
        net.pins['u0/Y'] = ('O', truncated)
        with self.assertRaisesRegex(ValueError, '^Transformed LEF and GDS access differ: u0/Y$'):
            verify(truncated)

    def test_utility_cell_abstracts_match_gds_and_fit_platform(self):
        inputs = Inputs()
        scale = 1000 / inputs.dbu_nm
        layers = ('metal1', 'metal2', 'metal3')
        scripts = routing.scripts('typical.lib')
        width, pitch, gap, offset = (int(Fraction(value) * scale) for value in re.search(
            r'-layer metal3 -width (\S+) -pitch (\S+) -spacing (\S+) -offset (\S+)',
            scripts['pdn.tcl']).groups())
        tap_limit = int(re.search(r'\$width > (\d+)', scripts['tapcell.tcl'])[1])
        work = Path(self.enterContext(TemporaryDirectory()))
        for profile in rail.RAIL_PROFILES:
            for name in utility_cells.CELL_NAMES:
                with self.subTest(profile=profile, name=name):
                    cell = utility_cells.build_utility_cell(name, rail_profile=profile)
                    layout, _ = utility_cells.write_utility_cell(cell, work / profile)
                    text = layout.with_suffix('.lef').read_text()
                    pin_blocks = re.findall(r'(?ms)^  PIN (\w+)\n(.*?)^  END \1$', text)
                    self.assertEqual([pin for pin, _ in pin_blocks], list(cell.ports))
                    pins = [record for _, block in pin_blocks for record in lef_masks(block, scale)]
                    self.assertIn('  OBS\n', text)
                    obstacles = lef_masks(text.split('  OBS\n')[1], scale)
                    for layer in layers:
                        info = inputs.layers[layer]
                        number = info['gds_layer']
                        p = info['purposes']
                        drawn = db.Region()
                        for rect in cell.rectangles:
                            if (rect.layer, rect.datatype) == (number, p['drawing']):
                                drawn.insert(db.Box(rect.x1, rect.y1, rect.x2, rect.y2))
                        pin_boxes = sorted((rect.x1, rect.y1, rect.x2, rect.y2) for rect in cell.pins
                                           if (rect.layer, rect.datatype) == (number, p['pin']))
                        self.assertEqual(sorted(coords for l, *coords in pins if l == layer),
                                         [list(box) for box in pin_boxes])
                        ports = geometry.mask_regions(pins, db).get(layer, db.Region())
                        obs = geometry.mask_regions(obstacles, db).get(layer, db.Region())
                        self.assertTrue((ports & obs).is_empty())
                        self.assertTrue(((ports + obs) ^ drawn).is_empty())
                    if name in utility_cells.ICGS:
                        spacing = inputs.rule('METAL3.2')
                        buses = [(low, high) for layer, _, low, _, high in pins + obstacles if layer == 'metal3']
                        for row_y in range(0, pitch, cell.height):
                            for mirror in (False, True):
                                bounds = [(cell.height - high, cell.height - low)
                                          for low, high in buses] if mirror else buses
                                for center in (offset, offset + width + gap):
                                    stripe_low, stripe_high = center - width // 2, center + width // 2
                                    # Edge contact has zero clearance.
                                    clearance = min(max(row_y + low - stripe_high, stripe_low - row_y - high)
                                                    for low, high in bounds)
                                    with self.subTest(row_y=row_y, mirror=mirror, center=center):
                                        self.assertGreaterEqual(clearance, spacing)
                        self.assertLessEqual(cell.width, tap_limit)
