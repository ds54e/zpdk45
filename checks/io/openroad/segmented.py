# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Place the passive inventory with native IO rows and verify the written DEF."""
from collections import Counter
from dataclasses import replace
from fractions import Fraction
import re

from checks.io.openroad.geometry import DEF_ROTATIONS, Macro, Placement, rail_rectangles, lef_geometry, read_def
from checks.io.openroad.native import REPORT_NETS, Row, floorplan, run_tcl
from checks.io.segmented import check_tracks, inspect_ring, read_masters
from checks.io.segmented_fixture import CORE, IO, TOP, layout, plan, vertex_break
from generators.digital.flow.scripts import quote
from generators.digital.stdcells.junction import decimal
from generators.io.frame import RAIL_METAL
from generators.io.segmented import LIBRARY, emit, pin_uses
from generators.io.views import CORNER_SITE, SITE, write_gds

CORNER_ROWS = {corner: f'IO_CORNER_{name}' for corner, name in (
    ('nw', 'NORTH_WEST'), ('ne', 'NORTH_EAST'), ('se', 'SOUTH_EAST'), ('sw', 'SOUTH_WEST'),
)}


def rows_for(slots, pitch, size):
    width, height = size
    corners = [Row(CORNER_ROWS[s.name], CORNER_SITE, s.x, s.y, DEF_ROTATIONS[s.turn], 1, 1,
                   pitch, 0)
               for s in slots if s.corner]
    sides = [
        Row('IO_NORTH', SITE, pitch, height-pitch, 'N', width//pitch-2, 1, pitch, 0),
        Row('IO_EAST', SITE, width-pitch, pitch, 'E', 1, height//pitch-2, 0, pitch),
        Row('IO_SOUTH', SITE, pitch, 0, 'S', width//pitch-2, 1, pitch, 0),
        Row('IO_WEST', SITE, 0, pitch, 'W', 1, height//pitch-2, 0, pitch),
    ]
    return corners+sides


def check_abutment(native, slots):
    outputs = Counter(tuple(line.split()[1:]) for line in native.splitlines() if line.startswith('IO_PAD_NET '))
    uses = pin_uses()
    expected = Counter((uses[net], *sorted(f'{slot.name}/{net}' for slot in slots
                                           if net in (*slot.incoming, *slot.outgoing)))
                       for net in (*CORE, *IO))
    assert outputs == expected, 'Passive ring abutment nets differ from the four planned rail nets'


def transformed(placements, macros):
    return Counter((name, net, rect) for name, place in placements.items()
                   for net, rect in rail_rectangles(place, macros[place.master],
                                                    DEF_ROTATIONS.index(place.orient), False))


def shift_lef_rail(text, master, net, bounds, dy, units):
    def rect(coords):
        return '      RECT ' + ' '.join(decimal(Fraction(coord, units)) for coord in coords) + ' ;\n'

    before, macro, tail = text.partition(f'MACRO {master}\n')
    body, end, after = tail.partition(f'END {master}\n')
    start, pin, tail = body.partition(f'  PIN {net}\n')
    port, pin_end, rest = tail.partition(f'  END {net}\n')
    original = rect(bounds)
    assert macro and end and pin and pin_end and port.count(original) == 1, 'Expected one LEF rail to shift'
    x1, y1, x2, y2 = bounds
    shifted = port.replace(original, rect((x1, y1+dy, x2, y2+dy)))
    return before+macro+start+pin+shifted+pin_end+rest+end+after


def check_segmented(out, tech, frame):
    import klayout.db as db

    out.mkdir(parents=True, exist_ok=True)
    library = out/'library'
    emit(library)
    pitch = frame.pitch
    die, slots = plan(pitch)
    units = int(1000/frame.inputs.dbu_nm)
    rows = rows_for(slots, pitch, die)
    (out/'rows.def').write_text(floorplan(TOP, units, die, rows))
    lef = library/'lef'/f'{LIBRARY}.lef'
    expect = {slot.master: (slot.width//pitch, tuple(dict.fromkeys((*slot.incoming, *slot.outgoing))))
              for slot in slots}
    expect['IO_FILL_5_IO'] = 5, IO
    lef_text = lef.read_text()
    macros = lef_geometry(lef_text, units, pitch, inventory=expect)

    read = f'read_lef -tech {quote(tech)}\nread_lef -library {quote(lef)}\n'
    commands = ['set block [ord::get_db_block]', 'set db [ord::get_db]',
                'foreach row [$block getRows] { dict set rows [$row getName] $row }']
    for s in slots:
        if s.corner:
            # place_corners takes a single master for all corners. Fix each
            # domain-specific master on its explicit row in OpenDB.
            commands.extend([f'set inst [odb::dbInst_create $block [$db findMaster {s.master}] {s.name}]',
                             f'set row [dict get $rows {CORNER_ROWS[s.name]}]',
                             '$inst setOrient [$row getOrient]', f'$inst setLocation {s.x} {s.y}',
                             '$inst setPlacementStatus FIRM'])
        else:
            location = (s.y if s.turn % 2 else s.x)/units
            commands.append(f'place_pad -master {s.master} -row IO_{s.side} -location {location} {s.name}')
    place = read + 'read_def rows.def\n' + '\n'.join(commands) + '\nconnect_by_abutment\n'
    native = run_tcl(out, 'place', place + REPORT_NETS + 'write_def ring.def')
    assert not re.search(r'\[(?:ERROR|WARNING) ', native), 'OpenROAD reported a passive ring diagnostic'
    actual_rows, placements = read_def((out/'ring.def').read_text(), TOP, units, die)
    assert actual_rows == Counter(tuple(row.def_line().split()) for row in rows), 'Passive IO rows changed'
    expected_placements = {s.name: Placement(s.master, s.x, s.y, DEF_ROTATIONS[s.turn]) for s in slots}
    assert placements == expected_placements, 'Passive ring DEF placement differs from the inventory'
    check_abutment(native, slots)
    netlist = run_tcl(out, 'read-nets', read + 'read_def ring.def\n' + REPORT_NETS)
    check_abutment(netlist, slots)

    cells, gds_pins, _ = read_masters(library, frame)
    gds_macros = {
        name: Macro(macros[name].site, size,
                    {net: [tuple(coords) for (layer, *coords), count in pins[net].items()
                           for _ in range(count) if layer == RAIL_METAL] for net in macros[name].rails})
        for name, (size, pins) in gds_pins.items()
    }
    drawn_endpoints = transformed(expected_placements, gds_macros)

    def compare_endpoints(abstracts):
        assert transformed(placements, abstracts) == drawn_endpoints, (
            'Placed LEF rail endpoints differ from drawn GDS pins')

    def tracks(placement, abstracts):
        rectangles = transformed(placement, abstracts)
        region = db.Region([db.Box(*rect) for _, _, rect in rectangles])
        return check_tracks(region.merged(), slots, frame)

    gds = out/'ring.gds'
    write_gds(layout(cells, frame), gds, library=LIBRARY)
    compare_endpoints(macros)
    seams = tracks(placements, macros)
    inspect_ring(gds, frame)

    master, net = 'IO_FILL_5_CORE', 'VDDC'
    filler = macros[master]
    rail, = filler.rails[net]
    shifted = out/'shifted-rail.lef'
    shifted.write_text(shift_lef_rail(lef_text, master, net, rail, -int(frame.inputs.grid), units))
    shifted_macros = lef_geometry(shifted.read_text(), units, pitch, inventory=expect)
    try:
        compare_endpoints(shifted_macros)
    except AssertionError as exc:
        assert str(exc) == 'Placed LEF rail endpoints differ from drawn GDS pins', str(exc)
    else:
        raise AssertionError('Shifted LEF rail escaped the endpoint comparison')

    broken = {**macros, master: replace(filler, rails={**filler.rails, net: vertex_break(rail, frame)})}
    try:
        tracks(placements, broken)
    except AssertionError as exc:
        assert str(exc) == 'w1: open VDDC track', str(exc)
    else:
        raise AssertionError('Vertex contact escaped the placed track check')

    corner = {**placements, 'nw': replace(placements['nw'], orient='W')}
    try:
        tracks(corner, macros)
    except AssertionError as exc:
        assert str(exc) == 'nw: joined VDDC and VSSC', str(exc)
    else:
        raise AssertionError('Rotated corner escaped the placed track check')

    short = run_tcl(out, 'shorted-aux', read + 'read_def ring.def\n'
                    'set inst [[ord::get_db_block] findInst aux]\n'
                    '[$inst findITerm AUX] connect [[$inst findITerm VSSC] getNet]\n' + REPORT_NETS)
    try:
        check_abutment(short, slots)
    except AssertionError as exc:
        assert str(exc) == 'Passive ring abutment nets differ from the four planned rail nets', str(exc)
    else:
        raise AssertionError('Auxiliary plate short escaped the placed abutment check')

    return dict(segmented_rows=len(rows), segmented_cells=len(placements), segmented_track_seams=seams,
                segmented_abutment_nets=4, segmented_controls=4)
