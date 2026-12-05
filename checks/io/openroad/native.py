# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Shared OpenROAD commands and row declarations for pad placement."""
from dataclasses import dataclass

from checks.common import command
from checks.io.openroad.geometry import Placement
from generators.klayout.manifest import executable


REPORT_NETS = '''foreach net [[ord::get_db_block] getNets] {
  set terms {}
  foreach term [$net getITerms] {
    lappend terms "[[$term getInst] getName]/[[$term getMTerm] getName]"
  }
  puts "IO_PAD_NET [$net getSigType] [join [lsort $terms] { }]"
}
'''


@dataclass(frozen=True)
class Row:
    name: str
    site: str
    x: int
    y: int
    orient: str
    columns: int
    lines: int
    dx: int
    dy: int

    def def_line(self):
        return (f'ROW {self.name} {self.site} {self.x} {self.y} {self.orient} '
                f'DO {self.columns} BY {self.lines} STEP {self.dx} {self.dy} ;')

    def placement(self, master, slot):
        return Placement(master, self.x + slot * self.dx, self.y + slot * self.dy, self.orient)


def floorplan(design_name, units, die_size, rows=()):
    width, height = die_size if isinstance(die_size, tuple) else (die_size, die_size)
    return '\n'.join(['VERSION 5.8 ;', 'DIVIDERCHAR "/" ;', 'BUSBITCHARS "[]" ;', f'DESIGN {design_name} ;',
                      f'UNITS DISTANCE MICRONS {units} ;', f'DIEAREA ( 0 0 ) ( {width} {height} ) ;',
                      *(row.def_line() for row in rows), 'END DESIGN', ''])


def run_tcl(out, name, script):
    path = out / f'{name}.tcl'
    path.write_text(script + '\nputs IO_PAD_COMPLETE\n')
    result = command([executable('openroad'), '-threads', '1', '-exit', path],
                     out / f'{name}.log', cwd=out, timeout=15)
    assert result.stdout.splitlines().count('IO_PAD_COMPLETE') == 1, f'{name}: OpenROAD did not finish'
    return result.stdout + result.stderr
