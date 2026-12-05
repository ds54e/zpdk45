# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check an active two-bank ring with native OpenROAD placement and KLayout DRC."""
from env.python_requirement import require_python
require_python()

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import cached_property
from hashlib import sha256
from itertools import combinations
from pathlib import Path
import re
from tempfile import mkdtemp

from checks.common import BUILD, ROOT, command, write_json
from checks.io.openroad.geometry import DEF_ROTATIONS, Macro, Placement, rail_rectangles, read_def
from checks.io.openroad.native import REPORT_NETS, floorplan, run_tcl
from checks.io.openroad.segmented import CORNER_ROWS, rows_for, shift_lef_rail
from checks.io.segmented import check_tracks
from checks.io.segmented_fixture import CORE, IO, plan, terminal_probes
from checks.io.views import gds_geometry, metal_components
from env.lock import load_lock
from generators.digital.flow.scripts import quote
from generators.digital.stdcells.junction import decimal
from generators.io import active, segmented
from generators.io.frame import RAIL_METAL, Frame
from generators.klayout import generate
from generators.klayout.manifest import check_version, executable
from tools.zpdk45_drc import report_counts, run as run_drc

TOP = 'ACTIVE_BANKED_RING'
PAD_MASTERS = {'e2': 'IO_IN_IO', 's1': 'IO_OUT_IO', 's2': 'IO_BIDIR_IO'}
# The installed pad pins carry the local-voltage nets used in the switching fixture.
SIGNALS = {
    'IO_IN_IO': {'PAD': 'PAD', 'Y': 'RECEIVER_IO'},
    'IO_OUT_IO': {'PAD': 'PAD', 'A': 'DATA_IO'},
    'IO_BIDIR_IO': {'PAD': 'PAD', 'A': 'DATA_IO', 'OE': 'ENABLE_IO', 'Y': 'RECEIVER_IO'},
    'IO_UP': {'A': 'A', 'Y': 'Y'},
    'IO_DOWN': {'A': 'A', 'Y': 'Y'},
}
SHIFTERS = {'lift': 'IO_UP', 'lower': 'IO_DOWN'}
RAILS = (*CORE, *IO)

REPORT_GEOMETRY = '''
foreach inst [[ord::get_db_block] getInsts] {
    set name [$inst getName]
    set master [$inst getMaster]
    puts "IO_MASTER $name [[$master getLib] getName] [$master getWidth] [$master getHeight]"
    foreach term [$master getMTerms] {
        foreach port [$term getMPins] {
            foreach box [$port getGeometry] {
                set bounds "[$box xMin] [$box yMin] [$box xMax] [$box yMax]"
                puts "IO_RECT $name [$term getName] [[$box getTechLayer] getName] $bounds"
            }
        }
    }
    foreach term [$inst getITerms] {
        set pin [[$term getMTerm] getName]
        foreach geometry [$term getGeometries] {
            lassign $geometry layer rect
            if {[$layer getName] eq $rail_metal} {
                puts "IO_ITERM_RECT $name $pin [$rect xMin] [$rect yMin] [$rect xMax] [$rect yMax]"
            }
        }
    }
}
'''


def pin_boxes(pins, layer):
    return {net: [tuple(bounds) for metal, *bounds in pins[net].elements() if metal == layer]
            for net in RAILS if net in pins}


def placed_rectangles(placement, size, ports):
    return rail_rectangles(placement, Macro('', size, ports), DEF_ROTATIONS.index(placement.orient), False)


def reported_nets(log):
    return Counter(tuple(line.split()[1:]) for line in log.splitlines()
                   if line.startswith('IO_PAD_NET '))


def check_abutment(log, slots):
    uses = segmented.pin_uses()
    expected = {net: (uses[net], *sorted(f'{s.name}/{net}' for s in slots
                                       if net in (*s.incoming, *s.outgoing))) for net in RAILS}
    observed = reported_nets(log)
    wanted = Counter(expected.values())
    assert observed == wanted, (
        f'IO_PAD_NET abutment differs from four planned rails. '
        f'Missing {sorted((wanted - observed).elements())}. '
        f'Unexpected {sorted((observed - wanted).elements())}.')
    return {net: {'use': use, 'terminals': list(terms)} for net, (use, *terms) in expected.items()}


@dataclass
class NativeRing:
    path: Path
    log: str
    placements: dict
    sizes: dict
    pins: dict
    rails: dict


class Ring:
    def __init__(self, work, pdk):
        self.work = work.resolve()
        self.pdk = pdk.resolve()
        self.tech = self.pdk/'libs.tech/lef/zpdk45.tech.lef'
        if not self.tech.is_file():
            raise FileNotFoundError('Run make pdk to install the technology LEF')
        self.frame = Frame()
        self.units = int(1000 / self.frame.inputs.dbu_nm)
        self.pitch = self.frame.pitch
        self.die, passive = plan(self.pitch)
        self.slots = [replace(s, master=PAD_MASTERS.get(s.name, s.master)) for s in passive]
        # Place each shifter just inside the edge that carries its adjacent pad.
        pads = {s.name: s for s in self.slots}
        self.shifters = {
            'lift': Placement(SHIFTERS['lift'], pads['s1'].x, self.pitch + self.pitch//4, 'N'),
            # The long, narrow down-shifter runs parallel to the east edge.
            'lower': Placement(SHIFTERS['lower'], self.die[0] - 2*self.pitch,
                               pads['e2'].y - self.pitch, 'W'),
        }
        libraries = self.work/'libs.ref'
        self.passive = libraries/segmented.LIBRARY
        self.active = libraries/active.LIBRARY
        segmented.emit(self.passive)
        active.install(self.work)
        self.active_lef = self.active/'lef'/f'{active.LIBRARY}.lef'

    def versions(self):
        pins = {entry['name']: entry for entry in load_lock()}
        road = command([executable('openroad'), '-version'],
                       self.work/'openroad-version.log', timeout=15).stdout.strip()
        check_version(road, pins['openroad']['components']['openroad']['version'])
        klayout = command([executable('klayout'), '-b', '-v'],
                          self.work/'klayout-version.log', timeout=30).stdout.strip().removeprefix('KLayout ')
        check_version(klayout, pins['klayout']['version'])
        return {'openroad': road, 'klayout': klayout}

    def place(self, out, *, slots=None, shifters=None, active_lef=None):
        slots = self.slots if slots is None else slots
        shifters = self.shifters if shifters is None else shifters
        out.mkdir()
        rows = rows_for(slots, self.pitch, self.die)
        (out/'rows.def').write_text(floorplan(TOP, self.units, self.die, rows))
        passive_lef = self.passive/'lef'/f'{segmented.LIBRARY}.lef'
        read = (f'read_lef -tech {quote(self.tech)}\nread_lef -library {quote(passive_lef)}\n'
                f'read_lef -library {quote(active_lef or self.active_lef)}\n')
        lines = ['set block [ord::get_db_block]', 'set db [ord::get_db]',
                 'foreach row [$block getRows] { dict set rows [$row getName] $row }']
        for slot in slots:
            if slot.corner:
                # OpenROAD's place_corners uses one master for all four corners.
                lines += [
                    f'set inst [odb::dbInst_create $block [$db findMaster {slot.master}] {slot.name}]',
                    f'set row [dict get $rows {CORNER_ROWS[slot.name]}]',
                    '$inst setOrient [$row getOrient]', f'$inst setLocation {slot.x} {slot.y}',
                    '$inst setPlacementStatus FIRM',
                ]
            else:
                location = decimal(Fraction(slot.y if slot.turn % 2 else slot.x, self.units))
                lines.append(f'place_pad -master {slot.master} -row IO_{slot.side} -location {location} {slot.name}')
        for name, shifter in shifters.items():
            orient = f'R{90 * DEF_ROTATIONS.index(shifter.orient)}'
            lines += [
                f'set inst [odb::dbInst_create $block [$db findMaster {shifter.master}] {name}]',
                f'$inst setOrient {orient}', f'$inst setLocation {shifter.x} {shifter.y}',
                '$inst setPlacementStatus FIRM',
            ]
        log = run_tcl(out, 'place', read + 'read_def rows.def\n' + '\n'.join(lines) +
                      '\nconnect_by_abutment\n' + REPORT_NETS + 'write_def ring.def\n')
        assert not re.search(r'\[(?:ERROR|WARNING) ', log), 'OpenROAD reported a placement diagnostic'
        path = out/'ring.def'
        actual_rows, placements = read_def(path.read_text(), TOP, self.units, self.die)
        assert actual_rows == Counter(tuple(row.def_line().split()) for row in rows), 'Native IO rows changed'
        expected = {s.name: Placement(s.master, s.x, s.y, DEF_ROTATIONS[s.turn]) for s in slots}
        assert placements == {**expected, **shifters}, 'Written DEF placements differ from the plan'

        # Read the persisted DEF in a new OpenROAD process, retaining its netlist.
        stored = run_tcl(out, 'read-back', read + 'read_def ring.def\n' + REPORT_NETS +
                         f'set rail_metal {RAIL_METAL}\n' + REPORT_GEOMETRY)
        assert not re.search(r'\[(?:ERROR|WARNING) ', stored), 'OpenROAD reported a DEF readback diagnostic'
        assert reported_nets(log) == reported_nets(stored), 'IO_PAD_NET abutment changed on DEF readback'
        sizes, pins = {}, defaultdict(lambda: defaultdict(Counter))
        rails = defaultdict(Counter)
        for line in stored.splitlines():
            if line.startswith('IO_MASTER '):
                _, name, library, width, height = line.split()
                assert name not in sizes, f'{name}: duplicate OpenROAD master'
                expected_library = self.library(placements[name].master).name
                assert library == expected_library, f'{name}: expected LEF master from {expected_library}'
                sizes[name] = int(width), int(height)
            elif line.startswith('IO_RECT '):
                _, name, pin, layer, *bounds = line.split()
                pins[name][pin][(layer, *map(int, bounds))] += 1
            elif line.startswith('IO_ITERM_RECT '):
                _, name, pin, *bounds = line.split()
                if pin in RAILS:
                    rails[name][pin, tuple(map(int, bounds))] += 1
        assert sizes.keys() == pins.keys() == placements.keys(), 'Incomplete native master geometry'
        return NativeRing(path, stored, placements, sizes, pins, rails)

    def library(self, name):
        return self.active if name in SIGNALS else self.passive

    def master_path(self, name):
        return self.library(name)/'gds'/f'{name}.gds'

    @cached_property
    def gds_geometry(self):
        masters = {slot.master for slot in self.slots} | set(SHIFTERS.values())
        circuits = active.PADS | active.CIRCUITS
        return {name: gds_geometry(self.master_path(name), name, self.frame,
                                   internal_labels=[net for net, _ in circuits[name].nodes]
                                   if name in circuits else ())[:2] for name in sorted(masters)}

    def check_outlines(self, native):
        import klayout.db as db

        outlines = {}
        for name, p in native.placements.items():
            w, h = native.sizes[name]
            assert (w, h) == self.gds_geometry[p.master][0], f'{name}: LEF and GDS sizes differ'
            if p.orient in ('W', 'E'):
                w, h = h, w
            outlines[name] = db.Box(p.x, p.y, p.x+w, p.y+h)
        die = db.Box(0, 0, *self.die)
        cavity = db.Box(self.pitch, self.pitch, self.die[0]-self.pitch, self.die[1]-self.pitch)
        for name, box in outlines.items():
            container = cavity if name in self.shifters else die
            assert (box & container) == box, f'{name}: placement outside the allowed area'
        for first, second in combinations(outlines, 2):
            assert not outlines[first].overlaps(outlines[second]), f'{first} overlaps {second}'

    def check_pins(self, native):
        import klayout.db as db

        region = db.Region()
        signal_count = 0
        for name, p in native.placements.items():
            size = native.sizes[name]
            pins = native.pins[name]
            drawn_pins = self.gds_geometry[p.master][1]
            rails = native.rails.get(name, Counter())
            drawn = Counter(placed_rectangles(p, size, pin_boxes(drawn_pins, RAIL_METAL)))
            assert rails == drawn, f'{name}: OpenDB dbITerm rail rectangles differ from installed GDS pins'
            for _, rect in rails:
                region.insert(db.Box(*rect))
            for pin, signal in SIGNALS.get(p.master, {}).items():
                boxes = pins.get(pin)
                assert boxes and boxes == drawn_pins.get(pin), (
                    f'{name}/{pin} ({signal}): missing or mismatched signal geometry')
                for _, rect in placed_rectangles(p, size, {pin: [bounds for _, *bounds in boxes]}):
                    assert all(coord % self.frame.inputs.grid == 0 for coord in rect), (
                        f'{name}/{pin} ({signal}): off the manufacturing grid')
                signal_count += 1
        return check_tracks(region.merged(), self.slots, self.frame), signal_count

    def stream(self, native):
        import klayout.db as db

        path = native.path.with_suffix('.gds')
        layout = db.Layout()
        for master in sorted({p.master for p in native.placements.values()}):
            layout.read(str(self.master_path(master)))
        top = layout.create_cell(TOP)
        for p in native.placements.values():
            cell = layout.cell(p.master)
            turn = DEF_ROTATIONS.index(p.orient)
            bounds = cell.bbox().transformed(db.Trans(turn, False, 0, 0))
            pose = db.Trans(turn, False, p.x-bounds.left, p.y-bounds.bottom)
            top.insert(db.CellInstArray(cell.cell_index(), pose))
        options = db.SaveLayoutOptions()
        options.gds2_write_timestamps = False
        layout.write(str(path), options)

        streamed = db.Layout()
        streamed.read(str(path))
        top, = streamed.top_cells()
        assert top.name == TOP and top.bbox() == db.Box(0, 0, *self.die), 'Wrong streamed die outline'
        expected = Counter((p.master, p.x, p.y, DEF_ROTATIONS.index(p.orient))
                           for p in native.placements.values())
        observed = Counter()
        for inst in top.each_inst():
            assert not (inst.is_regular_array() or inst.is_complex() or inst.trans.is_mirror()), (
                f'{inst.cell.name}: unexpected instance transform in streamed GDS')
            box = inst.bbox()
            observed[inst.cell.name, box.left, box.bottom, inst.trans.angle] += 1
        assert observed == expected, 'Streamed GDS placements differ from the DEF'
        top.flatten(False)
        drawing, _, component, root = metal_components(streamed, top, self.frame)
        check_tracks(drawing[RAIL_METAL], self.slots, self.frame)
        connected = {}
        for slot in self.slots:
            for _, rail, point in terminal_probes(slot, self.frame):
                node = root(component(RAIL_METAL, db.Point(*point)))
                assert connected.setdefault(rail, node) == node, f'{rail}: open drawn rail'
        assert len(set(connected.values())) == len(RAILS), 'Drawn bank rails are shorted'
        return path

    def check_drc(self, gds):
        report = gds.with_suffix('.lyrdb')
        # The shared runner generates the deck, executes it and checks report
        # completeness before returning. Read its counts for this summary.
        run_drc(gds, report, executable('klayout'))
        doc = generate.load_tech(ROOT/'tech')
        counts, _ = report_counts(report, doc)
        density = {rule['id'] for rule in generate.output_rules(doc)
                   if rule['kind'] in ('density_min', 'density_max')}
        non_density = sum(count for rule, count in counts.items() if rule not in density)
        assert non_density == 0, f'KLayout DRC found {non_density} non-density violations: {dict(counts)}'
        return {'non_density': non_density, 'density': sum(counts[r] for r in density),
                'by_rule': dict(sorted(counts.items()))}


def rejected(check, diagnostic):
    try:
        check()
    except AssertionError as error:
        if str(error).startswith(diagnostic):
            return diagnostic.rstrip('.')
        raise
    raise AssertionError(f'Planted fault escaped the {diagnostic} check')


def shifted_rail(ring, clean):
    rail, = pin_boxes(clean.pins['s1'], RAIL_METAL)['VDDIO']
    rail_width = rail[3] - rail[1]
    shift = -(rail_width + int(ring.frame.inputs.grid))
    directory = ring.work/'shifted-lef'
    directory.mkdir()
    path = directory/ring.active_lef.name
    path.write_text(shift_lef_rail(ring.active_lef.read_text(), 'IO_OUT_IO', 'VDDIO', rail, shift, ring.units))
    changed = ring.place(ring.work/'shifted-rail', active_lef=path)
    return rejected(lambda: check_abutment(changed.log, ring.slots),
                    'IO_PAD_NET abutment differs from four planned rails')


def mismatched_slot(ring, label, inst, master):
    slots = [replace(slot, master=master) if slot.name == inst else slot for slot in ring.slots]
    changed = ring.place(ring.work/label, slots=slots)
    return rejected(lambda: check_abutment(changed.log, ring.slots),
                    'IO_PAD_NET abutment differs from four planned rails')


def swapped_breaker(ring):
    return mismatched_slot(ring, 'swapped-breaker', 'break_w', 'IO_BREAK_CORE_IO')


def wrong_bank(ring):
    return mismatched_slot(ring, 'wrong-bank', 'n1', 'IO_IN_IO')


def overlapping_shifter(ring):
    lift, lower = (ring.shifters[name] for name in ('lift', 'lower'))
    shifters = {**ring.shifters, 'lift': replace(lift, x=lower.x, y=lower.y)}
    changed = ring.place(ring.work/'overlapping-shifter', shifters=shifters)
    return rejected(lambda: ring.check_outlines(changed), 'lift overlaps lower')


def new_ring():
    parent = BUILD/'banked-active-ring'
    parent.mkdir(parents=True, exist_ok=True)
    return Ring(Path(mkdtemp(prefix='run-', dir=parent)), ROOT/'build/pdk')


def run(ring):
    versions = ring.versions()
    native = ring.place(ring.work/'positive')
    abutment = check_abutment(native.log, ring.slots)
    ring.check_outlines(native)
    seams, signals = ring.check_pins(native)
    gds = ring.stream(native)
    drc = ring.check_drc(gds)
    controls = {
        'shifted_active_rail': shifted_rail(ring, native),
        'swapped_breaker': swapped_breaker(ring),
        'active_pad_in_core_bank': wrong_bank(ring),
        'overlapping_shifter': overlapping_shifter(ring),
    }
    masters = Counter(p.master for p in native.placements.values())
    counts = {'passive': sum(count for master, count in masters.items() if master not in SIGNALS),
              'active_pads': sum(masters[master] for master in PAD_MASTERS.values()),
              'shifters': sum(masters[master] for master in SHIFTERS.values()),
              'io_rows': len(rows_for(ring.slots, ring.pitch, ring.die)),
              'rail_seams': seams, 'signal_pins': signals}
    return {'status': 'pass', 'tool_versions': versions,
            'die_um': [coord / ring.units for coord in ring.die],
            'counts': counts, 'masters': dict(sorted(masters.items())), 'rail_nets': abutment,
            'drc': drc, 'controls': controls,
            'sha256': {p.suffix[1:]: sha256(p.read_bytes()).hexdigest() for p in (native.path, gds)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    ring = new_ring()
    write_json(args.out, run(ring))
    print(f'Active two-bank ring passed. Native files in {ring.work.relative_to(ROOT)}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
