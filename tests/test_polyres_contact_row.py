# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify release gating and native DRC/LVS for contacted poly resistor heads."""
from copy import deepcopy
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import klayout.db as db

from checks.lvs.devices import res_fixtures
from checks.pcells.common import drawing
from generators.klayout import pdk, release
from generators.klayout.manifest import executable
from generators.pcells import passive, res_poly
from generators.pcells.tapvia import Inputs, ROOT
from generators.pcells.zpdk45_pcells import create, register, res_poly_hr
from tools import zpdk45_drc, zpdk45_lvs


WIDTHS = (100, 300, 1000, 2000, 5000)
LENGTH = 500
RELEASE = (6, 0)


def resistor(kind, width, version):
    params = dict(W=width, L=LENGTH, kit_version=version)
    if kind == 'res_poly':
        return res_poly(**params)
    return res_poly_hr(**params).geometry


class ContactRowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = Inputs()
        cls.size = int(cls.inputs.rule('CONTACT.1'))
        cls.pitch = cls.size + int(cls.inputs.rule('CONTACT.2'))
        cls.enc = int(cls.inputs.rule('CONTACT.5'))

    def assert_heads(self, kind, width, version):
        geometry = resistor(kind, width, version)
        input_layer = self.inputs.layers['contact']
        cuts = [r for r in geometry.rectangles
                if (r.layer, r.datatype) == (input_layer['gds_layer'], input_layer['purposes']['drawing'])]
        width_dbu = int(width / self.inputs.dbu_nm)
        length_dbu = int(LENGTH / self.inputs.dbu_nm)
        spacing = int(self.inputs.rule('PRJ.POLYRES.2'))
        metal_enc = int(max(self.inputs.rule('CONTACT.4'), self.inputs.rule('METAL1.3')))
        metal_min = int(self.inputs.rule('METAL1.1'))
        ys = list(range(0, width_dbu - 2*self.enc - self.size + 1, self.pitch))
        if version < RELEASE:
            ys = [0]
        terminal_names = ('A', 'B') if kind == 'res_poly' else ('a', 'b')
        head_xs = (-spacing - self.size, length_dbu + spacing)
        for name, x in zip(terminal_names, head_xs):
            expected = [(x, y, x + self.size, y + self.size) for y in ys]
            head = [(r.x1, r.y1, r.x2, r.y2) for r in cuts if r.x1 == x]
            self.assertEqual(head, expected)
            pad, = geometry.terminals[name]
            left, bottom = x - metal_enc, -metal_enc
            self.assertEqual((pad.x1, pad.y1, pad.x2, pad.y2),
                             (left, bottom, max(x + self.size + metal_enc, left + metal_min),
                              max(expected[-1][3] + metal_enc, bottom + metal_min)))
            self.assertEqual(geometry.rectangles.count(pad), 1)
        metal = self.inputs.layers['metal1']
        metal_shapes = {r for r in geometry.rectangles
                        if (r.layer, r.datatype) == (metal['gds_layer'], metal['purposes']['drawing'])}
        self.assertEqual(metal_shapes, {pad for pads in geometry.terminals.values() for pad in pads})
        if kind == 'res_poly_hr':
            sub, = geometry.terminals['sub']
            cuts = [r for r in cuts if r.x1 > sub.x2]
        self.assertEqual(len(cuts), 2 * len(ys))
        return len(ys)

    def test_release_geometry(self):
        kinds = ('res_poly', 'res_poly_hr')
        second_cut = 2*self.enc + self.size + self.pitch
        widths = (*WIDTHS, (second_cut - self.inputs.grid)*self.inputs.dbu_nm,
                  second_cut*self.inputs.dbu_nm)
        for kind, width in product(kinds, widths):
            with self.subTest(kind=kind, width=width):
                for version in ((4, 0), (4, 5), (5, 0), (5, 5)):
                    self.assertEqual(self.assert_heads(kind, width, version), 1)
                self.assertEqual(resistor(kind, width, (4, 5)), resistor(kind, width, (5, 5)))
                count = self.assert_heads(kind, width, RELEASE)
                self.assertEqual(resistor(kind, width, RELEASE), resistor(kind, width, (6, 1)))
                if width == 100:
                    self.assertEqual(count, 1)
                if width == 5000:
                    self.assertGreaterEqual(count, 30)

    def test_installed_projection_round_trip(self):
        legacy = ((4, 0), (4, 5), (5, 0), (5, 5))
        paths = ('generators/pcells/passive.py', 'generators/pcells/zpdk45_pcells.py')
        source = tuple((ROOT / path).read_bytes() for path in paths)
        with TemporaryDirectory() as folder:
            kit = Path(folder)
            pdk.install_inputs(kit, release.Projection(selected=legacy[0]))
            original = tuple((kit / path).read_bytes() for path in paths)
            for old, current in zip(original, source):
                self.assertNotEqual(old, current)
            for version in (*legacy[1:], RELEASE, *reversed(legacy)):
                with self.subTest(version=version):
                    pdk.install_inputs(kit, release.Projection(selected=version))
                    self.assertEqual(tuple((kit / path).read_bytes() for path in paths),
                                     source if version == RELEASE else original)

    def test_native_shared_open_control(self):
        contact = self.inputs.layers['contact']
        app = executable('klayout')
        with TemporaryDirectory() as folder:
            for version, count in (((5, 5), 1), (RELEASE, 7)):
                with self.subTest(version=version):
                    work = Path(folder) / '.'.join(map(str, version))
                    kit = work / 'kit'
                    pdk.install_inputs(kit, release.Projection(selected=version))
                    with patch.object(passive, '_res_poly_kit_version', return_value=version):
                        row, = (case for case in res_fixtures.fault_cases() if case['id'] == 'N-OPEN')
                    self.assertEqual(row['expected'], 'mismatch')
                    baseline, fault = row['baseline'], row['fault']
                    cuts = [r for r in baseline['shapes'] if (r.layer, r.datatype) ==
                            (contact['gds_layer'], contact['purposes']['drawing'])]
                    left = [r for r in cuts if r.x2 < 0]
                    self.assertEqual(len(left), count)
                    self.assertEqual(len(cuts), 2 * count)
                    self.assertEqual(fault['shapes'], [r for r in baseline['shapes'] if r not in left])
                    self.assertEqual(fault['labels'], baseline['labels'])
                    for code, case in enumerate((baseline, fault)):
                        layout = work / f"{case['name']}.gds"
                        reference = layout.with_suffix('.json')
                        res_fixtures.write_layout(case, layout)
                        reference.write_text(json.dumps(case['reference']))
                        self.assertEqual(zpdk45_lvs.run(layout, reference, layout.with_suffix('.lvsdb'),
                                                        app, kit=kit, timeout=90), code)

    def test_native_drc_and_lvs(self):
        with TemporaryDirectory() as folder:
            work = Path(folder)
            kit = work / 'kit'
            pdk.install_inputs(kit, release.Projection(selected=RELEASE))
            gds, reference, bad_spacing = self.write_coupons(kit, work)
            app = executable('klayout')
            deck, doc = zpdk45_drc.deck(work, kit / 'tech')
            for path, violations in ((gds, set()), (bad_spacing, {'CONTACT.2'})):
                report = path.with_suffix('.lyrdb')
                zpdk45_drc.invoke_deck(app, deck, ['-rd', f'input={path}', '-rd', f'report={report}'], 90)
                zpdk45_drc.report_complete(report, deck, doc)
                counts, warnings = zpdk45_drc.report_counts(report, doc)
                self.assertEqual(counts.keys() - warnings, violations)

            wrong_width = deepcopy(reference)
            wrong_width['devices'][0]['parameters']['W'] += float(self.inputs.grid*self.inputs.dbu_nm)
            for index, expected in enumerate((reference, wrong_width)):
                source = work / f'reference_{index}.json'
                source.write_text(json.dumps(expected))
                report = source.with_suffix('.lvsdb')
                self.assertEqual(zpdk45_lvs.run(gds, source, report, app, kit=kit, timeout=90), index)

    def write_coupons(self, kit, work):
        register(db, kit)
        layout = db.Layout()
        layout.dbu = float(self.inputs.dbu_nm / 1000)
        top = layout.create_cell('POLYRES_CONTACT_ROWS')
        metal = self.inputs.layers['metal1']
        labels = layout.layer(metal['gds_layer'], metal['purposes']['label'])
        gds = work / 'rows.gds'
        reference = dict(schema_version=2, circuit=top.name, expected_nets=[], devices=[])
        for index, (kind, width) in enumerate(product(('res_poly', 'res_poly_hr'), WIDTHS)):
            geometry = resistor(kind, width, RELEASE)
            y = int(index * 10000 / self.inputs.dbu_nm)
            cell = layout.create_cell(f'{kind}_{width}')
            if kind == 'res_poly':
                variant = create(layout, kind, dict(W=width, L=LENGTH))
                cell.insert(db.CellInstArray(variant.cell_index(), db.Trans()))
            else:
                drawing(layout, cell, geometry.rectangles)
            top.insert(db.CellInstArray(cell.cell_index(), db.Trans(0, y)))
            prefix = f'X{index}'
            for name, (pad,) in geometry.terminals.items():
                net = prefix + name.upper()
                top.shapes(labels).insert(db.Text(net, db.Trans((pad.x1+pad.x2)//2, y + (pad.y1+pad.y2)//2)))
                reference['expected_nets'].append([net])
            # The shipped recognizer compares both marked bodies as res_poly,
            # with the HR tap separately present on its own labelled net.
            reference['devices'].append(dict(name=prefix, device='res_poly',
                terminals={name: prefix + name for name in ('A', 'B')},
                parameters=dict(W=width, L=LENGTH)))
        top.flatten(True)
        layout.write(str(gds))
        contact = self.inputs.layers['contact']
        shapes = top.shapes(layout.layer(contact['gds_layer'], contact['purposes']['drawing']))
        # The second coupon has two cuts per head. Shift an upper cut one
        # grid step toward its neighbour while retaining both enclosures.
        bad_cut = next(s for s in shapes.each()
                       if s.box.left < 0 and s.box.bottom == int(10000/self.inputs.dbu_nm) + self.pitch)
        bad_cut.box = bad_cut.box.moved(0, -int(self.inputs.grid))
        bad_spacing = work / 'bad_spacing.gds'
        layout.write(str(bad_spacing))
        return gds, reference, bad_spacing
