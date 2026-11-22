# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast contracts for fill coverage and deterministic generated gate diagnostics."""
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

from checks.fill.check import wide_clearance
from generators.klayout import lvs


class WideWireTests(unittest.TestCase):
    def test_wide_fixture_aligns_every_wire_with_fill_pitch(self):
        from checks.fill import fixtures
        from generators.fill import FillEngine
        from generators.pcells.tapvia import Inputs
        i=Inputs();engine=FillEngine()
        with patch.object(fixtures,'write_gds') as write:
            fixtures.wide('fixture.gds')
        shapes=write.call_args.args[0].rectangles
        boundary=next(r for r in shapes if r.layer==i.layers['text']['gds_layer'])
        def nm(rect):
            return [float(v*i.dbu_nm) for v in (rect.x1,rect.y1,rect.x2,rect.y2)]
        for layer in i.layers.values():
            if 'fill' not in layer['purposes']:continue
            wire=next(r for r in shapes if r.layer==layer['gds_layer'])
            ranges=engine.parameter_ranges(layer['name'])
            tile,gap=ranges['tile_nm'][1],ranges['gap_nm'][0]
            self.assertGreater((wire.x2-wire.x1)*i.dbu_nm,tile)
            self.assertEqual((wire.x2*i.dbu_nm+gap) % (tile+gap),0,layer['name'])
            self.assertTrue(all(w['below_minimum'] for w in engine.density(layer['name'],[nm(wire)],nm(boundary))),layer['name'])

    def test_every_drawn_metal_requires_fill_at_base_spacing(self):
        doc=lvs.load_tech()
        metals=[layer for layer in doc['layers.json']['layers'] if 'fill' in layer['purposes']]
        bases={layer['name']:next(r['value'] for r in doc['rules.json']['rules']
               if r['id']==layer['name'].upper()+'.2') for layer in metals}
        boxes={}
        def shape(left,bottom,right,top):
            return SimpleNamespace(bbox=lambda:SimpleNamespace(left=left,bottom=bottom,right=right,top=top))
        for layer in metals:
            number=layer['gds_layer'];purposes=layer['purposes']
            boxes[number,purposes['drawing']]=[shape(0,0,1000,10000)]
            boxes[number,purposes['fill']]=[shape(1000+bases[layer['name']],0,2000,100)]
        cell=SimpleNamespace(begin_shapes_rec=lambda pair:boxes[pair],
                             shapes=lambda pair:SimpleNamespace(each=lambda:iter(boxes[pair])))
        layout=SimpleNamespace(read=lambda path:None,dbu=.001,top_cell=lambda:cell,layer=lambda *pair:pair)
        db=SimpleNamespace(Layout=lambda:layout,Region=lambda shapes:SimpleNamespace(
            is_empty=lambda:not shapes,bbox=lambda:shapes[0].bbox()))
        with patch.dict(sys.modules,{'klayout':SimpleNamespace(db=db),'klayout.db':db}):
            self.assertEqual(wide_clearance('fixture.gds',doc),bases)
            for layer in metals:
                pair=layer['gds_layer'],layer['purposes']['fill']
                previous=boxes[pair];boxes[pair]=[]
                with self.subTest(layer=layer['name']),self.assertRaisesRegex(AssertionError,layer['name']+': No fill'):
                    wide_clearance('fixture.gds',doc)
                boxes[pair]=previous
            # Layers with no drawn wire have no wide-wire precondition.
            absent=metals[-1];boxes[absent['gds_layer'],absent['purposes']['drawing']]=[]
            self.assertEqual(wide_clearance('fixture.gds',doc),{k:v for k,v in bases.items() if k!=absent['name']})


class GateDiagnosticTests(unittest.TestCase):
    """Inspect emitted Ruby predicates/order without requiring an EDA tool."""
    def setUp(self):
        self.block=lvs.MOS_RUNTIME.split('      well_names =',1)[1].split('      raise "MISSING_VTG"',1)[0]

    def test_well_diagnostics_precede_implant_diagnostics(self):
        self.assertIn('raise "GATE_OUTSIDE_WELL" if covered_wells.empty?',self.block)
        self.assertIn('raise "AMBIGUOUS_WELL" unless covered_wells.size == 1',self.block)
        partial='raise "AMBIGUOUS_WELL" if other_wells.any? { |well| overlaps.call(region, materials.fetch(well)) }'
        self.assertIn('other_wells = well_names - covered_wells',self.block)
        self.assertIn(partial,self.block)
        self.assertLess(self.block.index(partial),self.block.index('raise "BOTH_IMPLANTS"'))

    def test_both_implants_checks_all_unique_materials(self):
        self.assertIn('flat_map { |v| [v[:implant], v[:opposite_implant]] }.uniq.sort',self.block)
        self.assertIn('touched_implants = implant_names.select { |implant| overlaps.call(region, materials.fetch(implant)) }',self.block)
        self.assertIn('raise "BOTH_IMPLANTS" if touched_implants.size > 1',self.block)
        self.assertLess(self.block.index('raise "BOTH_IMPLANTS"'),self.block.index('matches = well_matches.select'))

    def test_partial_opposite_implant_uses_host_not_spec_order(self):
        predicate='well_matches.values.select { |v| v.fetch("terminals").include?("B") }.map { |v| v[:opposite_implant] }.uniq'
        self.assertIn(predicate,self.block)
        self.assertIn('raise(host_opposites.any? { |implant| overlaps.call(region, materials.fetch(implant)) } ? "UNSUPPORTED_GATE_CLASS" : "MISSING_IMPLANT")',self.block)
        self.assertNotIn('first_spec',lvs.MOS_RUNTIME)
        specs=lvs.device_specification(lvs.load_tech())['devices']
        for order in (specs,dict(reversed(list(specs.items())))):
            host=[s for s in order.values() if s.get('well')=='nwell' and 'B' in s['terminals']]
            self.assertEqual(len(host),1)
            self.assertEqual(host[0]['opposite_implant'],'nimplant')
        self.assertIn('raise "UNSUPPORTED_GATE_CLASS" unless matches.size == 1',self.block)


class UserNotesTests(unittest.TestCase):
    def test_generated_limits_and_decision_describe_cut_guard(self):
        from models.fit.limits import render, ROOT
        text=render()
        self.assertIn('LVS refuses fill touching drawn metal,\na contact cut or a via cut',text)
        self.assertEqual((ROOT/'docs/limits.md').read_text(),text)
        self.assertIn('fill touching drawn metal, a contact cut or a via cut.',(ROOT/'docs/decisions.md').read_text())

    def test_generated_limits_describe_simulator_multiplier(self):
        from models.fit.limits import render
        text=render()
        self.assertIn('`C1 a b 1p m=3` gives 3 pF alone,\nbut 1 pF',text)
        self.assertIn('This is simulator behaviour, not a kit parameter or model rule.',text)
