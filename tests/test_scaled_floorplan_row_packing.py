# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The scaled floorplan must leave room for every tapped cell and the row-end guard in the rows."""
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from generators.digital.flow import scripts
from generators.digital.platform import routing

PITCH, HEIGHT, TAP = 0.19, 1.4, 3                      # site width, row height, tap width in sites
MACROS = {'INV_X1': 4, 'NAND2_X1': 6, 'SDFF_X1': 96, 'WIDE_X1': 120, 'TAPCELL_X1': TAP}
TECH = ('VERSION 5.8 ;\nUNITS\n  DATABASE MICRONS 2000 ;\nEND UNITS\nMANUFACTURINGGRID 0.0025 ;\n'
        f'LAYER metal1\n  TYPE ROUTING ;\n  DIRECTION HORIZONTAL ;\n  WIDTH 0.065 ;\n  PITCH 0.13 ;\nEND metal1\n')
SITE = f'SITE zpdk45_core\n  CLASS CORE ;\n  SYMMETRY Y ;\n  SIZE {PITCH} BY {HEIGHT} ;\nEND zpdk45_core\n'
LEF = SITE + ''.join(f'MACRO {name}\n  CLASS CORE ;\n  ORIGIN 0 0 ;\n  SIZE {sites * PITCH:.2f} BY {HEIGHT} ;\n'
                     f'  SITE zpdk45_core ;\nEND {name}\n' for name, sites in MACROS.items())
# Fixed floorplan: 100 sites wide, 4 usable rows; the same shape as the project's, only smaller.
FIXED = ('initialize_floorplan -site zpdk45_core -die_area {0 0 26.6 16.8} -core_area {3.8 2.8 22.8 14}\n'
         'foreach row [[ord::get_db_block] getRows] {\n    if {[$row getOrient] ne "R0"} {odb::dbRow_destroy $row}\n}\n')
FIXED_SITES, FIXED_ROWS = 100, 4
ROW_CELLS = {'TAPCELL_X1': 0.57, 'WIDE_X1': 18.62, 'MEDIUM_X1': 17.29, 'INV_X1': 0.76}
SETUP = ('read_lef tech.lef\nread_lef std.lef\nread_verilog top.v\nlink_design top\n')
LEGALIZE = '''
set block [ord::get_db_block]
set core [$block getCoreArea]
foreach inst [$block getInsts] {
 $inst setLocation [$core xMin] [$core yMin]
 $inst setPlacementStatus PLACED
}
%s
puts "ROWS [llength [$block getRows]] [file exists scaled-floorplan.tsv]"
'''


def old_capacity(counts):
    """The area-only core of the previous script and what it holds with the row-end guard."""
    widths = [MACROS[name] + TAP for name, n in counts.items() for _ in range(n)]
    side = math.sqrt(2 * sum(w * PITCH * HEIGHT for w in widths) / scripts.choices.TAPPED_UTILIZATION)
    cols, rows = math.ceil(side / PITCH), math.ceil(side / (2 * HEIGHT))
    return cols, rows, rows * ((cols - TAP) // (max(widths)))


def ffd(widths, rows, usable):
    """Python oracle for the first-fit decreasing packing the Tcl performs."""
    free = [usable] * rows
    for w in sorted(widths, reverse=True):
        spot = next((i for i, f in enumerate(free) if f >= w), None)
        if spot is None:
            return False
        free[spot] -= w
    return True


class ScaledFloorplanRowPacking(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        platform = self.dir/'platform'
        platform.mkdir()
        (platform/'floorplan.tcl').write_text(FIXED)
        (platform/'config.mk').write_text('export TAP_CELL_NAME = TAPCELL_X1\n')
        (self.dir/'tech.lef').write_text(TECH + SITE)
        (self.dir/'std.lef').write_text(LEF.replace(SITE, '', 1))
        self.platform = platform

    def run_flow(self, counts):
        body = ''.join(f'  {name} u{n}_{i} ();\n' for n, (name, count) in enumerate(counts.items()) for i in range(count))
        (self.dir/'top.v').write_text(f'module top ();\n{body}endmodule\n')
        placement = scripts.scaled_placement(self.platform).replace('global_placement', '#')
        plan = scripts.floorplan(self.platform, SITE)
        (self.dir/'run.tcl').write_text(SETUP + plan + LEGALIZE % placement + 'exit\n')
        done = subprocess.run(['openroad', '-exit', 'run.tcl'], cwd=self.dir, text=True,
                              capture_output=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn('DPL-0036', done.stdout + done.stderr)
        rows, scaled = next(line.split()[1:] for line in done.stdout.splitlines() if line.startswith('ROWS '))
        report = self.dir/'scaled-floorplan.tsv'
        shape = tuple(map(float, report.read_text().split()[:2])) if report.exists() else None
        return int(rows), scaled == '1', shape

    def test_generated_script_packs_rows_before_keeping_the_fixed_floorplan(self):
        text = scripts.floorplan(self.platform, SITE)
        self.assertIn('proc fits', text)
        self.assertIn('proc packs', text)
        self.assertLess(text.index('source '), text.index('packs $named 0'))
        self.assertIn('$tap_sites', text)
        self.assertIn('scaled-floorplan.tsv', text)

    @unittest.skipUnless(shutil.which('openroad'), 'OpenROAD is not installed')
    def test_fifteen_wide_flops_fit_in_the_scaled_rows(self):
        counts = {'SDFF_X1': 15}
        cols, rows, capacity = old_capacity(counts)                    # negative control: the old formula
        self.assertEqual((cols, rows, capacity), (200, 14, 14))
        self.assertLess(capacity, 15)
        kept, scaled, (width, height) = self.run_flow(counts)
        new_cols, new_rows = round(width/PITCH), round(height/(2*HEIGHT))
        self.assertTrue(scaled)
        self.assertEqual(kept, new_rows)                               # one orientation survives
        self.assertGreaterEqual(new_rows * ((new_cols - TAP) // (96 + TAP)), 15)
        self.assertTrue(ffd([96 + TAP] * 15, new_rows, new_cols - TAP))
        print(f'15xSDFF_X1: width={width} height={height} row_sites={new_cols} usable={new_cols - TAP} '
              f'rows={new_rows} capacity={new_rows * ((new_cols - TAP) // 99)}')

    @unittest.skipUnless(shutil.which('openroad'), 'OpenROAD is not installed')
    def test_mixed_widths_and_a_cell_wider_than_the_fixed_rows(self):
        counts = {'INV_X1': 20, 'NAND2_X1': 7, 'SDFF_X1': 5}
        _, scaled, shape = self.run_flow(counts)
        widths = [MACROS[n] + TAP for n, c in counts.items() for _ in range(c)]
        if shape:
            self.assertTrue(ffd(widths, round(shape[1]/(2*HEIGHT)), round(shape[0]/PITCH) - TAP))
        wide = {'WIDE_X1': 1}                                          # 123 sites with its tap: area fits, width does not
        _, scaled, shape = self.run_flow(wide)
        self.assertTrue(scaled)
        self.assertGreaterEqual(round(shape[0]/PITCH), 120 + 2 * TAP)

    @unittest.skipUnless(shutil.which('openroad'), 'OpenROAD is not installed')
    def test_small_designs_keep_the_fixed_floorplan(self):
        kept, scaled, shape = self.run_flow({'INV_X1': 2})
        self.assertEqual((kept, scaled, shape), (FIXED_ROWS, False, None))

    def run_fixed(self, core, orient, cells, scale):
        """Run a rewritten fixed floorplan through the generated decision and the placer that follows it."""
        (self.platform/'floorplan.tcl').write_text(
            f'initialize_floorplan -site zpdk45_core -die_area {{0 0 45.6 35}} -core_area {{{core}}}\n'
            f'foreach row [[ord::get_db_block] getRows] {{\n if {{[$row getOrient] ne "{orient}"}} {{odb::dbRow_destroy $row}}\n}}\n')
        (self.dir/'scaled-floorplan.tsv').unlink(missing_ok=True)
        (self.platform/'tapcell.tcl').write_text(routing.scripts('unused.lib')['tapcell.tcl'])
        (self.dir/'std.lef').write_text(''.join(f'MACRO {n}\n  CLASS CORE ;\n  ORIGIN 0 0 ;\n  SYMMETRY X Y ;\n  SIZE {w} BY {HEIGHT} ;\n'
                                                f'  SITE zpdk45_core ;\nEND {n}\n' for n, w in ROW_CELLS.items()))
        (self.dir/'top.v').write_text('module top ();\n' + ''.join(f'  {c} u{i:02} ();\n' for i, c in enumerate(cells)) + 'endmodule\n')
        place = ('if {![file exists scaled-floorplan.tsv]} {\n source platform/tapcell.tcl\n} else {\n'
                 ' foreach inst [$block getInsts] {\n  $inst setOrient [$row getOrient]\n'
                 '  $inst setLocation {*}[$row getOrigin]\n  $inst setPlacementStatus PLACED\n }\n'
                 + scripts.scaled_placement(self.platform) + scripts.insert_taps(self.platform) + '}\n')
        (self.dir/'run.tcl').write_text(
            'set_thread_count 1\n' + SETUP + scripts.floorplan(self.platform, SITE) +
            'set row [lindex [$block getRows] 0]\n'
            'puts "ROWS [llength [$block getRows]] [$row getOrient] [$row getSiteCount] [file exists scaled-floorplan.tsv]"\n'
            + place + 'exit\n')
        done = subprocess.run(['openroad', '-exit', 'run.tcl'], cwd=self.dir, text=True, capture_output=True, timeout=120)
        log = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, log)
        rows, kept, sites, scaled = next(l.split()[1:] for l in log.splitlines() if l.startswith('ROWS '))
        self.assertEqual(scaled == '1', scale, log)
        return int(rows), kept, int(sites)

    @unittest.skipUnless(shutil.which('openroad'), 'OpenROAD is not installed')
    def test_fixed_rows_are_read_back_with_the_orientation_openroad_keeps(self):
        # Ten cells need one 101-site slot each; the fixed rows hold 9. A partial row or an odd mirrored
        # row count must not round the retained rows up to the 10 that the height ratio suggests.
        for top, orient in (('30.79', 'R0'), ('30.8', 'MX')):
            with self.subTest(top=top):
                rows, kept, sites = self.run_fixed(f'3.8 4.2 41.8 {top}', orient, ['WIDE_X1'] * 10, True)
                self.assertEqual(kept, orient)
                self.assertGreaterEqual(rows, 10)

    @unittest.skipUnless(shutil.which('openroad'), 'OpenROAD is not installed')
    def test_fixed_decision_follows_the_name_ordered_tap_placer(self):
        core = '3.8 2.8 22.8 14'
        # 7, 94, 7, 94, 7 sites in name order need five rows because tapcell.tcl never revisits a row,
        # although first-fit decreasing holds them in three; the fixed floorplan has four.
        rows, _, _ = self.run_fixed(core, 'R0', ['INV_X1', 'MEDIUM_X1', 'INV_X1', 'MEDIUM_X1', 'INV_X1'], True)
        self.assertGreaterEqual(rows, 5)
        # The same widths in an order the next-row placer handles keep the fixed floorplan.
        self.assertEqual(self.run_fixed(core, 'R0', ['INV_X1'] * 3 + ['MEDIUM_X1'] * 2, False), (FIXED_ROWS, 'R0', FIXED_SITES))

    def run_snapped(self, x, y, cols, orient, instances, cell_sites):
        """Connected chain through the generated floorplan, global and detailed placement and tap insertion."""
        pin = ('  PIN %s\n    DIRECTION %s ;\n    PORT\n      LAYER metal1 ;\n      RECT %s 0.1 %s 0.2 ;\n    END\n  END %s\n')
        (self.dir/'std.lef').write_text(
            f'MACRO WIDE_X1\n  CLASS CORE ;\n  ORIGIN 0 0 ;\n  SYMMETRY X Y ;\n  SIZE {cell_sites * PITCH:.2f} BY {HEIGHT} ;\n'
            f'  SITE zpdk45_core ;\n{pin % ("D", "INPUT", 0.1, 0.2, "D")}{pin % ("Q", "OUTPUT", 0.3, 0.4, "Q")}END WIDE_X1\n'
            f'MACRO TAPCELL_X1\n  CLASS CORE ;\n  ORIGIN 0 0 ;\n  SYMMETRY X Y ;\n  SIZE {TAP * PITCH:.2f} BY {HEIGHT} ;\n'
            '  SITE zpdk45_core ;\nEND TAPCELL_X1\n')
        (self.platform/'tapcell.tcl').write_text(routing.scripts('unused.lib')['tapcell.tcl'])
        (self.platform/'floorplan.tcl').write_text(
            f'initialize_floorplan -site zpdk45_core -die_area {{0 0 27.5 25}} -core_area {{{x} {y} {x + cols * PITCH:.4f} {y + 11.2:.4f}}}\n'
            f'foreach row [[ord::get_db_block] getRows] {{\n if {{[$row getOrient] ne "{orient}"}} {{odb::dbRow_destroy $row}}\n}}\n')
        (self.dir/'scaled-floorplan.tsv').unlink(missing_ok=True)
        chain = ''.join(f'  WIDE_X1 u{i} (.D(n[{i}]), .Q(n[{i + 1}]));\n' for i in range(instances))
        (self.dir/'top.v').write_text(f'module top (input d, output q);\nwire [{instances}:0] n;\n'
                                      f'assign n[0] = d; assign q = n[{instances}];\n{chain}endmodule\n')
        readback = (
            'set sites [lsort -integer -unique [lmap row [$block getRows] {$row getSiteCount}]]\n'
            'puts "ROWS [llength [$block getRows]] $sites [file exists scaled-floorplan.tsv]"\n'
            'set layer [[[ord::get_db] getTech] findLayer metal1]\n'
            'foreach term [$block getBTerms] x {0 1000} {\n set pin [odb::dbBPin_create $term]\n'
            ' odb::dbBox_create $pin $layer $x 100 [expr {$x + 130}] 230\n $pin setPlacementStatus PLACED\n}\n')
        place = ('if {![file exists scaled-floorplan.tsv]} {\n source platform/tapcell.tcl\n} else {\n'
                 + scripts.scaled_placement(self.platform, initial=True) + scripts.insert_taps(self.platform) + '}\n')
        (self.dir/'run.tcl').write_text('set_thread_count 1\n' + SETUP + scripts.floorplan(self.platform, SITE)
                                        + readback + place + 'check_placement -verbose\nexit\n')
        done = subprocess.run(['openroad', '-exit', 'run.tcl'], cwd=self.dir, text=True, capture_output=True, timeout=120)
        log = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, log)
        self.assertNotIn('DPL-0036', log)
        rows, sites, scaled = next(l.split()[1:] for l in log.splitlines() if l.startswith('ROWS '))
        return int(rows), int(sites), scaled == '1'

    @unittest.skipUnless(shutil.which('openroad'), 'OpenROAD is not installed')
    def test_scaled_core_origin_is_snapped_to_the_site_and_row_grids(self):
        # OpenROAD rounds a core origin up to the site column and row, discarding one site or one row.
        # A 98-site cell needs 104 sites; the unaligned fixed core has 103 but scaling asked for 104 again.
        self.assertEqual(self.run_snapped(3.8025, 2.8, 104, 'R0', 1, 98)[1:], (104, True))
        # Fifteen 96-site cells on mirrored rows from an unaligned y keep all 15 retained rows.
        rows, sites, scaled = self.run_snapped(3.8, 2.8025, 100, 'MX', 15, 96)
        self.assertEqual((rows, scaled), (15, True))
        self.assertGreaterEqual(sites, 200)

    def test_scaled_origin_is_computed_in_dbu(self):
        text = scripts.floorplan(self.platform, SITE)
        self.assertIn('$sdbu - 1) / $sdbu * $sdbu', text)
        self.assertIn('$hdbu - 1) / $hdbu * $hdbu', text)

    def test_oracle_and_old_formula(self):
        self.assertFalse(ffd([99] * 15, 14, 197))
        self.assertTrue(ffd([99] * 15, 15, 197))
        self.assertTrue(ffd([99] * 15, 8, 296))
        self.assertTrue(ffd([], 1, 1))
