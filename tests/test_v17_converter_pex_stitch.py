# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise real layout faults and SPICE stitch/provenance controls."""
from contextlib import redirect_stderr
from io import StringIO
from itertools import combinations
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import klayout.db as db

from checks import run_all
from checks.common import ROOT, write_json
from checks.mixed import dual_domain_pex_check as check
from examples.mixed.converter import dual_domain_pex as pex
from generators.io.frame import Frame
from generators.klayout import lvs
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from generators.pex import routed_io
from generators.top.routing import Routing


class StitchTests(unittest.TestCase):
    def setUp(self):
        (ROOT/'build').mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(dir=ROOT/'build', prefix='pex-unit-')))

    def test_check_is_not_an_unregistered_entry_point(self):
        self.assertNotIn('checks/mixed/dual_domain_pex_check.py', run_all.unregistered())

    def test_spice_units_and_ground(self):
        for token, value in (('1n', 1e-9), ('1U', 1e-6), ('1M', 1e-3), ('1MEG', 1e6),
                             ('1G', 1e9), ('1t', 1e12), ('1e-15', 1e-15)):
            for kind in ('R', 'C'):
                with self.subTest(token=token, kind=kind):
                    self.assertEqual(pex.Element.read([kind+'1', 'a', 'b', token]).value, value)
        for token, value in (('1ohm', 1.), ('1MoHm', 1e-3), ('1Kohm', 1e3), ('10OHMS', 10.),
                             ('1e-15F', 1e-30)):
            with self.subTest(token=token):
                self.assertEqual(pex.Element.read(['Rres', 'a', 'b', token]).value, value)
        for token, value in (('1e-15farad', 1e-15), ('1e-15F', 1e-15), ('1.5E-12F', 1.5e-12),
                             ('1e-15f', 1e-15 / 1e15), ('1fF', 1e-15), ('1pF', 1e-12), ('1nF', 1e-9), ('1uF', 1e-6),
                             ('10ff', 1e-14), ('10f', 1e-14), ('10fF', 1e-14),
                             ('10p', 1e-11), ('10pF', 1e-11), ('10n', 1e-8), ('10nF', 1e-8),
                             ('10u', 1e-5), ('10uF', 1e-5)):
            with self.subTest(token=token):
                self.assertEqual(pex.Element.read(['C1', 'a', '0', token]).value, value)
        for a, b, value in [('vddc', 'vddio', '1'), ('vddc', '0', '1'), ('a', 'b', '0'), ('a', 'A', '1')]:
            with self.subTest(a=a, b=b, value=value), self.assertRaises(pex.PhysicalError):
                pex.collapses([pex.Element.read(['Rshort', a, b, value])], ('vddc', 'vddio', '0'))

    def test_spice_rejects_mismatched_units(self):
        for name, token in (('C2', '10ohms'), ('C2', '10kohm'), ('Rres', '10farads'),
                            ('Rres', '10fF'), ('Rres', '10pF')):
            with self.subTest(name=name, token=token), self.assertRaisesRegex(ValueError, 'invalid SPICE SI value'):
                pex.Element.read([name, 'a', '0', token])

    def test_model_resistor_keeps_model_and_value(self):
        card = ['Rwire', 'a', 'b', 'resistor_model', '1k']
        self.assertEqual(pex.Element.read(card).value, 1000.)
        text = pex.canonical_block('top_blk', ['a', 'b'], [card])
        _, _, body = pex.definitions(text)['top_blk']
        self.assertEqual(body, [['R0', 'a', 'b', 'resistor_model', '1000']])
        for invalid in ([], card[:3], [*card, 'extra'], ['C1', *card[1:]], ['X1', 'a', 'b', '1k']):
            with self.subTest(card=invalid), self.assertRaisesRegex(ValueError, 'invalid resistor or capacitor card'):
                pex.Element.read(invalid)
        with self.assertRaisesRegex(ValueError, 'invalid SPICE SI value'):
            pex.Element.read([*card[:-1], '1nF'])

    def test_io_leaf_rail_short_to_global_ground(self):
        for name in pex.ACTIVE:
            cdl = pex.io_check.reference_cards()[name]
            _, pins, _ = pex.definitions(cdl)[name.lower()]
            with self.subTest(leaf=name), self.assertRaisesRegex(pex.PhysicalError, 'short between'):
                pex.audit_io_leaf((name, [*pins, *(pex.RING_OUT if name in pex.RING_PADS else ())],
                                   [['Rprobe', 'VDDIO', 'px_0_1', '1meg'],
                                    ['Rground_probe', 'px_0_1', '0', '1meg']]), name, cdl)

    def test_simulator_failure_exit_codes(self):
        def qualify(work, pdk, report):
            pex.ngspice_op('ngspice', work, '', work)
        for returncode, diagnostic, status in ((-9, 'killed', 2), (1, 'internal error', 2), (1, 'singular matrix', 1)):
            result = subprocess.CompletedProcess(['ngspice'], returncode, '', diagnostic)
            with (self.subTest(returncode=returncode, diagnostic=diagnostic), patch.object(check, 'ROOT', self.work),
                  patch.object(check, 'qualify', qualify), patch.object(pex, 'command', return_value=result)):
                self.assertEqual(check.main(['--out', str(self.work/'report.json')]), status)

    def test_missing_op_vector_after_successful_stepping_is_an_interface_error(self):
        result = subprocess.CompletedProcess(
            ['ngspice'], 0, 'No. of Data Rows : 1\n', 'Note: Starting dynamic gmin stepping\n'
            'Note: Dynamic gmin stepping completed\n' 'Error: no such vector v(xtop.unknown)\n')
        with patch.object(pex, 'command', return_value=result):
            with self.assertRaisesRegex(ValueError, 'could not resolve an operating-point probe'):
                pex.ngspice_op('ngspice', self.work, '', self.work)

    def test_substituted_controller_is_refused_before_assembly(self):
        gds, cdl = (self.work/name for name in ('controller.gds', 'controller.cdl'))
        gds.write_bytes(b'controller geometry')
        cdl.write_text('.subckt ramp_ctrl a b\n.ends ramp_ctrl\n')
        sources = {'controller': (gds, cdl)}
        for corner, resistance in (('min', 1), ('typ', 2)):
            (self.work/corner).mkdir()
            identity = pex.partition_identity('controller', corner, sources['controller'])
            text = pex.block('ramp_ctrl', ['a', 'b'], [['Rwire', 'a', 'b', str(resistance)]])
            receipt = pex.write_partition(self.work, identity, text)
        self.assertIn('ramp_ctrl', pex.read_partition(self.work, 'controller', 'typ', (gds, cdl), receipt))
        shutil.copyfile(self.work/'min/controller.spice', self.work/'typ/controller.spice')
        with self.assertRaisesRegex(ValueError, 'typ/controller: native partition provenance mismatch'):
            pex.assemble_corner(self.work, 'typ', sources, {'controller': receipt}, {})

    def manifest_fixture(self, *, copy_ports=False, copy_probes=False):
        deck, path = self.work/'die.spice', self.work/'manifest.json'
        deck.write_text('fixture')
        digest = pex.digest(deck)
        ports = dict(pex.PORTS) if copy_ports else pex.PORTS
        probes = dict(pex.PROBES) if copy_probes else pex.PROBES
        return deck, path, dict(top=pex.die.TOP, ports=ports, probes=probes, temperature_C=25,
                                die_pex_sha256=digest, spice_sha256=digest, rc_corner='typ')

    def test_manifest_keys_are_exact_and_unique(self):
        deck, path, manifest = self.manifest_fixture(copy_ports=True)
        circuit = (pex.die.TOP, pex.die.PORT_ORDER, [['Xprobes', *pex.PROBES, 'probes']])
        with patch.object(pex, 'reconcile_top', return_value={pex.die.TOP.lower(): circuit}):
            write_json(path, manifest)
            self.assertEqual(check.manifest_contract(deck, path, 'typ'), manifest)
            duplicate = json.dumps(manifest).replace('"pad_clk": "clk"', '"pad_clk": "clk", "pad_clk": "clk"')
            self.assertNotEqual(duplicate, json.dumps(manifest))
            for text in (duplicate, '{"top": "duplicate", ' + json.dumps(manifest)[1:]):
                path.write_text(text)
                self.assertRaisesRegex(ValueError, 'Duplicate JSON', check.manifest_contract, deck, path, 'typ')
            manifest['ports']['pad_clock'] = manifest['ports'].pop('pad_clk')
            write_json(path, manifest)
            self.assertRaisesRegex(ValueError, 'manifest interface', check.manifest_contract, deck, path, 'typ')

    def test_manifest_probes_must_name_electrical_terminals(self):
        deck, path, manifest = self.manifest_fixture(copy_probes=True)
        cards = [['Xcontroller', *pex.PROBES, 'ramp_ctrl'], ['Xextra', 'cmp', 'other_master', 'params:', 'size=1'],
                 ['M1', 'a', 'b', 'c', 'd', 'mos_model', 'l=1'], ['D1', 'a', 'b', 'diode_model'],
                 ['Rwire', 'a', 'b', 'resistor_model', '1k'], ['C1', 'a', 'b', 'capacitor_model', '1p']]
        circuit = (pex.die.TOP, pex.die.PORT_ORDER, cards)
        with patch.object(pex, 'reconcile_top', return_value={pex.die.TOP.lower(): circuit}):
            for value in ('ramp_ctrl', 'other_master', 'mos_model', 'diode_model', 'resistor_model',
                          'capacitor_model'):
                with self.subTest(value=value):
                    manifest['probes']['cmp'] = value
                    write_json(path, manifest)
                    self.assertRaisesRegex(ValueError, 'manifest interface', check.manifest_contract, deck, path, 'typ')

    def test_canonical_spice_ignores_native_ids_edge_order_and_roundoff(self):
        first = [['Xd', 'px_1_110', 'a', 'device'],
                 ['Rinput', 'a', 'px_1_100', '1.0000000000000002'], ['Rdevice', 'px_1_110', 'px_1_100', '2'],
                 ['Rstub', 'px_1_100', 'px_1_111', '3'], ['C0', 'b', 'a', '1fF']]
        second = [['Xd', 'px_1_111', 'a', 'device'],
                  ['C9', 'a', 'b', '1e-15'], ['Rstub_rev', 'px_1_99', 'px_1_110', '3'],
                  ['Rinput_rev', 'px_1_99', 'a', '1'], ['Rdevice_rev', 'px_1_99', 'px_1_111', '2']]
        files = [self.work/f'{i}/die_pex.spice' for i in range(2)]
        for rows, path in zip((first, second), files, strict=True):
            path.parent.mkdir()
            path.write_text(pex.canonical_block('fixture', ['a', 'b'], rows))
        self.assertEqual(pex.digest(files[0]), pex.digest(files[1]))

    def test_canonical_spice_preserves_master_and_parameters(self):
        for parameters in (['params:', 'm=1'], ['PaRaMs:', 'm=1'], ['m=1'], []):
            for master in ('inv_cell', 'px_1_0'):
                with self.subTest(parameters=parameters, master=master):
                    cards = [['X1', 'a', 'px_1_0', master, *parameters], ['Rres', 'px_1_0', 'inv_cell', '10']]
                    text = pex.canonical_block('top_blk', ['A', 'INV_CELL'], cards)
                    _, _, body = pex.definitions(text)['top_blk']
                    self.assertEqual(body[0], ['X1', 'A', 'px_0_0', master, *parameters])
                    self.assertEqual(body[1], ['R0', 'INV_CELL', 'px_0_0', '10'])

    def test_controller_escapes_shared_edges_before_rising_to_the_trunk(self):
        # Opposite rows share columns. An eastward clock escape hits done.
        pins = {'clk': (10085, 70, 0, -1), 'done': (23805, 70, 0, -1),
                'data[0]': (10085, 59930, 0, 1), 'data[1]': (23805, 59930, 0, 1),
                'start': (70, 20000, -1, 0), 'rst_n': (79930, 20000, 1, 0)}
        self.route_controller(pins)

    def test_controller_corner_uses_edge_touched_by_pin_metal(self):
        # The long axis of each rectangle reaches the edge farther from its label.
        pins = {'clk': (79300, 565, 1, 0), 'done': (700, 59435, -1, 0),
                'rst_n': (565, 700, 0, -1), 'start': (79435, 59300, 0, 1)}
        self.route_controller(pins, half_length=700)

    def test_controller_minimum_pitch_clears_via_landings(self):
        inputs = Frame().inputs
        pitch = int(inputs.value('width', 'metal2') + inputs.value('space', 'metal2'))
        # Put the alphabetically first signal between two others. Both sides
        # of its lead are occupied until one of its neighbors turns away.
        pins = {}
        for i, port in enumerate(('done', 'clk', 'start')):
            x = 10085 + i*pitch
            y = 20000 + i*pitch
            pins[port] = (x, 70, 0, -1)
            pins[f'data[{i}]'] = (x, 59930, 0, 1)
            pins[f'east{i}'] = (79930, y, 1, 0)
            pins[f'west{i}'] = (70, y, -1, 0)
        self.assert_route_spacing(self.route_controller(pins))

    def assert_route_spacing(self, routing):
        for layer, boxes in routing.occupied.items():
            regions = {}
            for net, box in boxes:
                regions.setdefault(net, db.Region()).insert(db.Box(*box))
            spacing = int(routing.inputs.value('space', layer))
            for net, other in combinations(regions, 2):
                with self.subTest(layer=layer, net=net, other=other):
                    errors = regions[net].separation_check(regions[other], spacing)
                    self.assertTrue(errors.is_empty(), str(errors))

    def test_comparator_join_and_controller_spacing_at_minimum_pitch(self):
        frame = Frame()
        inputs = frame.inputs
        die = pex.die
        die.analog.write_gds(die.analog.build(die.analog.load('comparator')), self.work/'comparator.gds')
        library = self.work/'libs.ref'/pex.active.LIBRARY/'gds'
        library.mkdir(parents=True)
        pex.active.write_gds(pex.active.master('IO_DOWN'), library/'IO_DOWN.gds', library=pex.active.LIBRARY)
        _, blocks = die.interior()
        controller, = [b for b in blocks if b['cell'] == 'ramp_ctrl']
        gds = self.work/controller['gds']
        gds.parent.mkdir()
        ox, oy = controller['origin']
        connections = die.connections()
        wires = {name: connections[name] for name in ('core_clk', 'cmp', 'core_rst_n')}
        for side in ('south', 'north', 'west', 'east'):
            vertical = side in ('south', 'north')
            metal = 'metal2' if vertical else 'metal3'
            width = int(inputs.value('width', metal))
            pitch = width + int(inputs.value('space', metal))
            edge = {'south': width, 'north': 60000-width, 'west': width, 'east': 80000-width}[side]
            layout = db.Layout()
            layout.dbu = float(inputs.dbu_nm / 1000)
            cell = layout.create_cell('ramp_ctrl')
            cell.shapes(layout.layer(239, 0)).insert(db.Box(0, 0, 80000, 60000))
            layer = inputs.layers[metal]
            drawing, label = (layout.layer(layer['gds_layer'], layer['purposes'][purpose])
                              for purpose in ('drawing', 'label'))
            routing = Routing(inputs, die.perimeter(frame.pitch)[0])
            # Sandwich cmp between two parallel leads so neither side can widen.
            for i, (name, pins) in enumerate(wires.items()):
                center = 10085 + i*pitch
                x, y = (center, edge) if vertical else (edge, center)
                dx, dy = (width//2, width) if vertical else (width, width//2)
                box = db.Box(x-dx, y-dy, x+dx, y+dy)
                cell.shapes(drawing).insert(box)
                cell.shapes(label).insert(db.Text(pins[1].removeprefix('controller.'), x, y))
                routing.occupy(name, metal, (ox+box.left, oy+box.bottom, ox+box.right, oy+box.top))
            layout.write(str(gds))
            with self.subTest(side=side):
                routes = wires if vertical else {name: pins[::-1] for name, pins in wires.items()}
                spec = die.description(self.work, self.work, wires=routes)
                access = die.contacts(spec, self.work, self.work, routes, frame)
                for net in spec['nets']:
                    path, = net['paths']
                    ends = (access[path['from']].metal, access[path['to']].metal)
                    routing.path(net['name'], path['points'], path['segments'], ends,
                                 net.get('width_multiple', 1), net.get('via_cuts', 1))
                self.assert_route_spacing(routing)
                # The off-center stock label still needs the entire double-width M2 join.
                cmp = access['comparator.CMP']
                lead = db.Box(db.Point(*cmp.pin), db.Point(*cmp.escape))
                expected = db.Region(lead.enlarged(int(inputs.value('width', 'metal2'))))
                actual = db.Region()
                for layer, box in routing.geometry['cmp']:
                    if layer == 'metal2': actual.insert(db.Box(*box))
                self.assertTrue((actual.merged().interacting(expected) ^ expected).is_empty())

    def route_controller(self, pins, half_length=70):
        frame = Frame()
        layout = db.Layout()
        layout.dbu = float(frame.inputs.dbu_nm / 1000)
        cell = layout.create_cell('ramp_ctrl')
        die, pads = pex.die.perimeter(frame.pitch)
        _, blocks = pex.die.interior()
        controller, = [block for block in blocks if block['cell'] == 'ramp_ctrl']
        ox, oy = controller['origin']
        routing = Routing(frame.inputs, die)
        wires = {}
        for port, (x, y, _, dy) in pins.items():
            metal = 'metal2' if dy else 'metal3'
            layer = frame.inputs.layers[metal]
            drawing, label = (layout.layer(layer['gds_layer'], layer['purposes'][purpose])
                              for purpose in ('drawing', 'label'))
            half_x, half_y = (70, half_length) if dy else (half_length, 70)
            box = db.Box(x-half_x, y-half_y, x+half_x, y+half_y)
            cell.shapes(drawing).insert(box)
            cell.shapes(label).insert(db.Text(port, x, y))
            routing.occupy(port, metal, (ox+box.left, oy+box.bottom, ox+box.right, oy+box.top))
            wires[port] = [f'controller.{port}', f'external.{port}']
        cell_path = self.work/'controller.gds'
        layout.write(str(cell_path))
        spec = dict(die_dbu=die, pads=pads, shifters=[], blocks=[dict(controller, gds=cell_path.name)])
        access = pex.die.contacts(spec, self.work, self.work, wires, frame)
        for i, (port, (x, y, dx, dy)) in enumerate(pins.items()):
            with self.subTest(port=port):
                contact = access[f'controller.{port}']
                self.assertEqual(contact.pin, (ox+x, oy+y))
                for start, end, direction in zip(contact.pin, contact.escape, (dx, dy), strict=True):
                    if direction:
                        self.assertGreater((end-start)*direction, 0)
                    else:
                        self.assertEqual(start, end)
                point = (600000+2000*i, 500000)
                access[f'external.{port}'] = pex.die.Contact('metal6', point, point)
                endpoints, metals = wires[port], (contact.metal, 'metal6')
                if dy > 0 or dx < 0:
                    endpoints, metals = endpoints[::-1], metals[::-1]
                net = pex.die.routed_net(port, endpoints, access, 925000+2500*i)
                path, = net['paths']
                routing.path(port, path['points'], path['segments'], metals)
        return routing

    def test_compact_pin_rows_get_separate_escape_geometry(self):
        # The compact comparator places all three signal landings on one row,
        # and VDD and VRAMP have nearly the same X on different rows.
        accesses = {'IBIAS': (405, -2350), 'VRAMP': (4505, -2350), 'VIN': (6555, -2350),
                    'VDD': (4500, 6150), 'VSS': (0, -3200), 'CMP': (10250, 500)}
        nets = []
        for i, (pin, (x, y)) in enumerate(accesses.items()):
            target = f'comparator.{pin}'
            x, y = x+330000, y+400000
            start = 600000+2000*i
            ports = {'external': pex.die.Contact('metal6', (start, 500000), (start, 500000)),
                     target: pex.die.Contact('metal1', (x, y), (x-12000-i*2000, y))}
            ends = (target, 'external') if pin == 'CMP' else ('external', target)
            nets.append(pex.die.routed_net(pin, ends, ports, 925000+2500*i))

        def verify(routes):
            routing = Routing(Frame().inputs, (1440000, 1200000))
            for net in routes:
                path, = net['paths']
                ends = ('metal1', 'metal6') if path['from'].startswith('comparator.') else ('metal6', 'metal1')
                routing.path(net['name'], path['points'], path['segments'], ends)
            return routing.geometry

        self.assertRaisesRegex(ValueError, 'Two nets', verify, nets)
        geometry = verify(pex.comparator_routes({'nets': nets})['nets'])
        self.assertTrue(all(sum(layer == 'metal1' for layer, _ in shapes) == 1 for shapes in geometry.values()))

    def test_jogged_poly_leads_preserve_resistor_dimensions(self):
        inputs = Inputs()
        doc = lvs.load_tech(ROOT/'tech')
        spec = lvs.device_specification(doc)['devices']
        oxide, = lvs.excluded_markers(doc)
        body = db.Box(0, 0, 2000, 200)
        left = [db.Box(-400, 0, 0, 200), db.Box(-400, 200, -200, 600),
                db.Box(-400, 400, 200, 600)]
        left_cut = db.Box(50, 450, 110, 510)

        def draw(rotation, second_lead, second_cut):
            trans = db.ICplxTrans(float(1 / inputs.dbu_nm), rotation, False, 0, 0)
            masks = {name: db.Region() for name in inputs.layers}
            masks['polyres'] = db.Region(body.transformed(trans))
            for box in (body, *left, second_lead):
                masks['poly'].insert(box.transformed(trans))
            nets = {}
            for net, cut in zip(('a', 'b'), (left_cut, second_cut)):
                cut = cut.transformed(trans)
                masks['contact'].insert(cut)
                nets[net] = {'metal1': db.Region(cut)}
            return list(routed_io.drawn_devices(db, masks, nets, inputs, spec, oxide))

        for rotation in (0, 90):
            with self.subTest(rotation=rotation):
                device, = draw(rotation, db.Box(2000, 0, 2400, 200), db.Box(2200, 70, 2260, 130))
                self.assertEqual(device.device, 'res_poly')
                self.assertEqual(device.parameters, dict(W=200, L=2000))
                self.assertEqual({port.net for port in device.terminals.values()}, {'a', 'b'})
        with self.assertRaisesRegex(ValueError, 'opposite edges'):
            draw(0, db.Box(1500, 200, 1700, 600), db.Box(1550, 400, 1610, 460))

    def test_recursive_metal_labels_require_text_and_use_top_coordinates(self):
        inputs = Inputs()
        grid = int(inputs.grid)
        layout = db.Layout()
        layout.dbu = float(inputs.dbu_nm / 1000)
        top, child = (layout.create_cell(name) for name in ('top', 'child'))
        metal = inputs.layers['metal1']
        drawing, label = (layout.layer(metal['gds_layer'], metal['purposes'][purpose])
                          for purpose in ('drawing', 'label'))
        child.shapes(drawing).insert(db.Box(0, 0, 4*grid, 4*grid))
        child.shapes(label).insert(db.Text('signal', grid, 2*grid))
        child_transform = db.Trans(1, False, 8*grid, 10*grid)
        top.insert(db.CellInstArray(child.cell_index(), child_transform))
        path = self.work/'label.gds'

        def read():
            layout.write(str(path))
            return routed_io.read_masks(db, path, 'top', inputs, {'layers': {'metal1': {}}}, ['signal'])

        for cell in (top, child):
            box = cell.shapes(label).insert(db.Box(0, 0, grid, grid))
            with self.subTest(cell=cell.name):
                with self.assertRaisesRegex(ValueError, 'metal1.label.*text'):
                    read()
            box.delete()
        _, labels = read()
        self.assertEqual(labels['signal'],
                         dict(net='signal', layer='metal1', rect=(6*grid, 11*grid, 7*grid, 12*grid)))


class NativeStitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(dir=build, prefix='pex-stitch-tests-')))
        cls.pdk = pex.die.DEFAULT_PDK
        cls.store = build/'v17-pex/sections'
        cls.clean = pex.coupon(cls.work/'clean', cls.pdk, cls.store)

    def run_klayout(self, work, name, body):
        script, log = (work/f'{name}.{extension}' for extension in ('py', 'log'))
        script.write_text('from pathlib import Path\n' 'import pya, sys\n'
            f'sys.path.insert(0, {str(ROOT)!r})\n' 'from examples.mixed.converter import dual_domain_pex as pex\n'
            + body)
        result = pex.command([executable('klayout'), '-b', '-r', script], log)
        self.assertEqual(result.returncode, 0, log.read_text())

    def test_removed_top_level_via(self):
        self.assertRaisesRegex(pex.PhysicalError, 'Open', pex.coupon,
                               self.work/'broken', self.pdk, self.store, broken=True)

    def test_dropped_parallel_coupling_cap(self):
        outcome = check.cap_controls(self.clean)
        self.assertEqual(outcome['dropped_parallel_cap']['status'], 1)

    def test_separate_fields_include_both_halves_of_boundary_coupling(self):
        for part in ('left', 'right'):
            rows = self.clean['partition_caps'][part]
            contribution, = [row['farads'] for row in rows if (row['a'], row['b']) == ('a', 'b')]
            self.assertGreater(contribution, 0)
            self.assertLess(contribution, self.clean['flat']['coupling_C_F'])
        self.assertLessEqual(self.clean['delta_percent']['coupling_C_F'], 1)

    def test_top_and_controller_crossing_stitches_one_reciprocal_capacitor(self):
        work = self.work/'crossing'
        work.mkdir()
        self.run_klayout(work, 'crossing',
            f'kit, work, store = map(Path, {(str(self.pdk), str(work), str(self.store))!r})\n'
            'corner = pex.layout_rc.selected_corner(kit, "typ")\n'
            'tech = pex.routed_io.technology(corner)\n' 'width = int(140 / tech["dbu_nm"])\n'
            'top = {"ibias": {"metal6": pya.Region(pya.Box(0, 0, 10*width, width))}}\n'
            'internal = "N636f756e745b305d"\n'
            'controller = {internal: {"metal3": pya.Region(pya.Box(0, -4*width, width, 6*width))}}\n'
            'move = pya.Trans(4*width, 0)\n' 'parent, leaf, taps = pex.die_route_fields(\n'
            '    work, (top, {}), controller, ["VSS"], ["VSSC"], move, tech, store, corner)\n'
            'ambient = dict(top, **{pex.CONTROLLER_TAP + internal: {\n'
            '    "metal3": controller[internal]["metal3"].transformed(move)}})\n'
            'flat = pex.field_caps(ambient, tech, store, corner, "0", work/"flat")\n'
            'pex.write_json(work/"crossing.json", dict(parent=parent, leaf=leaf, taps=taps, flat=flat))\n')
        data = pex.strict_json(work/'crossing.json')
        internal = 'N636f756e745b305d'
        pair = {pex.CONTROLLER_TAP + internal, 'ibias'}
        self.assertEqual(data['taps'], [internal])
        self.assertTrue(all('ibias' not in (cap['a'], cap['b']) for cap in data['leaf']))
        parent, flat = ([cap['farads'] for cap in data[part] if {cap['a'], cap['b']} == pair]
                        for part in ('parent', 'flat'))
        self.assertEqual(len(parent), 1)
        self.assertEqual(len(flat), 1)
        self.assertGreater(parent[0], 0)
        self.assertAlmostEqual(parent[0] / flat[0], 1, places=12)

    def test_active_pad_ring_to_device_resistance(self):
        self.assertGreater(self.clean['flat']['ring_to_device_R_ohm'], 0)
        self.assertLessEqual(self.clean['delta_percent']['ring_to_device_R_ohm'], 1)

    def test_actual_compact_override_when_fixture_is_available(self):
        fixture = os.environ.get('ZPDK45_TEST_COMPACT_COMPARATOR')
        if fixture is None:
            try:
                from examples.analog.layout import comparator_compact
            except ImportError:
                self.skipTest('Compact comparator generator is unavailable in this checkout')
            gds, _ = comparator_compact.write(comparator_compact.build(), self.work)
        else:
            gds = Path(fixture).resolve()
        work = self.work/'compact-die'
        work.mkdir()
        source = work/'comparator.cdl'
        source.write_text(pex.die.render(pex.analog.load('comparator')))
        pins = pex.die.terminals(gds, 'COMPARATOR', Frame(), ('VIN', 'VRAMP'))
        self.assertEqual(pins['VIN'][0][0::2], pins['VRAMP'][0][0::2])
        die_dir, _, sources, stock = pex.prepare(work, self.pdk, None, gds, source)
        self.assertFalse(stock)
        destination = work/'compact.spice'
        master, reference = sources['COMPARATOR']
        self.run_klayout(work, 'compact', 'pex.extract.application_version(pya.Application.instance().version())\n'
            f'kit, die, store = map(Path, {(str(self.pdk), str(die_dir), str(self.store))!r})\n'
            'corner = pex.layout_rc.selected_corner(kit, "typ")\n' 'layout = pya.Layout()\n'
            f'layout.read(str(die/{pex.die.GDS!r}))\n' 'receipt = pex.strict_json(die/"placement.json")\n'
            'pex.validate_comparator_routes(layout, receipt, pex.Inputs(kit), pex.routed_io.technology(corner))\n'
            f'gds, cdl, out = map(Path, {(str(master), str(reference), str(destination))!r})\n'
            'out.write_text(pex.comparator_native(gds, cdl, corner, kit, store, None))\n')
        actual = pex.definitions(destination.read_text())['comparator']
        pex.reconcile_leaf(actual, pex.definitions(source.read_text())['comparator'])
        resistors, caps = pex.elements(actual[2])
        self.assertTrue(resistors and caps)

    def test_duplicate_boundary_and_changed_cap_units(self):
        outcome = check.cap_controls(self.clean)
        self.assertEqual(outcome['duplicate_boundary_cap']['status'], 1)
        self.assertEqual(outcome['cap_unit_mismatch']['status'], 1)

    def test_wrong_corner_io_leaf_is_rejected_after_producer_returns(self):
        work = self.work/'substituted-io'
        (work/'min').mkdir(parents=True)
        library = work/'io'
        pex.active.install(library)
        installed = library/'libs.ref'/pex.active.LIBRARY
        name = 'IO_DOWN'
        sources = {name: (installed/'gds'/f'{name}.gds', installed/'cdl'/f'{name}.cdl')}
        raw_min = work/'raw-min.spice'
        command = pex.command

        def substitute(argv, log, **kwargs):
            run = command(argv, log, **kwargs)
            self.assertEqual(run.returncode, 0, log.read_text())
            output, selector = argv[6:8]
            self.assertEqual(pex.digest(output), json.loads(run.stdout)['spice_sha256'])
            if selector == 'min':
                shutil.copyfile(output, raw_min)
            else:
                self.assertNotEqual(output.read_bytes(), raw_min.read_bytes())
                shutil.copyfile(raw_min, output)
            return run

        def extract_die(directory, pdk, **kwargs):
            (directory/'typ').mkdir()
            pex.io_spice(directory, pdk, sources, 'typ', self.store)

        output = work/'published'
        log = StringIO()
        with patch.object(pex, 'ACTIVE', (name,)), patch.object(pex, 'command', side_effect=substitute):
            pex.io_spice(work, self.pdk, sources, 'min', self.store)
            with (patch.object(pex, 'extract_die', side_effect=extract_die),
                  patch.object(pex, 'canonical_block', wraps=pex.canonical_block) as canonical, redirect_stderr(log)):
                self.assertEqual(pex.main(['--out', str(output), '--rc-corner', 'typ']), 2)
                canonical.assert_not_called()
        self.assertIn('IO_DOWN: stale native RC provenance', log.getvalue())
        self.assertFalse(output.exists())

    def test_stale_gds_and_wrong_route_rc(self):
        alternate = pex.coupon(self.work/'alternate', self.pdk, self.store, alternate=True)
        paths = [self.work/f'{name}.spice' for name in ('nominal', 'alternate')]
        for path, layout in zip(paths, (self.clean, alternate), strict=True):
            caps = layout['flat']['caps']
            resistance = layout['flat']['series_R_ohm']
            path.write_text(pex.block('PEX_COUPON', ['a', 'b'], [['Rseries', 'a', 'end', str(resistance)], *caps]))
        gds = self.work/'clean/flat.gds'
        manifest = dict(gds_sha256=pex.digest(gds), spice_sha256=pex.digest(paths[0]))
        self.assertEqual(pex.verify_route(paths[0], manifest, manifest, gds=gds), paths[0].read_text())
        stale = dict(manifest, gds_sha256=pex.digest(self.work/'alternate/flat.gds'))
        self.assertNotEqual(stale['gds_sha256'], manifest['gds_sha256'])
        with self.assertRaisesRegex(ValueError, 'RC provenance mismatch'):
            pex.verify_route(paths[0], stale, stale, gds=gds)
        outcomes = check.provenance_controls(paths[0], manifest, paths[1], gds=gds)
        self.assertEqual({key: row['status'] for key, row in outcomes.items()},
                         {'stale_gds_sha256': 2, 'wrong_route_rc': 2})


def load_tests(loader, suite, pattern):
    if os.environ.get('ZPDK45_TEST_MODE') == 'fast' or pattern is not None:
        return loader.loadTestsFromTestCase(StitchTests)
    return suite
