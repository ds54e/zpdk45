# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare persisted IO pin geometry, physical nets, abstracts and CDL ports."""
from collections import Counter, defaultdict
from fractions import Fraction
import re

from checks.common import command
from generators.digital.flow.scripts import quote
from generators.digital.stdcells.junction import decimal
from generators.io.cells import SPECS
from generators.io.frame import CORE_SUPPLIES, Frame, RAIL_METAL, SUPPLIES
from generators.io.logic import LOGIC_PORTS
from generators.io.views import LIBRARY, USES, cell_site, direction, write_gds
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import subcircuits


def check_installed_gds(out, library, cells):
    """Require the deterministic installed layouts to match the placement inputs."""
    for name, cell in cells.items():
        installed = library/'gds'/f'{name}.gds'
        generated = out/f'{name}-generated.gds'
        write_gds(cell, generated)
        assert installed.read_bytes() == generated.read_bytes(), (
            f'{name}: installed GDS differs from the generated cell')


def read_gds(path, name, frame):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    cell, = layout.top_cells()
    assert cell.name == name and cell.child_cells() == 0, f'{name}: wrong GDS top'
    assert Fraction(str(layout.dbu)) * 1000 == frame.inputs.dbu_nm, 'GDS database unit mismatch'
    bbox = cell.bbox()
    assert bbox.left == bbox.bottom == 0, f'{name}: GDS origin mismatch'
    return layout, cell


def shapes(layout, cell, frame, layer, purpose='drawing'):
    info = frame.inputs.layers[layer]
    index = layout.find_layer(info['gds_layer'], info['purposes'][purpose])
    return () if index is None else cell.shapes(index).each()


def gds_pins(path, name, frame):
    import klayout.db as db

    layout, cell = read_gds(path, name, frame)
    stack = frame.inputs.stack
    metals = [row['layer'] for row in stack if row.get('layer', '').startswith('metal')]
    regions = {}
    for layer in metals:
        region = db.Region()
        for shape in shapes(layout, cell, frame, layer):
            assert shape.is_box(), f'{name}: nonrectangular drawn metal'
            region.insert(shape.box)
        regions[layer] = list(region.merged().each())

    def component(layer, point):
        found = [i for i, polygon in enumerate(regions[layer]) if polygon.inside(point)]
        assert len(found) == 1, f'{name}: contact or pin outside {layer} drawing'
        return layer, found[0]

    parents = {(layer, i): (layer, i) for layer in metals for i in range(len(regions[layer]))}

    def root(node):
        while parents[node] != node:
            node = parents[node]
        return node

    for lower, cut, upper in zip(stack, stack[1:], stack[2:]):
        if lower.get('layer') not in metals or upper.get('layer') not in metals:
            continue
        for shape in shapes(layout, cell, frame, cut['via_layer']):
            assert shape.is_box(), f'{name}: nonrectangular via'
            point = shape.box.center()
            a = root(component(lower['layer'], point))
            b = root(component(upper['layer'], point))
            parents[b] = a

    labels, nets = {}, set()
    for layer in metals:
        for shape in shapes(layout, cell, frame, layer, 'label'):
            assert shape.is_text(), f'{name}: expected an electrical label'
            label = shape.text
            node = root(component(layer, db.Point(label.x, label.y)))
            assert node not in labels and label.string not in nets, f'{name}: short or duplicate pin'
            labels[node] = label.string
            nets.add(label.string)

    pins = defaultdict(Counter)
    for layer in metals:
        for shape in shapes(layout, cell, frame, layer, 'pin'):
            assert shape.is_box(), f'{name}: nonrectangular pin'
            box = shape.box
            local = component(layer, box.center())
            assert (db.Region(box) - db.Region(regions[layer][local[1]])).is_empty(), (
                f'{name}: pin shape extends outside drawing')
            node = root(local)
            assert node in labels, f'{name}: pin shape disconnected from its label'
            pins[labels[node]][(layer, box.left, box.bottom, box.right, box.top)] += 1
    if name not in LOGIC_PORTS:
        assert pins.keys() == nets, f'{name}: label without pin geometry'
    return (cell.bbox().width(), cell.bbox().height()), dict(pins)


def rail_paths(path, name, frame):
    """Read metal3 polygons reached by the labels at the rail endpoints."""
    import klayout.db as db

    layout, cell = read_gds(path, name, frame)
    region = db.Region()
    for shape in shapes(layout, cell, frame, RAIL_METAL):
        region.insert(shape.box)
    polygons = list(region.merged().each())
    paths = {}
    for shape in shapes(layout, cell, frame, RAIL_METAL, 'label'):
        label = shape.text
        index, = (j for j, polygon in enumerate(polygons)
                  if polygon.inside(db.Point(label.x, label.y)))
        paths[label.string] = index, polygons[index].holes()
    return paths


def openroad_geometry(path, out, tech):
    """Read LEF into OpenDB and list the resulting sites, masters and pins."""
    script = out / f'{path.stem}.tcl'
    script.write_text(f'read_lef -tech {quote(tech)}\nread_lef -library {quote(path)}\n' + r'''
foreach lib [[ord::get_db] getLibs] {
    foreach site [$lib getSites] {
        puts "SITE [$site getName] [$site getClass] [$site getWidth] [$site getHeight]"
    }
    foreach master [$lib getMasters] {
        set name [$master getName]
        set site [[$master getSite] getName]
        puts "MASTER $name [$master getType] [$master getWidth] [$master getHeight] $site"
        foreach pin [$master getMTerms] {
            set port [$pin getName]
            puts "PIN $name $port [$pin getSigType] [$pin getIoType]"
            foreach access [$pin getMPins] {
                foreach box [$access getGeometry] {
                    set layer [[$box getTechLayer] getName]
                    puts "RECT $name $port $layer [$box xMin] [$box yMin] [$box xMax] [$box yMax]"
                }
            }
        }
    }
}
puts IO_LEF_COMPLETE
exit
''')
    result = command([executable('openroad'), '-threads', '1', '-exit', script],
                     out / f'{path.stem}-road.log', cwd=out, timeout=30)
    lines = result.stdout.splitlines()
    assert lines.count('IO_LEF_COMPLETE') == 1, 'OpenROAD LEF read did not finish'
    assert not re.search(r'\b(error|warning|failed)\b', result.stdout+result.stderr, re.I), (
        'OpenROAD reported a LEF diagnostic')
    return Counter(line for line in lines if line.startswith(('SITE ', 'MASTER ', 'PIN ', 'RECT ')))


def expected_geometry(cells, frame):
    sites = {cell_site(name) for name in cells}
    records = Counter({f'SITE {site} PAD {frame.pitch} {frame.pitch}': 1 for site in sites})
    for name, ((width, height), pins) in cells.items():
        records[f'MASTER {name} PAD_{SPECS[name][1]} {width} {height} {cell_site(name)}'] += 1
        for pin, boxes in pins.items():
            records[f'PIN {name} {pin} {USES.get(pin, "SIGNAL")} {direction(name, pin)}'] += 1
            for (layer, *values), count in boxes.items():
                coords = ' '.join(map(str, values))
                records[f'RECT {name} {pin} {layer} {coords}'] += count
    return records


def compare_geometry(actual, expected):
    assert actual == expected, (f'LEF geometry mismatch. Missing {list((expected-actual).elements())}. '
                                f'Unexpected {list((actual-expected).elements())}.')


def moved_pin(text, frame):
    before, start, ana = text.partition('  PIN ANA\n')
    prefix, layer, after = ana.partition('      LAYER metal1 ;\n')
    rect, _, tail = after.partition('\n')
    tag, x1, y1, x2, y2, end = rect.split()
    assert start and layer and tag == 'RECT' and end == ';'
    step = frame.inputs.grid * frame.inputs.dbu_nm / 1000
    left, right = (decimal(Fraction(x)+step) for x in (x1, x2))
    return before+start+prefix+layer+f'      RECT {left} {y1} {right} {y2} ;\n'+tail


def check_views(out, library, tech):
    import klayout.db as db

    frame = Frame()
    layout = db.Layout()
    layout.read(str(tech))
    combined = library / 'lef' / f'{LIBRARY}.lef'
    layout.read(str(combined))
    masters = {c.name: c for c in layout.top_cells()}
    assert set(masters) == SPECS.keys(), 'KLayout LEF master inventory mismatch'
    combined_cdl, ignored = subcircuits((library/'cdl'/f'{LIBRARY}.cdl').read_text())
    assert not ignored and set(combined_cdl) == {name.lower() for name in SPECS}, (
        'Combined CDL master inventory mismatch')
    cells = {}
    lef_scale = Fraction(str(layout.dbu)) * 1000 / frame.inputs.dbu_nm
    for name, (sites, _, pad) in SPECS.items():
        size, pins = gds_pins(library/'gds'/f'{name}.gds', name, frame)
        assert size == (sites*frame.pitch, frame.pitch), f'{name}: GDS size mismatch'
        extra = (pad,) if pad == 'ANA' or pad in CORE_SUPPLIES else LOGIC_PORTS.get(name, ())
        pin_names = [*SUPPLIES, *extra]
        assert pins.keys() == set(pin_names), f'{name}: GDS pin names mismatch'
        bounds = masters[name].bbox()
        assert (bounds.left, bounds.bottom) == (0, 0), f'{name}: KLayout LEF origin mismatch'
        assert (bounds.width()*lef_scale, bounds.height()*lef_scale) == size, (
            f'{name}: KLayout LEF size mismatch')
        cdl, ignored = subcircuits((library/'cdl'/f'{name}.cdl').read_text())
        assert not ignored and set(cdl) == {name.lower()}, f'{name}: CDL inventory mismatch'
        assert cdl[name.lower()] == combined_cdl[name.lower()], f'{name}: CDL views disagree'
        assert cdl[name.lower()][1] == pin_names, f'{name}: CDL/GDS pin mismatch'
        cells[name] = size, pins
        expected = expected_geometry({name: cells[name]}, frame)
        compare_geometry(openroad_geometry(library/'lef'/f'{name}.lef', out, tech), expected)
    expected = expected_geometry(cells, frame)
    compare_geometry(openroad_geometry(combined, out, tech), expected)
    mutant = out / 'moved-pin.lef'
    mutant.write_text(moved_pin(combined.read_text(), frame))
    moved = openroad_geometry(mutant, out, tech)
    try:
        compare_geometry(moved, expected)
    except AssertionError as exc:
        changed = list((expected-moved).elements()) + list((moved-expected).elements())
        assert len(changed) == 2 and all(r.startswith('RECT IO_ANA ANA metal1 ') for r in changed), str(exc)
    else:
        raise AssertionError('Moved LEF pin escaped the geometry comparison')
    return len(cells)
