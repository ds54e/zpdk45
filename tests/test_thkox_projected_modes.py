# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check installed thick-oxide defaults against the drawn source and body pads."""

from collections import Counter
from contextlib import contextmanager
from functools import partial
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout.release import ROOT, kit_version, uses_oxide


OXIDE_SELECTED = uses_oxide(ROOT / 'tech', kit_version())
DEVICES = ('nfet_thkox', 'pfet_thkox')
SIZE = dict(W=1000, L=180, NF=1, M=1)
MARKER = 'tech/kit.json'
FIELD = 'thkox_body_modes'


def encloses(outer, inner):
    x1, y1, x2, y2 = outer
    a1, b1, a2, b2 = inner
    return x1 <= a1 and y1 <= b1 and x2 >= a2 and y2 >= b2


def touches(first, second):
    dx = min(first[2], second[2]) - max(first[0], second[0])
    dy = min(first[3], second[3]) - max(first[1], second[1])
    return dx >= 0 and dy >= 0 and (dx > 0 or dy > 0)


def connected(metal, source, body):
    remaining = set(metal) - {source}
    pending = [source]
    while pending:
        current = pending.pop()
        neighbors = {box for box in remaining if touches(current, box)}
        if body in neighbors:
            return True
        remaining.difference_update(neighbors)
        pending.extend(neighbors)
    return False


@unittest.skipUnless(OXIDE_SELECTED, 'The installed IO PCells require thick-oxide technology')
class ProjectedBodyModeTests(unittest.TestCase):
    def setUp(self):
        from generators.klayout.pdk import install_inputs
        from generators.klayout.release import LAYOUT_OPTION, Projection
        from tests import test_pcell_library

        scratch = ROOT / 'build/tmp'
        scratch.mkdir(parents=True, exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(dir=scratch)))
        self.clean = self.work / 'clean'
        install_inputs(self.clean, Projection(selected=(1, 2)))
        self.marker = json.loads((self.clean / MARKER).read_text())
        self.option = LAYOUT_OPTION
        self.double = test_pcell_library

    @contextmanager
    def relocated(self, kit):
        # Keep the checkout imports used by the layout double separate from the installed readers.
        spec = spec_from_file_location('_installed_pcells', kit / 'generators/pcells/__init__.py')
        package = module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: package}):
            spec.loader.exec_module(package)
            api = import_module(spec.name + '.zpdk45_pcells')
            with (patch.object(self.double.StubLibrary, 'current', None),
                  patch.object(self.double, 'Inputs', partial(api.tapvia.Inputs, kit))):
                yield api

    def variant(self, name):
        return shutil.copytree(self.clean, self.work / name, ignore=shutil.ignore_patterns('__pycache__'))

    def assert_connection(self, kit, boxes, *, joined):
        layers = json.loads((kit / 'tech/layers.json').read_text())['layers']
        drawing = {row['name']: (row['gds_layer'], row['purposes']['drawing']) for row in layers}

        def on(layer):
            return [box[2:] for box in boxes if box[:2] == drawing[layer]]

        # The body cut is in the separate tap active left of the transistor.
        # The source cut is in the transistor active on the tap side of poly.
        tap, *channel = sorted(on('active'))
        gate_left = min(box[0] for box in on('poly'))
        body_cut, = (cut for cut in on('contact') if encloses(tap, cut))
        source_cut, = (cut for cut in on('contact')
                       if cut[2] <= gate_left and any(encloses(active, cut) for active in channel))
        metal = on('metal1')
        source, = (pad for pad in metal if encloses(pad, source_cut))
        body, = (pad for pad in metal if encloses(pad, body_cut))
        self.assertNotEqual(source, body)
        self.assertEqual(connected(metal, source, body), joined, 'metal1 source/body connectivity')
        return source, body

    def assert_defaults(self, kit, modes):
        with self.relocated(kit) as api:
            library = api.register(self.double.DB, kit)
            layout = self.double.Layout()
            for device in DEVICES:
                with self.subTest(device=device):
                    declaration = library.layout().declarations[device]
                    body, = (p for p in declaration.params if p.name == 'body')
                    self.assertEqual(body.default, 'tied')
                    self.assertEqual(body.choices, [(mode, mode) for mode in modes])
                    default = layout.create_cell(device, 'ZPDK45', SIZE).rectangles
                    tied = layout.create_cell(device, 'ZPDK45', dict(SIZE, body='tied')).rectangles
                    self.assertEqual(Counter(default), Counter(tied))
                    pads = self.assert_connection(kit, default, joined=True)
                    if 'separate' in modes:
                        separate = api.create(layout, device, dict(SIZE, body='separate')).rectangles
                        self.assertEqual(self.assert_connection(kit, separate, joined=False), pads)
                    else:
                        with self.assertRaisesRegex(ValueError, "^Invalid body: 'separate'$"):
                            api.create(layout, device, dict(SIZE, body='separate'))

    def test_projected_defaults_and_separate_connection(self):
        self.assertEqual(self.marker[FIELD], ['tied', 'separate'])
        self.assert_defaults(self.clean, ['tied', 'separate'])
        tied_only = self.variant('tied-only')
        (tied_only / MARKER).write_text(json.dumps(dict(self.marker, thkox_body_modes=['tied'])))
        self.assert_defaults(tied_only, ['tied'])

    def test_older_kit_without_the_projected_field(self):
        older = self.variant('older')
        marker = self.marker.copy()
        del marker[FIELD]
        (older / MARKER).write_text(json.dumps(marker))
        (older / self.option).unlink()
        self.assert_defaults(older, ['tied'])

    def test_rejects_malformed_lists_before_registration_or_drawing(self):
        faults = (
            ('reversed', ['separate', 'tied'], {}),
            ('unknown', ['tied', 'separate', 'floating'], {'body': 'floating'}),
            ('repeated', ['tied', 'separate', 'separate'], {}),
            ('string', 'tied', {'body': 'tie'}),
            ('null', None, {}),
            ('empty', [], {}),
        )
        original = (self.clean / MARKER).read_bytes()
        for name, modes, parameters in faults:
            kit = self.variant(name)
            marker = kit / MARKER
            marker.write_text(json.dumps({**self.marker, FIELD: modes}))
            reason = rf'^tech/kit\.json: {FIELD}\b.*{re.escape(repr(modes))}$'
            with self.relocated(kit) as api:
                with (self.subTest(fault=name, entry='register'),
                      patch.object(self.double.StubLibrary, '__init__', side_effect=AssertionError(
                          'Constructed a library before rejecting the marker')),
                      self.assertRaisesRegex(ValueError, reason)):
                    api.register(self.double.DB, kit)
                for device in DEVICES:
                    with (self.subTest(fault=name, device=device),
                          patch.object(api.thkox, 'Inputs', side_effect=AssertionError(
                              'Started geometry before rejecting the marker')),
                          self.assertRaisesRegex(ValueError, reason)):
                        api.thkox.thkox(device, root=kit, **SIZE, **parameters)
            marker.write_bytes(original)
            self.assert_defaults(kit, ['tied', 'separate'])
