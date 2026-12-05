# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast checks for routed extraction input refusals and node allocation."""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.digital.rcx import allocation, geometry, routed, spef, wire
from generators.pex.corners import Corner


class RoutedGeometryTests(unittest.TestCase):
    def test_geometry_snapshot_checks_saved_digests(self):
        build = Path('build').resolve()
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=build) as folder:
            work = Path(folder)
            flow = work / 'flow'
            flow.mkdir()
            (flow / 'routed.def').write_text('bound geometry')
            data = {'routed.def': routed.digest(flow / 'routed.def')}
            (flow / 'routed.def').write_text('changed geometry')
            with self.assertRaisesRegex(ValueError, 'changed while copying routed.def'):
                routed.snapshot_route(flow, work, data)

    def test_geometry_records_and_faults(self):
        text = ('BLOCK\tsample\t2000\nNET\ta\tSIGNAL\nPIN\t\ta\tINPUT\n'
                'ACCESS\tmetal1\t0\t0\t140\t140\n'
                'VIA\tVIA1\t70\t70\nVBOX\tvia1\t5\t5\t135\t135\nEND\n')
        route = geometry.read_odb_geometry(text)
        self.assertEqual(route.units, 2000)
        self.assertEqual(route.nets['a'].pins['a'], ('I', [('metal1', 0, 0, 140, 140)]))
        self.assertEqual(route.nets['a'].vias, [('VIA1', 70, 70, [('via1', 5, 5, 135, 135)])])
        for bad, message in (
            (text.replace('END\n', ''), 'Incomplete'),
            (text.replace('VIA\tVIA1\t70\t70\n', ''), 'Orphan'),
            (text.replace('\t135\t135', '\t5\t135'), 'Nonpositive'),
            (text.replace('\tSIGNAL', '\tANALOG'), 'Unsupported'),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                geometry.read_odb_geometry(bad)

    def test_routed_verilog_bus_is_independent_of_route(self):
        master = {'BUF': {'A': ('I', 'SIGNAL'), 'Y': ('O', 'SIGNAL'),
                          'VDD': ('B', 'POWER'), 'VSS': ('B', 'GROUND')}}
        top = 'module sample (d,q); input [1:1] d; output q; BUF u (.A(d[1]),.Y(q)); endmodule'
        segments = {
            'd[1]': geometry.Net('signal', {'d[1]': ('I', []), 'u/A': ('I', [])}),
            'q': geometry.Net('signal', {'q': ('O', []), 'u/Y': ('O', [])}),
            'VDD': geometry.Net('pg', {'VDD': ('B', []), 'u/VDD': ('B', [])}),
            'VSS': geometry.Net('pg', {'VSS': ('B', []), 'u/VSS': ('B', [])}),
        }
        route = geometry.Route('sample', 2000, {'u': ('BUF', 'R' + '0', 0, 0)}, segments)
        inventory = geometry.logical_inventory(top, master, route)
        self.assertEqual(inventory.nets['d[1]'].terminals,
                         (spef.Terminal('d[1]', 'I'), spef.Terminal('u/A', 'I', 'BUF')))
        with self.assertRaisesRegex(ValueError, 'endpoints differ'):
            geometry.logical_inventory(top.replace('.A(d[1])', '.A(q)'), master, route)

    def test_top_port_boxes_must_land_on_one_routed_component(self):
        from klayout import db

        tech = {'dbu_nm': 1, 'layers': {'metal1': {'type': 'conductor'}}}
        boxes = [('metal1', 0, 0, 70, 70), ('metal1', 140, 0, 210, 70)]
        port = geometry.Net('signal', {'a': ('I', boxes)})
        route = geometry.Route('sample', 1000, {}, {'a': port})
        disconnected = {'a': geometry.mask_regions(boxes, db)}
        with self.assertRaisesRegex(ValueError, '^Split port a$'):
            geometry.contacts(route, disconnected, tech, db)

        bridge = ('metal1', 70, 0, 140, 70)
        connected = {'a': geometry.mask_regions([*boxes, bridge], db)}
        self.assertEqual(len(geometry.contacts(route, connected, tech, db)['a']['a']), 2)
        # A separately verified master conductor can join multiple routed contacts.
        instance = replace(port, pins={'u/A': ('I', boxes)})
        instance_route = replace(route, nets={'a': instance})
        self.assertEqual(len(geometry.contacts(instance_route, disconnected, tech, db)['a']['u/A']), 2)

    def test_stale_outputs_are_removed_when_extraction_fails(self):
        build = Path('build').resolve()
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=build) as folder:
            work = Path(folder)
            out = work / 'result'
            out.mkdir()
            for name in routed.OUTPUTS:
                (out / name).write_text('earlier output')
            with patch.object(routed, '_run', side_effect=ValueError('missing extraction input')):
                with self.assertRaisesRegex(ValueError, 'missing extraction input'):
                    routed.run(work / 'kit', work / 'flow', 'typ', out)
            self.assertFalse(out.exists())

    def test_refuses_an_output_directory_with_unrelated_files(self):
        build = Path('build').resolve()
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=build) as folder:
            work = Path(folder)
            out = work / 'result'
            out.mkdir()
            (out / 'unrelated').write_text('keep this')
            with self.assertRaisesRegex(ValueError, 'outside the extraction contract'):
                routed.run(work / 'kit', work / 'flow', 'typ', out)
            self.assertEqual((out / 'unrelated').read_text(), 'keep this')


class RoutedAllocationTests(unittest.TestCase):
    def test_two_facing_spans_use_overlap_length_and_midpoint(self):
        rects = [('a', (0, 0, 900, 70)), ('a', (1200, 0, 1500, 70)),
                 ('b', (0, 140, 900, 210)), ('b', (1200, 140, 1500, 210))]
        request = {'order': ['metal2'], 'substrate': 'VSS',
                   'shapes': [dict(net=n, layer='metal2', rect=r) for n, r in rects]}
        field = {'components': [dict(a='a', b='b', kind='lateral', farads=8e-18)],
                 'area_tiles': [], 'substrate_edges': []}
        spans = allocation.cap_spans(request, field)['a', 'b']
        observed = {}
        for fraction, locations in spans:
            key = locations['a'][1]
            self.assertEqual(key, locations['b'][1])
            observed[key] = observed.get(key, 0) + fraction
        self.assertEqual(observed, {450: 0.75, 1350: 0.25})

    def test_reference_folding_scales_once_and_preserves_physical_mutual(self):
        inventory = spef.Inventory('sample', {
            n: spef.LogicalNet('signal', (spef.Terminal(n, 'I'), spef.Terminal(n + '_end', 'O')))
            for n in ('a', 'b')})
        inventory.nets['VSS'] = spef.LogicalNet('pg', (spef.Terminal('VSS', 'B'),))
        native = {n: {'points': {'1': [0, y, 'metal2'], '2': [300, y, 'metal2']},
                      'landings': {n: 1, n + '_end': 2}, 'resistors': [[1, 2, 1]],
                      'anchors': [[1, [0, y, 'metal2']], [2, [300, y, 'metal2']]]}
                  for n, y in [('a', 35), ('b', 175)]}
        request = {'order': ['metal2'], 'substrate': 'VSS',
                   'shapes': [{'net': 'a', 'layer': 'metal2', 'rect': (0, 0, 400, 70)},
                              {'net': 'b', 'layer': 'metal2', 'rect': (0, 140, 400, 210)}]}
        caps = [dict(a='a', b='b', farads=2e-18), dict(a='VSS', b='a', farads=4e-18)]
        report = {'components': [dict(caps[0], kind='lateral'), dict(caps[1], kind='substrate_area')],
                  'area_tiles': [{'a': 'a', 'b': 'VSS', 'upper': 'metal2', 'lower': 'substrate',
                                  'rect': (0, 0, 400, 70)}], 'substrate_edges': [], 'notices': []}
        field = dict(caps=caps, report=report)
        corner = Corner('typ', Decimal('1'), Decimal('1'), Decimal('1'), Decimal('0.386'))
        for factor in ('0.95', '1.00', '1.05'):
            selected = replace(corner, interconnect_c_multiplier=Decimal(factor))
            nets, mutual, records = wire.assemble(inventory, native, request, field, selected, 1)
            self.assertEqual(nets['VSS'].exclusion, 'power-ground')
            self.assertEqual(nets['a'].ground, (spef.Ground(2, 4e-18 * float(factor)),))
            self.assertEqual(mutual, (spef.Mutual(('a', 2), ('b', 2), 2e-18 * float(factor)),))
            self.assertEqual([row['treatment'] for row in records], ['mutual', 'ground'])
        with self.assertRaisesRegex(ValueError, 'beyond'):
            wire.assemble(inventory, native, request,
                          dict(field, report=dict(report, notices=['width beyond range'])), corner, 1)
