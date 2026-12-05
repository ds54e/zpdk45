# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise comparator placement, route readback and the fixture fault mutations."""
from dataclasses import replace
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from checks import run_all
from checks.common import ROOT
from checks.mixed import comparator_assembly as assembly, comparator_route, comparator_routing as route
from checks.mixed.comparator_package import check_geometry
from checks.sram.abstract.check import read_lef
from examples.analog import comparator_package as package
from examples.analog.sim import netlist
from examples.mixed.converter.comparator_placement import placement
from generators.klayout import generate
from generators.klayout.netlist_ref import subcircuits
from generators.pcells.tapvia import Inputs
from generators.top.description import ROTATIONS


class ComparatorRoute(TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.inputs = Inputs()
        self.access = package.Access.for_kit(self.inputs)
        self.design = netlist.load('comparator')
        self.gds, self.lef = self.work/'comparator.gds', self.work/'comparator.lef'
        package.draw(self.design, self.gds, self.inputs, self.access)
        self.physical = package.read_gds(self.gds, self.design, self.inputs)
        self.lef.write_text(package.render_lef('COMPARATOR', package.port_roles(self.design),
                                              self.physical, self.inputs, self.access))
        self.abstract, self.landings = check_geometry(self.lef, self.physical, self.inputs,
                                                     self.access)
        self.points = {k: (p.x, p.y) for k, p in self.physical.points.items()}
        b = self.physical.outline
        self.units = package.units_per_micron(self.inputs)
        self.manifest = dict(orientations=['N'], master='COMPARATOR', ports=list(self.points),
                             track_pitch_dbu=self.access.pitch, units_per_micron=self.units,
                             manufacturing_grid_dbu=int(self.inputs.grid),
                             outline_gds_dbu=[b.left, b.bottom, b.right, b.top],
                             views={view: {'path': filename} for view, filename in package.VIEWS.items()})

    def fixture(self):
        return route.Fixture.write(self.work/'input.def', self.manifest, self.abstract,
                                   self.landings, self.physical, self.inputs, 'N')

    def test_negative_gds_origin_and_named_anchors(self):
        block, anchors = placement(self.manifest, self.points, (1000, 2000), 'N')
        self.assertEqual(block['origin'], [1000, 2000 - self.physical.outline.bottom])
        self.assertEqual((block['orientation'], block['gds'], block['netlist']),
                         (ROTATIONS[0], 'package/comparator.gds', 'package/comparator.cdl'))
        x, y = self.points['CMP']
        self.assertEqual(anchors['CMP'], (1000+x, 2000+y-self.physical.outline.bottom))
        with self.assertRaisesRegex(ValueError, 'orientation S'):
            placement(self.manifest | {'orientations': ['N', 'S']}, self.points, (1000, 2000), 'S')
        with self.assertRaisesRegex(ValueError, 'manufacturing-grid'):
            placement(self.manifest, self.points, (1001, 2000), 'N')
        with self.assertRaisesRegex(ValueError, 'differ from the package ports'):
            placement(self.manifest, {}, (1000, 2000), 'N')

    def test_readback_requires_fixed_origin_and_every_named_endpoint(self):
        fixture = self.fixture()
        header = 'PLACEMENT ' + ' '.join(map(str, (fixture.units, ROTATIONS[0], 'FIRM',
                                                   *fixture.location, *fixture.origin)))
        endpoints = [' '.join(map(str, (*key, *box))) for key, box in fixture.endpoints.items()]
        cut = 'WIRE VIN via2 5810 13650 5950 13790'
        log = '\n'.join([header, *endpoints, cut])
        self.assertEqual(route.geometry(log, fixture), {('VIN', 'via2'): [(5810, 13650, 5950, 13790)]})
        with self.assertRaisesRegex(AssertionError, 'location, transform or DBU'):
            route.geometry(log.replace('FIRM', 'PLACED'), fixture)
        with self.assertRaisesRegex(AssertionError, 'ext_VIN'):
            route.geometry(log.replace('ext_VIN', 'ext_wrong'), fixture)

    def test_requires_enclosed_via_at_each_port(self):
        fixture = self.fixture()
        wires = {}
        for name, landing in self.landings.items():
            for layer, box in landing.items():
                bounds = box.left, box.bottom, box.right, box.top
                wires[name, layer] = [route.shifted(bounds, *fixture.origin)]
            x0, y0, _, y1 = fixture.endpoints['TOP', name, 'ext_'+name, route.M3]
            x1 = wires[name, route.M3][0][0]
            wires[name, route.M3].append((x0, y0, x1, y1))
        x, y0, y1 = fixture.probe
        half = int(self.inputs.value('width', route.M2)) // 2
        wires[route.THROUGH, route.M2] = [(x-half, y0, x+half, y1)]
        self.assertEqual(route.verify_routes(wires, fixture, self.inputs),
                         dict.fromkeys(self.points, 1))
        key = 'VIN', route.CUT
        x0, y0, x1, y1 = wires[key][0]
        bad = wires | {key: [(x0, y0, x1-1, y1)]}
        with self.assertRaisesRegex(AssertionError, 'VIN: wrong via2 size'):
            route.verify_routes(bad, fixture, self.inputs)

    def test_port_closure_changes_only_the_vin_window(self):
        text = self.lef.read_text()
        self.lef.write_text(route.close_port(text, self.abstract, self.landings['VIN'],
                                             int(self.inputs.grid), self.units))
        closed = read_lef(self.lef, self.units)
        self.assertEqual(closed, replace(self.abstract, pins=self.abstract.pins | {'VIN': closed.pins['VIN']}))
        self.assertNotEqual(closed.pins['VIN'], self.abstract.pins['VIN'])
        bounds, = closed.pins['VIN'].geometry[route.M2]
        self.assertTrue((route.region([bounds]) - self.physical.conductors['VIN']).is_empty())
        self.assertLess(bounds[2]-bounds[0], self.landings['VIN'][route.M2].width())
        with self.assertRaisesRegex(ValueError, 'LEF VIN: PORT is off its labelled GDS conductor'):
            check_geometry(self.lef, self.physical, self.inputs, self.access)

    def test_probe_fault_replaces_only_through_route_and_hits_real_metal(self):
        fixture = self.fixture()
        original = ('    - VIN ( PIN ext_VIN ) ( dut VIN ) + USE SIGNAL\n'
                    '      + ROUTED metal3 ( 0 0 ) ( 100 * ) ;\n'
                    '    - through ( PIN probe_north ) ( PIN probe_south ) + USE SIGNAL\n'
                    '      + ROUTED metal2 ( 0 0 ) ( * 100 )\n'
                    '      NEW metal3 ( 0 100 ) ( 100 * ) ;\nEND NETS\n')
        x, y0, y1 = fixture.probe
        changed = route.obstruct_probe(original, fixture)
        self.assertEqual(changed.splitlines()[:3], original.splitlines()[:3])
        self.assertEqual(changed.splitlines()[3], f'      + ROUTED metal2 ( {x} {y0} 0 ) ( * {y1} 0 ) ;')
        half = int(self.inputs.value('width', 'metal2')) // 2
        wires = {'metal2': route.region([(x-half, y0, x+half, y1)])}
        with self.assertRaisesRegex(AssertionError, 'metal2: route intersects drawn obstruction'):
            route.verify_clearance(wires, fixture, self.physical, self.abstract)

    def test_gds_readback_rejects_geometry_on_unused_routing_and_cut_layers(self):
        import klayout.db as db

        fixture = self.fixture()
        merged = self.work/'merged.gds'
        route.merge(merged, self.gds, fixture, {}, self.inputs)
        _, _, regions = route.gds_route_regions(merged, fixture, {}, self.inputs, self.physical)
        for layer, purpose in [('contact', 'drawing'), ('metal1', 'drawing'), ('via1', 'drawing'),
                               ('metal10', 'drawing'), ('metal10', 'fill')]:
            with self.subTest(layer=layer, purpose=purpose):
                self.assertTrue(regions[layer].is_empty())
                layout = db.Layout()
                layout.read(str(merged))
                index = route.layer_index(layout, self.inputs, layer, purpose)
                layout.top_cell().shapes(index).insert(db.Box(5, 5, 15, 15))
                damaged = self.work/'extra.gds'
                layout.write(str(damaged))
                with self.assertRaisesRegex(AssertionError, f'Merged GDS .*{layer}'):
                    route.gds_route_regions(damaged, fixture, {}, self.inputs, self.physical)

    def test_fixture_swap_exchanges_only_the_two_comparator_inputs(self):
        pads = {'vin.ANA': (300065, 361000), 'vramp.ANA': (540065, 361000),
                'bias.ANA': (420065, 361000), 'corep.CVDD': (407935, 119000),
                'coreg.CVSS': (168065, 361000), 'clock.ANA': (299935, 119000),
                'output.ANA': (179935, 119000)}
        digital = dict(A=(145070, 239245), CLK=(166005, 230070), Y=(205205, 230070),
                       VSS=(155400, 263600), VDD=(158760, 263600))
        good, swapped = ({n['name']: n for n in assembly.description(
            self.manifest, self.points, 'N', pads, digital, swapped=case)['nets']}
            for case in (False, True))
        self.assertEqual({n for n in good if good[n] != swapped[n]}, {'VIN', 'VRAMP'})
        for name, other in (('VIN', 'VRAMP'), ('VRAMP', 'VIN')):
            self.assertEqual(good[name]['pins'][-1], 'comparator.'+name)
            self.assertEqual(swapped[name]['pins'][-1], 'comparator.'+other)
        definitions, _ = subcircuits((assembly.HERE/'comparator_reference.cdl').read_text())
        instance, = (row for row in definitions[assembly.TOP.lower()][2] if row[-1] == 'COMPARATOR')
        self.assertEqual(instance[1:-1], ['CVDD', 'CVSS', 'VRAMP', 'VIN', 'IBIAS', 'CMP_LINK'])

    def test_internal_contact_fault_preserves_the_entire_abstract_contract(self):
        damaged = self.work/'damaged.gds'
        self.assertGreater(assembly.disconnect(self.gds, damaged, self.design, self.inputs), 0)
        changed = package.read_gds(damaged, self.design, self.inputs)
        self.assertEqual(changed.points, self.physical.points)
        self.assertEqual(check_geometry(self.lef, changed, self.inputs, self.access)[0], self.abstract)

    def test_native_entry_is_standalone(self):
        script = 'checks/mixed/comparator_route.py'
        self.assertIn(script, run_all.STANDALONE_SCRIPTS)
        self.assertNotIn(script, run_all.SCRIPTS.values())
        self.assertEqual(run_all.unregistered(), [])
        self.assertEqual(run_all.missing_children(), [])
        with patch.object(run_all, 'STANDALONE_SCRIPTS', run_all.STANDALONE_SCRIPTS - {script}):
            self.assertIn(script, run_all.unregistered())


class ComparatorRouteDrc(TestCase):
    def test_installed_deck_numeric_edit_fails_the_audit_before_klayout(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        kit = work/'kit'
        shutil.copytree(ROOT/'tech', kit/'tech')
        generate.generate(kit, tech=kit/'tech')
        deck = kit/comparator_route.DRC_DECK
        original = deck.read_text()
        needle = 'metal2_with_fill.width(0.07)].each { |errors| errors.output("METAL2.1"'
        self.assertEqual(original.count(needle), 1)
        deck.write_text(original.replace(needle, needle.replace('0.07', '1.0')))
        with patch.object(comparator_route, 'command') as command:
            with self.assertRaisesRegex(AssertionError, 'installed DRC deck differs from kit technology'):
                comparator_route.drc(work, work/'merged.gds', 'edited-deck', kit)
        command.assert_not_called()
