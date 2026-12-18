# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify saved Manhattan route masks and terminal access geometry."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import re

from .spef import Inventory, LogicalNet, Terminal
from generators.digital.flow.physical import same_master
from generators.digital.platform.choices import ROUTE_VIA_PREFIX

DIRECTIONS = {'INPUT': 'I', 'OUTPUT': 'O', 'INOUT': 'B'}
KINDS = {'SIGNAL': 'signal', 'CLOCK': 'clock', 'POWER': 'pg', 'GROUND': 'pg'}
# The standard-cell route uses metal4 only for its power grid. The macro
# route reaches metal8 to route around the block and its obstructions.
SIGNAL_LAYERS = frozenset(('metal1', 'metal2', 'metal3', 'via1', 'via2'))
SUPPLY_LAYERS = SIGNAL_LAYERS | {'metal4', 'via3'}
MACRO_SIGNAL_LAYERS = SUPPLY_LAYERS | {f'metal{n}' for n in range(5, 9)} | {f'via{n}' for n in range(4, 8)}
ESCAPED = r'\\[^\s(),;]+\s+'
ATOM = rf'(?:[A-Za-z_$][\w.$+-]*|{ESCAPED})'
SIMPLE_IDENTIFIER = r'[A-Za-z_][A-Za-z0-9_$]*'
PORT = rf'(?:({SIMPLE_IDENTIFIER})(?:\[(\d+)\])?\s*|({ESCAPED})(?:\[(\d+)\]\s*)?)'
VERILOG_KEYWORDS = frozenset('''
always and assign automatic begin buf bufif0 bufif1 case casex casez cell cmos config deassign default defparam design
disable edge else end endcase endconfig endfunction endgenerate endmodule endprimitive endspecify endtable endtask
event for force forever fork function generate genvar highz0 highz1 if ifnone incdir include initial inout input
instance integer join large liblist library localparam macromodule medium module nand negedge nmos nor noshowcancelled
not notif0 notif1 or output parameter pmos posedge primitive pull0 pull1 pulldown pullup pulsestyle_onevent
pulsestyle_ondetect rcmos real realtime reg release repeat rnmos rpmos rtran rtranif0 rtranif1 scalared showcancelled
signed small specify specparam strong0 strong1 supply0 supply1 table task time tran tranif0 tranif1 tri tri0 tri1
triand trior trireg unsigned use uwire vectored wait wand weak0 weak1 while wire wor xnor xor
'''.split())


@dataclass
class Net:
    kind: str
    pins: dict = field(default_factory=dict)
    masks: list = field(default_factory=list)
    vias: list = field(default_factory=list)


@dataclass(frozen=True)
class Route:
    top: str
    units: int
    instances: dict
    nets: dict


def read_odb_geometry(text):
    first, *body, last = text.splitlines()
    tag, top, unit = first.split('\t')
    if tag != 'BLOCK' or last != 'END' or int(unit) < 1:
        raise ValueError('Incomplete OpenDB geometry')
    route = Route(top, int(unit), {}, {})
    net = access = via = None
    for line in body:
        tag, *values = line.split('\t')
        if tag == 'INST':
            name, master, orient, x, y = values
            if name in route.instances or net is not None:
                raise ValueError(f'Unexpected instance {name}')
            route.instances[name] = master, orient, int(x), int(y)
        elif tag == 'NET':
            name, kind = values
            if name in route.nets or kind not in KINDS:
                raise ValueError(f'Unsupported or duplicate net {name}')
            net = route.nets[name] = Net(KINDS[kind])
            access = via = None
        elif tag == 'PIN' and net is not None:
            instance, pin, direction = values
            endpoint = f'{instance}/{pin}' if instance else pin
            if endpoint in net.pins or direction not in DIRECTIONS:
                raise ValueError(f'Unsupported or duplicate terminal {endpoint}')
            access = []
            net.pins[endpoint] = DIRECTIONS[direction], access
            via = None
        elif tag == 'VIA' and net is not None:
            name, x, y = values
            via = []
            net.vias.append((name, int(x), int(y), via))
            access = None
        elif tag in ('METAL', 'ACCESS', 'VBOX') and net is not None:
            layer, *coords = values
            x0, y0, x1, y1 = map(int, coords)
            if x0 >= x1 or y0 >= y1:
                raise ValueError('Nonpositive OpenDB mask rectangle')
            target = {'METAL': net.masks, 'ACCESS': access, 'VBOX': via}[tag]
            if target is None:
                raise ValueError(f'Orphan OpenDB {tag}')
            target.append((layer, x0, y0, x1, y1))
            if tag == 'METAL':
                access = via = None
        else:
            raise ValueError(f'Unexpected OpenDB geometry row {tag}')
    return route


def lef_ports(text):
    """Read the directions and uses from the installed LEF."""
    cells = {}
    for macro in re.finditer(r'(?ms)^MACRO (\w+)\n(.*?)^END \1\s*$', text):
        name, body = macro.groups()
        pins = {}
        for pin in re.finditer(r'(?ms)^  PIN (\w+(?:\[\d+\])?)\n(.*?)^  END \1\s*$', body):
            terminal, rules = pin.groups()
            direction = re.search(r'^    DIRECTION (INPUT|OUTPUT|INOUT)\b[^;]*;', rules, re.M)
            use = re.search(r'^    USE (SIGNAL|CLOCK|POWER|GROUND)\s*;', rules, re.M)
            if terminal in pins or not direction or not use:
                raise ValueError(f'Unsupported LEF terminal {name}/{terminal}')
            pins[terminal] = DIRECTIONS[direction[1]], use[1]
        if name in cells or not pins or body.count('\n  PIN ') != len(pins) - body.startswith('  PIN '):
            raise ValueError(f'Incomplete LEF terminal inventory on {name}')
        cells[name] = pins
    if not cells:
        raise ValueError('Missing LEF pin inventory')
    return cells


def _connections(body, expected):
    for entry in re.split(r',\s*(?=\.)', body) if body.strip() else ():
        mapping = re.fullmatch(r'\s*\.(\w+)\s*\((.*?)\)\s*', entry, re.S)
        if not mapping:
            raise ValueError(f'Unsupported routed Verilog connection {entry!r}')
        pin, value = mapping.groups()
        value = value.lstrip()
        if value.startswith('{') and value.rstrip().endswith('}'):
            values = value.rstrip()[1:-1].split(',')
            pins = [f'{pin}[{index}]' for index in reversed(range(len(values)))]
        else:
            pins, values = [pin], [value]
        for bit, net in zip(pins, values, strict=True):
            connection = re.fullmatch(rf'\s*{PORT}', net)
            if bit not in expected or not connection or connection[1] in VERILOG_KEYWORDS:
                raise ValueError(f'Unsupported routed Verilog connection {entry!r}')
            name = connection[1] or connection[3].strip().removeprefix('\\')
            yield bit, (name, connection[2] or connection[4])


def _identifier(raw):
    identifier = re.fullmatch(rf'\s*(?:({SIMPLE_IDENTIFIER})\s*|{ESCAPED})', raw)
    if not identifier or identifier[1] in VERILOG_KEYWORDS:
        raise ValueError(f'Unsupported routed Verilog identifier {raw!r}')
    return raw.strip().removeprefix('\\')


def logical_inventory(text, masters, route, *, physical_only=None):
    """Read the flat structural Verilog written by OpenROAD independently of its wires."""
    module = re.fullmatch(r'\s*module\s+(\w+)\s*\(([^;]*)\);(.*)\bendmodule\s*', text, re.S)
    if module is None or module[1] != route.top:
        raise ValueError('Expected one matching routed Verilog module')
    header = set()
    for raw in module[2].split(',') if module[2].strip() else ():
        name = _identifier(raw)
        if name in header:
            raise ValueError(f'Duplicate routed Verilog port {raw!r}')
        header.add(name)
    # An escaped scalar and a bus bit can have the same OpenDB name.
    nets, instances, public, bases, declared = defaultdict(list), {}, set(), set(), {}
    flattened = set()
    bare_signals = set()
    module_body = module[3].rstrip()
    if module_body and not module_body.endswith(';'):
        raise ValueError('Missing routed Verilog statement terminator')
    for statement in module_body.rstrip(';').split(';'):
        statement = statement.lstrip()
        declaration = re.match(r'(input|output|inout|wire)\s+(?:\[(\d+):(\d+)\]\s+)?', statement)
        if declaration:
            direction, left, right = declaration.groups()
            for raw in statement[declaration.end():].split(','):
                name = _identifier(raw)
                names = {(name, None): name} if left is None else {
                    (name, str(i)): f'{name}[{i}]'
                    for i in range(min(int(left), int(right)), max(int(left), int(right)) + 1)}
                if name in bases or flattened.intersection(names.values()):
                    raise ValueError(f'Duplicate Verilog declaration {name}')
                bases.add(name)
                flattened.update(names.values())
                declared.update(names)
                if direction != 'wire':
                    public.add(name)
                    for net, terminal in names.items():
                        nets[net].append(Terminal(terminal, DIRECTIONS[direction.upper()]))
            continue
        instance = re.fullmatch(rf'(\w+)\s+({ATOM})\s*\((.*)\)', statement.rstrip(), re.S)
        if not instance:
            raise ValueError(f'Unsupported routed Verilog statement {statement!r}')
        master, raw, body = instance.groups()
        name = raw.strip().removeprefix('\\')
        if master not in masters or name in instances:
            raise ValueError(f'Unsupported routed Verilog instance {name}: {master}')
        instances[name] = master
        expected = masters[master]
        supplies = {pin for pin, (_, use) in expected.items() if use in ('POWER', 'GROUND')}
        actual = set()
        for pin, net in _connections(body, expected):
            if pin in actual or (pin in supplies and (net != (pin, None) or pin not in public)):
                raise ValueError(f'Duplicate or invalid routed Verilog connection on {name}/{pin}')
            actual.add(pin)
            if pin not in supplies and net[1] is None:
                bare_signals.add(net[0])
            nets[net].append(Terminal(f'{name}/{pin}', expected[pin][0], master))
        implicit = supplies - public
        if actual | implicit != expected.keys():
            raise ValueError(f'Missing Verilog terminal on {name}: {sorted(expected.keys() - actual - implicit)}')
        for pin in implicit:
            nets[pin, None].append(Terminal(f'{name}/{pin}', expected[pin][0], master))
    physical = {name: row[0] for name, row in route.instances.items()}
    taps = {name: master for name, master in physical.items() if master == physical_only}
    for name, master in taps.items():
        for pin, (direction, use) in masters[master].items():
            if use not in ('POWER', 'GROUND'):
                raise ValueError(f'Physical-only instance has a signal terminal: {name}/{pin}')
            nets[pin, None].append(Terminal(f'{name}/{pin}', direction, master))
    if header != public or instances.keys() & taps.keys() or instances | taps != physical:
        raise ValueError('Verilog top ports or instances differ from OpenDB')
    for name in sorted(bare_signals & bases):
        if (name, None) not in declared:
            raise ValueError(f'Unsupported bare routed Verilog vector {name}; select a bit')
    for supply in ('VDD', 'VSS'):
        net = supply, None
        if net not in nets or (net in declared and supply not in public):
            raise ValueError(f'Missing separate physical supply {supply}')
        if supply not in public:
            nets[net].append(Terminal(supply, 'B'))
            declared[net] = supply
    if undeclared := nets.keys() - declared.keys():
        raise ValueError(f'Undeclared routed Verilog net {min(undeclared, key=repr)!r}')
    nets = {declared[net]: terminals for net, terminals in nets.items()}
    if nets.keys() != route.nets.keys():
        raise ValueError(f'Verilog net inventory differs from OpenDB: {sorted(nets.keys() ^ route.nets.keys())}')
    result = {}
    for name, terminals in nets.items():
        physical = route.nets[name]
        if {t.name: t.direction for t in terminals} != {p: d for p, (d, _) in physical.pins.items()}:
            raise ValueError(f'Verilog endpoints differ from OpenDB on {name}')
        if (physical.kind == 'pg') != (name in ('VDD', 'VSS')):
            raise ValueError(f'Supply classification differs on {name}')
        result[name] = LogicalNet(physical.kind, tuple(sorted(terminals, key=lambda t: t.name)))
    return Inventory(route.top, result)


def mask_regions(records, db):
    result = defaultdict(db.Region)
    for layer, *rect in records:
        result[layer].insert(db.Box(*rect))
    return {layer: region.merged() for layer, region in result.items()}


def route_regions(route, tech, db, *, macro_route=False):
    """Check actual individual cuts before merging masks, keeping per-net identity."""
    signal_layers = MACRO_SIGNAL_LAYERS if macro_route else SIGNAL_LAYERS
    for name, net in route.nets.items():
        admitted = SUPPLY_LAYERS if net.kind == 'pg' else signal_layers
        records = list(net.masks)
        records.extend(box for terminal, (_, access) in net.pins.items() if '/' not in terminal for box in access)
        cuts = Counter()
        for via, x, y, boxes in net.vias:
            layers = {layer for layer, *_ in boxes}
            if not layers or not layers <= admitted:
                raise ValueError(f'Unqualified via on {name}: {via} {sorted(layers)}')
            cut_layers = [layer for layer in layers if tech['layers'][layer]['type'] == 'via']
            if len(cut_layers) != 1:
                raise ValueError(f'Expected one cut layer on {name}: {via}')
            cut, = cut_layers
            definition = tech['layers'][cut]
            if layers != {cut, definition['top'], definition['bottom']}:
                raise ValueError(f'Wrong via enclosures on {name}: {via}')
            masks = mask_regions(boxes, db)
            size = definition['cut_size_nm'] / tech['dbu_nm']
            for layer, *coords in boxes:
                if layer != cut:
                    continue
                box = db.Box(*coords)
                if box.width() != size or box.height() != size or any(
                    not (db.Region(box) - masks[side]).is_empty()
                    for side in (definition['top'], definition['bottom'])
                ):
                    raise ValueError(f'Invalid cut geometry on {name}: {via} at ({x}, {y})')
                cuts[(layer, *coords)] += 1
            records.extend(boxes)
        if max(cuts.values(), default=1) > 1:
            raise ValueError(f'Duplicate via cuts on {name}')
        for layer, *coords in records:
            if layer not in admitted or any(value * tech['dbu_nm'] % tech['grid_nm'] for value in coords):
                raise ValueError(f'Unqualified layer or off-grid mask on {name}: {layer} {coords}')
        yield name, mask_regions(records, db), Counter(layer for layer, *_ in cuts)


def cell_transform(db, orient, x, y):
    transforms = {f'R{angle}': (angle // 90, False) for angle in (0, 90, 180, 270)}
    transforms.update({'MX': (0, True), 'MY': (2, True),
                       'MXR90': (1, True), 'MYR90': (3, True)})
    if orient not in transforms:
        raise ValueError(f'Unsupported placement orientation {orient}')
    turns, mirror = transforms[orient]
    return db.Trans(turns, mirror, x, y)


def read_gds(path, route, layers, library, db, *, extra_gds=None, hierarchical=()):
    """Audit master transforms and layouts separately from the top route masks."""
    layout = db.Layout()
    layout.read(str(path))
    if (len(layout.top_cells()) != 1 or layout.top_cell().name != route.top
            or layout.dbu != 1 / route.units):
        raise ValueError('Merged GDS top or DBU differs from OpenDB')
    top = layout.top_cell()
    masters, vias = Counter(), []
    for inst in top.each_inst():
        if inst.is_regular_array() or inst.is_complex():
            raise ValueError('Unsupported GDS array or non-Manhattan transform')
        if inst.cell.name.startswith(ROUTE_VIA_PREFIX):
            if list(inst.cell.each_inst()):
                raise ValueError('Unexpected hierarchy in a route via')
            vias.append(inst)
        else:
            masters[inst.cell.name, str(inst.trans)] += 1
    expected = Counter((master, str(cell_transform(db, orient, x, y)))
                       for master, orient, x, y in route.instances.values())
    if masters != expected:
        raise ValueError('GDS master placements differ from OpenDB')
    cells = {}
    for master, _ in masters:
        if master in cells:
            continue
        saved = db.Layout()
        saved.read(str((extra_gds or {}).get(master, library / 'gds' / (master + '.gds'))))
        observed = layout.cell(master)
        if master in hierarchical:
            if not same_master(saved.top_cell(), observed):
                raise ValueError(f'Merged GDS changed installed master {master}')
            cells[master] = observed
            continue
        if saved.dbu != layout.dbu or list(observed.each_inst()):
            raise ValueError(f'Unsupported GDS master geometry {master}')
        declared = saved.top_cell()
        pairs = {(i.layer, i.datatype) for i in saved.layer_infos() + layout.layer_infos()}
        for layer, purpose in pairs:
            old, new = saved.find_layer(layer, purpose), layout.find_layer(layer, purpose)
            a = declared.shapes(old) if old is not None else None
            b = observed.shapes(new) if new is not None else None
            if (a is not None or b is not None) and (
                not ((db.Region(a) if a is not None else db.Region())
                        ^ (db.Region(b) if b is not None else db.Region())).is_empty()
                or texts(a) != texts(b)
            ):
                raise ValueError(f'Merged GDS changed installed master {master}')
        cells[master] = observed
    gds = {}
    drawing = {(row['gds_layer'], row['purposes']['drawing']): name for name, row in layers.items()}
    purposes = {(row['gds_layer'], value): purpose for row in layers.values()
                for purpose, value in row['purposes'].items()}
    for layer in layout.layer_indexes():
        info = layout.get_info(layer)
        key = info.layer, info.datatype
        masks = db.Region(top.shapes(layer))
        for via in vias:
            masks += db.Region(via.cell.shapes(layer)).transformed(via.trans)
        if not masks.is_empty():
            if key not in drawing:
                raise ValueError(f'Unexpected top-level GDS geometry on {key}')
            gds[drawing[key]] = masks.merged()
        if texts(top.shapes(layer)) and purposes.get(key) != 'label':
            raise ValueError(f'Unexpected top-level GDS text on {key}')
    return layout, top, cells, gds


def verify_cuts(layout, top, route, tech):
    """Verify the individual cuts as well as their merged mask."""
    vias = [inst for inst in top.each_inst() if inst.cell.name.startswith(ROUTE_VIA_PREFIX)]
    for name, data in tech['layers'].items():
        if data['type'] != 'via':
            continue
        expected = Counter(tuple(rect) for net in route.nets.values() for _, _, _, shapes in net.vias
                           for layer, *rect in shapes if layer == name)
        observed = Counter()
        index = layout.find_layer(*data['gds'])
        if index is not None:
            sources = [(top, None), *((inst.cell, inst.trans) for inst in vias)]
            for cell, transform in sources:
                for shape in cell.shapes(index).each():
                    if not shape.is_box():
                        raise ValueError(f'Nonrectangular cut in merged GDS on {name}')
                    box = shape.box
                    if transform is not None:
                        box = box.transformed(transform)
                    observed[box.left, box.bottom, box.right, box.top] += 1
        if observed != expected:
            raise ValueError(f'Individual OpenDB and merged GDS cuts differ on {name}')


def texts(shapes):
    return Counter((shape.text.string, shape.text.x, shape.text.y)
                   for shape in shapes.each() if shape.is_text()) if shapes is not None else Counter()


def verify_masks(gds, regions, db):
    expected = defaultdict(db.Region)
    for layers in regions.values():
        for layer, region in layers.items():
            expected[layer] += region
    for layer in (expected.keys() | gds.keys()):
        delta = expected[layer] ^ gds.get(layer, db.Region())
        if not delta.is_empty():
            raise ValueError(f'OpenDB and merged GDS masks differ on {layer}: {delta.area()} DBU squared')


def _shape_set(layout, cell, lp):
    index = layout.find_layer(*lp)
    return None if index is None else cell.shapes(index)


def verify_accesses(layout, top, cells, layers, route, regions, db, *, hierarchical=()):
    """Require each transformed LEF access to match its named GDS pin geometry."""
    access_layers = ('metal1', 'metal2')
    metal_and_labels = {}
    for master, cell in cells.items():
        if master in hierarchical:
            continue
        for layer in access_layers:
            spec = layers[layer]
            drawing, pins, labels = (_shape_set(layout, cell, (spec['gds_layer'], spec['purposes'][purpose]))
                                     for purpose in ('drawing', 'pin', 'label'))
            metal_and_labels[master, layer] = (
                db.Region(drawing).merged() if drawing is not None else db.Region(),
                db.Region(pins).merged() if pins is not None else db.Region(), texts(labels))
    public = defaultdict(Counter)
    for name, info in layers.items():
        if 'label' in info['purposes']:
            for key, count in texts(_shape_set(layout, top, (info['gds_layer'], info['purposes']['label']))).items():
                public[name][key] += count

    owned = defaultdict(dict)
    for name, net in route.nets.items():
        for terminal, (_, boxes) in net.pins.items():
            if not boxes:
                raise ValueError(f'Terminal has no saved access geometry: {terminal}')
            instance, sep, pin = terminal.rpartition('/')
            if not sep:
                for layer, x0, y0, x1, y1 in boxes:
                    key = pin, round((x0 + x1) / 2), round((y0 + y1) / 2)
                    if not public[layer][key]:
                        raise ValueError(f'Missing merged GDS port label at access: {terminal}')
                    public[layer][key] -= 1
                continue
            master, orient, x, y = route.instances[instance]
            transform = cell_transform(db, orient, x, y)
            if master in hierarchical:
                # The physical check verifies the SRAM abstract against named
                # conductors. Recheck its access markers in the merged drawing.
                for layer, area in mask_regions(boxes, db).items():
                    spec = layers[layer]
                    markers = _shape_set(layout, cells[master],
                                         (spec['gds_layer'], spec['purposes']['pin']))
                    if markers is None or not (area - db.Region(markers).transformed(transform)).is_empty():
                        raise ValueError(f'Missing merged macro access marker: {terminal}')
                continue
            access_masks = mask_regions(boxes, db)
            if len(access_masks) != 1 or not access_masks.keys() <= set(access_layers):
                raise ValueError(f'Transformed LEF and GDS access differ: {terminal}')
            (layer, access), = access_masks.items()
            drawing, markers, labels = metal_and_labels[master, layer]
            points = [db.Point(px, py) for (label, px, py), count in labels.items()
                      if label == pin for _ in range(count)]
            marked = [poly for poly in markers.each() if len(points) == 1 and poly.inside(points[0])]
            if len(marked) != 1:
                raise ValueError(f'Missing or ambiguous installed GDS pin: {terminal}')
            components = [p for p in drawing.each() if p.inside(points[0])]
            if len(components) != 1:
                raise ValueError(f'Ambiguous GDS pin component: {terminal}')
            conductor = db.Region(components[0]).transformed(transform)
            marker = db.Region(marked[0]).transformed(transform)
            # Metal2 pins and supply rails can expose the marked landing.
            # Metal1 signal pins expose the complete connected drawing shape.
            matches_marker = (layer == 'metal2' or net.kind == 'pg') and (access ^ marker).is_empty()
            matches_component = layer == 'metal1' and (access ^ conductor).is_empty()
            if not (matches_marker or matches_component) or not (marker - conductor).is_empty():
                raise ValueError(f'Transformed LEF and GDS access differ: {terminal}')
            owned[instance].setdefault((name, layer), db.Region()).insert(conductor)
    if not hierarchical and any(sum(counts.values()) for counts in public.values()):
        raise ValueError('Unmatched merged GDS top port labels')
    for instance, (master, orient, x, y) in route.instances.items():
        if master in hierarchical:
            continue
        transform = cell_transform(db, orient, x, y)
        for layer in access_layers:
            drawing = metal_and_labels[master, layer][0].transformed(transform).merged()
            for name, masks in regions.items():
                if layer in masks:
                    foreign = drawing - owned[instance].get((name, layer), db.Region())
                    if not masks[layer].interacting(foreign).is_empty():
                        raise ValueError(f'Route {name} contacts unowned master metal on {instance} ({layer})')


def _components(regions, tech, db):
    """Return native conductive components, before contracting pin equivalences."""
    graph = db.LayoutToNetlist('Routed mask continuity', tech['dbu_nm'] / 1000)
    layers = {name: region.dup() for name, region in regions.items()}
    for name, region in layers.items():
        graph.register(region, name)
        graph.connect(region)
    for layer, region in layers.items():
        info = tech['layers'][layer]
        if info['type'] == 'via':
            for side in ('bottom', 'top'):
                if info[side] not in layers or not (region - layers[info[side]]).is_empty():
                    raise ValueError(f'Cut without full conducting landing on {layer}')
                graph.connect(region, layers[info[side]])
    graph.extract_netlist()
    graph.check_extraction_errors()
    circuit = graph.netlist().top_circuit()
    if circuit is None:
        return []
    return [{name: db.Region(list(graph.shapes_of_net(net, region).each())).merged()
             for name, region in layers.items()} for net in circuit.each_net()]


def contacts(route, regions, tech, db, *, edge_access_instance=None):
    """Check for cross-net shorts, then bind every pin and account for every island."""
    by_layer = defaultdict(dict)
    for name, layers in regions.items():
        for layer, mask in layers.items():
            for other, foreign in by_layer[layer].items():
                if not mask.interacting(foreign).is_empty():
                    raise ValueError(f'Short between {name} and {other} on {layer}')
            by_layer[layer][name] = mask

    result = {}
    for name, net in route.nets.items():
        components = _components(regions[name], tech, db)
        lands = result[name] = {}
        seen = []
        for terminal, (_, boxes) in net.pins.items():
            areas = mask_regions(boxes, db)
            for layer, area in areas.items():
                for other, mask in by_layer[layer].items():
                    if name != other and not area.interacting(mask).is_empty():
                        raise ValueError(f'Wrong net {other} contacts {terminal} on {name}')
            indices, hits = set(), []
            for index, component in enumerate(components):
                for layer, area in areas.items():
                    if layer not in component:
                        continue
                    common = component[layer] & area
                    if common.is_empty():
                        if terminal.rpartition('/')[0] == edge_access_instance:
                            shared = component[layer].edges() & area.edges()
                            for edge in shared.each():
                                if edge.length() > 0:
                                    indices.add(index)
                                    hits.append((layer, db.Box(edge.p1, edge.p2).center()))
                        continue
                    indices.add(index)
                    for polygon in common.merged().each():
                        pieces = [polygon] if polygon.is_convex() else polygon.decompose_trapezoids(
                            db.Polygon.TD_htrapezoids)
                        hits.extend((layer, poly) for poly in pieces)
            if not indices:
                raise ValueError(f'Open connection on {name}: {terminal} has no routed contact')
            if '/' not in terminal and len(indices) != 1:
                raise ValueError(f'Split port {terminal}')
            lands[terminal] = hits
            seen.append(indices)
        if not seen:
            raise ValueError(f'Unbound net {name}')
        reachable = seen.pop()
        while seen:
            expanded = [part for part in seen if part & reachable]
            if not expanded:
                raise ValueError(f'Disconnected terminal component on {name}')
            reachable.update(*expanded)
            seen = [part for part in seen if part not in expanded]
        if reachable != set(range(len(components))):
            raise ValueError(f'Unbound routed mask component on {name}')
    return result
