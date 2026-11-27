# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent, strict LEF reader and geometry comparison against Cell data."""
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
import itertools
import json
import random
import re
import unittest

from generators.digital.stdcells.generate import NAMES, build, topology
from generators.digital.stdcells.lef import generate
from generators.pcells.tapvia import Inputs, ROOT


from checks.cells.oracle import parse_lef, check_lef


class CellLef(unittest.TestCase):

    def test_defaults_and_determinism(self):
        cells = tuple(build(n) for n in NAMES)
        text = generate(cells)
        check_lef(text,cells)
        self.assertEqual(text,generate(cells))
        self.assertEqual([c.width // 380 for c in cells],[4,6,72,3])

    def test_full_template_envelope(self):
        rng = random.Random(830045)
        points = set(itertools.product((115,250),repeat=2))
        axis = [Fraction(115)+Fraction(5,2)*j for j in range(55)]
        points.update((v,200) for v in axis); points.update((200,v) for v in axis)
        points.update((rng.choice(axis),rng.choice(axis)) for _ in range(32))
        for wn,wp in sorted(points):
            cells = tuple(build(n,Wn=wn,Wp=wp) for n in NAMES)
            check_lef(generate(cells),cells)

    def test_core_site_symmetry(self):
        cells = (build('INV_X1'),)
        text = generate(cells)
        check_lef(text, cells)
        site_clause = '  SYMMETRY Y ;\n'
        self.assertEqual(text.count(site_clause), 1)
        for clause in ('  SYMMETRY X ;\n', '  SYMMETRY X Y ;\n', ''):
            with self.subTest(clause=clause):
                broken = text.replace(site_clause, clause, 1)
                with self.assertRaisesRegex(AssertionError, r'^SITE zpdk45_core SYMMETRY mismatch\b'):
                    check_lef(broken, cells)

    def test_shifted_pin_negative(self):
        cells = (build('INV_X1'),)
        text = generate(cells)
        # A stays inside the cell and on GRID.1; the independent reader must detect it.
        pin = next(r for r in cells[0].pins if r.y1 > 0 and r.y2 < cells[0].height)
        i = Inputs()
        def um(v):
            return format(Decimal(v) * Decimal(str(float(i.dbu_nm))) / 1000, 'f').rstrip('0').rstrip('.')
        original = 'RECT ' + ' '.join(um(v) for v in (pin.x1,pin.y1,pin.x2,pin.y2))
        shifted = 'RECT ' + ' '.join(um(v) for v in (pin.x1+int(i.grid),pin.y1,pin.x2+int(i.grid),pin.y2))
        bad = text.replace(original, shifted, 1)
        self.assertNotEqual(text,bad)
        with self.assertRaisesRegex(AssertionError,'geometry mismatch'):
            check_lef(bad,cells)

    def test_missing_and_halved_antenna_areas_fail(self):
        cells = (build('INV_X1'),)
        text = generate(cells)
        for statement in ('ANTENNAGATEAREA', 'ANTENNADIFFAREA'):
            missing = re.sub(rf'^    {statement} .*\n', '', text, flags=re.M)
            halved = re.sub(rf'(?<={statement} )\S+', lambda m: str(Decimal(m[0])/2), text)
            for broken in (missing, halved):
                with self.subTest(statement=statement, broken=broken), \
                        self.assertRaisesRegex(AssertionError, statement+' mismatch'):
                    check_lef(broken, cells)

    def test_antenna_areas_follow_connected_geometry_for_library_and_candidates(self):
        from generators.digital.stdcells.generate import ALL_NAMES
        cells = tuple(build(name, Wn=150, Wp=225) for name in ALL_NAMES)
        pins = {name: macro['pins'] for name, macro in check_lef(generate(cells), cells)['macros'].items()}
        self.assertIn('ANTENNADIFFAREA', pins['INV_X1']['Y'])
        self.assertIn('ANTENNADIFFAREA', pins['DFF_X1']['D'])
        self.assertNotIn('ANTENNAGATEAREA', pins['DFF_X1']['D'])
        self.assertNotIn('ANTENNADIFFAREA', pins['TIEHI']['Y'])
        self.assertNotIn('ANTENNADIFFAREA', pins['TAPCELL_X1']['VSS'])

    def test_refusals(self):
        cell = build('INV_X1')
        arch = json.loads((ROOT/'generators/digital/stdcells/architecture.json').read_text())
        with self.assertRaisesRegex(ValueError,'integer number of sites'):
            generate((cell,),architecture={**arch,'site_pitch_nm':192.5})
        for bad in (replace(cell,name='unknown'), replace(cell,width=cell.width+5),
                    replace(cell,height=cell.height+5),
                    replace(cell,rectangles=(replace(cell.rectangles[0],x1=1),)+cell.rectangles[1:])):
            with self.assertRaises(ValueError): generate((bad,))
        for params in ({'Wn':112.5},{'Wp':252.5},{'Wn':116},{'L':52.5}):
            with self.assertRaises(ValueError): generate((build('INV_X1',**params),))


class C1CellLef(unittest.TestCase):
    def test_group_1_export_and_pin_controls(self):
        from generators.digital.stdcells.generate import C1_NAMES
        from generators.digital.stdcells.lef import abstract
        cells=tuple(build(n) for n in NAMES+C1_NAMES)
        parsed=check_lef(generate(cells),cells)
        self.assertEqual(set(parsed['macros']),set(NAMES+C1_NAMES))
        cell=build('AOI21_X1')
        shorted=replace(cell,pins=(cell.pins[0],)*len(cell.pins))
        with self.assertRaises(ValueError): abstract(shorted)
        with self.assertRaises(ValueError): generate((cell,cell))


class C2CellLef(unittest.TestCase):
    def test_explicit_c2_export_freezes_every_c1_macro(self):
        from generators.digital.stdcells.generate import C1_NAMES, C2_NAMES
        from generators.digital.stdcells.lef import abstract
        old=tuple(build(n) for n in NAMES+C1_NAMES)
        cells=old+tuple(build(n) for n in C2_NAMES)
        text=generate(cells)
        parsed=check_lef(text,cells)
        self.assertEqual(set(parsed['macros']),set(NAMES+C1_NAMES+C2_NAMES))
        # Each old macro also stays identical when surrounded by C2 macros.
        old_text=generate(old)
        for cell in old:
            macro=lambda t:t.split('MACRO '+cell.name+'\n')[1].split('\nEND '+cell.name+'\n')[0]
            self.assertEqual(macro(text),macro(old_text))
        for name in C2_NAMES:
            cell=build(name)
            with self.assertRaises(ValueError):
                abstract(replace(cell,pins=(cell.pins[0],)*len(cell.pins)))


class C3CellLef(unittest.TestCase):
    def test_group_3_export_and_pin_controls(self):
        from generators.digital.stdcells.generate import C1_NAMES, C2_NAMES, C3_NAMES
        from generators.digital.stdcells.lef import abstract
        old=tuple(build(n) for n in NAMES+C1_NAMES+C2_NAMES)
        cells=old+tuple(build(n) for n in C3_NAMES)
        text=generate(cells)
        self.assertEqual(set(check_lef(text,cells)['macros']),{c.name for c in cells})
        old_text=generate(old)
        for cell in old:
            macro=lambda t:t.split('MACRO '+cell.name+'\n')[1].split('\nEND '+cell.name+'\n')[0]
            self.assertEqual(macro(text),macro(old_text))
        for name in C3_NAMES:
            cell=build(name)
            self.assertEqual(cell.width//380,24 if name in C3_NAMES[:2] else 32)
            with self.assertRaises(ValueError):
                abstract(replace(cell,pins=(cell.pins[0],)*len(cell.pins)))


class C4CellLef(unittest.TestCase):
    def test_group_4_export_and_pin_controls(self):
        from generators.digital.stdcells.generate import C1_NAMES, C2_NAMES, C3_NAMES, C4_NAMES
        from generators.digital.stdcells.lef import abstract
        old=tuple(build(n) for n in NAMES+C1_NAMES+C2_NAMES+C3_NAMES)
        cells=old+tuple(build(n) for n in C4_NAMES)
        text=generate(cells)
        self.assertEqual(set(check_lef(text,cells)['macros']),{c.name for c in cells})
        old_text=generate(old)
        for cell in old:
            macro=lambda t:t.split('MACRO '+cell.name+'\n')[1].split('\nEND '+cell.name+'\n')[0]
            self.assertEqual(macro(text),macro(old_text))
        for name in C4_NAMES:
            cell=build(name)
            self.assertEqual(cell.width//380,len(cell.devices)//2*8)
            with self.assertRaises(ValueError):
                abstract(replace(cell,pins=(cell.pins[0],)*len(cell.pins)))


class C5CellLef(unittest.TestCase):
    def test_group_5_export_and_pin_controls(self):
        from generators.digital.stdcells.generate import C1_NAMES,C2_NAMES,C3_NAMES,C4_NAMES,C5_NAMES
        from generators.digital.stdcells.lef import abstract
        old=tuple(build(n) for n in NAMES+C1_NAMES+C2_NAMES+C3_NAMES+C4_NAMES)
        cells=old+tuple(build(n) for n in C5_NAMES)
        text=generate(cells)
        self.assertEqual(len(check_lef(text,cells)['macros']),31)
        old_text=generate(old)
        for cell in old:
            macro=lambda t:t.split('MACRO '+cell.name+'\n')[1].split('\nEND '+cell.name+'\n')[0]
            self.assertEqual(macro(text),macro(old_text))
        for name in C5_NAMES:
            cell=build(name)
            with self.assertRaises(ValueError):abstract(replace(cell,pins=(cell.pins[0],)*len(cell.pins)))


class C6CellLef(unittest.TestCase):
    def test_group_6_export_and_pin_controls(self):
        from generators.digital.stdcells.generate import C1_NAMES,C2_NAMES,C3_NAMES,C4_NAMES,C5_NAMES,C6_NAMES
        from generators.digital.stdcells.lef import abstract
        old=tuple(build(n) for n in NAMES+C1_NAMES+C2_NAMES+C3_NAMES+C4_NAMES+C5_NAMES)
        cells=old+tuple(build(n) for n in C6_NAMES)
        text=generate(cells)
        self.assertEqual(len(check_lef(text,cells)['macros']),38)
        old_text=generate(old)
        for cell in old:
            macro=lambda t:t.split('MACRO '+cell.name+'\n')[1].split('\nEND '+cell.name+'\n')[0]
            self.assertEqual(macro(text),macro(old_text))
        for name in C6_NAMES:
            cell=build(name)
            self.assertEqual(cell.width//380,len(cell.devices)//2*8)
            with self.assertRaises(ValueError):abstract(replace(cell,pins=(cell.pins[0],)*len(cell.pins)))
