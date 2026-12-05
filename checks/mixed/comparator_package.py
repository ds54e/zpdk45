# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check a fresh comparator package, its native circuit behavior, and its fault cases."""
import argparse
from collections import Counter, defaultdict
from fractions import Fraction
from hashlib import sha256
from itertools import combinations
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, command, single_thread_env, write_json
from checks.examples import waveforms
from checks.examples.check import comparator_fault
from checks.sram.abstract.check import read_lef
from env.lock import load_lock
from examples.analog import comparator_package as package, schematic
from examples.analog.sim import benches, netlist
from generators.digital.techlef.generate import generate as technology_lef
from generators.klayout import netlist_ref, release
from generators.klayout.generate import load_tech
from generators.klayout.manifest import check_version, executable
from generators.pcells.tapvia import Inputs
from generators.sram.lef import _bounds, rectangle_line
from generators.top.description import ROTATIONS
from tools.zpdk45_drc import report_complete, report_counts

MASTER = 'COMPARATOR'
# The bench and converter attach a ramp, a held input and a bias
# to these positions independently of the circuit generator.
PIN_ROLES = {
    'VDD': ('INOUT', 'POWER'), 'VSS': ('INOUT', 'GROUND'),
    'VRAMP': ('INPUT', 'SIGNAL'), 'VIN': ('INPUT', 'SIGNAL'),
    'IBIAS': ('INPUT', 'SIGNAL'), 'CMP': ('OUTPUT', 'SIGNAL'),
}
DUT_CARD = 'XDUT vdd vss vramp vin ibias cmp COMPARATOR'


def check_electrical(cdl, spice, kit):
    for kind, text in [('CDL', cdl), ('SPICE', spice)]:
        definitions, ignored = netlist_ref.subcircuits(text, kit)
        if (ignored or definitions.keys() != {MASTER.lower()} or
                definitions[MASTER.lower()][:2] != (MASTER, list(PIN_ROLES))):
            raise ValueError(f'{kind} master or positional port order differs from the pin roles')
    cdl_spec, _ = netlist_ref.parse(cdl, MASTER, kit)
    spice_spec, _ = netlist_ref.parse(spice, MASTER, kit)
    if cdl_spec != spice_spec:
        raise ValueError('CDL and SPICE devices or terminal connections differ')
    installed = kit/'examples/analog/netlist/comparator.spice'
    if cdl.encode('utf-8') != installed.read_bytes():
        raise ValueError('Package CDL differs from the installed comparator SPICE')


def check_obstruction_widths(layer, occupied, exposed, boxes, widths, inputs):
    import klayout.db as db

    if not layer.startswith('metal'):
        if any((layer, box) in widths for box in boxes):
            raise ValueError(f'LEF {layer}: unexpected cut OBS DESIGNRULEWIDTH')
        return

    # A point needs width W if a square of side W can cover it while staying
    # inside the metal. Recover that area with erosion followed by dilation,
    # independently of the rectangular tiling used to write the LEF.
    # Scale by four and erode just under half of W so exact-width squares
    # survive as nonempty polygons. Drawn coordinates are integer DBU.
    scale = db.ICplxTrans(4, 0, False, 0, 0)
    metal, ports = (r.transformed(scale) for r in (occupied, exposed))
    nominal = int(inputs.value('width', layer))
    actual = defaultdict(db.Region)
    wide_boxes = []
    for box in boxes:
        rect = db.Box(*box)
        width = widths.get((layer, box), min(rect.width(), rect.height()))
        if width > nominal:
            actual[width].insert(rect.transformed(scale))
            wide_boxes.append((rect, width))

    # Compare both sides of each transition, including the first width
    # above nominal, so a missing or understated width cannot go undetected.
    for width in sorted({nominal + 1} | set(actual) | {w + 1 for w in actual}):
        radius = 2 * width - 1
        expected = metal.sized(-radius, 2).sized(radius, 2).merged() - ports
        represented = db.Region()
        for rule_width, region in actual.items():
            if rule_width >= width:
                represented |= region
        if not (expected ^ represented).is_empty():
            raise ValueError(f'LEF {layer}: OBS DESIGNRULEWIDTH differs from the drawn widths')

    # Width coverage alone cannot detect the loss of a straight edge when
    # adjacent rectangles cover it. For each band between GDS edge levels,
    # project its empty space across the band to find full-height runs.
    for polygon in (occupied - exposed).merged().each():
        shape = db.Region(polygon)
        bounds = polygon.bbox()
        if min(bounds.width(), bounds.height()) <= nominal:
            continue
        levels = sorted({edge.p1.y for edge in polygon.each_edge() if edge.p1.y == edge.p2.y})
        for bottom, top in combinations(levels, 2):
            if top - bottom <= nominal:
                continue
            band = db.Region(db.Box(bounds.left, bottom, bounds.right, top))
            gaps = [piece.bbox() for piece in (band - shape).each()]
            projected = db.Region([db.Box(gap.left, bottom, gap.right, top) for gap in gaps])
            for run in (band - projected).each():
                rectangle = run.bbox()
                width = min(rectangle.width(), rectangle.height())
                if width > nominal and not any(
                        rule_width >= width and rectangle.inside(box) for box, rule_width in wide_boxes):
                    raise ValueError(f'LEF {layer}: OBS splits a drawn wide-metal run')


def check_geometry(lef_path, physical, inputs, access):
    """Return one clear M2–M3 via and westbound track per persisted LEF port."""
    import klayout.db as db

    abstract = read_lef(lef_path, package.units_per_micron(inputs))
    if abstract.name != MASTER or list(abstract.pins) != list(PIN_ROLES):
        raise ValueError('LEF master or ports differ from the pin roles')
    outline = physical.outline
    origin = db.Trans(*abstract.origin)
    if outline.transformed(origin) != db.Box(0, 0, *abstract.size):
        raise ValueError('LEF placement boundary differs from GDS')
    m2 = package.ACCESS_LAYER

    def checked_box(bounds):
        left, bottom, right, top = bounds
        if not (outline.left <= left < right <= outline.right
                and outline.bottom <= bottom < top <= outline.top):
            raise ValueError(f'LEF rectangle {bounds} extends outside the GDS outline')
        if any(c % inputs.grid for c in bounds):
            raise ValueError(f'LEF rectangle {bounds} is off the manufacturing grid')
        return db.Box(*bounds)

    obstructions = {}
    for layer, boxes in abstract.obstructions.items():
        if layer not in physical.occupied or len(set(boxes)) != len(boxes):
            raise ValueError(f'LEF {layer}: unknown layer or duplicate OBS rectangle')
        obstructions[layer] = db.Region([checked_box(box) for box in boxes])

    open_windows = []
    landings = {}
    for name, pin in abstract.pins.items():
        if (pin.direction, pin.use) != PIN_ROLES[name] or pin.geometry.keys() != {m2}:
            raise ValueError(f'LEF {name}: wrong role or access layer')
        if len(pin.geometry[m2]) != 1:
            raise ValueError(f'LEF {name}: expected one PORT rectangle')
        bounds, = pin.geometry[m2]
        box = checked_box(bounds)
        point = physical.points[name]
        if not box.contains(point) or not (db.Region(box) - physical.conductors[name]).is_empty():
            raise ValueError(f'LEF {name}: PORT is off its labelled GDS conductor')
        placed = box.transformed(origin)
        if not (db.Region(placed) - physical.conductors[name].transformed(origin)).is_empty():
            raise ValueError(f'LEF {name}: placed PORT differs from the GDS conductor')
        landing = track_landing(box, outline, obstructions, access, inputs.grid)
        if landing is None:
            raise ValueError(f'LEF {name}: no legal via/track landing')
        if bounds != access.window(outline, (point.x, point.y), inputs):
            raise ValueError(f'LEF {name}: PORT differs from the intended access window')
        open_windows.append(bounds)
        landings[name] = landing

    for layer, occupied in physical.occupied.items():
        opened = open_windows if layer == m2 else []
        exposed = db.Region([db.Box(*box) for box in opened])
        blocked = obstructions.get(layer, db.Region())
        if not ((occupied - exposed) ^ blocked).is_empty():
            raise ValueError(f'LEF {layer}: OBS coverage differs from occupied GDS outside PORTs')
        check_obstruction_widths(layer, occupied, exposed, abstract.obstructions.get(layer, ()),
                                 abstract.rule_widths, inputs)
    return abstract, landings


def track_landing(port, outline, obstructions, access, grid):
    import klayout.db as db

    m2, cut, m3 = package.ACCESS_LAYER, package.CUT_LAYER, package.ESCAPE_LAYER
    left, bottom, right, top = access.via[m2]
    pitch_x, pitch_y = access.pitch

    def tracks(low, high, phase, pitch):
        first = low + (phase - low) % pitch
        return range(first, high + 1, pitch)

    for x in tracks(port.left - left, port.right - right, outline.left, pitch_x):
        for y in tracks(port.bottom - bottom, port.top - top, outline.bottom, pitch_y):
            if x % grid or y % grid:
                continue
            shapes = {layer: db.Box(x+a, y+b, x+c, y+d)
                      for layer, (a, b, c, d) in access.via.items()}
            upper = shapes[m3]
            # Extend the M3 enclosure west along its preferred routing track.
            shapes[m3] = db.Box(outline.left, upper.bottom, upper.right, upper.top)
            if (shapes[cut].left < outline.left or shapes[m3].bottom < outline.bottom
                    or shapes[m3].top > outline.top or shapes[m3].right > outline.right):
                continue
            if all((db.Region(box).sized(access.space[layer]) &
                    obstructions.get(layer, db.Region())).is_empty()
                   for layer, box in shapes.items()):
                return shapes
    return None


def require_fault(operation, message):
    try:
        operation()
    except ValueError as exc:
        if message not in str(exc):
            raise AssertionError(f'Expected {message!r}, got {exc}') from exc
        return str(exc)
    else:
        raise AssertionError(f'Fault escaped detection: {message}')


def installed_spice_fault(directory, kit, cdl, spice):
    directory.mkdir()
    for name in ('tech', 'devices', 'libs.tech'):
        (directory/name).symlink_to((kit/name).resolve(), target_is_directory=True)
    installed = directory/package.INSTALLED_SPICE
    installed.parent.mkdir(parents=True)
    text = (kit/package.INSTALLED_SPICE).read_text()
    drifted, count = re.subn(r'(?m)^(XMINN[^\n]* w=)0\.000001 ', r'\g<1>0.0000008 ', text)
    assert count == 1, 'Expected one XMINN device of width 1 µm'
    installed.write_text(drifted)
    out = directory/'package'
    diagnostic = require_fault(lambda: package.build(out, directory), 'differs from the comparator design')
    assert not out.exists(), 'Circuit drift left package outputs'
    require_fault(lambda: check_electrical(cdl, spice, directory),
                  'Package CDL differs from the installed comparator SPICE')
    return diagnostic


def wide_metal_fault(directory, gds, design, inputs, access, *, stepped=False):
    """Check that a widened LOAD section retains its width and straight edge."""
    import klayout.db as db

    directory.mkdir()
    units = package.units_per_micron(inputs)
    layer = package.ACCESS_LAYER
    layout = db.Layout()
    layout.read(str(gds))
    spec = inputs.layers[layer]
    cell = layout.top_cell()
    drawing = layout.layer(spec['gds_layer'], spec['purposes']['drawing'])
    labels = layout.layer(spec['gds_layer'], spec['purposes']['label'])
    load = next(s.text for s in cell.shapes(labels).each() if s.text.string == 'LOAD')
    left = load.x - int(inputs.grid) + 10 * units
    bottom = load.y - int(inputs.grid)
    right = left + 2 * units
    top = bottom + int(Fraction(135, 1000) * units)
    bus_top = bottom + int(inputs.value('width', layer))
    wide = db.Box(left, bottom, right, top)
    cell.shapes(drawing).insert(wide)
    if stepped:
        # Widen 700 nm at the middle of the lower edge without touching
        # the straight upper edge. All three disjoint pieces would be
        # shorter than the parallel run length for wide-metal spacing.
        step_left = left + int(Fraction(650, 1000) * units)
        step_right = right - int(Fraction(650, 1000) * units)
        step_bottom = bottom - int(Fraction(55, 1000) * units)
        step = db.Box(step_left, step_bottom, step_right, top)
        cell.shapes(drawing).insert(db.Box(step_left, step_bottom, step_right, bottom))
    modified = directory/'wide.gds'
    layout.write(str(modified))

    physical = package.read_gds(modified, design, inputs)
    good = directory/'wide.lef'
    text = package.render_lef(MASTER, package.port_roles(design), physical, inputs, access)
    good.write_text(text)
    abstract, _ = check_geometry(good, physical, inputs, access)
    assert abstract.rule_widths[layer, _bounds(wide)] == wide.height()
    old = rectangle_line(_bounds(wide), units) + '\n'
    assert text.count(old) == 1, 'Expected one full 135 nm LOAD section'
    bad = directory/'split.lef'
    if stepped:
        assert abstract.rule_widths[layer, _bounds(step)] == step.height()
        # Keep the wider center rectangle and both 135 nm end pieces.
        # Their width coverage is identical to the overlapping rectangles.
        ends = [(left, bottom, step_left, top), (step_right, bottom, right, top)]
        bad.write_text(text.replace(old, ''.join(rectangle_line(box, units) + '\n' for box in ends)))
        message = 'OBS splits a drawn wide-metal run'
    else:
        stripped = '\n'.join([f'    LAYER {layer} ;',
                              rectangle_line((left, bottom, right, bus_top), units),
                              rectangle_line((left, bus_top, right, top), units)])
        end = f'  END\nEND {MASTER}\n'
        bad.write_text(text.replace(old, '').replace(end, stripped + '\n' + end))
        message = 'OBS DESIGNRULEWIDTH differs'
    diagnosis = require_fault(lambda: check_geometry(bad, physical, inputs, access), message)
    return wide, diagnosis


def router_spacing_fault(directory, kit, gds, design, inputs, access, abstract, *, stepped=False):
    wide, diagnosis = wide_metal_fault(directory, gds, design, inputs, access, stepped=stepped)
    layer = package.ACCESS_LAYER
    units = package.units_per_micron(inputs)
    nominal = int(inputs.value('width', layer))
    spacing = int(inputs.value('space', layer))
    wide_spacing = int(inputs.rule('METAL2.5'))
    near = spacing + 2 * int(inputs.grid)
    assert spacing < near < wide_spacing
    dx, dy = abstract.origin
    left, right = wide.left + dx, wide.right + dx
    width, height = (size + units for size in abstract.size)
    (directory/'technology.lef').write_text(technology_lef(kit/'tech'))

    def report(view, gap):
        name = f'{view}-{gap}'
        y = wide.top + dy + gap + nominal // 2
        (directory/f'{name}.def').write_text(f'''VERSION 5.8 ;
DIVIDERCHAR "/" ;
BUSBITCHARS "[]" ;
DESIGN spacing ;
UNITS DISTANCE MICRONS {units} ;
DIEAREA ( 0 0 ) ( {width} {height} ) ;
GCELLGRID X 0 DO {width//units + 2} STEP {units} ;
GCELLGRID Y 0 DO {height//units + 2} STEP {units} ;
COMPONENTS 1 ;
- dut {MASTER} + FIXED ( 0 0 ) N ;
END COMPONENTS
NETS 1 ;
- probe + ROUTED {layer} ( {left} {y} 0 ) ( {right} {y} 0 ) ;
END NETS
END DESIGN
''')
        (directory/f'{name}.tcl').write_text(f'''
set_thread_count 1
read_lef technology.lef
read_lef {view}.lef
read_def {name}.def
drt::check_drc -output_file {name}.drc
''')
        command([executable('openroad'), '-exit', f'{name}.tcl'], directory/f'{name}.log',
                cwd=directory, timeout=60)
        return (directory/f'{name}.drc').read_text().strip()

    violation = report('wide', near)
    assert (violation.count('violation type: Metal Spacing') == 1
            and violation.endswith(f'on Layer {layer}')), violation
    assert not report('split', near), 'Split OBS unexpectedly retained wide spacing'
    assert not report('wide', wide_spacing), 'OpenROAD rejected the kit spacing'
    return diagnosis


def geometry_faults(directory, source, physical, inputs, access, abstract):
    import klayout.db as db

    directory.mkdir()
    lef, gds = (source/package.VIEWS[kind] for kind in ('lef', 'gds'))
    text = lef.read_text()
    units = package.units_per_micron(inputs)
    design = netlist.load('comparator')
    pin = 'VIN'
    spec = inputs.layers[package.ACCESS_LAYER]
    detected = {}

    def changed_gds(name, mutate, message):
        layout = db.Layout()
        layout.read(str(gds))
        path = directory/(name+'.gds')
        mutate(layout)
        layout.write(str(path))
        detected[name] = require_fault(lambda: package.read_gds(path, design, inputs), message)

    def move_text(layout, purpose, x, y):
        index = layout.layer(spec['gds_layer'], spec['purposes'][purpose])
        shape = next(s for s in layout.top_cell().shapes(index).each() if s.text.string == pin)
        shape.text = db.Text(pin, db.Trans(x, y))

    changed_gds('pin-off-conductor',
                lambda layout: move_text(layout, 'pin', physical.outline.right + int(inputs.grid), 0),
                'pin text is off its conductor')
    for purpose in ('label', 'pin'):
        changed_gds(f'{purpose}-one-dbu-off-conductor',
                    lambda layout: move_text(layout, purpose, physical.conductors[pin].bbox().left - 1,
                                             physical.points[pin].y),
                    f'{purpose} text is off its conductor')
    changed_gds('wrong-gds-dbu', lambda layout: setattr(layout, 'dbu', 2 * layout.dbu),
                'GDS database unit differs')

    def changed_lef(name, old, new, message):
        if text.count(old) != 1:
            raise AssertionError(f'{name}: fault must change exactly one LEF section')
        path = directory/(name+'.lef')
        path.write_text(text.replace(old, new))
        detected[name] = require_fault(lambda: check_geometry(path, physical, inputs, access), message)

    m2 = package.ACCESS_LAYER
    (left, bottom, right, top), = abstract.pins[pin].geometry[m2]
    via_left, _, via_right, _ = access.via[m2]
    # Fit the via width, but put its only possible centre between vertical tracks.
    edge = left + via_right - via_left
    changed_lef('no-via-track', rectangle_line((left, bottom, right, top), units),
                rectangle_line((left, bottom, edge, top), units), 'no legal via/track landing')
    section = re.search(rf'(?ms)^  PIN {pin}\n.*?^  END {pin}\n', text)[0]
    changed_lef('duplicate-port', section, section + section, 'duplicate pin')
    changed_lef('wrong-lef-dbu', f'DATABASE MICRONS {units}', f'DATABASE MICRONS {units*2}',
                f"expected '{units}'")

    # Find a blocked portion of a private bus by its GDS label. Make a hole
    # in the corresponding metal2 OBS without changing any PORT.
    layout = db.Layout()
    layout.read(str(gds))
    labels = layout.layer(spec['gds_layer'], spec['purposes']['label'])
    internal = next(s.text for s in layout.top_cell().shapes(labels).each()
                    if s.text.string not in PIN_ROLES)
    old = next(box for box in abstract.obstructions[m2]
               if db.Box(*box).contains(db.Point(internal.x, internal.y)))
    left, bottom, right, top = old
    hole_start = left + access.pitch[0]
    hole_end = hole_start + access.pitch[0]
    assert left < hole_start < hole_end < right
    changed_lef('exposed-private-metal', rectangle_line(old, units),
                '\n'.join([rectangle_line((left, bottom, hole_start, top), units),
                           rectangle_line((hole_end, bottom, right, top), units)]),
                'OBS coverage differs')
    return detected


def router_readback(work, kit, abstract, physical, inputs, access):
    """Compare OpenDB's N placement and placed pin rectangles against raw GDS."""
    units = package.units_per_micron(inputs)
    px, py = access.pitch
    location = (2*px, 2*py)
    width, height = abstract.size
    (work/'technology.lef').write_text(technology_lef(kit/'tech'))
    (work/'placed.def').write_text(f'''VERSION 5.8 ;
DIVIDERCHAR "/" ;
BUSBITCHARS "[]" ;
DESIGN comparator_access ;
UNITS DISTANCE MICRONS {units} ;
DIEAREA ( 0 0 ) ( {width + 4*px} {height + 4*py} ) ;
COMPONENTS 1 ;
- dut {MASTER} + FIXED ( {location[0]} {location[1]} ) N ;
END COMPONENTS
END DESIGN
''')
    (work/'readback.tcl').write_text('''
set_thread_count 1
read_lef technology.lef
read_lef first/comparator.lef
read_def placed.def
proc coords {box} {
    return [list [$box xMin] [$box yMin] [$box xMax] [$box yMax]]
}
set block [ord::get_db_block]
set dut [$block findInst dut]
puts "BOUNDARY [$block getDbUnitsPerMicron] [$dut getOrient] [coords [$dut getBBox]]"
lassign [$dut getOrigin] dx dy
puts "TRANSFORM $dx $dy"
foreach mterm [[$dut getMaster] getMTerms] {
    foreach pin [$mterm getMPins] {
        foreach box [$pin getGeometry] {
            lassign [coords $box] x1 y1 x2 y2
            puts "PORT [$mterm getName] [[$box getTechLayer] getName] [expr {$x1+$dx}] [expr {$y1+$dy}] [expr {$x2+$dx}] [expr {$y2+$dy}]"
        }
    }
}
''')
    proc = command([executable('openroad'), '-exit', 'readback.tcl'], work/'openroad.log',
                   cwd=work, timeout=60)
    dx = location[0] - physical.outline.left
    dy = location[1] - physical.outline.bottom
    lines = proc.stdout.splitlines()
    orientation = ROTATIONS[0]
    assert list(line for line in lines if line.startswith('BOUNDARY ')) == [
        f'BOUNDARY {units} {orientation} {location[0]} {location[1]} {location[0]+width} {location[1]+height}']
    assert list(line for line in lines if line.startswith('TRANSFORM ')) == [f'TRANSFORM {dx} {dy}']
    expected = []
    for name, pin in abstract.pins.items():
        layer = package.ACCESS_LAYER
        (x1, y1, x2, y2), = pin.geometry[layer]
        expected.append(f'PORT {name} {layer} {x1+dx} {y1+dy} {x2+dx} {y2+dy}')
    assert Counter(line for line in lines if line.startswith('PORT ')) == Counter(expected)


def landing_drc(work, kit, gds, landings, inputs, kit_python):
    """Place all six checked access vias and westbound stubs on the GDS for native DRC."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(gds))
    cell = layout.top_cell()
    # M2 enclosures are already present in the GDS PORTs.
    for shapes in landings.values():
        for layer in (package.CUT_LAYER, package.ESCAPE_LAYER):
            spec = inputs.layers[layer]
            index = layout.layer(spec['gds_layer'], spec['purposes']['drawing'])
            cell.shapes(index).insert(shapes[layer])
    path = work/'landed.gds'
    layout.write(str(path))
    report = work/'landed.lyrdb'
    command([*kit_python, ROOT/'tools/zpdk45_drc.py', '--layout', path, '--top', MASTER,
             '--report', report], work/'landing-drc.log', cwd=work, timeout=120)
    technology = load_tech(kit/'tech')
    report_complete(report, kit/'libs.tech/klayout/drc/zpdk45.drc', technology)
    markers, warnings = report_counts(report, technology)
    assert not (markers.keys() - warnings), f'Landing DRC violations: {markers}'
    return sum(markers.values())


def trip_bench(work, spice, kit, *, bench, vin=None, crossed=False):
    label = bench if vin is None else f'{bench}-{vin}'
    directory = work/(label + ('-inputs-exchanged' if crossed else ''))
    directory.mkdir()
    library = os.path.relpath(kit/package.LIBRARIES, directory)
    text, meta = benches.deck(bench, spice, library_dir=library, comparator_vin=vin)
    assert text.splitlines().count(DUT_CARD) == 1, 'Comparator bench wrapper has wrong pin roles'
    if crossed:
        text = comparator_fault(text, 'inputs_exchanged')
    (directory/'bench.cir').write_text(text)
    proc = subprocess.run([executable('ngspice'), '-n', '-b', 'bench.cir'], cwd=directory,
                          env=single_thread_env(), capture_output=True,
                          text=True, timeout=30)
    output = proc.stdout + '\n' + proc.stderr
    (directory/'ngspice.log').write_text(output)
    path = directory/meta['waveform']
    row = waveforms.assess(proc.returncode, output, path.read_text() if path.exists() else '', meta)
    write_json(directory/'measurement.json', row)
    assert not row['errors'], f'{label}: {row["errors"]}'
    if crossed:
        assert 'comparator_transition' in row['failed_checks'], 'Swapped wrapper preserved the trip'
    else:
        assert not row['failed_checks'], f'{label}: {row["failed_checks"]}'
    return row


def run(work, kit):
    work.mkdir(parents=True, exist_ok=True)
    first, second = (work/name for name in ('first', 'second'))
    manifest = package.build(first, kit)
    package.build(second, kit)
    names = {'manifest.json', *package.VIEWS.values()}
    assert {f.name for f in first.iterdir()} == {f.name for f in second.iterdir()} == names
    for name in names:
        assert (first/name).read_bytes() == (second/name).read_bytes(), f'Builds differ in {name}'
    assert manifest['kit_release'] == release.read(kit/'tech/kit.json')['version']
    assert manifest['orientations'] == ['N'] and manifest['master'] == MASTER
    assert manifest['ports'] == list(PIN_ROLES)
    for kind, name in package.VIEWS.items():
        assert manifest['views'][kind] == dict(path=name, sha256=sha256((first/name).read_bytes()).hexdigest())
    inputs = Inputs(kit)
    access = package.Access.for_kit(inputs)
    design = netlist.load('comparator')
    gds, lef, cdl, spice = (first/package.VIEWS[kind] for kind in ('gds', 'lef', 'cdl', 'spice'))
    physical = package.read_gds(gds, design, inputs)
    assert manifest['outline_gds_dbu'] == list(_bounds(physical.outline))
    assert manifest['units_per_micron'] == package.units_per_micron(inputs)
    assert manifest['manufacturing_grid_dbu'] == inputs.grid
    assert manifest['track_pitch_dbu'] == list(access.pitch)
    assert manifest['track_phase_from_boundary_dbu'] == [0, 0]
    assert manifest['analog_keepout'] is None
    selectors = manifest['model_selectors']
    assert [(Path(item['path']).name, item['section']) for item in selectors] == schematic.selectors('tt')
    for item in selectors:
        name = Path(item['path']).name
        assert item['path'] == (package.LIBRARIES/name).as_posix()
        netlist_ref.kit_selector(('.lib', name, item['section']), kit=kit)
        assert item['sha256'] == sha256((kit/item['path']).read_bytes()).hexdigest()
    abstract, landings = check_geometry(lef, physical, inputs, access)
    check_electrical(cdl.read_text(), spice.read_text(), kit)
    faults = geometry_faults(work/'faults', first, physical, inputs, access, abstract)
    faults['installed-spice-width-drift'] = installed_spice_fault(
        work/'faults/installed-spice-width-drift', kit, cdl.read_text(), spice.read_text())
    faults['split-wide-metal'] = router_spacing_fault(
        work/'faults/split-wide-metal', kit, gds, design, inputs, access, abstract)
    faults['split-stepped-wide-metal'] = router_spacing_fault(
        work/'faults/split-stepped-wide-metal', kit, gds, design, inputs, access, abstract, stepped=True)

    router_readback(work, kit, abstract, physical, inputs, access)
    kit_python = ['env', f'PDK_ROOT={kit.parent}', f'PDK={kit.name}', sys.executable]
    proc = command([*kit_python, ROOT/'tools/zpdk45_lvs.py', '--layout', gds,
                    '--mixed-netlist', cdl, '--cell', MASTER, '--report', work/'comparator.lvsdb'],
                   work/'lvs.log', cwd=work, timeout=120)
    assert 'LVS: match (connectivity and drawn device parameters)' in proc.stdout.splitlines()
    warnings = landing_drc(work, kit, gds, landings, inputs, kit_python)
    pins = {item['name']: item['version'] for item in load_lock(ROOT/'env/tools.lock.json')}
    proc = command([executable('ngspice'), '--version'], work/'ngspice-version.log', cwd=work, timeout=30)
    match = re.search(r'ngspice-(\d+\.\d+(?:\.\d+)?)', proc.stdout)
    check_version(match[1] if match else '', pins['ngspice'])
    text = spice.read_text()
    ramp = {vin: trip_bench(work, text, kit, bench=bench)
            for bench, vin in benches.COMPARATOR_INPUTS_V.items()}
    for vin in benches.comparator_range_points():
        if vin not in ramp:
            ramp[vin] = trip_bench(work, text, kit, bench='comparator_mid', vin=vin)
    spread, failures = waveforms.comparator_offset_spread(list(ramp.values()),
                                                        float(benches.COMPARATOR_OFFSET_LIMIT_V))
    assert not failures, failures
    for bench in benches.COMPARATOR_STATIC_INPUTS_V:
        trip_bench(work, text, kit, bench=bench)
    crossed = trip_bench(work/'faults', text, kit, bench='comparator_low', crossed=True)
    faults['inputs-exchanged'] = crossed['failed_checks']
    return dict(status='pass', pins=len(landings), orientations=manifest['orientations'],
                mixed_lvs='match', landing_drc_density_warnings=warnings, ramp_vectors=len(ramp),
                static_vectors=len(benches.COMPARATOR_STATIC_INPUTS_V), offset_spread_v=spread,
                fault_cases=len(faults), detected_faults=faults)


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kit', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path, help='Fresh check directory')
    args = parser.parse_args(argv)
    work = args.out.resolve()
    if work.exists() and any(work.iterdir()):
        parser.error('--out must be a fresh directory')
    result = run(work, args.kit.resolve())
    write_json(work/'result.json', result)
    print(json.dumps(result))


if __name__ == '__main__':
    main(sys.argv[1:])
