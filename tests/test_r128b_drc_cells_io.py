# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise DRC fixtures, connected ports, folded transistors and segmented pad access."""
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import klayout.db as db

from checks.cells import euler, junction_geometry
from checks.drc.fixtures import case, validate_case
from checks.io import segmented
from generators.digital.stdcells import euler_v2 as v2, install
from generators.io.frame import CORE_METAL, Frame
from generators.io.segmented import build_cell, catalog
from generators.io.views import wide_spacing_tiers, write_gds
from generators.klayout import release
from generators.klayout.generate import load_tech


class ContactClearance(unittest.TestCase):
    def test_contact_to_active_isolated_from_implant_edges(self):
        doc = load_tech()
        rules = {r['id']: r for r in doc['rules.json']['rules']}
        rule = rules['CONTACT.7']
        for bad in (False, True):
            with self.subTest(bad=bad):
                spec = case(rule, bad, doc=doc)
                validate_case(spec, doc)
                self.assertEqual(spec['expected'], [rule['id']] if bad else [])
                shapes = spec['shapes']
                (left, bottom, right, top), = [b for layer, *b in shapes if layer == 'nimplant']
                active_top, = [y2 for layer, *_, y2 in shapes if layer == 'active']
                contacts = [b for layer, *b in shapes if layer == 'contact']
                self.assertEqual(len(contacts), 2)
                for x1, y1, x2, y2 in contacts:
                    self.assertGreaterEqual(min(x1-left, y1-bottom, right-x2, top-y2),
                                            rules['IMPLANT.2']['value'])
                self.assertEqual(max(b[1] for b in contacts) - active_top,
                                 rule['value'] - (2.5 if bad else 0))

    def test_resistor_overlap_has_two_usable_leads(self):
        doc = load_tech()
        rules = {r['id']: r for r in doc['rules.json']['rules']}
        rule = rules['PRJ.POLYRES.3']
        for bad in (False, True):
            spec = case(rule, bad, doc=doc)
            validate_case(spec, doc)
            self.assertEqual(spec['expected'], [rule['id']] if bad else [])
            shapes = {layer: bounds for layer, *bounds in spec['shapes']}
            left, bottom, right, top = shapes['polyres']
            x1, y1, x2, y2 = shapes['contact']
            self.assertEqual(left <= x1 < x2 <= right and bottom <= y1 < y2 <= top, bad)
            if bad:
                a, b, c, d = shapes['poly']
                self.assertGreaterEqual(min(a-left, right-c), rules['PRJ.POLYRES.1']['value'])
                self.assertGreaterEqual(min(bottom-b, d-top),
                                        rules['PRJ.POLYRES.2']['value'] + rules['CONTACT.1']['value'])
                self.assertGreaterEqual(min(x1-a, c-x2), rules['CONTACT.5']['value'])


class FoldedTransistors(unittest.TestCase):
    def test_finger_count_and_junctions_match_the_drawing(self):
        name = 'NAND2_X2'
        cell = v2.place(name).cell
        _, views, _ = v2._compile_cell((name, 0, (6, 0)))
        cdl = views[name+'.cdl'].decode()
        self.assertIn('NF=1 M=2', cdl)
        self.assertIn('NF=2 M=1', cdl)
        layout = views[name+'.gds']
        lef = install._euler_abstract(name, views[name+'.lef'].decode(), layout, selected=(6, 0))
        path = Path(self.enterContext(TemporaryDirectory())) / (name+'.gds')
        path.write_bytes(layout)
        with patch.object(release, 'kit_version', return_value=(6, 0)):
            euler.check_views(path, lef, cdl, cell)
            junction_geometry.compare(cell, cdl, folded=True)
            broken = cdl.replace(' M=2', ' M=1', 1)
            with self.assertRaisesRegex(AssertionError, 'CDL finger count differs'):
                euler.check_views(path, lef, broken, cell)
            with self.assertRaisesRegex(AssertionError, 'written junction geometry differs'):
                junction_geometry.compare(cell, broken, folded=True)
            # The generic netlist reader defaults a missing M to one. The cell must state it.
            with self.assertRaisesRegex(AssertionError, 'Unexpected cell multiplicity'):
                euler.check_views(path, lef, cdl.replace(' M=1', '', 1), cell)

    def test_instance_count_must_be_explicit_and_positive(self):
        line = 'M1 D G S B nfet_core W=200n L=50n AS=2e-14 AD=3e-14 PS=6e-7 PD=7e-7 NF=1'
        single = junction_geometry.written_totals(line+' M=1')
        double = junction_geometry.written_totals(line+' M=2', folded=True)
        self.assertEqual(double, {net: {key: 2*v for key, v in values.items()}
                                  for net, values in single.items()})
        for suffix, folded in [('', True), (' M=0', True), (' M=-1', True), (' M=1.5', True),
                               (' M=2 M=1', True), (' M=2', False)]:
            with self.subTest(suffix=suffix, folded=folded), self.assertRaises(AssertionError):
                junction_geometry.written_totals(line+suffix, folded=folded)


class SignalPorts(unittest.TestCase):
    def test_clock_islands_and_foreign_metal(self):
        name = 'DFF_X1'
        cell = v2.place(name).cell
        arch = v2.architecture()
        masks = v2.drawing_masks(cell, arch)
        pins = v2.read_pins(cell, v2.source_cell(name).ports, masks, arch)
        original = v2.lef_text(cell, pins, masks, kit_version=(6, 0))
        layout = v2.gds.encode(cell)
        lef = install._euler_abstract(name, original, layout, selected=(6, 0))
        legacy = install._euler_abstract(name, original, layout, selected=(5, 5))
        with patch.object(release, 'kit_version', return_value=(5, 5)):
            euler.check_lef(legacy, (cell,))
        with patch.object(release, 'kit_version', return_value=(6, 0)):
            euler.check_lef(lef, (cell,))
            with self.assertRaisesRegex(AssertionError, 'geometry mismatch'):
                euler.check_lef(legacy, (cell,))

            clock = lef.split('  PIN CLK\n')[1].split('    END\n')[0]
            scale = 1000 / arch.inputs.dbu_nm
            rects = {line: db.Box(*(int(Fraction(v)*scale) for v in line.split()[1:5]))
                     for line in clock.splitlines(keepends=True) if line.strip().startswith('RECT ')}
            islands = db.Region(list(rects.values())).merged()
            self.assertEqual(islands.count(), 2)
            landing = db.Region(db.Box(*pins['CLK']))
            remote = islands.not_interacting(landing)
            self.assertEqual(remote.count(), 1)
            # Return the entire second island to OBS so the drawing stays fully covered.
            moved = [line for line, rect in rects.items() if not (db.Region(rect) & remote).is_empty()]
            reduced = ''.join(line for line in clock.splitlines(keepends=True) if line not in moved)
            before, obs = lef.replace(clock, reduced).split('  OBS\n')
            layer = '    LAYER metal2 ;\n'
            self.assertIn(layer, obs)
            missing = before + '  OBS\n' + obs.replace(layer, layer + ''.join(moved), 1)
            data = next(line for line in lef.split('  PIN D\n')[1].splitlines(keepends=True)
                        if line.strip().startswith('RECT '))
            foreign = lef.replace(clock, clock + data)
            for broken in (missing, foreign):
                with self.assertRaisesRegex(AssertionError, r'DFF_X1\.CLK geometry mismatch'):
                    euler.check_lef(broken, (cell,))


class CoreAccess(unittest.TestCase):
    def setUp(self):
        self.frame = Frame()
        self.tiers = wide_spacing_tiers(self.frame.inputs)[CORE_METAL]
        self.spec = catalog()['IO_VDDC']
        self.cell = build_cell(self.spec)
        self.library = Path(self.enterContext(TemporaryDirectory()))
        (self.library/'gds').mkdir()

    def read(self, cell, version=(6, 0)):
        write_gds(cell, self.library/'gds/IO_VDDC.gds')
        with patch.object(segmented, 'catalog', return_value={cell.name: self.spec}), \
                patch.object(release, 'kit_version', return_value=version):
            cells, geometry, _ = segmented.read_masters(self.library, self.frame)
        return cells[cell.name], geometry[cell.name][1]['VDDC']

    def test_only_exact_wide_strap_is_accepted(self):
        cell, boxes = self.read(self.cell)
        _, legacy = self.read(self.cell, (5, 5))
        segmented.check_core_access(cell, 'VDDC', legacy, self.frame, ())
        segmented.check_core_access(cell, 'VDDC', boxes, self.frame, self.tiers)
        strap, = [b for b in boxes if b[0] == CORE_METAL]
        layer, left, bottom, right, top = strap
        self.assertGreater(top, self.frame.pin_depth)
        for changed in ((layer, left, 1, right, top), (layer, left, bottom, right, top-1)):
            broken = boxes.copy()
            broken[changed] = broken.pop(strap)
            with self.assertRaisesRegex(AssertionError, 'IO_VDDC/VDDC: metal1 access'):
                segmented.check_core_access(cell, 'VDDC', broken, self.frame, self.tiers)
        with self.assertRaisesRegex(AssertionError, 'metal1 access'):
            segmented.check_core_access(cell, 'VDDC', boxes, self.frame, ())
        with self.assertRaisesRegex(AssertionError, 'metal1 access'):
            segmented.check_core_access(cell, 'VDDC', legacy, self.frame, self.tiers)

    def test_promotion_cannot_hide_a_bad_raw_pin(self):
        _, good = self.read(self.cell)
        for shift in (dict(y1=1), dict(y2=self.frame.pin_depth-1)):
            def damage(port):
                if port.layer == CORE_METAL:
                    return replace(port, shape=replace(port.shape, **shift))
                return port

            pins = tuple(replace(pin, ports=tuple(map(damage, pin.ports))) if pin.name == 'VDDC' else pin
                         for pin in self.cell.terminals)
            cell, boxes = self.read(replace(self.cell, terminals=pins))
            self.assertEqual(boxes, good)
            with self.assertRaisesRegex(AssertionError, 'IO_VDDC/VDDC: raw metal1 access'):
                segmented.check_core_access(cell, 'VDDC', boxes, self.frame, self.tiers)
