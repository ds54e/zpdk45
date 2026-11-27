# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the OpenROAD pad ring check without EDA tools."""
from collections import Counter
from dataclasses import replace
import unittest

from checks.io.openroad.check import PADS, SIDE_SLOTS, check_abutment, check_placement, floorplan, ring_rows
from checks.io.openroad.geometry import Placement, check_rails, lef_geometry, read_def
from generators.io.cells import build
from generators.io.frame import Frame
from generators.io.views import CORNER_SITE, SITE, lef


class OpenROADPadRingReaders(unittest.TestCase):
    design_name = 'io_ring'
    def_units = 'UNITS DISTANCE MICRONS 2000 ;'
    def_die_area = 'DIEAREA ( 0 0 ) ( 1200000 1200000 ) ;'
    def_row = f'ROW IO_EAST {SITE} 1080000 120000 E DO 1 BY 9 STEP 0 120000 ;'
    def_text = f'''DESIGN io_ring ;
{def_units}
{def_die_area}
{def_row}
COMPONENTS 1 ;
    - FILLER IO_FILL_5 + FIXED ( 1080000 240000 ) E ;
END COMPONENTS
END DESIGN
'''

    def test_lef_site_assignment_and_filler_size(self):
        frame = Frame()
        units = int(1000 / frame.inputs.dbu_nm)
        text = lef(build(name) for name in ('IO_VDD', 'IO_CORNER', 'IO_FILL_5'))
        macros = lef_geometry(text, units, frame.pitch)
        self.assertEqual(macros['IO_CORNER'].site, CORNER_SITE)
        self.assertEqual(macros['IO_FILL_5'].size, (5 * frame.pitch, frame.pitch))
        for original, changed, diagnostic in (
            (f'  SITE {CORNER_SITE} ;', f'  SITE {SITE} ;', 'wrong IO site'),
            ('  SIZE 300 BY 60 ;', '  SIZE 240 BY 60 ;', 'LEF size'),
        ):
            with self.subTest(changed=changed), self.assertRaisesRegex(AssertionError, diagnostic):
                lef_geometry(text.replace(original, changed, 1), units, frame.pitch)

    def test_def_requires_a_counted_fixed_placement(self):
        spaced = self.def_text.replace(self.def_units, '  UNITS\tDISTANCE  MICRONS 2000 ;  ')
        spaced = spaced.replace(self.def_die_area, '\tDIEAREA  ( 0  0 )\t( 1200000 1200000 ) ;  ')
        for text in (self.def_text, spaced):
            with self.subTest(header=text.splitlines()[:3]):
                rows, placed = read_def(text, self.design_name, 2000, 1200000)
                self.assertEqual(rows, Counter({tuple(self.def_row.split()): 1}))
                self.assertEqual(placed, {'FILLER': Placement('IO_FILL_5', 1080000, 240000, 'E')})
        for original, changed, diagnostic in (
            ('+ FIXED', '+ PLACED', 'Invalid fixed DEF component'),
            ('COMPONENTS 1', 'COMPONENTS 2', 'Wrong DEF component count'),
        ):
            with self.subTest(changed=changed), self.assertRaisesRegex(AssertionError, diagnostic):
                read_def(self.def_text.replace(original, changed, 1), self.design_name, 2000, 1200000)

    def test_def_requires_one_matching_declaration_per_field(self):
        for original, wrong, diagnostic in (
            (self.def_units, 'UNITS DISTANCE MICRONS 1000 ;', '^Unexpected DEF units$'),
            (self.def_die_area, 'DIEAREA ( 0 0 ) ( 1200000 1080000 ) ;', '^Unexpected DEF die area$'),
        ):
            for case, declarations in (
                ('missing', ()),
                ('wrong value', (wrong,)),
                ('identical duplicate', (original, original)),
                ('conflicting duplicate after expected', (original, wrong)),
                ('conflicting duplicate before expected', (wrong, original)),
            ):
                replacement = ''.join(line + '\n' for line in declarations)
                text = self.def_text.replace(original + '\n', replacement, 1)
                with self.subTest(field=original.split()[0], case=case), self.assertRaisesRegex(AssertionError, diagnostic):
                    read_def(text, self.design_name, 2000, 1200000)


class OpenROADPadRingChecks(unittest.TestCase):
    design_name = 'io_ring'

    @classmethod
    def setUpClass(cls):
        frame = Frame()
        cls.pitch = frame.pitch
        cls.units = int(1000 / frame.inputs.dbu_nm)
        cls.die_size = (SIDE_SLOTS + 2) * cls.pitch
        cls.corners, cls.sides = ring_rows(cls.pitch)

        components = {row.name: row.placement('IO_CORNER', 0) for row in cls.corners}
        for row in cls.sides:
            first, middle, last = PADS[row.name.removeprefix('IO_')]
            for slot, master in ((0, first), (2, middle), (8, last)):
                components[f'{row.name}_PAD_{slot}'] = row.placement(master, slot)
            for slot, master in ((1, 'IO_FILL_1'), (3, 'IO_FILL_5')):
                components[f'{row.name}_{slot}'] = row.placement(master, slot)

        names = sorted({place.master for place in components.values()})
        cls.macros = lef_geometry(lef(build(name) for name in names), cls.units, cls.pitch)
        header = floorplan(cls.design_name, cls.units, cls.die_size, cls.corners + cls.sides)
        header = header.removesuffix('END DESIGN\n')
        cls.def_text = header + '\n'.join([
            f'COMPONENTS {len(components)} ;',
            *(f'- {name} {place.master} + FIXED ( {place.x} {place.y} ) {place.orient} ;'
              for name, place in components.items()),
            'END COMPONENTS', 'END DESIGN', '',
        ])
        cls.rows, cls.placements = read_def(cls.def_text, cls.design_name, cls.units, cls.die_size)
        cls.abutment_nets = [
            f'IO_PAD_NET {use} ' + ' '.join(f'{name}/{pin}' for name in sorted(cls.placements))
            for use, pin in (('GROUND', 'VSS'), ('POWER', 'VDD'))
        ]

    def test_valid_placement(self):
        check_placement(self.rows, self.placements, self.corners, self.sides, self.macros)

    def test_valid_placement_with_reordered_components(self):
        lines = self.def_text.split('\n')
        start = next(index for index, line in enumerate(lines) if line.startswith('COMPONENTS ')) + 1
        end = lines.index('END COMPONENTS')
        lines[start:end] = reversed(lines[start:end])
        rows, placements = read_def('\n'.join(lines), self.design_name, self.units, self.die_size)
        self.assertEqual(list(placements), list(reversed(self.placements)))
        check_placement(rows, placements, self.corners, self.sides, self.macros)

    def test_def_requires_one_matching_design_before_placement(self):
        declaration = f'DESIGN {self.design_name} ;\n'
        missing = self.def_text.replace(declaration, '', 1)
        renamed = self.def_text.replace(declaration, 'DESIGN other ;\n', 1)
        for case, text in (
            ('wrong name', renamed),
            ('missing', missing),
            ('repeated', self.def_text.replace(declaration, declaration * 2, 1)),
            ('after rows', missing.replace('COMPONENTS ', declaration + 'COMPONENTS ', 1)),
        ):
            with self.subTest(case=case), self.assertRaisesRegex(
                AssertionError, '^Expected one DEF DESIGN declaration for io_ring before placement data$'
            ):
                read_def(text, self.design_name, self.units, self.die_size)
        self.assertEqual(read_def(renamed, 'other', self.units, self.die_size), (self.rows, self.placements))

    def test_def_requires_one_final_design_terminator(self):
        ending = 'END DESIGN\n'
        missing = self.def_text.removesuffix(ending)
        for case, text in (
            ('missing', missing),
            ('early', missing.replace('COMPONENTS ', ending + 'COMPONENTS ', 1)),
            ('repeated', self.def_text + ending),
            ('followed by another section', self.def_text + 'NETS 0 ;\nEND NETS\n'),
        ):
            with self.subTest(case=case), self.assertRaisesRegex(
                AssertionError, '^Expected one END DESIGN as the last nonblank DEF line$'
            ):
                read_def(text, self.design_name, self.units, self.die_size)

    def test_swapped_pad_names_are_rejected(self):
        text = (self.def_text.replace('- IO_NORTH_PAD_0 ', '- SWAPPED_PAD ')
                .replace('- IO_NORTH_PAD_2 ', '- IO_NORTH_PAD_0 ')
                .replace('- SWAPPED_PAD ', '- IO_NORTH_PAD_2 '))
        rows, placements = read_def(text, self.design_name, self.units, self.die_size)
        self.assertEqual(placements['IO_NORTH_PAD_0'], self.placements['IO_NORTH_PAD_2'])
        self.assertEqual(placements['IO_NORTH_PAD_2'], self.placements['IO_NORTH_PAD_0'])
        check_rails(placements, self.macros)
        with self.assertRaisesRegex(
            AssertionError, '^IO_NORTH_PAD_0: wrong DEF pad master, coordinates or orientation$'
        ):
            check_placement(rows, placements, self.corners, self.sides, self.macros)

    def test_renamed_pad_is_rejected(self):
        text = self.def_text.replace('- IO_NORTH_PAD_2 ', '- RENAMED_PAD ')
        rows, placements = read_def(text, self.design_name, self.units, self.die_size)
        with self.assertRaisesRegex(AssertionError, '^IO_NORTH_PAD_2: missing DEF pad$'):
            check_placement(rows, placements, self.corners, self.sides, self.macros)

    def test_valid_placement_with_whitespace(self):
        text = self.def_text.replace(f'DESIGN {self.design_name} ;', f' \tDESIGN\t{self.design_name}; \t', 1)
        text = text.replace('END DESIGN', '\tEND  \tDESIGN \t\n \t', 1)
        for row in self.corners + self.sides:
            line = row.def_line()
            text = text.replace(line, '  ' + line.replace('ROW ', 'ROW\t', 1), 1)
        rows, placements = read_def(text, self.design_name, self.units, self.die_size)
        self.assertEqual(rows, self.rows)
        self.assertEqual(rows.total(), 8)
        self.assertEqual(placements, self.placements)
        check_placement(rows, placements, self.corners, self.sides, self.macros)

    def test_extra_rows_are_rejected(self):
        north = self.sides[0]
        line = north.def_line()
        for extra in (
            '  ' + line,
            replace(north, orient='S').def_line().replace('ROW ', 'ROW\t', 1),
        ):
            text = self.def_text.replace(line, f'{line}\n{extra}', 1)
            rows, placements = read_def(text, self.design_name, self.units, self.die_size)
            with self.subTest(extra=extra), self.assertRaisesRegex(
                AssertionError, '^DEF row site, origin, orientation or grid changed$'
            ):
                check_placement(rows, placements, self.corners, self.sides, self.macros)

    def test_split_row_is_rejected_by_name(self):
        line = self.sides[-1].def_line()
        for extra in (
            line.replace('ROW ', '  ROW\n\t', 1),
            line.replace('IO_WEST ', 'IO_WEST\n\t', 1),
            line.removesuffix(' ;') + '\n  ;',
        ):
            text = self.def_text.replace(line, f'{line}\n{extra}', 1)
            with self.subTest(extra=extra), self.assertRaisesRegex(
                AssertionError, '^IO_WEST: DEF row declaration must end on the same line$'
            ):
                read_def(text, self.design_name, self.units, self.die_size)

    def test_wrong_row_orientation(self):
        north = self.sides[0]
        text = self.def_text.replace(north.def_line(), replace(north, orient='S').def_line())
        rows, placements = read_def(text, self.design_name, self.units, self.die_size)
        with self.assertRaisesRegex(AssertionError, '^DEF row site, origin, orientation or grid changed$'):
            check_placement(rows, placements, self.corners, self.sides, self.macros)

    def test_wrong_filler_width(self):
        # Set the width after parsing so this exercises placement's own check.
        filler = replace(self.macros['IO_FILL_5'], size=(4 * self.pitch, self.pitch))
        macros = {**self.macros, 'IO_FILL_5': filler}
        with self.assertRaisesRegex(AssertionError, '^IO_NORTH: LEF widths do not fill the row$'):
            check_placement(self.rows, self.placements, self.corners, self.sides, macros)

    def test_misplaced_pad_is_rejected(self):
        name = 'IO_NORTH_PAD_0'
        pad = self.placements[name]
        for field, value in (('master', 'IO_ANA'), ('x', pad.x + 1), ('y', pad.y + 1), ('orient', 'S')):
            placements = {**self.placements, name: replace(pad, **{field: value})}
            with self.subTest(field=field), self.assertRaisesRegex(
                AssertionError, '^IO_NORTH_PAD_0: wrong DEF pad master, coordinates or orientation$'
            ):
                check_placement(self.rows, placements, self.corners, self.sides, self.macros)

    def test_corner_or_filler_off_site(self):
        for name in ('IO_CORNER_NORTH_WEST', 'IO_NORTH_1'):
            place = self.placements[name]
            placements = {**self.placements, name: replace(place, x=place.x + 1)}
            with self.subTest(name=name), self.assertRaisesRegex(
                AssertionError, '^DEF components do not tile the intended rows and corners$'
            ):
                check_placement(self.rows, placements, self.corners, self.sides, self.macros)

    def test_closed_rails(self):
        check_rails(self.placements, self.macros)

    def test_abutment_keeps_core_supplies_isolated(self):
        check_abutment('\n'.join(self.abutment_nets), self.placements)

        for index, pin in enumerate(('CVSS', 'CVDD')):
            name, = (name for name, place in self.placements.items() if place.master == f'IO_{pin}')
            term = f'{name}/{pin}'
            shorted = self.abutment_nets.copy()
            shorted[index] += f' {term}'
            with self.subTest(pin=pin), self.assertRaisesRegex(AssertionError, f'Core supply pin {term} joined'):
                check_abutment('\n'.join(shorted), self.placements)

    def test_abutment_joins_every_ring_component(self):
        for index, pin in enumerate(('VSS', 'VDD')):
            incomplete = self.abutment_nets.copy()
            terms = incomplete[index].split()
            terms.remove(f'IO_NORTH_1/{pin}')
            incomplete[index] = ' '.join(terms)
            with self.subTest(pin=pin), self.assertRaisesRegex(AssertionError, 'did not join all ring supply pins'):
                check_abutment('\n'.join(incomplete), self.placements)

    def test_one_unit_rail_gap(self):
        filler = self.macros['IO_FILL_5']
        (x1, y1, x2, y2), = filler.rails['VDD']
        shortened = replace(filler, rails={**filler.rails, 'VDD': [(x1, y1, x2 - 1, y2)]})
        place = self.placements['IO_NORTH_3']
        placements = {**self.placements, 'IO_NORTH_3': replace(place, master='GAPPED_FILLER')}
        with self.assertRaisesRegex(AssertionError, '^VDD rail does not form one closed loop$'):
            check_rails(placements, {**self.macros, 'GAPPED_FILLER': shortened})
