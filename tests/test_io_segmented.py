# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the proposed passive catalog and seam plan without native tools."""
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from checks.io.fixtures import drawn
from checks.io.openroad.geometry import Placement, lef_field, lef_geometry, read_def
from checks.io.openroad.segmented import check_abutment
from checks.io.segmented_fixture import CORE, IO, TOP, end_strip, plan, seams
from generators.io.frame import PAD_METAL, RAIL_METAL, SUPPLIES, Frame
from generators.io.segmented import LIBRARY, Bank, breaker_gap, build_cell, catalog, emit, pin_uses
from generators.io.views import SITE, lef


class SegmentedIO(unittest.TestCase):
    def setUp(self):
        self.frame = Frame()
        self.catalog = catalog()

    def test_breakers_have_four_distinct_pins_and_a_rule_sized_gap(self):
        for left, right in ((CORE, IO), (IO, CORE)):
            spec = next(s for s in self.catalog.values() if s.left.rails == left and s.right.rails == right)
            cell = build_cell(spec)
            with self.subTest(master=cell.name):
                self.assertEqual(tuple(pin.name for pin in cell.terminals), left+right)
                self.assertEqual((cell.width, cell.height), (self.frame.pitch, self.frame.pitch))
                self.assertEqual(drawn(cell, PAD_METAL, self.frame), ())
                for track, a, b in zip(SUPPLIES, cell.rectangles[:2], cell.rectangles[2:], strict=True):
                    self.assertEqual((a.x1, b.x2), (0, self.frame.pitch))
                    self.assertEqual(b.x1-a.x2, breaker_gap(self.frame))
                    self.assertEqual((a.y1, b.y1), (self.frame.rail_y[track],)*2)

    def test_catalog_can_rebind_distinct_bank_rails(self):
        banks = (Bank('LOW', 'PLOW', 'GLOW', 1.0), Bank('HIGH', 'PHIGH', 'GHIGH', 1.8))
        with TemporaryDirectory() as folder:
            out = Path(folder)
            cells = emit(out, banks=banks)
            views = {f'{view}/{name}.{view}' for name in cells for view in ('gds', 'lef', 'cdl')}
            views.update((f'lef/{LIBRARY}.lef', f'cdl/{LIBRARY}.cdl'))
            self.assertEqual({p.relative_to(out).as_posix() for p in out.rglob('*') if p.is_file()}, views)
            breaker = (out/'cdl/IO_BREAK_HIGH_LOW.cdl').read_text()
            analog = (out/'cdl/IO_ANA_HIGH.cdl').read_text()
            self.assertIn('.subckt IO_BREAK_HIGH_LOW GHIGH PHIGH GLOW PLOW', breaker)
            self.assertIn('XCLAMP_GHIGH GHIGH ANA dio_np', analog)
            self.assertIn('XCLAMP_PHIGH ANA PHIGH dio_pn', analog)
            abstract = (out/'lef/IO_PHIGH.lef').read_text().split('MACRO IO_PHIGH\n', 1)[1]
            self.assertIn('  PIN PHIGH\n    DIRECTION INOUT ;\n    USE POWER ;', abstract)
            self.assertEqual(lef_field(abstract, 'SITE'), SITE)
            self.assertEqual(lef_field(abstract, 'CLASS'), 'PAD POWER')

            for reserved in ('PAD', 'CORNER', 'CORNER_OTHER', 'IN'):
                with self.subTest(rail=reserved), self.assertRaisesRegex(ValueError, 'Reserved rail identifier'):
                    emit(out/'invalid', banks=(replace(banks[0], supply=reserved), banks[1]))
            self.assertFalse((out/'invalid').exists())
        with self.assertRaisesRegex(ValueError, 'four distinct rail pins'):
            catalog((banks[0], replace(banks[1], return_net='GLOW')))

    def test_every_seam_pairs_matching_bank_tracks(self):
        frame = self.frame
        size, slots = plan(frame.pitch)
        self.assertEqual(size, (7*frame.pitch, 8*frame.pitch))
        self.assertEqual(Counter(s.plate for s in slots if s.plate),
                         Counter(('VSSC', 'VDDC', 'VSSIO', 'VDDIO', 'ANA', 'AUX')))
        self.assertEqual([(s.name, s.incoming, s.outgoing) for s in slots if s.incoming != s.outgoing],
                         [('break_e', CORE, IO), ('break_w', IO, CORE)])
        self.assertEqual(len(slots), 22)
        self.assertEqual({s.turn for s in slots if s.corner}, set(range(4)))
        for first, second in seams(slots):
            self.assertEqual(first.outgoing, second.incoming)
            for track in SUPPLIES:
                ax, ay, bx, by = end_strip(first, frame, track, False)
                cx, cy, dx, dy = end_strip(second, frame, track, True)
                self.assertTrue(((bx == cx or dx == ax) and (ay, by) == (cy, dy)) or
                                ((by == cy or dy == ay) and (ax, bx) == (cx, dx)),
                                (first.name, second.name, track))

    def test_lef_inventory_and_rectangular_def(self):
        frame = self.frame
        units = int(1000/frame.inputs.dbu_nm)
        names = ('IO_CORNER_CORE', 'IO_BREAK_CORE_IO', 'IO_FILL_5_IO')
        dimensions = {name: self.catalog[name].dimensions for name in names}
        inventory = dict(zip(names, ((1, CORE), (1, CORE+IO), (5, IO)), strict=True))
        text = lef((build_cell(self.catalog[name]) for name in names), specs=dimensions, uses=pin_uses())
        macros = lef_geometry(text, units, frame.pitch, inventory=inventory)
        self.assertEqual(tuple(macros[names[1]].rails), CORE+IO)
        with self.assertRaisesRegex(AssertionError, 'wrong LEF origin'):
            lef_geometry(text.replace('ORIGIN 0 0', 'ORIGIN 1 0', 1), units, frame.pitch, inventory=inventory)

        contents = f"""DESIGN {TOP} ;
UNITS DISTANCE MICRONS {units} ;
DIEAREA ( 0 0 ) ( 100 200 ) ;
COMPONENTS 1 ;
  - ne IO_CORNER_CORE + FIXED ( 10 20 ) E ;
END COMPONENTS
END DESIGN
"""
        _, placements = read_def(contents, TOP, units, (100, 200))
        self.assertEqual(placements, {'ne': Placement('IO_CORNER_CORE', 10, 20, 'E')})
        with self.assertRaisesRegex(AssertionError, 'Unexpected DEF die area'):
            read_def(contents, TOP, units, (100, 100))

    def test_abutment_comparison_refuses_a_split_return(self):
        _, slots = plan(self.frame.pitch)
        use = pin_uses()
        lines = [' '.join(('IO_PAD_NET', use[net], *sorted(
            f'{s.name}/{net}' for s in slots if net in (*s.incoming, *s.outgoing)))) for net in (*CORE, *IO)]
        check_abutment('\n'.join(lines), slots)
        lines[0] = lines[0].replace('core_return/VSSC ', '')
        lines.append('IO_PAD_NET GROUND core_return/VSSC')
        with self.assertRaisesRegex(AssertionError, 'four planned rail nets'):
            check_abutment('\n'.join(lines), slots)
