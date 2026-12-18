# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check persisted IO geometry, routing obstructions, physical nets and CDL ports."""
from collections import Counter, defaultdict
from fractions import Fraction
import re

from env.check_tools import guarded_command
from generators.digital.flow.scripts import quote
from generators.digital.stdcells.junction import decimal
from generators.io.cells import SPECS
from generators.io.frame import CORE_SUPPLIES, Frame, RAIL_METAL, SUPPLIES
from generators.io.logic import LOGIC_PORTS
from generators.io.views import LIBRARY, USES, _wide_pin_access, cell_site, direction, wide_spacing_tiers, write_gds
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import subcircuits
from generators.klayout.release import kit_version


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


def metal_components(layout, cell, frame):
    """Join drawn metal regions through the cuts in the persisted layout."""
    import klayout.db as db

    name = cell.name
    stack = frame.inputs.stack
    metals = [row['layer'] for row in stack if row.get('layer', '').startswith('metal')]
    drawing = {}
    for layer in metals:
        region = db.Region()
        for shape in shapes(layout, cell, frame, layer):
            assert shape.is_box(), f'{name}: nonrectangular drawn metal'
            region.insert(shape.box)
        drawing[layer] = region.merged()
    regions = {layer: list(region.each()) for layer, region in drawing.items()}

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
    return drawing, regions, component, root


def gds_geometry(path, name, frame, *, internal_labels=(), selected=None):
    """Derive the selected release's pin and obstruction geometry from GDS."""
    import klayout.db as db

    layout, cell = read_gds(path, name, frame)
    drawing, regions, component, root = metal_components(layout, cell, frame)
    metals = drawing.keys()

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
    blocked = {}
    selected = kit_version(frame.inputs.root / 'tech') if selected is None else selected
    tiers = wide_spacing_tiers(frame.inputs) if selected >= (6, 0) else {}
    for layer in metals:
        access = defaultdict(list)
        for shape in shapes(layout, cell, frame, layer, 'pin'):
            assert shape.is_box(), f'{name}: nonrectangular pin'
            box = shape.box
            local = component(layer, box.center())
            assert (db.Region(box) - db.Region(regions[layer][local[1]])).is_empty(), (
                f'{name}: pin shape extends outside drawing')
            node = root(local)
            assert node in labels, f'{name}: pin shape disconnected from its label'
            access[labels[node]].append((box.left, box.bottom, box.right, box.top))
        layer_tiers = tiers.get(layer, ())
        rectangles = []
        if access and layer_tiers:
            for shape in shapes(layout, cell, frame, layer):
                box = shape.box
                rectangles.append((box.left, box.bottom, box.right, box.top))
        exposed = db.Region()
        for pin, boxes in access.items():
            if rectangles:
                boxes = _wide_pin_access(boxes, rectangles, layer_tiers)
            for bounds in boxes:
                pins[pin][(layer, *bounds)] += 1
                exposed.insert(db.Box(*bounds))
        blocked[name, layer] = drawing[layer] - exposed
    if name not in LOGIC_PORTS:
        assert pins.keys() == nets - set(internal_labels), f'{name}: label without pin geometry'
        assert set(internal_labels) <= nets, f'{name}: missing internal net label'
    return (cell.bbox().width(), cell.bbox().height()), dict(pins), blocked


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


# OpenROAD took up to 0.103 s to read a pad LEF, including the changed abstract.
PAD_GEOMETRY_HANG_SECONDS = 60


def openroad_geometry(path, out, tech):
    """Read the OpenDB sites, masters, pins and obstruction rectangles."""
    script = out / f'{path.stem}.tcl'
    script.write_text(f'read_lef -tech {quote(tech)}\nread_lef -library {quote(path)}\n' + r'''
puts "DBU [[[ord::get_db] getTech] getDbUnitsPerMicron]"
foreach lib [[ord::get_db] getLibs] {
    foreach site [$lib getSites] {
        puts "SITE [$site getName] [$site getClass] [$site getWidth] [$site getHeight]"
    }
    foreach master [$lib getMasters] {
        set name [$master getName]
        set site [$master getSite]
        if {$site eq "NULL"} {set site -} else {set site [$site getName]}
        puts "MASTER $name [$master getType] [$master getWidth] [$master getHeight] $site"
        foreach box [$master getObstructions] {
            set layer [[$box getTechLayer] getName]
            puts "OBS $name $layer [$box xMin] [$box yMin] [$box xMax] [$box yMax]"
        }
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
    result = guarded_command([executable('openroad'), '-threads', '1', '-exit', script],
                             out/f'{path.stem}-road.log', cwd=out, timeout=PAD_GEOMETRY_HANG_SECONDS)
    lines = result.stdout.splitlines()
    assert lines.count('IO_LEF_COMPLETE') == 1, 'OpenROAD LEF read did not finish'
    assert not re.search(r'\b(error|warning|failed)\b', result.stdout+result.stderr, re.I), (
        'OpenROAD reported a LEF diagnostic')
    records = Counter(line for line in lines
                      if line.startswith(('DBU ', 'SITE ', 'MASTER ', 'PIN ', 'RECT ')))
    obstructions = defaultdict(list)
    for line in lines:
        if line.startswith('OBS '):
            _, name, layer, x1, y1, x2, y2 = line.split()
            obstructions[name, layer].append(tuple(map(int, (x1, y1, x2, y2))))
    return records, obstructions


def expected_geometry(cells, frame, *, specs=SPECS, uses=USES):
    sites = {site for name in cells if (site := cell_site(name)) is not None}
    records = Counter({f'SITE {site} PAD {frame.pitch} {frame.pitch}': 1 for site in sites})
    records[f'DBU {1000 / frame.inputs.dbu_nm}'] = 1
    for name, ((width, height), pins) in cells.items():
        site = cell_site(name)
        kind = f'PAD_{specs[name][1]}' if site else 'BLOCK'
        records[f'MASTER {name} {kind} {width} {height} {site or "-"}'] += 1
        for pin, boxes in pins.items():
            records[f'PIN {name} {pin} {uses.get(pin, "SIGNAL")} {direction(name, pin)}'] += 1
            for (layer, *values), count in boxes.items():
                coords = ' '.join(map(str, values))
                records[f'RECT {name} {pin} {layer} {coords}'] += count
    return records


def compare_geometry(actual, expected):
    assert actual == expected, (f'LEF geometry mismatch. Missing {list((expected-actual).elements())}. '
                                f'Unexpected {list((actual-expected).elements())}.')


def _lef_tokens(text):
    """Scan once, keeping quoted strings intact and dropping comments."""
    cursor = 0
    while cursor < len(text):
        start = cursor
        char = text[cursor]
        cursor += 1
        if char.isspace():
            continue
        if char == '#':
            while cursor < len(text) and text[cursor] not in '\r\n':
                cursor += 1
            continue
        if char == '"':
            while cursor < len(text):
                char = text[cursor]
                cursor += 1
                if char == '"':
                    break
                if char == '\\':
                    cursor += 1
            else:
                raise AssertionError('Unterminated quoted string in LEF')
        elif char != ';':
            while cursor < len(text) and not text[cursor].isspace() and text[cursor] not in ';"':
                cursor += 1
        yield text[start:cursor]


def _skip_lef_section(tokens, name, *, nondefault=False):
    for word in tokens:
        keyword = word.upper()
        if keyword == 'END':
            if next(tokens, '').upper() == name.upper():
                return
            break
        if nondefault and keyword in ('LAYER', 'VIA', 'SPACING'):
            child = keyword if keyword == 'SPACING' else next(tokens, '')
            _skip_lef_section(tokens, child)
        elif not any(field == ';' for field in tokens):
            break
    raise AssertionError(f'Missing END {name} in LEF')


def reject_polygon_obstructions(text):
    """Check shape keywords that OpenDB's rectangle view can hide."""
    tokens = _lef_tokens(text)
    master = pin = block = layer = None
    for word in tokens:
        keyword = word.upper()
        if master is None:
            if keyword == 'MACRO':
                master = next(tokens, None)
            elif keyword in ('PROPERTYDEFINITIONS', 'SPACING', 'UNITS'):
                _skip_lef_section(tokens, keyword)
            elif keyword in ('LAYER', 'SITE', 'VIA', 'VIARULE'):
                _skip_lef_section(tokens, next(tokens, ''))
            elif keyword == 'NONDEFAULTRULE':
                _skip_lef_section(tokens, next(tokens, ''), nondefault=True)
            elif keyword == 'BEGINEXT':
                if not any(field.upper() == 'ENDEXT' for field in tokens):
                    raise AssertionError('Missing ENDEXT in LEF')
            elif keyword == 'END':
                next(tokens, None)
            elif keyword != ';':
                for field in tokens:
                    if field == ';':
                        break
            continue
        if keyword == 'END':
            if block is not None:
                block = None
            else:
                name = next(tokens, None)
                if pin is not None:
                    if name == pin:
                        pin = None
                elif name == master:
                    master = None
        elif block is None and keyword == 'PIN':
            pin = next(tokens, None)
        elif block is None and keyword in ('OBS', 'PORT', 'DENSITY'):
            block = keyword
            layer = None
        else:
            if block in ('OBS', 'PORT'):
                if keyword in ('POLYGON', 'PATH', 'VIA'):
                    location = f'{master} {layer}' if layer else master
                    scope = 'obstruction' if block == 'OBS' else 'port geometry'
                    raise AssertionError(f'{location}: unsupported LEF {keyword} {scope}')
                if keyword == 'LAYER':
                    layer = next(tokens, None)
            for field in tokens:
                if field == ';':
                    break


def compare_obstructions(actual, expected, *, lef_text):
    """Compare occupied area by master and layer in integer database units."""
    reject_polygon_obstructions(lef_text)
    import klayout.db as db

    for key in sorted(actual.keys() | expected.keys()):
        name, layer = key
        blocked = db.Region([db.Box(*coords) for coords in actual.get(key, ())])
        drawn = expected.get(key, db.Region())
        missing = drawn - blocked
        unexpected = blocked - drawn
        assert missing.is_empty() and unexpected.is_empty(), (
            f'{name} {layer}: LEF blocked-area mismatch '
            f'(missing {missing.area()} DBU^2, unexpected {unexpected.area()} DBU^2)')


def moved_pin(text, frame):
    before, start, ana = text.partition('  PIN ANA\n')
    prefix, layer, after = ana.partition('      LAYER metal1 ;\n')
    rect, _, tail = after.partition('\n')
    tag, x1, y1, x2, y2, end = rect.split()
    assert start and layer and tag == 'RECT' and end == ';'
    step = frame.inputs.grid * frame.inputs.dbu_nm / 1000
    left, right = (decimal(Fraction(x)+step) for x in (x1, x2))
    return before+start+prefix+layer+f'      RECT {left} {y1} {right} {y2} ;\n'+tail


def without_ana_obstructions(text):
    before, macro, tail = text.partition('MACRO IO_ANA\n')
    ana, end, after = tail.partition('END IO_ANA\n')
    ana, removed = re.subn(r'^  OBS\n.*?^  END\n', '', ana, flags=re.M | re.S)
    assert macro and end and removed == 1, 'Expected one IO_ANA obstruction block'
    return before + macro + ana + end + after


def check_views(out, library, tech):
    import klayout.db as db

    frame = Frame()
    selected = kit_version(library.parent.parent / 'tech')
    layout = db.Layout()
    layout.read(str(tech))
    combined = library / 'lef' / f'{LIBRARY}.lef'
    layout.read(str(combined))
    masters = {c.name: c for c in layout.top_cells()}
    assert set(masters) == SPECS.keys(), 'KLayout LEF master inventory mismatch'
    combined_cdl, ignored = subcircuits((library/'cdl'/f'{LIBRARY}.cdl').read_text())
    assert not ignored and set(combined_cdl) == {name.lower() for name in SPECS}, (
        'Combined CDL master inventory mismatch')
    cells, blocked = {}, {}
    lef_scale = Fraction(str(layout.dbu)) * 1000 / frame.inputs.dbu_nm
    for name, (sites, _, pad) in SPECS.items():
        size, pins, cell_blocked = gds_geometry(library/'gds'/f'{name}.gds', name, frame, selected=selected)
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
        blocked.update(cell_blocked)
        expected = expected_geometry({name: cells[name]}, frame)
        path = library/'lef'/f'{name}.lef'
        actual, obstructions = openroad_geometry(path, out, tech)
        compare_obstructions(obstructions, cell_blocked, lef_text=path.read_text())
        compare_geometry(actual, expected)
    expected = expected_geometry(cells, frame)
    combined_text = combined.read_text()
    actual, obstructions = openroad_geometry(combined, out, tech)
    compare_obstructions(obstructions, blocked, lef_text=combined_text)
    compare_geometry(actual, expected)
    mutant = out / 'moved-pin.lef'
    mutant.write_text(moved_pin(combined_text, frame))
    moved, _ = openroad_geometry(mutant, out, tech)
    try:
        compare_geometry(moved, expected)
    except AssertionError as exc:
        changed = list((expected-moved).elements()) + list((moved-expected).elements())
        assert len(changed) == 2 and all(r.startswith('RECT IO_ANA ANA metal1 ') for r in changed), str(exc)
    else:
        raise AssertionError('Moved LEF pin escaped the geometry comparison')
    mutant = out / 'missing-obstructions.lef'
    without_obstructions = without_ana_obstructions(combined_text)
    mutant.write_text(without_obstructions)
    unchanged, unblocked = openroad_geometry(mutant, out, tech)
    compare_geometry(unchanged, expected)
    try:
        compare_obstructions(unblocked, blocked, lef_text=without_obstructions)
    except AssertionError as exc:
        assert re.match(r'IO_ANA metal\d+: LEF blocked-area mismatch', str(exc)), str(exc)
    else:
        raise AssertionError('Missing LEF obstructions escaped the blocked-area comparison')
    return len(cells)
