# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""LEF SITE, Liberty group/header and GDS zero-area guards of the view selector."""
import re
import struct
import tempfile
import unittest
from pathlib import Path

from generators.digital.flow import kit_select, scripts
from generators.digital.stdcells.gds import _real
from tests import test_kit50_euler_selection as euler

LEF_HEAD = 'VERSION 5.8 ;\n'
CELL = 'MACRO INV_X1\n  CLASS CORE ;\n  SIZE 0.76 BY 1.4 ;\nEND INV_X1\n'
LIBERTY = 'library ("zpdk45_std__tt__max") { nom_voltage : 1.0; nom_temperature : 27; cell (INV_X1) {} }'


def lef(site_name, *statements):
    body = ''.join(f'  {statement}\n' for statement in statements)
    return f'{LEF_HEAD}SITE {site_name}\n{body}END {site_name}\n{CELL}END LIBRARY\n'


def record(kind, form, body=b''):
    return struct.pack('>HBB', 4 + len(body), kind, form) + body


def stream(element, name=b'TOP\0'):
    """A complete one-structure GDS stream named `name` holding `element`."""
    head = (record(0, 2, b'\x00\x03') + record(1, 2, bytes(24)) + record(2, 6, b'LIB\0')
            + record(3, 5, _real(0.001) + _real(1e-9)) + record(5, 2, bytes(24)) + record(6, 6, name))
    return head + element + record(7, 0) + record(4, 0)


def boundary(*points):
    return (record(8, 0) + record(13, 2, b'\0\1') + record(14, 2, b'\0\0')
            + record(16, 3, struct.pack('>%di' % (2 * len(points)), *(c for p in points for c in p))) + record(17, 0))


def path(width, *points):
    return (record(9, 0) + record(13, 2, b'\0\1') + record(14, 2, b'\0\0') + record(15, 3, struct.pack('>i', width))
            + record(16, 3, struct.pack('>%di' % (2 * len(points)), *(c for p in points for c in p))) + record(17, 0))


PORT = '    DIRECTION INOUT ;\n    PORT\n      LAYER M1 ;\n      RECT 0 0 0.1 0.1 ;\n    END\n'
PINS = ''.join(f'  PIN {pin}\n{PORT}  END {pin}\n'
               for pin in ('A', 'Y', 'VDD', 'VSS'))
PIN_CELL = f'MACRO INV_X1\n  CLASS CORE ;\n  SIZE 0.76 BY 1.4 ;\n{PINS}END INV_X1\n'
NO_SIZE = 'LEF is malformed: no SITE zpdk45_core with a positive SIZE'
SPICE = '.SUBCKT INV_X1 A Y VDD VSS\n.ENDS\n'


class LefSiteTests(unittest.TestCase):
    def test_a_site_named_size_parses_and_keeps_its_size(self):
        sites = kit_select.lef_parse(lef('SIZE', 'CLASS PAD ;', 'SIZE 10.0 BY 10.0 ;'))[1]
        self.assertEqual(sites, {'SIZE': (10.0, 10.0)})

    def test_a_site_without_a_size_statement_has_no_size(self):
        self.assertEqual(kit_select.lef_parse(lef('SIZE', 'CLASS PAD ;'))[1], {'SIZE': None})

    def test_the_last_size_statement_wins_in_the_parser(self):
        text = lef('core', 'CLASS CORE ;', 'SIZE 1.0 BY 1.0 ;', 'SIZE 2.0 BY 3.0 ;')
        self.assertEqual(kit_select.lef_parse(text)[1], {'core': (2.0, 3.0)})

    def views(self, folder, site_lines, spice=SPICE, gds=None, close=None):
        """Write one LEF (an auxiliary SITE SIZE, then the core site), CDL and GDS view; return the views mapping."""
        from generators.digital.stdcells.lef import SITE
        folder = Path(folder)
        aux = 'SITE SIZE\n  CLASS PAD ;\n  SIZE 10.0 BY 10.0 ;\nEND SIZE\n'
        body = ''.join(f'  {line}\n' for line in site_lines)
        close = f'END {SITE}\n' if close is None else close
        (folder/'a.lef').write_text(f'{LEF_HEAD}{aux}SITE {SITE}\n{body}{close}{PIN_CELL}END LIBRARY\n')
        (folder/'a.cdl').write_text(spice)
        data = stream(boundary((0, 0), (100, 0), (100, 100), (0, 100), (0, 0)), b'INV_X1\0\0') if gds is None else gds
        (folder/'INV_X1.gds').write_bytes(data)
        return {'lef': folder/'a.lef', 'spice': folder/'a.cdl', 'gds': folder}

    def floorplan_text(self, folder, lef):
        platform = Path(folder)/'platform'
        platform.mkdir()
        (platform/'floorplan.tcl').write_text('initialize_floorplan -site zpdk45_core -die_area {0 0 9 9} '
                                              '-core_area {1 1 8 8}\n[$row getOrient] ne "MY"\n')
        (platform/'config.mk').write_text('export TAP_CELL_NAME = TAPCELL_X1\n')
        return scripts.floorplan(platform, lef)

    def test_the_view_check_and_the_floorplan_read_the_same_last_active_size(self):
        decoys = ('CLASS CORE ;', '# END decoy', 'SIZE 0.0 BY 1.0 ;', 'SIZE 2.0 BY 3.0 ;', '# SIZE 8 BY 9 ;')
        with tempfile.TemporaryDirectory() as folder:
            views = self.views(folder, decoys)
            self.assertEqual(kit_select._view_cells(views, 'test'), ['INV_X1'])
            lef = views['lef'].read_text()
            self.assertEqual(kit_select.lef_parse(lef)[1], {'SIZE': (10.0, 10.0), 'zpdk45_core': (2.0, 3.0)})
            text = self.floorplan_text(folder, lef)
        self.assertIn('set sdbu [expr {round(2.0 * $units)}]', text)
        self.assertIn('set hdbu [expr {round(3.0 * $units)}]', text)
        self.assertNotIn('round(0.0 * $units)', text)
        self.assertNotIn('round(10.0 * $units)', text)

    def test_a_final_size_statement_may_span_lines_around_a_comment(self):
        forms = (('CLASS CORE ;', 'SIZE 0.0 BY 1.0 ;', 'SIZE 2.0 # final width\n  BY 3.0 ;'),
                 ('CLASS CORE ;', 'SIZE 0.0 BY 1.0 ;', 'SIZE 2.0 BY # final height\n  3.0 ;'),
                 ('CLASS CORE ;', 'SIZE 0.0 BY 1.0 ;', 'SIZE\t2.0   BY\n3.0 ;'),
                 ('CLASS CORE ;', 'SIZE 0.0 BY 1.0 ;', 'SIZE 2.0 BY 3.0 # done\n  ;'))
        for statements in forms:
            with self.subTest(statements), tempfile.TemporaryDirectory() as folder:
                views = self.views(folder, statements)
                self.assertEqual(kit_select._view_cells(views, 'test'), ['INV_X1'])
                lef = views['lef'].read_text()
                self.assertEqual(kit_select.lef_parse(lef)[1]['zpdk45_core'], (2.0, 3.0))
                text = self.floorplan_text(folder, lef)
            self.assertIn('set sdbu [expr {round(2.0 * $units)}]', text)
            self.assertIn('set hdbu [expr {round(3.0 * $units)}]', text)
            self.assertNotIn('round(0.0 * $units)', text)

    def test_the_final_size_may_use_every_number_form_of_the_parser(self):
        forms = (('SIZE 2e0 BY 3e0 ;', (2.0, 3.0), '2.0', '3.0'), ('SIZE 2.0e0 BY 3.0 ;', (2.0, 3.0), '2.0', '3.0'),
                 ('SIZE 2.0 BY 3E+0 ;', (2.0, 3.0), '2.0', '3.0'), ('SIZE 7.6e-1 BY 1.4 ;', (0.76, 1.4), '0.76', '1.4'),
                 ('SIZE 2. BY .5 ;', (2.0, 0.5), '2.0', '0.5'))
        for final, size, pitch, height in forms:
            with self.subTest(final), tempfile.TemporaryDirectory() as folder:
                views = self.views(folder, ('CLASS CORE ;', 'SIZE 0.0 BY 1.0 ;', final))
                self.assertEqual(kit_select._view_cells(views, 'test'), ['INV_X1'])
                lef = views['lef'].read_text()
                self.assertEqual(kit_select.lef_parse(lef)[1]['zpdk45_core'], size)
                text = self.floorplan_text(folder, lef)
            self.assertIn(f'set sdbu [expr {{round({pitch} * $units)}}]', text)
            self.assertIn(f'set hdbu [expr {{round({height} * $units)}}]', text)

    def refused(self, statements, close=None):
        """The view check and the floorplan both refuse a core site whose SIZE statements are `statements`."""
        with tempfile.TemporaryDirectory() as folder:
            views = self.views(folder, ('CLASS CORE ;',) + statements, close=close)
            with self.assertRaisesRegex(ValueError, 'is not in the exact form the floorplan reads'):
                kit_select._view_cells(views, 'test')
            lef = views['lef'].read_text()
            self.assertIsNone(kit_select.lef_site_size(lef, 'zpdk45_core'))
            with self.assertRaises(AttributeError):               # the floorplan reads no size either
                self.floorplan_text(folder, lef)

    def test_a_size_statement_with_the_semicolon_attached_is_refused_even_after_a_valid_one(self):
        for statements in (('SIZE 2.0 BY 3.0;',), ('SIZE 1.0 BY 1.0 ;', 'SIZE 2.0 BY 3.0;'),
                           ('SIZE 1.0 BY 1.0 ;', 'SIZE 2.0 BY 3.0 ;', 'SIZE 2.0 BY 3.0;'),
                           ('SIZE 1.0 BY 1.0;', 'SIZE 2e0 BY 3e0 ;'), ('SIZE 1.0 BY 1.0;', 'SIZE 2.0 BY 3.0 ;')):
            with self.subTest(statements):
                self.refused(statements)

    def test_a_size_statement_needs_white_space_after_its_semicolon(self):
        self.refused(('SIZE 2e0 BY 3e0 ;END zpdk45_core\n',), close='')
        # the end of the text counts as white space (site must be properly closed)
        self.assertIsNotNone(kit_select.lef_site_size('SITE core\n SIZE 2 BY 3 ;\nEND core\n', 'core'))
        self.assertIsNone(kit_select.lef_site_size('SITE core\n SIZE 2 BY 3 ;x\nEND core\n', 'core'))

    def test_a_size_with_a_leading_plus_is_refused_even_before_a_valid_one(self):
        for statements in (('SIZE +2. BY .5 ;',), ('SIZE 2 BY +3 ;',), ('SIZE +2. BY .5 ;', 'SIZE 2e0 BY 3e0 ;'),
                           ('SIZE 2e0 BY 3e0 ;', 'SIZE 2 BY +3 ;')):
            with self.subTest(statements):
                self.refused(statements)

    def test_a_size_under_one_database_unit_is_refused(self):
        for statements in (('SIZE 1e-4 BY 1.4 ;',), ('SIZE 0.76 BY 1e-4 ;',),
                           ('SIZE 2.0 BY 3.0 ;', 'SIZE 1e-4 BY 1.4 ;'), ('SIZE 0.00024 BY 1.4 ;',)):
            with self.subTest(statements):
                self.refused(statements)
        for statements in (('SIZE 0.00025 BY 0.00025 ;',), ('SIZE 1e-4 BY 1.4 ;', 'SIZE 0.76 BY 1.4 ;')):
            with self.subTest(statements), tempfile.TemporaryDirectory() as folder:
                views = self.views(folder, ('CLASS CORE ;',) + statements)       # one DBU (0.5 rounds up) is enough
                self.assertEqual(kit_select._view_cells(views, 'test'), ['INV_X1'])
                text = self.floorplan_text(folder, views['lef'].read_text())
                self.assertNotIn('round(0.0 * $units)', text)

    def test_the_database_unit_comes_from_the_units_statement_when_there_is_one(self):
        units = 'UNITS\n DATABASE MICRONS {} ;\nEND UNITS\n'
        for scale, size, valid in ((100, '0.004', False), (100, '0.005', True), (2000, '0.0002', False)):
            text = units.format(scale) + f'SITE core\n SIZE {size} BY 1 ;\nEND core\n'
            with self.subTest(scale=scale, size=size):
                self.assertEqual(kit_select.lef_site_size(text, 'core') is not None, valid)
        self.assertIsNone(kit_select.lef_site_size('SITE core\n SIZE 1e999 BY 1 ;\nEND core\n', 'core'))

    def test_a_quoted_scale_in_a_pin_attribute_states_no_scale(self):
        quoted = PIN_CELL.replace('    DIRECTION INOUT ;\n',
                                  '    DIRECTION INOUT ;\n    NETEXPR "DATABASE MICRONS 20000" ;\n', 1)
        self.assertIn('NETEXPR', quoted)
        for size in ('1e-4 BY 1.4', '0.76 BY 1e-4'):
            with self.subTest(size), tempfile.TemporaryDirectory() as folder:
                views = self.views(folder, ('CLASS CORE ;', f'SIZE {size} ;'))
                text = views['lef'].read_text().replace(PIN_CELL, quoted)
                views['lef'].write_text(text)
                with self.assertRaisesRegex(ValueError, 'is not in the exact form the floorplan reads'):
                    kit_select._view_cells(views, 'test')
                self.assertIsNone(kit_select.lef_site_size(text, 'zpdk45_core'))
                with self.assertRaises(AttributeError):
                    self.floorplan_text(folder, text)

    def test_the_scale_is_read_in_full_from_the_units_block_and_the_kit_scale_also_applies(self):
        units = 'UNITS\n DATABASE MICRONS {} ;\nEND UNITS\n'
        for scale, size, valid in (('2e3', '0.19 BY 1.4', True), ('20000e-1', '0.0001 BY 1.4', False),
                                   ('20000e-1', '0.19 BY 0.0001', False), ('20000e-1', '0.19 BY 1.4', True),
                                   ('20000', '0.0001 BY 1.4', False),      # the kit's 2000 per micron still applies
                                   ('0', '1 BY 1', False), ('-5', '1 BY 1', False), ('1e999', '1 BY 1', False)):
            text = units.format(scale) + f'SITE core\n SIZE {size} ;\nEND core\n'
            with self.subTest(scale=scale, size=size):
                self.assertEqual(kit_select.lef_site_size(text, 'core') is not None, valid)
        quoted = 'MACRO m\n NETEXPR "UNITS DATABASE MICRONS 9 ;" ;\nEND m\n# UNITS DATABASE MICRONS 9 ;\n'
        text = quoted + 'SITE core\n SIZE 0.0003 BY 1 ;\nEND core\n'
        self.assertEqual(kit_select._lef_scales(text), [])
        self.assertIsNone(kit_select._lef_scales('UNITS DATABASE MICRONS 2000'))
        self.assertEqual(kit_select._lef_scales(units.format(100) + units.format(2e3)), [100.0, 2000.0])

    def test_a_property_statement_in_a_pin_or_macro_states_no_scale(self):
        fake = 'PROPERTY UNITS DATABASE MICRONS 1 ;\n'
        pin = PIN_CELL.replace('    DIRECTION INOUT ;\n', '    DIRECTION INOUT ;\n    ' + fake, 1)
        macro = pin.replace('  CLASS CORE ;\n', '  CLASS CORE ;\n  ' + fake, 1)
        defined = 'PROPERTYDEFINITIONS\n  MACRO UNITS STRING ;\n  PIN DATABASE STRING ;\nEND PROPERTYDEFINITIONS\n'
        units = 'UNITS\n  DATABASE MICRONS 2000 ;\nEND UNITS\n'
        for cell in (pin, macro):
            site = 'SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n'
            text = f'{LEF_HEAD}{units}{defined}{site}{cell}END LIBRARY\n'
            with self.subTest(cell), tempfile.TemporaryDirectory() as folder:
                self.assertIn('PROPERTY UNITS', text)
                self.assertEqual(kit_select._lef_scales(text), [2000.0])
                self.assertIsNotNone(kit_select.lef_site_size(text, 'zpdk45_core'))
                self.assertIn('set sdbu [expr {round(0.19 * $units)}]', self.floorplan_text(folder, text))

    def test_every_unit_statement_of_a_top_level_units_block_is_walked(self):
        units = 'UNITS\n  {}\nEND UNITS\n'
        for first, second in (('TIME NANOSECONDS 1000 ;', 'DATABASE MICRONS 1000 ;'),
                              ('DATABASE MICRONS 1000 ;', 'TIME NANOSECONDS 1000 ;')):
            text = units.format(first + '\n  ' + second) + 'SITE core\n SIZE 0.0003 BY 1.4 ;\nEND core\n'
            with self.subTest(first):
                self.assertEqual(kit_select._lef_scales(text), [1000.0])
                self.assertIsNone(kit_select.lef_site_size(text, 'core'))          # 0.3 database unit
                text = text.replace('0.0003', '0.0005')
                self.assertIsNotNone(kit_select.lef_site_size(text, 'core'))
        for text in (units.format('TIME NANOSECONDS 1000 ;').replace('END UNITS', ''),
                     units.format('DATABASE MICRONS 1000'), units.format('DATABASE MICRONS ;'),
                     units.format('DATABASE MICRONS 1000 2000 ;'), units.format('DATABASE 1000 ;'),
                     'MACRO m\nEND other\n', 'SITE core\nEND\nEND core\n', 'END core\n'):
            with self.subTest(text):
                self.assertIsNone(kit_select._lef_scales(text))

    def test_units_inside_a_block_or_in_the_middle_of_a_statement_states_no_scale(self):
        decoy = 'UNITS\n  DATABASE MICRONS 1 ;\nEND UNITS\n'
        block = 'MACRO m\n  PIN a\n    PORT\n      LAYER M1 ;\n    END\n  END a\n  {}END m\n'
        for text in (block.format(decoy), 'SITE s\n' + decoy + 'END s\n',
                     'PROPERTYDEFINITIONS\n' + decoy + 'END PROPERTYDEFINITIONS\n',
                     'NONDEFAULTRULE n\n  LAYER M1 WIDTH 1 ;\n  END M1\n  ' + decoy + 'END n\n',
                     'MACRO m\n  PIN m\n  END m\n  ' + decoy + 'END m\nEND LIBRARY\n',
                     'VERSION 5.8 ; PROPERTY ' + decoy):     # a block in the wrong place: no scale, and no LEF
            with self.subTest(text):
                self.assertIsNone(kit_select._lef_scales(text))
        fake = 'PROPERTY UNITS DATABASE MICRONS 1 ;'
        for text in (block.format(fake + '\n  '), 'VERSION 5.8 ; ' + fake,
                     'MACRO m\n  PIN m\n  END m\n  ' + fake + '\nEND m\n'):
            with self.subTest(text):
                self.assertEqual(kit_select._lef_scales(text), [])
        self.assertEqual(kit_select._lef_scales(block.format('') + decoy + 'END LIBRARY\n'), [1.0])
        self.assertEqual(kit_select._lef_scales(decoy + block.format('') + decoy.replace('1', '2')), [1.0, 2.0])

    def test_valid_lef_5_8_blocks_do_not_hide_the_top_level_scale(self):
        units = 'UNITS\n  DATABASE MICRONS 2000 ;\nEND UNITS\n'
        site = 'SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n'
        pin = '  PIN END\n    DIRECTION INOUT ;\n    PORT\n      LAYER M1 ;\n    END\n  END END\n'
        blocks = {
            'array': 'ARRAY A\n  SITE zpdk45_core 0 0 N DO 2 BY 2 STEP 1 1 ;\n  DEFAULTCAP 1\n'
                     '    MINPINS 1 WIRECAP 0.1 ;\n  END DEFAULTCAP\n  FLOORPLAN F\n'
                     '    CANPLACE zpdk45_core 0 0 N DO 1 BY 1 STEP 1 1 ;\n  END F\nEND A\n',
            'rule': 'NONDEFAULTRULE wire2\n  LAYER M1\n    WIDTH 0.2 ;\n  END M1\n  SPACING\n    SAMENET M1 M1 0.1 ;\n'
                    '  END SPACING\nEND wire2\n',
            'bare end': 'NONDEFAULTRULE wire2\n  LAYER M1\n    WIDTH 0.2 ;\n  END M1\nEND\n',
            'site END': 'SITE END\n  CLASS PAD ;\n  SIZE 1.0 BY 1.0 ;\nEND END\n',
            'site UNITS': 'SITE UNITS\n  CLASS PAD ;\n  SIZE 1.0 BY 1.0 ;\nEND UNITS\n',
            'pin END': f'MACRO other\n  CLASS CORE ;\n{pin}END other\n'}
        for label, block in blocks.items():
            for order in (units + block + site, block + units + site, units + site + block):
                text = f'{LEF_HEAD}{order}END LIBRARY\n'
                with self.subTest(label, order=order[:12]), tempfile.TemporaryDirectory() as folder:
                    self.assertEqual(kit_select._lef_scales(text), [2000.0])
                    self.assertIsNotNone(kit_select.lef_site_size(text, 'zpdk45_core'))
                    self.assertIn('set sdbu [expr {round(0.19 * $units)}]', self.floorplan_text(folder, text))
        for text in (units + 'SITE END\n  SIZE 1 BY 1 ;\nEND\nMACRO m\nEND m\n',      # only a rule ends by a bare `END`
                     units + 'NONDEFAULTRULE n\n  LAYER M1\n  END n\nEND n\n'):    # the layer needs `END M1`
            with self.subTest(text):
                self.assertIsNone(kit_select._lef_scales(text))

    def test_a_lower_case_units_block_is_read_and_its_scale_applies(self):
        units = 'units\n  database microns 1000 ;\nend units\n'
        for size, valid in (('0.0003 BY 1.4', False), ('0.0005 BY 1.4', True), ('0.19 BY 0.0003', False)):
            text = f'{LEF_HEAD}{units}SITE zpdk45_core\n  CLASS CORE ;\n  SIZE {size} ;\nEND zpdk45_core\n'
            with self.subTest(size), tempfile.TemporaryDirectory() as folder:
                self.assertEqual(kit_select._lef_scales(text), [1000.0])
                self.assertEqual(kit_select.lef_site_size(text, 'zpdk45_core') is not None, valid)
                if not valid:
                    with self.assertRaises(AttributeError):
                        self.floorplan_text(folder, text)
        self.assertEqual(kit_select._lef_scales('Units\n DataBase Microns 100 ;\nEnd Units\nEnd Library\n'), [100.0])
        self.assertIsNone(kit_select._lef_scales('units\n database microns ;\nend units\n'))
        self.assertIsNone(kit_select._lef_scales('units\n database microns 1000 ;\n'))

    def test_an_empty_defaultcap_block_does_not_hide_the_top_level_scale(self):
        units = 'UNITS\n  DATABASE MICRONS 2000 ;\nEND UNITS\n'
        empty_cap = ('ARRAY A\n  DEFAULTCAP 0\n  END DEFAULTCAP\n  FLOORPLAN F\n'
                     '    CANPLACE zpdk45_core 0 0 N DO 1 BY 1 STEP 1 1 ;\n  END F\nEND A\n')
        site = 'SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n'
        for order in (units + empty_cap + site, empty_cap + units + site):
            text = f'{LEF_HEAD}{order}END LIBRARY\n'
            with self.subTest(order=order[:20]), tempfile.TemporaryDirectory() as folder:
                self.assertEqual(kit_select._lef_scales(text), [2000.0])
                self.assertIsNotNone(kit_select.lef_site_size(text, 'zpdk45_core'))
                self.assertIn('set sdbu [expr {round(0.19 * $units)}]', self.floorplan_text(folder, text))

    def test_a_site_named_site_needs_exact_case_to_close(self):
        units = 'UNITS\n  DATABASE MICRONS 2000 ;\nEND UNITS\n'
        zpdk = 'SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n'
        ok = f'{LEF_HEAD}{units}SITE SITE\n  CLASS PAD ;\n  SIZE 1 BY 1 ;\nEND SITE\n{zpdk}END LIBRARY\n'
        bad = f'{LEF_HEAD}{units}SITE SITE\n  CLASS PAD ;\n  SIZE 1 BY 1 ;\nEND site\n{zpdk}END LIBRARY\n'
        self.assertEqual(kit_select._lef_scales(ok), [2000.0])
        self.assertIsNone(kit_select._lef_scales(bad))

    def test_lef_site_reader_matches_keywords_case_insensitively(self):
        # lowercase 'end' closes the site correctly; it does not bleed into the following MACRO
        text = ('SITE zpdk45_core\n  SIZE 0.19 BY 1.4 ;\nend zpdk45_core\n'
                'MACRO INV_X1\n  SIZE 0.76 BY 1.4 ;\nEND INV_X1\nEND LIBRARY\n')
        read = kit_select.lef_site_size(text, 'zpdk45_core')
        self.assertIsNotNone(read)
        self.assertAlmostEqual(float(read.group(1)), 0.19)
        # lowercase 'size ... by' is the final SIZE statement and wins over the uppercase predecessor
        for final, pitch in (('size 0.095 by 1.4 ;', 0.095), ('SIZE 0.095 BY 1.4 ;', 0.095)):
            text2 = f'SITE zpdk45_core\n  SIZE 0.19 BY 1.4 ;\n  {final}\nEND zpdk45_core\n'
            with self.subTest(final):
                read2 = kit_select.lef_site_size(text2, 'zpdk45_core')
                self.assertIsNotNone(read2)
                self.assertAlmostEqual(float(read2.group(1)), pitch)
        # lowercase sub-DBU size is rejected
        self.assertIsNone(kit_select.lef_site_size(
            'SITE zpdk45_core\n  SIZE 0.19 BY 1.4 ;\n  size 0.0001 by 1.4 ;\nEND zpdk45_core\n', 'zpdk45_core'))
        # floorplan reads the same lowercase size
        with tempfile.TemporaryDirectory() as folder:
            lef_text = (f'{LEF_HEAD}SITE zpdk45_core\n  CLASS CORE ;\n  size 0.095 by 1.4 ;\n'
                        f'END zpdk45_core\n{CELL}END LIBRARY\n')
            self.assertIn('set sdbu [expr {round(0.095 * $units)}]', self.floorplan_text(folder, lef_text))

    def test_a_missing_semicolon_between_units_statements_is_rejected(self):
        site = 'SITE core\n  SIZE 0.19 BY 1.4 ;\nEND core\n'
        for bad in (
            'UNITS\n  TIME NANOSECONDS 1000\n  DATABASE MICRONS 2000 ;\nEND UNITS\n',
            'UNITS\n  DATABASE MICRONS 2000\n  TIME NANOSECONDS 1000 ;\nEND UNITS\n',
            'UNITS\n  DataBase Microns 2000\n  TIME NANOSECONDS 1000 ;\nEND UNITS\n',
        ):
            with self.subTest(bad[:40]):
                self.assertIsNone(kit_select._lef_scales(bad + site))
                self.assertIsNone(kit_select.lef_site_size(bad + site, 'core'))
                with tempfile.TemporaryDirectory() as folder:
                    with self.assertRaises(AttributeError):
                        self.floorplan_text(folder, f'{LEF_HEAD}{bad}SITE zpdk45_core\n  CLASS CORE ;\n'
                                            f'  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n{CELL}END LIBRARY\n')
        # a valid TIME statement alone does not break UNITS processing
        good = 'UNITS\n  TIME NANOSECONDS 1000 ;\nEND UNITS\n'
        self.assertIsNotNone(kit_select.lef_site_size(good + site, 'core'))

    def test_the_floorplan_script_stops_a_site_that_rounds_to_zero_in_the_database(self):
        with tempfile.TemporaryDirectory() as folder:
            text = self.floorplan_text(folder, lef('zpdk45_core', 'CLASS CORE ;', 'SIZE 2.0 BY 3.0 ;'))
        self.assertIn('if {round(2.0 * $units) <= 0 || round(3.0 * $units) <= 0}', text)
        self.assertLess(text.index('round(2.0 * $units) <= 0'), text.index('set sdbu'))

    def test_the_last_size_statement_wins_in_the_view_check(self):
        for statements, valid in ((('SIZE 1.0 BY 1.0 ;', 'SIZE 2.0 BY 3.0 ;'), True), (('SIZE 2.0 BY 3.0 ;',), True),
                                  (('SIZE 2.0 BY 3.0 ;', 'SIZE 0.0 BY 3.0 ;'), False),
                                  (('SIZE 2.0 BY 3.0 ;', '# SIZE 0.0 BY 3.0 ;'), True)):
            with self.subTest(statements), tempfile.TemporaryDirectory() as folder:
                views = self.views(folder, ('CLASS CORE ;',) + statements)
                if valid:
                    self.assertEqual(kit_select._view_cells(views, 'test'), ['INV_X1'])
                else:
                    with self.assertRaisesRegex(ValueError, NO_SIZE):
                        kit_select._view_cells(views, 'test')

    def test_a_size_inside_a_comment_is_not_a_size(self):
        with tempfile.TemporaryDirectory() as folder:
            views = self.views(folder, ('CLASS CORE ;', '# SIZE 8 BY 9 ;'))
            with self.assertRaisesRegex(ValueError, NO_SIZE):
                kit_select._view_cells(views, 'test')
            with self.assertRaises(AttributeError):               # the floorplan reads no size either
                self.floorplan_text(folder, views['lef'].read_text())

    def test_the_view_check_still_refuses_a_ports_or_gds_mismatch(self):
        with tempfile.TemporaryDirectory() as folder:
            views = self.views(folder, ('CLASS CORE ;', 'SIZE 2.0 BY 3.0 ;'), spice='.SUBCKT INV_X1 A Y VDD\n.ENDS\n')
            with self.assertRaisesRegex(ValueError, 'SPICE ports of INV_X1 differ'):
                kit_select._view_cells(views, 'test')
        with tempfile.TemporaryDirectory() as folder:
            views = self.views(folder, ('CLASS CORE ;', 'SIZE 2.0 BY 3.0 ;'),
                               gds=stream(path(0, (0, 0), (200, 0)), b'INV_X1\0\0'))
            with self.assertRaisesRegex(ValueError, 'draws nothing'):
                kit_select._view_cells(views, 'test')


    def test_a_pin_with_two_consecutive_port_blocks_is_accepted(self):
        units = 'UNITS\n  DATABASE MICRONS 2000 ;\nEND UNITS\n'
        two_port_a = ('  PIN A\n    DIRECTION INOUT ;\n'
                      '    PORT\n      LAYER M1 ;\n      RECT 0 0 0.1 0.1 ;\n    END\n'
                      '    PORT\n      LAYER M1 ;\n      RECT 0.2 0 0.3 0.1 ;\n    END\n  END A\n')
        other = ''.join(f'  PIN {p}\n{PORT}  END {p}\n' for p in ('Y', 'VDD', 'VSS'))
        cell = f'MACRO INV_X1\n  CLASS CORE ;\n  SIZE 0.76 BY 1.4 ;\n{two_port_a}{other}END INV_X1\n'
        site = 'SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n'
        text = f'{LEF_HEAD}{units}{site}{cell}END LIBRARY\n'
        self.assertEqual(kit_select._lef_scales(text), [2000.0])
        with tempfile.TemporaryDirectory() as folder:
            views = self.views(folder, ('CLASS CORE ;', 'SIZE 0.19 BY 1.4 ;'))
            views['lef'].write_text(text)
            self.assertEqual(kit_select._view_cells(views, 'test'), ['INV_X1'])
            self.assertIn('set sdbu', self.floorplan_text(folder, text))
        # 1-port control: a PIN with one PORT still works
        one_port = f'{LEF_HEAD}{units}{site}MACRO m\n  PIN a\n{PORT}  END a\nEND m\nEND LIBRARY\n'
        self.assertEqual(kit_select._lef_scales(one_port), [2000.0])
        # unclosed-block negative control: lef_parse is strict, _view_cells raises
        bad_lef = (f'{LEF_HEAD}{units}{site}MACRO INV_X1\n  CLASS CORE ;\n  SIZE 0.76 BY 1.4 ;\n'
                   f'  PIN A\n    DIRECTION INOUT ;\n    PORT\n      LAYER M1 ;\n  END A\nEND INV_X1\n'
                   f'END LIBRARY\n')
        with tempfile.TemporaryDirectory() as folder:
            views = self.views(folder, ('CLASS CORE ;', 'SIZE 0.19 BY 1.4 ;'))
            views['lef'].write_text(bad_lef)
            with self.assertRaises(ValueError):
                kit_select._view_cells(views, 'test')

    def test_all_invalid_units_pair_statements_are_rejected(self):
        site = 'SITE core\n  SIZE 0.19 BY 1.4 ;\nEND core\n'
        units = 'UNITS\n  {} ;\nEND UNITS\n'
        for bad in ('DATABASE NANOMETERS 2000', 'TIME DATABASE 1000', 'TIME MICRONS 1000',
                    'VOLTAGE NANOSECONDS 1', 'UNKNOWN MICRONS 2000', 'TIME NANOSECONDS 1e999'):
            with self.subTest(bad):
                self.assertIsNone(kit_select._lef_scales(units.format(bad) + site))
                self.assertIsNone(kit_select.lef_site_size(units.format(bad) + site, 'core'))
                lef_text = (f'{LEF_HEAD}{units.format(bad)}'
                            f'SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n'
                            f'{CELL}END LIBRARY\n')
                with tempfile.TemporaryDirectory() as folder:
                    with self.assertRaises(AttributeError):
                        self.floorplan_text(folder, lef_text)
        # all eight LEF 5.8 unit pairs pass together
        all8 = ('DATABASE MICRONS 2000 ;  TIME NANOSECONDS 1 ;  CAPACITANCE PICOFARADS 1 ;\n'
                '  RESISTANCE OHMS 1 ;  POWER MILLIWATTS 1 ;  CURRENT MILLIAMPS 1 ;\n'
                '  VOLTAGE VOLTS 1 ;  FREQUENCY MEGAHERTZ 1')
        self.assertEqual(kit_select._lef_scales('UNITS\n  ' + all8 + ' ;\nEND UNITS\n'), [2000.0])
        # a time-only UNITS block contributes no DATABASE scale
        self.assertEqual(kit_select._lef_scales('UNITS\n  TIME NANOSECONDS 1000 ;\nEND UNITS\n' + site), [])

    def test_site_body_rowpattern_does_not_trigger_end_or_size_handlers(self):
        text = ('SITE zpdk45_core\n  CLASS CORE ;\n  ROWPATTERN end 5 ;\n'
                '  ROWPATTERN size 0.1 ;\n  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n')
        read = kit_select.lef_site_size(text, 'zpdk45_core')
        self.assertIsNotNone(read)
        self.assertAlmostEqual(float(read.group(1)), 0.19)
        self.assertAlmostEqual(float(read.group(2)), 1.4)
        # END in a mid-statement position is ignored
        read2 = kit_select.lef_site_size(
            'SITE core\n  CLASS CORE ;\n  FOO end BAR ;\n  SIZE 0.5 BY 1.0 ;\nEND core\n', 'core')
        self.assertIsNotNone(read2)
        self.assertAlmostEqual(float(read2.group(1)), 0.5)
        # scripts.floorplan reads the correct size despite the ROWPATTERN decoys
        with tempfile.TemporaryDirectory() as folder:
            fp = self.floorplan_text(folder, f'{LEF_HEAD}{text}{CELL}END LIBRARY\n')
        self.assertIn('set sdbu [expr {round(0.19 * $units)}]', fp)
        self.assertIn('set hdbu [expr {round(1.4 * $units)}]', fp)


    def test_a_site_reference_inside_a_macro_does_not_hide_the_top_level_site(self):
        units = 'UNITS\n  DATABASE MICRONS 2000 ;\nEND UNITS\n'
        # MACRO INV_X1 contains a SITE zpdk45_core statement (site reference, not a block)
        # with the keyword and name on separate lines to verify it is treated as a statement, not a block
        macro_with_site = PIN_CELL.replace('  CLASS CORE ;\n', '  CLASS CORE ;\n  SITE\tzpdk45_core\n  ;\n')
        zpdk = 'SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n'
        text = f'{LEF_HEAD}{units}{macro_with_site}{zpdk}END LIBRARY\n'
        read = kit_select.lef_site_size(text, 'zpdk45_core')
        self.assertIsNotNone(read)
        self.assertAlmostEqual(float(read.group(1)), 0.19)
        self.assertAlmostEqual(float(read.group(2)), 1.4)
        # sub-DBU in the top-level SITE is still refused
        self.assertIsNone(kit_select.lef_site_size(
            text.replace('SIZE 0.19 BY 1.4 ;', 'SIZE 0.0001 BY 1.4 ;'), 'zpdk45_core'))
        # the view check and floorplan also read the top-level site (not the macro reference)
        with tempfile.TemporaryDirectory() as folder:
            views = self.views(folder, ('CLASS CORE ;', 'SIZE 0.19 BY 1.4 ;'))
            views['lef'].write_text(text)
            self.assertEqual(kit_select._view_cells(views, 'test'), ['INV_X1'])
            self.assertIn('set sdbu [expr {round(0.19 * $units)}]', self.floorplan_text(folder, text))

    def test_a_trailing_space_in_the_site_header_is_refused(self):
        # trailing whitespace before the newline in the SITE header makes the block unreadable
        self.assertIsNone(kit_select.lef_site_size('SITE core \n  SIZE 0.19 BY 1.4 ;\nEND core\n', 'core'))
        self.assertIsNone(kit_select.lef_site_size('SITE core\t\n  SIZE 0.19 BY 1.4 ;\nEND core\n', 'core'))
        self.assertIsNotNone(kit_select.lef_site_size('SITE core\n  SIZE 0.19 BY 1.4 ;\nEND core\n', 'core'))
        with tempfile.TemporaryDirectory() as folder:
            views = self.views(folder, ('CLASS CORE ;', 'SIZE 0.19 BY 1.4 ;'))
            bad = views['lef'].read_text().replace('SITE zpdk45_core\n', 'SITE zpdk45_core \n', 1)
            views['lef'].write_text(bad)
            with self.assertRaisesRegex(ValueError, 'is not in the exact form the floorplan reads'):
                kit_select._view_cells(views, 'test')
            self.assertIsNone(kit_select.lef_site_size(bad, 'zpdk45_core'))
            with self.assertRaises(AttributeError):
                self.floorplan_text(folder, bad)

    def test_unclosed_blocks_at_eof_fail_closed(self):
        units = 'UNITS\n  DATABASE MICRONS 2000 ;\nEND UNITS\n'
        site = 'SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n'
        # _lef_scales returns None when a block is left open at end-of-file
        self.assertIsNone(kit_select._lef_scales(units + 'MACRO m\n'))
        self.assertIsNone(kit_select._lef_scales(units + site + 'MACRO m\n  PIN a\n'))
        # lef_site_size returns None when the SITE block itself is unclosed
        self.assertIsNone(kit_select.lef_site_size('SITE core\n  SIZE 0.19 BY 1.4 ;\n', 'core'))
        # scripts.floorplan raises AttributeError when the site is unclosed
        with tempfile.TemporaryDirectory() as folder:
            lef_text = (f'{LEF_HEAD}SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.19 BY 1.4 ;\n'
                        f'{CELL}END LIBRARY\n')
            with self.assertRaises(AttributeError):
                self.floorplan_text(folder, lef_text)

    def test_a_hash_inside_a_site_name_is_not_a_comment(self):
        # hash NOT preceded by whitespace is part of the identifier, not a comment start
        # Test both newline-sep and same-line-sep between preceding statement and SITE keyword
        for sep, label in (('\n', 'newline-sep'), (' ', 'same-line-sep')):
            with self.subTest(label):
                hash_lef = (f'VERSION 5.8 ;{sep}SITE zpdk45_core#aux\n  CLASS CORE ;\n'
                            f'  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core#aux\n{CELL}END LIBRARY\n')
                self.assertIsNone(kit_select.lef_site_size(hash_lef, 'zpdk45_core'))
                self.assertIsNotNone(kit_select.lef_site_size(hash_lef, 'zpdk45_core#aux'))
                clean = hash_lef.replace('zpdk45_core#aux', 'zpdk45_core')
                self.assertIsNotNone(kit_select.lef_site_size(clean, 'zpdk45_core'))
        # a # that DOES follow whitespace is still a comment (normal behaviour preserved)
        comment_lef = (f'{LEF_HEAD}SITE zpdk45_core\n  CLASS CORE ;\n'
                       f'  SIZE 0.19 BY 1.4 ; # row pitch\nEND zpdk45_core\n{CELL}END LIBRARY\n')
        self.assertIsNotNone(kit_select.lef_site_size(comment_lef, 'zpdk45_core'))
        # _view_cells and scripts.floorplan both reject zpdk45_core#aux for BOTH separators
        for sep, label in (('\n', 'newline-sep'), (' ', 'same-line-sep')):
            with self.subTest(label + '-views-bad'):
                with tempfile.TemporaryDirectory() as folder:
                    views = self.views(folder, ('CLASS CORE ;', 'SIZE 0.19 BY 1.4 ;'))
                    bad = (f'VERSION 5.8 ;{sep}SITE zpdk45_core#aux\n  CLASS CORE ;\n'
                           f'  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core#aux\n{PIN_CELL}END LIBRARY\n')
                    views['lef'].write_text(bad)
                    with self.assertRaisesRegex(ValueError, 'zpdk45_core'):
                        kit_select._view_cells(views, 'test')
                    with self.assertRaises(AttributeError):
                        self.floorplan_text(folder, bad)
            with self.subTest(label + '-views-good'):
                with tempfile.TemporaryDirectory() as folder:
                    views = self.views(folder, ('CLASS CORE ;', 'SIZE 0.19 BY 1.4 ;'))
                    good = (f'VERSION 5.8 ;{sep}SITE zpdk45_core\n  CLASS CORE ;\n'
                            f'  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n{PIN_CELL}END LIBRARY\n')
                    views['lef'].write_text(good)
                    kit_select._view_cells(views, 'test')
                    self.floorplan_text(folder, good)

    def test_a_same_named_macro_before_the_site_does_not_affect_the_site_reader(self):
        # MACRO zpdk45_core (a cell) followed by SITE zpdk45_core (the placement row site)
        macro_zpdk = 'MACRO zpdk45_core\n  CLASS CORE ;\nSITE\tzpdk45_core\n;\n  SIZE 0.76 BY 1.4 ;\nEND zpdk45_core\n'
        site_zpdk = 'SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.19 BY 1.4 ;\nEND zpdk45_core\n'
        text = f'{LEF_HEAD}{macro_zpdk}{site_zpdk}END LIBRARY\n'
        read = kit_select.lef_site_size(text, 'zpdk45_core')
        self.assertIsNotNone(read)
        self.assertAlmostEqual(float(read.group(1)), 0.19)   # from SITE, not MACRO
        self.assertIsNone(kit_select.lef_site_size(
            text.replace('SIZE 0.19 BY 1.4 ;', 'SIZE 0.0001 BY 1.4 ;'), 'zpdk45_core'))
        with tempfile.TemporaryDirectory() as folder:
            self.assertIn('set sdbu [expr {round(0.19 * $units)}]',
                          self.floorplan_text(folder, text))
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(AttributeError):
                self.floorplan_text(folder, text.replace('SIZE 0.19 BY 1.4 ;', 'SIZE 0.0001 BY 1.4 ;'))

    def test_true_eof_truncation_in_all_four_blocks_fails_closed(self):
        # Truncation inside each block type: all three entry points fail closed
        site_trunc = f'{LEF_HEAD}SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.19 BY 1.4 ;\n'
        macro_trunc = f'{LEF_HEAD}MACRO INV_X1\n  CLASS CORE ;\n'
        pin_trunc = f'{LEF_HEAD}MACRO INV_X1\n  CLASS CORE ;\n  SIZE 0.76 BY 1.4 ;\n  PIN A\n'
        port_trunc = (f'{LEF_HEAD}MACRO INV_X1\n  CLASS CORE ;\n  SIZE 0.76 BY 1.4 ;\n'
                      f'  PIN A\n    PORT\n')
        for label, text in (('SITE', site_trunc), ('MACRO', macro_trunc),
                             ('PIN', pin_trunc), ('PORT', port_trunc)):
            with self.subTest(label):
                self.assertIsNone(kit_select._lef_scales(text))
                self.assertIsNone(kit_select.lef_site_size(text, 'zpdk45_core'))
                with tempfile.TemporaryDirectory() as folder:
                    with self.assertRaises(AttributeError):
                        self.floorplan_text(folder, text)


class LibertyTests(unittest.TestCase):
    def test_the_valid_library_parses_and_states_its_view_and_conditions(self):
        self.assertEqual(kit_select.liberty_cells(LIBERTY), {'INV_X1'})
        self.assertEqual(kit_select.liberty_conditions(LIBERTY), (1.0, 27.0))
        kit_select._require_view(LIBERTY, 'max', 'zpdk45_std__tt__max.lib')
        with self.assertRaises(ValueError):
            kit_select._require_view(LIBERTY, 'default', 'zpdk45_std__tt.lib')

    def test_a_library_header_needs_exactly_one_nonempty_name(self):
        for header in ('library ()', 'library ("")', 'library ("a", "b")', 'library ( )'):
            with self.subTest(header), self.assertRaises(ValueError):
                kit_select.liberty_cells(header + ' {}')
        self.assertEqual(kit_select.liberty_cells('library (a) {}'), set())

    def test_a_top_level_attribute_is_refused(self):
        for text in ('note : library ; library ("zpdk45_std__tt__max") {}', 'library ("a") {}  note : 1 ;'):
            with self.subTest(text), self.assertRaises(ValueError):
                kit_select.liberty_cells(text)

    def test_the_view_is_read_from_the_library_group_not_from_a_stray_token(self):
        text = 'note : library ; library ("zpdk45_std__tt__max") {}'
        for view in ('default', 'max'):
            with self.subTest(view), self.assertRaises(ValueError):
                name = 'zpdk45_std__tt.lib' if view == 'default' else 'zpdk45_std__tt__max.lib'
                kit_select._require_view(text, view, name)

    def test_the_view_is_the_terminal_suffix_of_the_trimmed_library_name(self):
        for label, name in (('an embedded suffix', '"zpdk45_std__tt__min.lib__max"'),
                            ('a trailing blank', '"zpdk45_std__tt__max "'),
                            ('a continued name', '"zpdk45_std__tt__ma\\\nx"')):
            text = f'library ({name}) {{}}'
            with self.subTest(label):
                kit_select._require_view(text, 'max', 'zpdk45_std__tt__max.lib')
                with self.assertRaisesRegex(ValueError, 'zpdk45_std__tt.lib is not a default view library'):
                    kit_select._require_view(text, 'default', 'zpdk45_std__tt.lib')
                with self.assertRaisesRegex(ValueError, 'zpdk45_std__tt__min.lib is not a min view library'):
                    kit_select._require_view(text, 'min', 'zpdk45_std__tt__min.lib')

    def test_a_quoted_name_is_resolved_once_for_the_grammar_and_the_view(self):
        space = 'zpdk45_std__tt__ma\\ \nx'                      # backslash, blank, newline: OpenSTA cannot read it
        for label, name in (('a blank before the newline', space),
                            ('a tab before the newline', 'zpdk45_std__tt__ma\\\t\nx'),
                            ('a lone newline', 'zpdk45_std__tt__ma\nx')):
            text = f'library ("{name}") {{}}'
            with self.subTest(label):
                for call in (lambda: kit_select.liberty_cells(text),
                             lambda: kit_select._require_view(text, 'max', 'zpdk45_std__tt__max.lib'),
                             lambda: kit_select._require_view(text, 'default', 'zpdk45_std__tt.lib')):
                    with self.assertRaisesRegex(ValueError, 'line break inside a Liberty name'):
                        call()
        for label, name in (('only a continuation', '\\\n'), ('only continuations', '\\\n\\\r\n'),
                            ('blanks and a continuation', ' \\\n ')):
            text = f'library ("{name}") {{}}'
            with self.subTest(label):
                for call in (lambda: kit_select.liberty_cells(text),
                             lambda: kit_select._require_view(text, 'default', 'zpdk45_std__tt.lib')):
                    with self.assertRaisesRegex(ValueError, 'needs exactly one name'):
                        call()
        kit_select._require_view('library ("zpdk45_std__tt__ma\\\r\nx") {}', 'max', 'zpdk45_std__tt__max.lib')

    def test_an_escaped_backslash_before_a_newline_is_not_a_continuation(self):
        single, double = 'zpdk45_std__tt__ma\\\nx', 'zpdk45_std__tt__ma\\\\\nx'      # one and two backslashes, LF
        for name in (single, single.replace('\n', '\r\n')):
            kit_select._require_view(f'library ("{name}") {{}}', 'max', 'zpdk45_std__tt__max.lib')
            self.assertEqual(kit_select._liberty_name(f'"{name}"'), 'zpdk45_std__tt__max')
        for name in (double, double.replace('\n', '\r\n'), 'zpdk45_std__tt__ma' + '\\' * 4 + '\nx'):
            text = f'library ("{name}") {{}}'
            with self.subTest(repr(name)):
                for call in (lambda: kit_select._liberty_name(f'"{name}"'), lambda: kit_select.liberty_cells(text),
                             lambda: kit_select._require_view(text, 'max', 'zpdk45_std__tt__max.lib'),
                             lambda: kit_select._require_view(text, 'default', 'zpdk45_std__tt.lib')):
                    with self.assertRaisesRegex(ValueError, 'line break inside a Liberty name'):
                        call()
        self.assertEqual(kit_select._liberty_name('"a\\\\b"'), 'a\\\\b')         # a doubled backslash alone stays

    def test_a_cell_name_is_resolved_like_the_library_name(self):
        self.assertEqual(kit_select.liberty_cells('library (a) { cell ("IN\\\nV") {} }'), {'INV'})
        with self.assertRaises(ValueError):
            kit_select.liberty_cells('library (a) { cell ("IN\\ \nV") {} }')
        with self.assertRaisesRegex(ValueError, 'a cell group needs exactly one name'):
            kit_select.liberty_cells('library (a) { cell ("\\\n") {} }')

    def test_a_file_name_states_its_view_only_at_its_end(self):
        for name, view in (('a__min.lib', 'min'), ('a__max.lib', 'max'), ('a.lib', 'default'),
                           ('a__max.lib__min', 'default'),
                           ('a__min.lib__max.lib', 'max'), ('a__max.libx', 'default'), ('a__max.lib\n', 'default'),
                           ('a__max .lib', 'default')):
            with self.subTest(name):
                self.assertEqual(kit_select._published_view(name), view)

    def test_conditions_come_only_from_the_library_group(self):
        other = 'other_group (x) { nom_voltage : 1.0; nom_temperature : 27; }'
        with self.assertRaises(ValueError):
            kit_select.liberty_conditions(other)
        with self.assertRaises(ValueError):
            kit_select.liberty_conditions(other + ' library (a) {}')
        inside = ' library (a) { nom_voltage : 0.9; nom_temperature : 125; }'
        self.assertEqual(kit_select.liberty_conditions(other + inside), (0.9, 125.0))


class StagedLibertyTests(unittest.TestCase):
    """The same continuation rule through a staged kit: selection reads the timing file the way the grammar does."""

    def select(self, header):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            euler.stage_kit(root, '4.5')
            euler.rewrite_liberty(root, 'zpdk45_std__tt.lib',
                                  lambda data: re.sub(rb'library \("[^"]*"\)', lambda _: header, data, count=1))
            return set(kit_select.legacy_cells(kit_select.view_paths(root)))

    def test_a_single_backslash_continues_a_name_and_a_doubled_one_does_not(self):
        for tail in (b'\n', b'\r\n'):
            with self.subTest(tail):
                self.assertEqual(self.select(b'library ("zpdk45_\\' + tail + b'std")'), set(euler.LEGACY_CELLS))
                with self.assertRaisesRegex(ValueError, 'not valid Liberty.*line break inside a Liberty name'):
                    self.select(b'library ("zpdk45_\\\\' + tail + b'std")')


class GdsAreaTests(unittest.TestCase):
    def problem(self, element):
        return kit_select._gds_problem(stream(element), 'TOP')

    def test_a_rectangle_and_a_positive_width_path_draw(self):
        self.assertIsNone(self.problem(boundary((0, 0), (100, 0), (100, 100), (0, 100), (0, 0))))
        self.assertIsNone(self.problem(path(10, (0, 0), (100, 0), (100, 50))))

    def test_a_collinear_diagonal_boundary_has_no_area(self):
        self.assertIsNotNone(self.problem(boundary((0, 0), (200, 200), (100, 100), (0, 0))))
        self.assertIsNotNone(self.problem(boundary((0, 0), (100, 0), (200, 0), (0, 0))))

    def test_a_clockwise_boundary_draws(self):
        self.assertIsNone(self.problem(boundary((0, 0), (0, 100), (100, 100), (100, 0), (0, 0))))

    def test_a_negative_width_path_draws_nothing(self):
        for width in (-10, -2147483648):
            with self.subTest(width):
                self.assertEqual(self.problem(path(width, (0, 0), (200, 0))), 'structure TOP draws nothing')

    def test_a_zero_width_or_zero_length_path_draws_nothing(self):
        self.assertIsNotNone(self.problem(path(0, (0, 0), (200, 0))))
        self.assertIsNotNone(self.problem(path(10, (0, 0), (0, 0))))
        self.assertIsNotNone(self.problem(path(0, (0, 0), (0, 0))))
        self.assertIsNotNone(self.problem(path(10, (5, 5), (5, 5), (5, 5))))

