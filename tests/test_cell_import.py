# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Complete installed inventory, contract range guards and checker controls."""
from dataclasses import replace
from fractions import Fraction
from functools import cache
import itertools
import os
from pathlib import Path
import random
import re
import tempfile
import unittest
from unittest.mock import patch

from generators.digital.liberty.config import FINAL_CELLS
from generators.digital.stdcells import generate as cell_generator
from generators.digital.stdcells import rail
from generators.digital.stdcells.generate import ALL_NAMES, abut, build, cdl, topology
from generators.digital.stdcells.install import VERILOG_VIEW, install
from generators.digital.stdcells.rail import rail_width, via_rectangles, check_crossing
from generators.digital.stdcells.lef import generate as cell_lef
from generators.digital.techlef.generate import generate as tech_lef
from generators.pcells.tapvia import Inputs
from generators.klayout.netlist_ref import parse
from checks.cells.fixtures import row, swapped_input, three_fingers, moved_pin
from checks.cells.oracle import check_lef
from checks.techlef.check import mutations
from checks.techlef.oracle import check_lef as check_tech
from tests import test_stdcells


class CellImportTests(unittest.TestCase):
    def test_install_all_views_and_combined_library(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = install(root)
            self.assertEqual(ALL_NAMES, FINAL_CELLS)
            for view in ('gds','lef','cdl'):
                expected = set(ALL_NAMES) | ({'zpdk45_std'} if view!='gds' else set())
                self.assertEqual({p.stem for p in (library/view).glob('*.'+view)},expected)
            cells = tuple(build(n) for n in ALL_NAMES)
            check_lef((library/'lef/zpdk45_std.lef').read_text(),cells)
            self.assertEqual((library/'cdl/zpdk45_std.cdl').read_text(),''.join(cdl(c) for c in cells))
            self.assertEqual(list(library.rglob('*.v')), [library/VERILOG_VIEW])
            self.assertCountEqual(re.findall(r'^module (\w+)\(', (library/VERILOG_VIEW).read_text(), re.M),
                                  ALL_NAMES)
            check_tech((root/'libs.tech/lef/zpdk45.tech.lef').read_text())

    def test_all_cell_corners_random_contracts_and_refusals(self):
        rng = random.Random(45012)
        points = set(itertools.product((115,250),repeat=2)) | {(200,200)}
        points |= {(rng.randrange(46,101)*2.5,rng.randrange(46,101)*2.5) for _ in range(3)}
        i = Inputs()
        geometry = test_stdcells.StdCells()
        routing_layers = test_stdcells.architecture.load()['routing_layers']
        self.enterContext(patch.object(cell_generator, 'load', cache(cell_generator.load)))
        self.enterContext(patch.object(rail, 'rail_width', cache(rail.rail_width)))

        @cache
        def parameters(model, width, length):
            return i.parameters(model, dict(W=width, L=length, NF=1, M=1))[1]

        for name in ALL_NAMES:
            for wn,wp in sorted(points):
                cell = build(name,Wn=wn,Wp=wp)
                test_stdcells.assert_device_structure(self, cell, inputs=i)
                geometry.assert_implant_contact_clearance(cell, inputs=i)
                geometry.assert_field_poly_clearance(cell, inputs=i)
                geometry.assert_cell_routing_layers(cell, inputs=i, routing_layers=routing_layers)
                spec, ignored = parse(cdl(cell),name)
                self.assertEqual(ignored,[])
                self.assertEqual(len(spec['devices']),len(cell.devices))
                for identity,model,d,g,s,b,w,length in cell.devices:
                    params = parameters(model, w, length)
                    self.assertEqual(params['W']*i.dbu_nm, Fraction(str(w)))
                    self.assertEqual(params['L']*i.dbu_nm, Fraction(str(length)))
                for r in cell.rectangles+cell.pins:
                    self.assertTrue(0<=r.x1<r.x2<=cell.width and 0<=r.y1<r.y2<=cell.height)
                    self.assertTrue(all(v%i.grid==0 for v in (r.x1,r.y1,r.x2,r.y2)))
            for key in ('Wn','Wp'):
                for bad in (87.5,112.5,252.5,20002.5,116,True,float('nan'),float('inf')):
                    with self.assertRaises(ValueError):build(name,**{key:bad})
            for length in (47.5,52.5,51,True):
                with self.assertRaises(ValueError):build(name,L=length)
            for pitch in (187.5,192.5,190.1,True):
                with self.assertRaises(ValueError):build(name,pitch=pitch)

    def test_rails_derive_from_vias_and_reject_small_crossings(self):
        i = Inputs();text = tech_lef();width = rail_width(lef=text)
        rects = via_rectangles(text)
        strap = max((b[2]-b[0])*1000/i.dbu_nm for _,_,b in rects)
        check_crossing(width,strap,text)
        self.assertEqual(width*i.dbu_nm,140)
        for name in ALL_NAMES:
            with self.assertRaises(ValueError):build(name,rail=width-i.grid)
        with self.assertRaises(ValueError):check_crossing(width,i.grid,text)
        with self.assertRaises(ValueError):rail_width(lef=re.sub(r'^VIA VIA2_[HV]\n.*?^END VIA2_[HV]\n','',text,flags=re.M|re.S))

    def test_rails_require_one_rectangle_per_via_layer(self):
        i = Inputs()
        lef = tech_lef()
        width = rail_width(lef=lef)
        strap = max((box[2]-box[0])*1000/i.dbu_nm for _, _, box in via_rectangles(lef))
        start = lef.index('\nVIA VIA1_H\n')
        end = lef.index('\nEND VIA1_H\n', start)

        def replace_rect(layer, replacement):
            pattern = re.compile(rf'^  LAYER {layer} ;\n(    RECT .* ;)$', re.M)
            rect = pattern.search(lef, start, end)
            self.assertIsNotNone(rect)
            return lef[:rect.start(1)] + rect.expand(replacement) + lef[rect.end(1):]

        larger = '    RECT -0.200 -0.200 0.200 0.200 ;'
        for layer, replacement in (('metal1', r'\1' + '\n' + larger), ('via1', r'\1\n\1')):
            broken = replace_rect(layer, replacement)
            diagnostic = rf'VIA1_H/{layer}\b'
            with self.subTest(layer=layer, check='technology LEF'), self.assertRaises(AssertionError):
                check_tech(broken)
            with self.subTest(layer=layer, check='rail width'), self.assertRaisesRegex(ValueError, diagnostic):
                rail_width(lef=broken)
            with self.subTest(layer=layer, check='crossing'), self.assertRaisesRegex(ValueError, diagnostic):
                check_crossing(width, strap, broken)

        self.assertEqual(rail_width(lef=replace_rect('metal1', larger))*i.dbu_nm, 400)
        with self.assertRaisesRegex(ValueError, r'off GRID\.1'):
            rail_width(lef=replace_rect('metal1', '    RECT -0.201 -0.200 0.201 0.200 ;'))
        with self.assertRaisesRegex(ValueError, 'Invalid centred stack VIA RECT'):
            rail_width(lef=replace_rect('metal1', '    RECT -0.200 -0.200 0.200 0.205 ;'))
        with self.assertRaisesRegex(ValueError, 'Incomplete stack VIA layers'):
            rail_width(lef=replace_rect('metal1', ''))

    def test_rails_reject_invalid_via_statements(self):
        lef = tech_lef()
        block = re.search(r'^VIA VIA1_H\n(.*?)^END VIA1_H$', lef, re.M | re.S)
        self.assertIsNotNone(block)
        body = block.group(1)
        repeated_layer = re.sub(r'(^  LAYER via1 ;\n    RECT .* ;\n)',
                                r'\1\1', body, count=1, flags=re.M)
        property_line = '  PROPERTY x 1 ;\n' + body
        polygon = body.replace('  LAYER metal1 ;\n', '  LAYER metal1 ;\n'
                               '    POLYGON -0.200 -0.200 0.200 -0.200 0.200 0.200 -0.200 0.200 ;\n', 1)

        for statement, broken_body, diagnostic in (
            ('repeated LAYER', repeated_layer, r'^Duplicate stack VIA layer VIA1_H/via1$'),
            ('PROPERTY', property_line, r'^Invalid stack VIA statement in VIA1_H: PROPERTY x 1 ;$'),
            ('POLYGON', polygon, r'^Invalid stack VIA statement in VIA1_H/metal1: POLYGON\b'),
        ):
            with self.subTest(statement=statement):
                self.assertNotEqual(broken_body, body)
                broken = lef[:block.start(1)] + broken_body + lef[block.end(1):]
                with self.assertRaisesRegex(ValueError, diagnostic):
                    rail_width(lef=broken)

    def test_structure_checker_detects_gate_and_implant_controls(self):
        i = Inputs()
        cell = build('INV_X1')
        test_stdcells.assert_device_structure(self,cell)
        gate = next(r for r in cell.rectangles if r.layer == i.layers['poly']['gds_layer'])
        broken = replace(cell,rectangles=tuple(r for r in cell.rectangles if r is not gate))
        with self.assertRaises(AssertionError):
            test_stdcells.assert_device_structure(self,broken)
        implant = next(r for r in cell.rectangles if r.layer == i.layers['nimplant']['gds_layer'])
        broken = replace(cell,rectangles=tuple(r for r in cell.rectangles if r is not implant))
        with self.assertRaises(AssertionError):
            test_stdcells.assert_device_structure(self,broken)

    def test_limits_derive_tap_distance_and_explain_match_scope(self):
        from models.fit.limits import liberty_lines, render
        i = Inputs()
        text = render()
        distance = i.rule('PRJ.WELL.TAP.1')*i.dbu_nm/1000
        self.assertIn(f'within {float(distance):g} µm',text)
        self.assertIn('PRJ.WELL.TAP.1 (a project value)',text)
        self.assertIn('no body contacts',text)
        self.assertIn('rail-only matches establish supply nets only',text)
        original = Inputs.rule
        def changed(instance,key):
            value = original(instance,key)
            return value/2 if key == 'PRJ.WELL.TAP.1' else value
        # Recompute the hypothetical tap rule for the limits under test.
        # The published Liberty sample still uses the released cell geometry.
        published_liberty = liberty_lines()
        with (patch.object(Inputs, 'rule', changed),
              patch('generators.digital.stdcells.architecture.load', test_stdcells.architecture.derive),
              patch('models.fit.limits.liberty_lines', return_value=published_liberty)):
            self.assertIn(f'within {float(distance/2):g} µm',render())

    def test_native_counts_use_devices_and_clean_density_only(self):
        from checks.cells.check import count_completed
        counts = dict(LVS_cells_with_devices_matched=0, LVS_rail_only_cells_matched=0,
                      controls_detected=0, DRC_clean=0, rows_DRC_clean=0, density_warnings=0)
        # The same cell name changes category when its device list changes.
        cell = build('INV_X1')
        cells = {'fixture':cell}
        record = dict(identity='fixture',kind='lvs',control=False,density_warnings=0)
        count_completed(counts,record,cells)
        cells['fixture'] = replace(cell,devices=())
        count_completed(counts,record,cells)
        self.assertEqual((counts['LVS_cells_with_devices_matched'],counts['LVS_rail_only_cells_matched']),(1,1))
        for identity,control,warnings in [('fixture',False,5),('ROW_normal',False,7),('broken',True,9)]:
            count_completed(counts,dict(identity=identity,kind='drc',control=control,
                                        density_warnings=warnings),cells)
        self.assertEqual(counts['density_warnings'],12)
        self.assertEqual((counts['DRC_clean'],counts['rows_DRC_clean'],counts['controls_detected']),(1,1,1))

    def test_rows_and_faults(self):
        r0, mx = row('normal'), row('mirrored')
        self.assertEqual(r0.width,sum((abut(build(n)) if n!='TAPCELL_X1' else build(n)).width for n in ALL_NAMES))
        self.assertEqual(mx.rectangles,tuple(replace(r,y1=r0.height-r.y2,y2=r0.height-r.y1) for r in r0.rectangles))
        with self.assertRaises(ValueError):row('unknown')
        self.assertEqual(len(three_fingers().devices),6)
        self.assertEqual(len(build('INV_X4').devices),8)
        self.assertNotEqual(parse(swapped_input(),'AOI211_X1'),parse(cdl(build('AOI211_X1')),'AOI211_X1'))
        cell = build('INV_X1')
        good = cell_lef((cell,));check_lef(good,(cell,))
        with self.assertRaises(AssertionError):check_lef(moved_pin(good),(cell,))
        for broken in mutations(tech_lef()).values():
            with self.assertRaises(AssertionError):check_tech(broken)
