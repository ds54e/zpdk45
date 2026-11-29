#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Place a native OpenROAD pad ring and verify its written DEF against LEF."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from collections import Counter
from dataclasses import dataclass, replace
from importlib.metadata import version
import re

from checks.common import ROOT, command, main
from checks.io.openroad.geometry import DEF_DESIGN_ERROR, Placement, check_rails, lef_geometry, read_def
from env.lock import load_lock
from generators.digital.flow.scripts import quote
from generators.io.frame import CORE_SUPPLIES, SUPPLIES, Frame
from generators.io.views import CORNER_SITE, LIBRARY, SITE, USES
from generators.klayout.manifest import check_version, executable


# All pad fixtures and the version probe together took 0.393 s.
OPENROAD_HANG_SECONDS = 60
PADS = {
    'NORTH': ('IO_VDD', 'IO_ANA', 'IO_IN'),
    'EAST': ('IO_OUT', 'IO_VSS', 'IO_BIDIR'),
    'SOUTH': ('IO_CVSS', 'IO_IN', 'IO_ANA'),
    'WEST': ('IO_BIDIR', 'IO_CVDD', 'IO_OUT'),
}
PAD_SLOTS = (0, 2, 8)
SIDE_SLOTS = PAD_SLOTS[-1] + 1
ROW_ERROR = 'DEF row site, origin, orientation or grid changed'
PAD_PLACEMENT_ERROR = '{name}: wrong DEF pad master, coordinates or orientation'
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


def ring_rows(pitch):
    far = (SIDE_SLOTS + 1) * pitch
    corners = [Row(f'IO_CORNER_{corner}', CORNER_SITE, x, y, orient, 1, 1, pitch, 0)
               for corner, x, y, orient in (('NORTH_WEST', 0, far, 'N'), ('NORTH_EAST', far, far, 'E'),
                                            ('SOUTH_EAST', far, 0, 'S'), ('SOUTH_WEST', 0, 0, 'W'))]
    sides = [Row('IO_NORTH', SITE, pitch, far, 'N', SIDE_SLOTS, 1, pitch, 0),
             Row('IO_EAST', SITE, far, pitch, 'E', 1, SIDE_SLOTS, 0, pitch),
             Row('IO_SOUTH', SITE, pitch, 0, 'S', SIDE_SLOTS, 1, pitch, 0),
             Row('IO_WEST', SITE, 0, pitch, 'W', 1, SIDE_SLOTS, 0, pitch)]
    return corners, sides


def floorplan(design_name, units, die_size, rows=()):
    return '\n'.join(['VERSION 5.8 ;', 'DIVIDERCHAR "/" ;', 'BUSBITCHARS "[]" ;', f'DESIGN {design_name} ;',
                      f'UNITS DISTANCE MICRONS {units} ;', f'DIEAREA ( 0 0 ) ( {die_size} {die_size} ) ;',
                      *(row.def_line() for row in rows), 'END DESIGN', ''])


def place_ring(sides, units):
    script = ['place_corners IO_CORNER']
    for row in sides:
        for slot, master in zip(PAD_SLOTS, PADS[row.name.removeprefix('IO_')], strict=True):
            place = row.placement(master, slot)
            location = (place.x if row.dx else place.y) / units
            script.append(f'place_pad -master {master} -row {row.name} -location {location} {row.name}_PAD_{slot}')
        script.append(f'place_io_fill -row {row.name} IO_FILL_5 IO_FILL_1')
    return '\n'.join(script) + '\n'


def check_placement(actual_rows, placements, corners, sides, macros):
    expected_rows = Counter(tuple(row.def_line().split()) for row in corners + sides)
    assert actual_rows == expected_rows, ROW_ERROR
    expected = Counter(row.placement('IO_CORNER', 0) for row in corners)
    for row in sides:
        slot = 0
        pads = PADS[row.name.removeprefix('IO_')]
        for master in (pads[0], 'IO_FILL_1', pads[1], 'IO_FILL_5', pads[2]):
            macro = macros[master]
            assert macro.site == row.site, f'{master}: macro and row sites differ'
            expected[row.placement(master, slot)] += 1
            slot += macro.size[0] // max(row.dx, row.dy)
        assert slot == SIDE_SLOTS, f'{row.name}: LEF widths do not fill the row'

    for row in sides:
        for slot, master in zip(PAD_SLOTS, PADS[row.name.removeprefix('IO_')], strict=True):
            name = f'{row.name}_PAD_{slot}'
            assert name in placements, f'{name}: missing DEF pad'
            assert placements[name] == row.placement(master, slot), PAD_PLACEMENT_ERROR.format(name=name)

    assert Counter(placements.values()) == expected, 'DEF components do not tile the intended rows and corners'


def run_tcl(out, name, script):
    path = out / f'{name}.tcl'
    path.write_text(script + '\nputs IO_PAD_COMPLETE\n')
    result = command([executable('openroad'), '-threads', '1', '-exit', path],
                     out / f'{name}.log', cwd=out, timeout=OPENROAD_HANG_SECONDS)
    assert result.stdout.splitlines().count('IO_PAD_COMPLETE') == 1, f'{name}: OpenROAD did not finish'
    return result.stdout + result.stderr


def require_rail_failure(placements, macros, net, description):
    try:
        check_rails(placements, macros)
    except AssertionError as error:
        assert str(error) == f'{net} rail does not form one closed loop', str(error)
    else:
        raise AssertionError(f'{description} escaped the rail check')


def check_abutment(native, placements):
    nets = Counter(tuple(line.split()[1:]) for line in native.splitlines() if line.startswith('IO_PAD_NET '))
    for _, *terms in nets:
        for term in terms:
            assert term.rsplit('/', 1)[-1] not in CORE_SUPPLIES, f'Core supply pin {term} joined an abutment net'
    expected = Counter((USES[pin], *sorted(f'{name}/{pin}' for name in placements)) for pin in SUPPLIES)
    assert nets == expected, 'OpenROAD abutment did not join all ring supply pins into their two nets'


def run(out):
    pins = {pin['name']: pin for pin in load_lock()}
    openroad = command([executable('openroad'), '-version'], out/'openroad-version.log',
                       timeout=OPENROAD_HANG_SECONDS).stdout.strip()
    check_version(openroad, pins['openroad']['components']['openroad']['version'])
    klayout = version('klayout')
    check_version(klayout, pins['klayout-python']['version'])

    pdk = ROOT/'build/pdk'
    lef = pdk/f'libs.ref/{LIBRARY}/lef/{LIBRARY}.lef'
    tech = pdk/'libs.tech/lef/zpdk45.tech.lef'
    frame = Frame()
    design_name = 'io_ring'
    units = int(1000 / frame.inputs.dbu_nm)
    die_size = (SIDE_SLOTS + 2) * frame.pitch
    macros = lef_geometry(lef.read_text(), units, frame.pitch)
    corners, sides = ring_rows(frame.pitch)
    (out/'outline.def').write_text(floorplan(design_name, units, die_size))
    (out/'rows.def').write_text(floorplan(design_name, units, die_size, corners + sides))

    tech_read = f'read_lef -tech {quote(tech)}\n'
    read = tech_read + f'read_lef -library {quote(lef)}\n'
    make_sites = (f'make_io_sites -horizontal_site {SITE} -vertical_site {SITE} '
                  f'-corner_site {CORNER_SITE} -offset 0')
    place = place_ring(sides, units)

    missing = run_tcl(out, 'missing-sites', tech_read + 'read_def outline.def\n' +
                      f'if {{![catch {{{make_sites}}} message]}} {{error "Missing IO sites were accepted"}}\n'
                      'puts "IO_PAD_REFUSED $message"')
    assert f'[ERROR PAD-0100] Unable to find site: {SITE}' in missing, 'Expected missing pad site diagnostic'

    default_def = out/'default.def'
    default_def.unlink(missing_ok=True)
    native = run_tcl(out, 'default', read + 'read_def outline.def\n' + make_sites + '\n' + place +
                     'write_def default.def')
    assert not re.search(r'\[(?:ERROR|WARNING) ', native), 'OpenROAD reported a default placement diagnostic'
    default_rows, default_placements = read_def(default_def.read_text(), design_name, units, die_size)
    assert len(default_rows) == len(corners) + len(sides), 'Default placement did not create all pad rows'
    try:
        check_placement(default_rows, default_placements, corners, sides, macros)
    except AssertionError as error:
        assert str(error) == ROW_ERROR, str(error)
    else:
        raise AssertionError('Default pad row orientations escaped the placement check')

    ring_def = out/'ring.def'
    ring_def.unlink(missing_ok=True)
    abut = read + 'read_def rows.def\n' + place + 'connect_by_abutment\n'
    native = run_tcl(out, 'ring', abut + REPORT_NETS + 'write_def ring.def')
    assert not re.search(r'\[(?:ERROR|WARNING) ', native), 'OpenROAD reported a ring placement diagnostic'
    ring_text = ring_def.read_text()
    actual_rows, placements = read_def(ring_text, design_name, units, die_size)
    check_placement(actual_rows, placements, corners, sides, macros)
    check_rails(placements, macros)
    check_abutment(native, placements)

    wrong_design, renamed = re.subn(r'(?m)^([ \t]*DESIGN[ \t]+)[^\s;]+', r'\g<1>other', ring_text, count=1)
    assert renamed == 1, 'Could not rename the written DEF design for the negative control'
    try:
        read_def(wrong_design, design_name, units, die_size)
    except AssertionError as error:
        assert str(error) == DEF_DESIGN_ERROR.format(name=design_name), str(error)
    else:
        raise AssertionError('Wrong design name escaped the DEF reader')

    first, second = 'IO_NORTH_PAD_0', 'IO_NORTH_PAD_2'
    swapped = {**placements, first: placements[second], second: placements[first]}
    try:
        check_placement(actual_rows, swapped, corners, sides, macros)
    except AssertionError as error:
        assert str(error) == PAD_PLACEMENT_ERROR.format(name=first), str(error)
    else:
        raise AssertionError('Swapped pad names escaped the placement check')

    inventory = Counter(place.master for place in placements.values())
    for pin in CORE_SUPPLIES:
        assert inventory[f'IO_{pin}'], f'Pad ring is missing the IO_{pin} core supply pad'
    assert Counter(place.master for place in default_placements.values()) == inventory, (
        'Default placement did not place the same pads, corners and fillers')
    require_rail_failure(default_placements, macros, 'VSS', 'Default pad row orientations')

    filler = macros['IO_FILL_5']
    (x1, y1, x2, y2), = filler.rails['VDD']
    shortened = replace(filler, rails={**filler.rails, 'VDD': [(x1, y1, x2 - int(frame.inputs.grid), y2)]})
    require_rail_failure(placements, {**macros, 'IO_FILL_5': shortened}, 'VDD', 'Shortened filler rail')

    core_pad = next(name for name, instance in placements.items() if instance.master == 'IO_CVDD')
    shorted = run_tcl(out, 'shorted-core', abut + f'set inst [[ord::get_db_block] findInst {quote(core_pad)}]\n'
                      '[$inst findITerm CVDD] connect [[$inst findITerm VDD] getNet]\n' + REPORT_NETS)
    try:
        check_abutment(shorted, placements)
    except AssertionError as error:
        assert str(error) == f'Core supply pin {core_pad}/CVDD joined an abutment net', str(error)
    else:
        raise AssertionError('Shorted core supply escaped the abutment check')

    return dict(counts=dict(pad_rows=len(sides), corners=inventory['IO_CORNER'],
                            pads=sum(map(len, PADS.values())), fillers=inventory['IO_FILL_1'] + inventory['IO_FILL_5'],
                            closed_rails=len(SUPPLIES), negative_controls=6),
                tool_versions={'openroad': openroad, 'klayout': klayout})


if __name__ == '__main__':
    raise SystemExit(main('io/openroad', run))
