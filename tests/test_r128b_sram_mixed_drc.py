# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the mirrored SRAM seam and the converter's routed output pins."""
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import klayout.db as db

from checks.sram.timing.check import _release_kit
from checks.status_inputs import installed_digest
from examples.mixed.converter.layout import CONTROLLER_Y, DIE, PAD_ACCESS, compact_waypoints
from generators.io import views
from generators.klayout import generate, pdk, release
from generators.pcells.tapvia import Inputs, ROOT
from generators.sram import install
from generators.sram.contract import resolve_member
from generators.sram.core.layout import Core
from generators.sram.liberty_release import SYNTHETIC
from generators.top.description import route_paths
from generators.top.routing import Routing
from tests.test_sram_family_install import fixture_release
from tools import zpdk45_drc as drc
from tools.sram_tile_invariance import FROZEN_MEMBERS


class PhysicalRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(dir=build)))
        cls.doc = generate.load_tech(projection=release.Projection(selected=(6, 0)))
        cls.deck = generate.generate(cls.work, doc=cls.doc)/'drc/zpdk45.drc'

    def violations(self, path):
        report = path.with_suffix('.lyrdb')
        drc.invoke_deck(drc.executable('klayout'), self.deck,
                        ['-rd', f'input={path}', '-rd', f'report={report}'], None)
        drc.report_complete(report, self.deck, self.doc)
        counts, warnings = drc.report_counts(report, self.doc)
        return {key: count for key, count in counts.items() if key not in warnings}

    def test_mirrored_bitline_landings(self):
        contract = resolve_member('ZPDK45_SRAM_8X4')
        for version, expected in (((6, 0), {}), ((5, 5), {'METAL2.5': 16})):
            with self.subTest(version=version), patch('generators.sram.core.layout.kit_version', return_value=version):
                path = self.work/f'core-{version[0]}.gds'
                Core(contract).write_gds(path)
                self.assertEqual(self.violations(path), expected)

    def test_tiled_compiler_preserves_shipped_members(self):
        for size in ('4x2', '8x2', '8x4'):
            with self.subTest(size=size):
                out = self.work / size
                result = subprocess.run(
                    [sys.executable, '-B', ROOT/'tools/sram_tiled_compiler.py',
                     'compile', '--size', size, '--out', out], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = FROZEN_MEMBERS[f'ZPDK45_SRAM_{size.upper()}']
                self.assertEqual(sha256((out/'core.gds').read_bytes()).hexdigest(), expected[0])

    def test_member_install_and_verify_follow_target_kit(self):
        master = 'ZPDK45_SRAM_8X4'
        kit, source = self.work/'target', self.work/'timing'
        _release_kit(kit)
        fixture_release(source, master)
        target = release.kit_version(kit/'tech')
        checkout = (5, 5) if target >= (6, 0) else (6, 0)
        with patch('generators.sram.core.layout.kit_version', return_value=checkout):
            install.install_member_views(kit, master, source, provenance=SYNTHETIC)
            _, views = install.verify_member_views(kit, master, provenance=SYNTHETIC)
        expected = self.work/'target.gds'
        Core(resolve_member(master), selected=target).write_gds(expected)
        self.assertEqual(views[0].read_bytes(), expected.read_bytes())

    def test_vertical_pin_landing_is_reversible(self):
        tech = Inputs()
        width = int(tech.value('width', 'metal2'))
        x, y = 164525, 336070
        points = [(x, y - 1000), (x, y)]
        ends = ('metal1', 'metal2')
        for direction in (1, -1):
            route = Routing(tech, DIE)
            route.path('data1', points[::direction], ['metal1'], ends[::direction])
            landing, = [db.Box(*box) for layer, box in route.geometry['data1'] if layer == 'metal2']
            self.assertEqual(landing.width(), width)
            self.assertEqual(landing.center(), db.Point(x, y))
            cut, = [db.Box(*box) for layer, box in route.geometry['data1'] if layer == 'via1']
            required = cut.enlarged(0, int(tech.rule('METAL2.3')))
            self.assertTrue((db.Region(required) - db.Region(landing)).is_empty())

    def test_controller_outputs(self):
        pad = self.work/'pad.gds'
        views.write_gds(views.build('IO_OUT'), pad)
        layout = db.Layout()
        layout.read(str(pad))
        top = layout.create_cell('OUTPUTS')
        for x in (480000, 720000):
            top.insert(db.CellInstArray(layout.cell('IO_OUT').cell_index(), db.Trans(x, 480000)))
        tech = Inputs()

        def draw(cell, layer, box):
            spec = tech.layers[layer]
            index = cell.layout().layer(spec['gds_layer'], spec['purposes']['drawing'])
            cell.shapes(index).insert(db.Box(*box))

        # Local portions of the two south-edge controller routes in die DBU.
        # Preserve the data[1] U-turn and the entire data[3] M3 island up to via3.
        for box in ((164455, 336000, 164595, 336355), (164455, 336215, 164875, 336355),
                    (164735, 336000, 164875, 336355), (164735, 336000, 165435, 336140),
                    (149335, 336000, 149475, 340065)):
            draw(top, 'metal2', box)
        draw(top, 'via2', (149335, 339855, 149475, 339995))
        draw(top, 'metal3', (149265, 339855, 161025, 339995))

        for broken in (False, True):
            version = (5, 5) if broken else (6, 0)
            with self.subTest(broken=broken), patch('examples.mixed.converter.layout.kit_version', return_value=version):
                coupon = layout.dup()
                routes = Routing(tech, DIE)
                for pin, port, start, x in (
                        ('data1', 'data[1]', PAD_ACCESS['data1'], 164525),
                        ('data3', 'data[3]', PAD_ACCESS['data3'], 149405),
                        ('CMP', 'cmp', (132005, 227005), 184685)):
                    end = (x, 336070)
                    layers, bends = compact_waypoints(pin, start, end, 'metal2', tuple(CONTROLLER_Y).index(port))
                    if broken and pin == 'data1':
                        # Restore the original all-sided via landing on the U-turn.
                        box = dict(routes.stack(1, 2))['metal2']
                        routes.add(pin, 'metal2', tuple(v + d for v, d in zip(box, end*2)))
                    points = [list(p) for p in (start, *bends, end)]
                    net = dict(name=pin, pins=[pin, port], layers=[f'metal{i}' for i in layers],
                               paths=[{'from': pin, 'to': port, 'points': points}])
                    access = {pin: [('metal2' if pin == 'CMP' else 'metal1', *start)], port: [('metal2', *end)]}
                    route, = route_paths(net, access, int(tech.grid), tech.layers.keys())
                    routes.path(pin, *route)
                for shapes in routes.geometry.values():
                    for layer, box in shapes:
                        draw(coupon.top_cell(), layer, box)
                path = self.work/f'outputs-{broken}.gds'
                coupon.write(str(path))
                self.assertEqual(self.violations(path), {'METAL2.2': 3, 'METAL3_ANTENNA': 3} if broken else {})

    def test_frozen_installations(self):
        for version, expected in (
                ((4, 5), 'c86a7f8c76bc11932219d19212601df665ec1c3add4d13ca07d7e26cb6709d20'),
                ((5, 0), 'bcba925f824c351981d0d896b733d5045dbce717d12fd124b9783b653c9164a1'),
                ((5, 5), 'f3332dc43b71cbade44d756f3f1617df224464a7cf038016ccfd8bd3bb7223cb')):
            with self.subTest(version=version):
                kit = pdk.build(self.work/'kit'/'.'.join(map(str, version)), selected=version)
                self.assertEqual(installed_digest(kit), expected)
