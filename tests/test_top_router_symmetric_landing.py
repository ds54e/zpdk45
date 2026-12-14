# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check top-router via landings in the KLayout wheel and native DRC deck."""
from collections import defaultdict
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import klayout.db as db

from checks.top.banked_ring_check import build, fixture
from generators.io.frame import Frame
from generators.top.routing import Routing
from tools import zpdk45_drc as drc


BUILD = Path(__file__).resolve().parents[1] / 'build'
HORIZONTAL = ((100000, 100000), (120000, 100000))
VERTICAL = ((100000, 100000), (100000, 120000))
BEND = (*HORIZONTAL, (120000, 120000))


def width_markers(region, width):
    return [pair.distance() for pair in region.width_check(width).each()]


class SymmetricLandingTests(unittest.TestCase):
    def setUp(self):
        self.inputs = Frame().inputs

    def route(self, metal, width_multiple, via_cuts, points=HORIZONTAL):
        route = Routing(self.inputs, (200000, 200000))
        route.path('n', points, [metal] * (len(points) - 1), ('metal1', 'metal1'),
                   width_multiple=width_multiple, via_cuts=via_cuts)
        boxes = defaultdict(list)
        for layer, box in route.geometry['n']:
            boxes[layer].append(db.Box(*box))
        return boxes

    def test_metal7_horizontal_width_and_controls(self):
        for metal, multiple, cuts in [('metal7', 1, 1), ('metal7', 2, 1),
                                      ('metal7', 1, 2), ('metal6', 1, 1)]:
            with self.subTest(metal=metal, width_multiple=multiple, via_cuts=cuts):
                boxes = self.route(metal, multiple, cuts)[metal]
                width = int(self.inputs.value('width', metal))
                self.assertEqual(width_markers(db.Region(boxes).merged(), width), [])
        landing = dict(Routing(self.inputs, (200000, 200000)).stack(6, 7))['metal7']
        self.assertEqual(landing, (-400, -400, 400, 400))

    def test_odd_grid_deficit_matches_wire_rounding(self):
        value = self.inputs.value

        def odd_width(*args):
            return value(*args) + self.inputs.grid if args == ('width', 'metal7') else value(*args)

        with patch.object(self.inputs, 'value', side_effect=odd_width):
            wire, *landings = self.route('metal7', 1, 1)['metal7']
        self.assertEqual((wire.bottom, wire.top), (99600, 100405))
        for (x, y), landing in zip(HORIZONTAL, landings, strict=True):
            self.assertEqual(landing, db.Box(x - 400, y - 400, x + 405, y + 405))

    def test_stack_width_grid_and_enclosure(self):
        enclosure_rules = [rule for rule in self.inputs.rules
                           if rule['kind'] in ('enclosure', 'enclosure_two_opposite_sides')]
        grid = int(self.inputs.grid)
        for top, multiple, cuts, points in product(range(2, 11), (1, 2), (1, 2),
                                                   (HORIZONTAL, VERTICAL, BEND)):
            with self.subTest(top=top, width_multiple=multiple, via_cuts=cuts, points=points):
                metal = f'metal{top}'
                boxes = self.route(metal, multiple, cuts, points)
                metals = {f'metal{i}' for i in range(1, top + 1)}
                vias = {f'via{i}' for i in range(1, top)}
                self.assertEqual(boxes.keys(), metals | vias)
                for layer, items in boxes.items():
                    for box in items:
                        self.assertTrue(all(coord % grid == 0 for coord in
                                            (box.left, box.bottom, box.right, box.top)),
                                        (layer, box))
                regions = {layer: db.Region(boxes[layer]).merged() for layer in metals}
                for layer, region in regions.items():
                    width = int(self.inputs.value('width', layer))
                    self.assertEqual(width_markers(region, width), [], layer)
                for via in vias:
                    self.assertEqual(len(boxes[via]), 2 * cuts, via)
                for rule in enclosure_rules:
                    margin = int(self.inputs.rule_dbu(rule))
                    for layer in metals.intersection(rule['layers']):
                        for via in vias.intersection(rule['relative_to']):
                            for cut in boxes[via]:
                                enclosed = db.Region(cut.enlarged(margin, margin))
                                self.assertTrue((enclosed - regions[layer]).is_empty(),
                                                (rule['id'], cut))

    def test_native_drc_and_shifted_landing_control(self):
        boxes = self.route('metal7', 1, 1)
        wire, *landings = boxes['metal7']
        shifted = {**boxes, 'metal7': [wire, *(box.moved(260, 260) for box in landings)]}
        BUILD.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='top-router-landing-', dir=BUILD) as directory:
            work = Path(directory)
            deck, doc = drc.deck(work)
            app = drc.executable('klayout')
            for label, geometry, expected in [('centered', boxes, {}),
                                              ('shifted', shifted, {'METAL7.1': 2})]:
                with self.subTest(label=label):
                    layout = db.Layout()
                    layout.dbu = float(self.inputs.dbu_nm / 1000)
                    cell = layout.create_cell('ROUTE')
                    for layer, items in geometry.items():
                        spec = self.inputs.layers[layer]
                        shapes = cell.shapes(layout.layer(spec['gds_layer'], spec['purposes']['drawing']))
                        for box in items:
                            shapes.insert(box)
                    gds = work / f'{label}.gds'
                    report = work / f'{label}.lyrdb'
                    layout.write(str(gds))
                    drc.invoke_deck(app, deck, ['-rd', f'input={gds}', '-rd', f'report={report}'], None)
                    drc.report_complete(report, deck, doc)
                    counts, warnings = drc.report_counts(report, doc)
                    self.assertEqual({rule: count for rule, count in counts.items()
                                      if rule not in warnings}, expected)

    def test_banked_assembly_domains_and_metal(self):
        BUILD.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=BUILD) as directory:
            work = Path(directory)
            pdk, spec = fixture(work)
            net = next(net for net in spec['nets'] if net['name'] == 'IN_CORE')
            path, = net['paths']
            points, segments = path['points'], path['segments']
            path.update(points=[*points[:2], [276140, 400000], [265000, 400000], [265000, 422600],
                                [300000, 422600], [300000, 170000], *points[3:]],
                        segments=[*segments[:2], 'metal5', 'metal6', 'metal3', *segments[1:]])
            with self.assertRaisesRegex(ValueError, 'IN_CORE and IN_IO on one point of metal3'):
                build(work, pdk, spec, 'shifter-short')
            net.update(name='ANA', pins=['ana.ANA', 'inv.A'])
            path.update({'from': 'ana.ANA', 'segments': segments,
                         'points': [[419935, 119000], [419935, 140000], [419935, 170000], *points[3:]]})
            spec['open_pins'] = {'aux.AUX': 'Unused auxiliary pad.', 'down.Y': 'Unused shifter output.'}
            with self.assertRaisesRegex(ValueError, 'unshifted CORE to IO signal tie'):
                build(work, pdk, spec, 'missing-domain')
            for invalid in (None, {'Z': 'IO'}, {'A': 'LEGACY'}, {'A': []}):
                spec['blocks'][0]['pin_domains'] = invalid
                with self.subTest(pin_domains=invalid), self.assertRaisesRegex(ValueError, 'pin_domains'):
                    build(work, pdk, spec, 'invalid-domain')
            spec['blocks'][0]['pin_domains'] = {'A': 'IO'}
            build(work, pdk, spec)
            layout = db.Layout()
            layout.read(str(work/'inv.gds'))
            metal = self.inputs.layers['metal6']
            layer = layout.layer(metal['gds_layer'], metal['purposes']['drawing'])
            layout.top_cell().shapes(layer).insert(db.Box(-18100, 900, -17900, 1100))
            layout.write(str(work/'inv.gds'))
            with self.assertRaisesRegex(ValueError, r'ANA and inv\.unassigned metal on one point of metal6'):
                build(work, pdk, spec, 'block-short')
