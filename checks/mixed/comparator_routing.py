# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""OpenROAD routing and physical readback for the six-pin comparator."""
from collections import defaultdict
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess

from checks.common import checkout_path
from checks.sram.abstract.check import _check_connections
from examples.analog import comparator_package as package
from examples.mixed.converter.comparator_placement import placement
from generators.klayout.manifest import executable
from generators.sram.lef import rectangle_line
from generators.top.description import ROTATIONS

M2, CUT, M3 = package.ACCESS_LAYER, package.CUT_LAYER, package.ESCAPE_LAYER
SCRIPTS = Path(__file__).parent
TECH_LEF = Path('libs.tech/lef/zpdk45.tech.lef')
CELL_LEF = Path('libs.ref/zpdk45_std/lef/INV_X1.lef')
THROUGH = 'through'
PIN_TO_CLOSE = 'VIN'


def shifted(box, x, y):
    a, b, c, d = box
    return a + x, b + y, c + x, d + y


@dataclass(frozen=True)
class Fixture:
    orientation: str
    origin: tuple
    location: tuple
    units: int
    boundary: tuple
    endpoints: dict
    landings: dict
    probe: tuple

    @classmethod
    def write(cls, path, manifest, abstract, landings, physical, inputs, orientation):
        px, py = manifest['track_pitch_dbu']
        x, y = location = 20 * px, 20 * py
        block, _ = placement(manifest, {n: (p.x, p.y) for n, p in physical.points.items()},
                             location, orientation)
        origin = tuple(block['origin'])
        width, height = abstract.size
        right, top = x + width, y + height
        die = right + 20 * px, top + 20 * py
        pins, signals, supplies, endpoints = [], [], [], {}
        points = {}
        m2_width = int(inputs.value('width', M2))
        m3_width = int(inputs.value('width', M3))

        def pin(name, net, direction, use, layer, cx, cy, width):
            half = width // 2
            endpoints['TOP', net, name, layer] = (cx-half, cy-half, cx+half, cy+half)
            special = '' if use == 'SIGNAL' else ' + SPECIAL'
            pins.append(f'- {name} + NET {net}{special} + DIRECTION {direction} + USE {use}'
                        f' + LAYER {layer} ( {-half} {-half} ) ( {half} {half} )'
                        f' + FIXED ( {cx} {cy} ) N ;')

        for name, spec in abstract.pins.items():
            port = 'ext_' + name
            cut = landings[name][CUT]
            cx, cy = cut.center().x + origin[0], cut.center().y + origin[1]
            points[name] = cx, cy
            west = x - 10 * px
            pin(port, name, spec.direction, spec.use, M3, west, cy, m3_width)
            bounds, = spec.geometry[M2]
            endpoints['MACRO', name, name, M2] = shifted(bounds, *origin)
            net = f'- {name} ( PIN {port} ) ( dut {name} ) + USE {spec.use}'
            if spec.use == 'SIGNAL':
                signals.append(net + ' ;')
            else:
                supplies.append(f'{net} + ROUTED {M3} {m3_width} + SHAPE STRIPE'
                                f' ( {west} {cy} ) ( {cx} * ) VIA2_H ;')

        # Project fixture constraints. The through net starts on the same M2
        # track at opposite sides of the macro. Reserve M3 over the interior,
        # leaving the west pin corridor open for the six landings.
        probe_x = x + 8 * px
        probe_low, probe_high = y - 10 * py, top + 10 * py
        pin('probe_south', THROUGH, 'INPUT', 'SIGNAL', M2, probe_x, probe_low, m2_width)
        pin('probe_north', THROUGH, 'OUTPUT', 'SIGNAL', M2, probe_x, probe_high, m2_width)
        signals.append(f'- {THROUGH} ( PIN probe_south ) ( PIN probe_north ) + USE SIGNAL ;')

        # Within the pin corridor, reserve M2 between via landings. The
        # fixture presents one unblocked M2/M3 approach to each package pin.
        clearance = max(landing[M2].height() // 2 for landing in landings.values())
        clearance += int(inputs.value('space', M2))
        open_rows = sorted(cy for _, cy in points.values())
        blocked_rows = zip([y-2*py, *(cy+clearance for cy in open_rows)],
                           [*(cy-clearance for cy in open_rows), top+2*py], strict=True)
        blocked = [f'- LAYER {M3} RECT ( {x+4*px} {y} ) ( {right} {top} ) ;',
                   f'- LAYER {M2} RECT ( {x-px} {y-2*py} ) ( {x} {top+2*py} ) ;']
        blocked.extend(f'- LAYER {M2} RECT ( {x} {low} ) ( {x+2*px} {high} ) ;'
                       for low, high in blocked_rows)

        units = manifest['units_per_micron']
        tracks = [f'TRACKS {axis} 0 DO {limit//pitch+1} STEP {pitch} LAYER {M2} {M3} ;'
                  for axis, limit, pitch in zip('XY', die, (px, py), strict=True)]
        lines = ['VERSION 5.8 ;', 'DIVIDERCHAR "/" ;', 'BUSBITCHARS "[]" ;',
                 'DESIGN comparator_access ;', f'UNITS DISTANCE MICRONS {units} ;',
                 f'DIEAREA ( 0 0 ) ( {die[0]} {die[1]} ) ;', *tracks,
                 'COMPONENTS 1 ;', f'- dut {abstract.name} + FIXED ( {x} {y} ) {orientation} ;',
                 'END COMPONENTS', f'PINS {len(pins)} ;', *pins, 'END PINS',
                 f'BLOCKAGES {len(blocked)} ;', *blocked,
                 'END BLOCKAGES', f'SPECIALNETS {len(supplies)} ;', *supplies, 'END SPECIALNETS',
                 f'NETS {len(signals)} ;', *signals, 'END NETS', 'END DESIGN', '']
        path.write_text('\n'.join(lines))
        return cls(orientation, origin, location, units, (x, y, right, top),
                   endpoints, points, (probe_x, probe_low, probe_high))


def prepare(work, kit, lef, manifest, abstract, landings, physical, inputs, orientation):
    work.mkdir()
    for source, name in ((kit/TECH_LEF, 'technology.lef'), (kit/CELL_LEF, 'cells.lef'),
                         (lef, 'comparator.lef'), (SCRIPTS/'comparator_route.tcl', 'route.tcl'),
                         (SCRIPTS/'comparator_readback.tcl', 'readback.tcl')):
        shutil.copyfile(source, work/name)
    return Fixture.write(work/'input.def', manifest, abstract, landings, physical, inputs, orientation)


def run_openroad(work, script, log, *, check=True):
    env = {**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}
    if script == 'route.tcl':
        # TritonRoute probes a two-thread OpenMP team even when the Tcl route uses one thread.
        env['OMP_THREAD_LIMIT'] = '2'
    result = subprocess.run([executable('openroad'), '-exit', script], cwd=work, env=env,
                            capture_output=True, text=True, timeout=120)
    (work/log).write_text(result.stdout + '\n' + result.stderr)
    if check and result.returncode:
        raise RuntimeError('Native command failed; see ' + checkout_path(work/log))
    return result


def readback(work, source='routed.odb'):
    load = f'read_db {source}\n' if source.endswith('.odb') else (
        f'read_lef technology.lef\nread_lef cells.lef\nread_lef comparator.lef\nread_def {source}\n')
    label = 'inspect-' + Path(source).suffix[1:]
    (work/(label+'.tcl')).write_text(load + 'source readback.tcl\n')
    return run_openroad(work, label+'.tcl', label+'.log').stdout


def geometry(output, fixture):
    lines = output.splitlines()
    assert [line.split()[1:] for line in lines if line.startswith('PLACEMENT ')] == [
        [str(a) for a in (fixture.units, ROTATIONS[0], 'FIRM', *fixture.location, *fixture.origin)]
    ], 'OpenROAD changed the fixed comparator location, transform or DBU'
    endpoints, wires = {}, defaultdict(list)
    for line in lines:
        fields = line.split()
        if not fields:
            continue
        kind, *fields = fields
        if kind == 'WIRE':
            net, layer, *coords = fields
            wires[net, layer].append(tuple(map(int, coords)))
        elif kind in ('TOP', 'MACRO'):
            net, pin, layer, *coords = fields
            key = kind, net, pin, layer
            assert key not in endpoints, f'{pin}: duplicate {kind} access'
            endpoints[key] = tuple(map(int, coords))
    for key in sorted(fixture.endpoints.keys() | endpoints.keys()):
        assert endpoints.get(key) == fixture.endpoints.get(key), f'{key}: OpenROAD access differs'
    return dict(wires)


def region(boxes):
    import klayout.db as db

    return db.Region([db.Box(*box) for box in boxes])


def verify_routes(wires, fixture, inputs):
    """Require routed metal and a physical, enclosed via at every package port."""
    for (_, net, name, layer), box in fixture.endpoints.items():
        conductor = region(wires.get((net, layer), []))
        assert not (conductor & region([box])).is_empty(), f'{name}: no route overlap on {layer}'
    _check_connections(wires, fixture.endpoints, fixture.units, inputs.stack)
    counts = {}
    for name in fixture.landings:
        port = region([fixture.endpoints['MACRO', name, name, M2]])
        lower = region(wires.get((name, M2), []))
        upper = region(wires.get((name, M3), []))
        cuts = set(wires.get((name, CUT), []))
        width = int(inputs.value('cut_size', CUT))
        assert cuts, f'{name}: no {CUT} access'
        for cut in cuts:
            left, bottom, right, top = cut
            actual = region([cut])
            assert right-left == top-bottom == width, f'{name}: wrong {CUT} size'
            assert (actual - (lower & upper & port)).is_empty(), (
                f'{name}: {CUT} does not overlap both enclosures inside the {M2} port')
        counts[name] = len(cuts)
    return counts


def verify_clearance(routes, fixture, physical, abstract):
    """Verify the persisted route geometry against abstract and drawn obstacles."""
    import klayout.db as db

    ports = region(box for (kind, _, _, layer), box in fixture.endpoints.items()
                   if kind == 'MACRO' and layer == M2)
    transform = db.Trans(*fixture.origin)
    for layer, route in routes.items():
        if layer not in physical.occupied:
            continue
        blocked = region(shifted(b, *fixture.origin)
                         for b in abstract.obstructions.get(layer, ()))
        drawn = physical.occupied[layer].transformed(transform)
        if layer == M2:
            drawn -= ports
        assert (blocked ^ drawn).is_empty(), f'{layer}: LEF OBS differs from GDS'
        hit = route & drawn
        assert hit.is_empty(), f'{layer}: route intersects drawn obstruction ({hit.area()} DBU²)'


def verify_through(wires, fixture, inputs, physical):
    import klayout.db as db

    boundary = region([fixture.boundary])
    through = {layer: region(boxes) for (net, layer), boxes in wires.items() if net == THROUGH}
    assert through and all((shapes & boundary).is_empty() for shapes in through.values()), (
        'through: route did not go around the comparator boundary')
    x, low, high = fixture.probe
    half = int(inputs.value('width', M2)) // 2
    direct = region([(x-half, low, x+half, high)])
    assert not (direct & physical.occupied[M2].transformed(db.Trans(*fixture.origin))).is_empty(), (
        'through: the direct path must cross drawn comparator metal')
    return len(wires[THROUGH, CUT])


def layer_index(layout, inputs, layer, purpose):
    row = inputs.layers[layer]
    return layout.layer(row['gds_layer'], row['purposes'][purpose])


def merge(path, master, fixture, wires, inputs):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(master))
    macro = layout.top_cell()
    top = layout.create_cell('comparator_access')
    top.insert(db.CellInstArray(macro.cell_index(), db.Trans(*fixture.origin)))
    for (_, layer), boxes in wires.items():
        shapes = top.shapes(layer_index(layout, inputs, layer, 'drawing'))
        for bounds in boxes:
            shapes.insert(db.Box(*bounds))
    for (kind, _, name, layer), bounds in fixture.endpoints.items():
        if kind == 'TOP':
            box = db.Box(*bounds)
            top.shapes(layer_index(layout, inputs, layer, 'drawing')).insert(box)
            top.shapes(layer_index(layout, inputs, layer, 'label')).insert(
                db.Text(name, db.Trans(box.center().x, box.center().y)))
    layout.write(str(path))


def gds_route_regions(path, fixture, wires, inputs, physical):
    """Read back the written top-level route and verify the macro placement."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    top = layout.top_cell()
    macro, = top.each_inst()
    assert layout.dbu == 1 / fixture.units and macro.cell.name == 'COMPARATOR'
    assert macro.trans == db.Trans(*fixture.origin), 'Merged GDS changed the macro transform'
    assert macro.bbox() == db.Box(*fixture.boundary), 'Merged GDS changed the macro boundary'
    for layer, source in physical.occupied.items():
        actual = db.Region(macro.cell.begin_shapes_rec(layer_index(layout, inputs, layer, 'drawing')))
        if 'fill' in inputs.layers[layer]['purposes']:
            actual |= db.Region(macro.cell.begin_shapes_rec(layer_index(layout, inputs, layer, 'fill')))
        assert (actual ^ source).is_empty(), f'Merged GDS changed comparator geometry on {layer}'

    results, expected = {}, defaultdict(list)
    for (_, layer), boxes in wires.items():
        expected[layer].extend(boxes)
    for (kind, _, _, layer), box in fixture.endpoints.items():
        if kind == 'TOP':
            expected[layer].append(box)
    # Include unused routing layers and cuts, including the contact layer.
    layers = [row.get('via_layer', row.get('layer')) for row in inputs.stack
              if 'via_layer' in row or row.get('layer', '').startswith('metal')]
    assert expected.keys() <= set(layers), 'OpenROAD used a layer outside the routing stack'
    for layer in layers:
        actual = db.Region(top.shapes(layer_index(layout, inputs, layer, 'drawing')))
        assert (actual ^ region(expected.get(layer, ()))).is_empty(), (
            f'Merged GDS changed the {layer} route')
        if 'fill' in inputs.layers[layer]['purposes']:
            fill = db.Region(top.shapes(layer_index(layout, inputs, layer, 'fill')))
            assert fill.is_empty(), f'Merged GDS added top-level {layer} fill'
        results[layer] = actual
    return layout, top, results


def verify_gds(path, fixture, wires, inputs, physical, abstract):
    import klayout.db as db

    from generators.sram.lef import extract_wiring, metal_vias

    layout, top, route_layers = gds_route_regions(path, fixture, wires, inputs, physical)
    verify_clearance(route_layers, fixture, physical, abstract)
    layer_names = route_layers.keys() | physical.occupied.keys()
    layers = {layer: db.Region(top.begin_shapes_rec(layer_index(layout, inputs, layer, 'drawing')))
              for layer in layer_names}
    extractor = extract_wiring(top.name, layout.dbu, layers, metal_vias(inputs.stack))
    actual = defaultdict(list)
    for (kind, net, name, layer), bounds in fixture.endpoints.items():
        if kind == 'MACRO':
            point = db.Trans(*fixture.origin) * physical.points[name]
        else:
            point = db.Box(*bounds).center()
        labels = top.begin_shapes_rec(layer_index(layout, inputs, layer, 'label'))
        assert any(it.shape().is_text() and it.shape().text.string == name and
                   it.trans() * db.Point(it.shape().text.x, it.shape().text.y) == point for it in labels.each()), (
            f'{name}: missing label at its expected merged GDS endpoint')
        connection = extractor.probe_net(layers[layer], point)
        assert connection is not None and any(
            polygon.inside(point) for polygon in
            extractor.shapes_of_net(connection, layers[layer]).each()), (
                f'{name}: merged GDS endpoint has no {layer} conductor')
        actual[net].append(connection.cluster_id)
    for net, ids in actual.items():
        assert len(ids) == 2 and ids[0] == ids[1], f'{net}: merged GDS endpoints are disconnected'
    assert len({ids[0] for ids in actual.values()}) == len(actual), 'Merged GDS shorts fixture nets'


def require_routed(work, fixture, output):
    assert re.findall(r'^ROUTE (\d+) (\d+)$', output, re.M) == [('0', '1')], (
        f'{fixture.orientation}: incomplete route or detailed-route violations')
    assert not (work/'route.drc').read_text().strip(), 'OpenROAD reported DRC violations'
    x, y = fixture.location
    placed = [line.split() for line in (work/'routed.def').read_text().splitlines()
              if line.lstrip().startswith('- dut ')]
    assert placed == [f'- dut COMPARATOR + FIXED ( {x} {y} ) {fixture.orientation} ;'.split()], (
        'Routed DEF changed the fixed comparator placement')


def obstruct_probe(definition, fixture):
    """Replace just the through net's path with the obstructed straight track."""
    x, low, high = fixture.probe
    route = f'+ ROUTED {M2} ( {x} {low} 0 ) ( * {high} 0 ) ;'
    changed, count = re.subn(r'(?m)^( +- ' + THROUGH + r' [^\n]+\n) +\+ ROUTED [^;]+;',
                             lambda match: match[1] + '      ' + route, definition)
    assert count == 1, 'Expected one routed through net in the DEF'
    return changed


def close_port(text, abstract, landing, grid, units):
    pin = PIN_TO_CLOSE
    center = landing[CUT].center()
    # Leave a small declared port inside the original conductor, off the
    # landing track and too small to admit the via enclosure.
    closed = (center.x, center.y-2*grid, center.x+grid, center.y-grid)
    old, = abstract.pins[pin].geometry[M2]
    left, bottom, right, top = old
    assert left <= closed[0] < closed[2] <= right and bottom <= closed[1] < closed[3] <= top
    line = rectangle_line(old, units)
    match = re.search(rf'(?ms)^  PIN {pin}\n.*?^  END {pin}\n', text)
    assert match is not None and match[0].splitlines().count(line) == 1
    return (text[:match.start()] + match[0].replace(line, rectangle_line(closed, units))
            + text[match.end():])
