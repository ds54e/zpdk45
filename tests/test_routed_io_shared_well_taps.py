# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Routed IO extraction binds well taps and forwards the LVS timeout."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import klayout.db as db

from generators.klayout import lvs, routed_io as klayout_io
from generators.pcells.tapvia import Inputs
from generators.pex import routed_io

ROOT = Path(__file__).resolve().parents[1]
CUT = 60


class SharedWellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        doc = lvs.load_tech(ROOT/'tech')
        cls.spec = lvs.device_specification(doc)['devices']
        cls.oxide, = lvs.excluded_markers(doc)
        cls.inputs = Inputs()

    def layout(self, model):
        """Two devices of one model on one well, separated by one shared tap."""
        item = self.spec[model]
        well, implant, tap_implant = item['well'], item['implant'], item['opposite_implant']
        self.masks = {name: db.Region() for name in self.inputs.layers}
        self.nets = {}

        def draw(layer, box):
            self.masks[layer].insert(box)
            return box

        def route(net, cut):
            draw('contact', cut)
            self.nets.setdefault(net, {}).setdefault('metal1', db.Region()).insert(cut.enlarged(10))
            return cut

        draw(well, db.Box(-1000, -1000, 5000, 1000))
        self.tap = draw('active', db.Box(1000, 0, 1300, 240))
        draw(tap_implant, db.Box(900, -100, 1400, 340))
        route('rail', db.Box(1100, 90, 1100+CUT, 90+CUT))
        self.islands = []
        for number, x in enumerate((0, 2000), 1):
            if model.startswith('dio'):
                self.islands.append(draw('active', db.Box(x, 0, x+330, 240)))
                draw(implant, db.Box(x-100, -100, x+430, 340))
                route(f'k{number}', db.Box(x+90, 90, x+90+CUT, 90+CUT))
                continue
            self.islands.append(draw('active', db.Box(x, 0, x+720, 240)))
            draw('poly', db.Box(x+330, -40, x+390, 320))
            draw(implant, db.Box(x-100, -100, x+820, 340))
            draw('vtg', db.Box(x-100, -100, x+820, 340))
            for net, offset in ((f'd{number}', 90), (f's{number}', 540), (f'g{number}', 330)):
                y = 245 if net[0] == 'g' else 90
                route(net, db.Box(x+offset, y, x+offset+CUT, y+CUT))
        return item

    def devices(self):
        return list(routed_io.drawn_devices(db, self.masks, self.nets, self.inputs, self.spec, self.oxide))

    def test_mos_body_binds_to_the_shared_tap_not_to_sibling_diffusion(self):
        for model in ('nfet_core', 'pfet_core'):
            with self.subTest(model=model):
                self.layout(model)
                devices = self.devices()
                self.assertEqual({device.device for device in devices}, {model})
                self.assertEqual(len(devices), 2)
                for device in devices:
                    self.assertEqual(device.terminals['B'].net, 'rail')
                    self.assertEqual({device.terminals[pin].net for pin in 'DS'} & {'rail'}, set())
                gates = (self.masks['active'] & self.masks['poly']).merged()
                tap = routed_io.well_tap(self.masks['active'], gates, self.masks, self.spec[model],
                                         self.masks[self.spec[model]['well']])
                self.assertEqual(tap.merged().bbox(), self.tap)
                self.assertTrue((tap & db.Region(self.islands)).is_empty())

    def test_diode_anode_and_cathode_stay_separate_when_clamps_share_a_well(self):
        for model in ('dio_np', 'dio_pn'):
            with self.subTest(model=model):
                item = self.layout(model)
                devices = self.devices()
                self.assertEqual(len(devices), 2)
                self.assertEqual({device.terminals[item['well_terminal']].net for device in devices}, {'rail'})
                self.assertEqual({device.terminals[item['junction_terminal']].net for device in devices},
                                 {'k1', 'k2'})

    def test_missing_or_wrong_implant_tap_is_rejected(self):
        for model in ('nfet_core', 'dio_np'):
            with self.subTest(model=model):
                item = self.layout(model)
                self.masks[item['opposite_implant']] = db.Region()
                with self.assertRaisesRegex(ValueError, 'well tap'):
                    self.devices()


class TimeoutForwardingTests(unittest.TestCase):
    def test_pex_run_forwards_timeout_to_routed_comparison(self):
        class Stop(Exception):
            pass

        seen = {}

        def compare(*args, **kwargs):
            seen.update(kwargs)
            raise Stop

        with TemporaryDirectory() as work, \
                patch.object(routed_io, 'layout_rc') as rc, \
                patch.object(routed_io.routed_io, 'read_reference'), \
                patch.object(routed_io, 'field_references'), \
                patch.object(routed_io.routed_io, 'compare', compare):
            work = Path(work)
            for name in ('layout.gds', 'reference.cdl', 'klayout'):
                (work/name).write_text('x')
            rc.selected_corner.return_value.selector = 'typ'
            with self.assertRaises(Stop):
                routed_io.run(work/'layout.gds', 'top', work/'reference.cdl', work/'out.spice', work/'klayout',
                              1, None, 'typ', [], timeout=12.5)
        self.assertEqual(seen['timeout'], 12.5)

    def test_compare_forwards_timeout_to_every_lvs_subprocess(self):
        import tools.zpdk45_lvs as tool

        calls = []

        def invoke(stage, command, timeout=None):
            calls.append(('invoke', timeout))
            return type('Result', (), dict(stdout='ZPDK45_ROUTED_IO_MARKED\n'))()

        def run(*args, **kwargs):
            calls.append(('run', kwargs.get('timeout')))
            return 0

        reference = type('Reference', (), dict(nets=('a',), specification={}))()
        with TemporaryDirectory() as work:
            work = Path(work)
            (work/'layout.gds').write_text('x')
            (work/'source.cdl').write_text('x')
            with patch.object(klayout_io, 'read_reference', return_value=reference), \
                    patch.object(klayout_io.lvs, 'routed_io_enabled', return_value=True), \
                    patch.object(klayout_io.lvs, 'load_tech'), \
                    patch.object(klayout_io.netlist_ref, 'dumps', return_value='{}'), \
                    patch.object(tool, 'routed_layout_policy', return_value={}), \
                    patch.object(tool, 'lvs_invoke', invoke), patch.object(tool, 'run', run):
                self.assertEqual(klayout_io.compare(work/'layout.gds', work/'source.cdl', work/'r.lvsdb',
                                                    'klayout', 'top', timeout=7.5), 0)
        self.assertEqual(calls, [('invoke', 7.5), ('run', 7.5)])

