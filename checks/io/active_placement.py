# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Place banked masters around a ring and inspect their drawing and pin access."""
from dataclasses import replace
from itertools import combinations
import re

from checks.io.fixtures import oriented, transform
from checks.io.openroad.geometry import DEF_ROTATIONS, Placement, read_def
from checks.io.openroad.native import floorplan, run_tcl
from checks.io.segmented import check_tracks
from checks.io.segmented_fixture import plan, terminal_probes
from checks.io.views import metal_components, read_gds
from generators.io.active import LIBRARY
from generators.io.cells import Cell
from generators.io.frame import CORE_METAL, RAIL_METAL
from generators.io.views import write_gds

TOP = 'BANKED_RING'
# Place signal pads on straight slots in their respective banks. The two
# shifters sit beside the inner north edge in the open placement area.
REPLACEMENTS = {'aux': 'IO_ANA_C', 'n1': 'IO_IN_C', 'n2': 'IO_OUT_C',
                'e1': 'IO_RAIL_CLAMP_C', 'e2': 'IO_IN_IO', 'e3': 'IO_RAIL_CLAMP_IO',
                's1': 'IO_OUT_IO', 's2': 'IO_BIDIR_IO'}


def inventory(frame):
    size, passive = plan(frame.pitch)
    slots = [replace(s, master=REPLACEMENTS.get(s.name, s.master.replace('_CORE', '_C')))
             for s in passive]
    units = int(1000/frame.inputs.dbu_nm)
    placements = {s.name: Placement(s.master, s.x, s.y, DEF_ROTATIONS[s.turn]) for s in slots}
    placements.update(lift=Placement('IO_UP', frame.dbu(85_000), frame.dbu(404_000), 'N'),
                      lower=Placement('IO_DOWN', frame.dbu(137_000), frame.dbu(404_000), 'N'))
    return size, slots, units, placements


def check_ring(out, cells, library, tech, frame):
    import klayout.db as db

    size, slots, units, placements = inventory(frame)
    path = out/'banked-placement.def'
    contents = floorplan(TOP, units, size).removesuffix('END DESIGN\n')
    path.write_text(contents+f'COMPONENTS {len(placements)} ;\n'+''.join(
        f'- {inst} {p.master} + FIXED ( {p.x} {p.y} ) {p.orient} ;\n'
        for inst, p in placements.items())+'END COMPONENTS\nEND DESIGN\n')
    abstract = library/'lef'/f'{LIBRARY}.lef'
    log = run_tcl(out, 'banked-place', f'read_lef -tech {{{tech}}}\nread_lef -library {{{abstract}}}\n'
                  f'read_def {path.name}\nwrite_def placed.def')
    assert not re.search(r'\[(?:ERROR|WARNING) ', log), 'OpenROAD reported a placement diagnostic'
    _, fixed = read_def((out/'placed.def').read_text(), TOP, units, size)
    assert fixed == placements, 'OpenROAD changed the ring or shifter positions'
    drawn = {}
    for inst, p in fixed.items():
        turn = DEF_ROTATIONS.index(p.orient)
        drawn[inst] = transform(oriented(cells[p.master], turn), 0, p.x, p.y)
    labels = sorted((slot.name, net, point) for slot in slots
                    for _, net, point in terminal_probes(slot, frame))
    info = frame.inputs.layers[RAIL_METAL]
    shapes = tuple(r for cell in drawn.values() for r in cell.rectangles)
    annotations = tuple((info['gds_layer'], info['purposes']['label'], f'{inst}_{i}', *point)
                        for i, (inst, _, point) in enumerate(labels))
    gds = out/'placed-banked.gds'
    write_gds(Cell(TOP, *size, shapes, annotations, ()), gds, library=LIBRARY)
    source, top = read_gds(gds, TOP, frame)
    metal, _, component, root = metal_components(source, top, frame)
    seams = check_tracks(metal[RAIL_METAL], slots, frame)
    rails = {}
    for _, rail, point in labels:
        cluster = root(component(RAIL_METAL, db.Point(*point)))
        assert rails.setdefault(rail, cluster) == cluster, f'{rail}: open ring segment'
    assert len(set(rails.values())) == 4, 'Two bank rails joined in drawing'

    def outline(inst):
        placement, cell = fixed[inst], drawn[inst]
        return db.Box(placement.x, placement.y, placement.x+cell.width, placement.y+cell.height)

    shifters = ('lift', 'lower')
    for first, second in combinations(fixed, 2):
        if first in shifters or second in shifters:
            assert not outline(first).overlaps(outline(second)), f'{first} overlaps {second}'
    accessible = 0
    for inst in shifters:
        for pin in drawn[inst].terminals:
            port, = pin.ports
            assert port.layer == CORE_METAL and port.shape.y1 == fixed[inst].y, (inst, pin.name)
            r = port.shape
            access = db.Region(db.Box(r.x1, r.y1, r.x2, r.y2))
            approach = db.Region(db.Box(r.x1, r.y1-frame.pin_depth, r.x2, r.y1))
            assert (access-metal[CORE_METAL]).is_empty(), (inst, pin.name, 'missing contact metal')
            assert (approach & metal[CORE_METAL]).is_empty(), (inst, pin.name, 'blocked approach')
            cluster = root(component(CORE_METAL, db.Box(r.x1, r.y1, r.x2, r.y2).center()))
            assert cluster not in rails.values(), (inst, pin.name, 'preconnected to ring')
            accessible += 1
    return seams, accessible, gds
