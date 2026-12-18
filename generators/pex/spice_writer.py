# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Flat predictive metal/via PEX, with lazy native KLayout execution.

SquareCounting samples polygon ports at their bounding-box centres.
From 6.0, layers with shorted, disjoint ports retry with tessellation.
Pin nodes are within one grid of pin text. Nothing below these ports is extracted:
no poly, contact, active or well R. Wire C includes poly, area, fringe,
lateral coupling and the field-region substrate reference.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
import json
import math
from pathlib import Path
import re

from examples.analog.layout import build as layouts
from examples.analog.sim import netlist
from generators.klayout.release import kit_version as selected_version
from generators.pcells import mos, tap
from generators.pcells.tapvia import Inputs, Rectangle, ROOT
from generators.pex import extract
from generators.pex.rules import NETLIST_BYTE_LIMIT
from generators.symbols.generate import contracts
from generators.symbols.testbench import instance_line


@dataclass(frozen=True)
class Port:
    key: str
    net: str
    layer: str
    rect: tuple  # Integer DBU, unlike extract.py's nm rectangle interface.


def rectangle_key(r):
    return (r.layer, r.datatype, r.x1, r.y1, r.x2, r.y2)


def unique_offset(template, rectangles):
    """Match the full rectangle multiset, refusing zero or multiple offsets."""
    template = tuple(template)
    anchor = template[0]
    present = Counter(rectangle_key(r) for r in rectangles)
    offsets = {(r.x1-anchor.x1, r.y1-anchor.y1) for r in rectangles
               if (r.layer, r.datatype, r.x2-r.x1, r.y2-r.y1) ==
               (anchor.layer, anchor.datatype, anchor.x2-anchor.x1, anchor.y2-anchor.y1)}
    matches = []
    for x, y in sorted(offsets):
        wanted = Counter(rectangle_key(replace(r, x1=r.x1+x, x2=r.x2+x,
                                              y1=r.y1+y, y2=r.y2+y)) for r in template)
        if not wanted - present:
            matches.append((x, y))
    if len(matches) != 1:
        raise ValueError(f'expected one full rectangle match, found {len(matches)}')
    return matches[0]


def terminal_ports(design, layout=None, root=ROOT, rectangles=None):
    """Match full MOS/tap sets once per build placement column, in design order.

    Column bounds come from build's ordered instance segments. The searched
    rectangles can be the actual GDS shapes, independent of serialization order.
    Identical devices in other columns cannot alias this instance's terminals.
    """
    inputs = Inputs(root)
    layouts.validate(design, inputs)
    nominal = layouts.build(design, root)
    searched = nominal.rectangles if layout is None else layout.rectangles
    if rectangles is not None:
        searched = rectangles
    starts, expected_offsets, expected_taps, start = [], [], [], 0
    for dev, indices in zip(design['devices'], nominal.taps):
        geometry = mos(dev['device'], root=root, **dev['parameters'])
        dx, dy = unique_offset(geometry.rectangles, nominal.rectangles[start:min(indices)])
        expected_offsets.append((dx, dy))
        kind = 'ptap' if dev['device'] == 'nfet_core' else 'ntap'
        expected_taps.append(unique_offset(tap(kind=kind, W=300, L=300, root=root),
                             [nominal.rectangles[j] for j in indices]))
        starts.append(min(min(r.x1+dx for r in geometry.rectangles),
                          min(nominal.rectangles[j].x1 for j in indices)))
        start = max(indices)+1
    m1 = inputs.layers['metal1']['gds_layer']
    ports = []
    for index, dev in enumerate(design['devices']):
        left = starts[index]
        right = starts[index+1] if index+1 < len(starts) else math.inf
        column = [r for r in searched if left <= r.x1 < right and r.x2 <= right]
        geometry = mos(dev['device'], root=root, **dev['parameters'])
        dx, dy = unique_offset(geometry.rectangles, column)
        if (dx, dy) != expected_offsets[index]:
            raise ValueError('MOS match differs from build placement')
        for name in ('D', 'G', 'S'):
            landings = geometry.terminals[name]
            if len(landings) != 1:
                raise ValueError('writer requires exactly one landing per terminal')
            r = landings[0]
            if r.layer != m1:
                raise ValueError('terminal landing must be metal1')
            ports.append(Port(dev['name']+'.'+name, dev['terminals'][name], 'metal1',
                              (r.x1+dx, r.y1+dy, r.x2+dx, r.y2+dy)))
        kind = 'ptap' if dev['device'] == 'nfet_core' else 'ntap'
        template = tap(kind=kind, W=300, L=300, root=root)
        tx, ty = unique_offset(template, column)
        if (tx, ty) != expected_taps[index]:
            raise ValueError('tap match differs from build placement')
        access = [r for r in template if r.layer == m1]
        if len(access) != 1:
            raise ValueError('expected one metal1 body access')
        r = access[0]
        ports.append(Port(dev['name']+'.B', dev['terminals']['B'], 'metal1',
                          (r.x1+tx, r.y1+ty, r.x2+tx, r.y2+ty)))
    return ports


def metal_technology(tech=None, *, kit_version=None):
    tech = extract.technology(kit_version=kit_version) if tech is None else tech
    # Select by the generated technology, retaining native IDs and stack links.
    return {**tech, 'layers': {n: v for n, v in tech['layers'].items()
                              if n.startswith('metal') or n.startswith('via')}}


def layer_mapping(root=ROOT):
    rows = json.loads((Path(root)/'tech/layers.json').read_text())['layers']
    return {(r['gds_layer'], datatype): (r['name'], purpose)
            for r in rows for purpose, datatype in r['purposes'].items()}


def validate_layer(layer, datatype, root=ROOT):
    try:
        return layer_mapping(root)[(layer, datatype)]
    except KeyError:
        raise ValueError('unknown GDS layer/purpose') from None


def validate_labels(groups, expected):
    """Groups are actual connected nets, including any unlabelled islands."""
    names = []
    for labels in groups:
        if len(labels) != 1 or labels[0] not in expected:
            raise ValueError('each net requires exactly one known M2 label')
        names.append(labels[0])
    if len(names) != len(expected) or set(names) != set(expected):
        raise ValueError('layout/design nets differ')
    return names


def validate_port(port, contains):
    if not contains(port.layer, port.rect):
        raise ValueError('port outside its conductor/net')


def read_layout(path, tech, root=ROOT):
    pya = extract._pya()
    layout = pya.Layout()
    layout.read(str(path))
    if (len(list(layout.top_cells())) != 1 or
            not math.isclose(layout.dbu, tech['dbu_nm']/1000, rel_tol=0, abs_tol=1e-15)):
        raise ValueError('expected one top cell and technology DBU')
    geo, labels, pins, rectangles = {}, [], [], []
    mapping = layer_mapping(root)
    for index in layout.layer_indexes():
        info = layout.get_info(index)
        if (info.layer, info.datatype) not in mapping:
            raise ValueError('unknown GDS layer/purpose')
        name, purpose = mapping[(info.layer, info.datatype)]
        iterator = layout.top_cell().begin_shapes_rec(index)
        if purpose == 'drawing':
            shapes = layout.top_cell().begin_shapes_rec(index)
            while not shapes.at_end():
                shape = shapes.shape()
                if not shape.is_box():
                    raise ValueError('expected build rectangle geometry')
                box = shape.box.transformed(shapes.trans())
                rectangles.append(Rectangle(info.layer, info.datatype,
                    box.left, box.bottom, box.right, box.top))
                shapes.next()
        if purpose == 'drawing' and name in tech['layers']:
            # Copy into owned storage before releasing layout.
            region = pya.Region()
            for poly in pya.Region(iterator).each():
                region.insert(poly)
            geo[name] = region.merged()
        elif name == 'metal2' and purpose in ('label', 'pin'):
            target = labels if purpose == 'label' else pins
            while not iterator.at_end():
                shape = iterator.shape()
                if not shape.is_text():
                    raise ValueError('M2 label/pin purpose must contain text')
                text = shape.text.transformed(iterator.trans())
                target.append((text.string, text.x, text.y))
                iterator.next()
    extract.validate_regions(geo, tech)
    return geo, labels, pins, rectangles


def connected_nets(geo, labels, design, tech):
    """Native connectivity with no implicit joining by net name."""
    pya = extract._pya()
    l2n = pya.LayoutToNetlist('PEX', tech['dbu_nm']/1000)
    layers = {n: r.dup() for n, r in geo.items()}
    for name, region in layers.items():
        l2n.register(region, name)
        l2n.connect(region)
    for name, item in tech['layers'].items():
        if item['type'] == 'via' and name in layers:
            for side in ('bottom', 'top'):
                if item[side] in layers:
                    l2n.connect(layers[name], layers[item[side]])
    l2n.extract_netlist()
    l2n.check_extraction_errors()
    circuit = l2n.netlist().top_circuit()
    actual = list(circuit.each_net()) if circuit else []
    groups = [[] for _ in actual]
    by_id = {n.cluster_id: j for j, n in enumerate(actual)}
    for name, x, y in labels:
        net = l2n.probe_net(layers.get('metal2', pya.Region()), pya.Point(x, y))
        if net is None or net.cluster_id not in by_id:
            raise ValueError('M2 label outside conductor')
        groups[by_id[net.cluster_id]].append(name)
    # A severed drop creates an extra island. It is both an invalid layout
    # net count and an open circuit; OpenCircuit subclasses ValueError.
    if len(actual) != len(design['nets']):
        raise extract.OpenCircuit('layout/design net count differs: disconnected or shorted conductor')
    names = validate_labels(groups, design['nets'])
    result = {}
    for name, native in zip(names, actual):
        owned = {}
        for layer, region in layers.items():
            value = pya.Region()
            for poly in l2n.shapes_of_net(native, region).each():
                value.insert(poly)
            if not value.is_empty():
                owned[layer] = value.merged()
        result[name] = owned
    return result


def pin_ports(design, labels, pins, tech):
    if Counter(n for n, _, _ in pins) != Counter(design['pins']):
        raise ValueError('external pin text mismatch')
    points = {n: (x, y) for n, x, y in labels}
    points.update({n: (x, y) for n, x, y in pins})
    grid = int(tech['grid_nm']/tech['dbu_nm'])
    # Internal nets have an M2 label, but no external pin text. Their lumping
    # node uses the label point; external nodes always use the pin text point.
    return [Port('pin.'+n, n, 'metal2', (points[n][0], points[n][1],
                points[n][0]+grid, points[n][1]+grid)) for n in design['nets']]


def merge_network(nodes, edges, ports):
    """Contract zero edges; IDs here are stable native enumeration indices."""
    parent = {n: n for n in nodes}
    def root(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n
    for a, b, r in edges:
        if not math.isfinite(r) or r < 0:
            raise ValueError('invalid native resistance')
        if r == 0:
            a, b = root(a), root(b)
            parent[max(a, b)] = min(a, b)
    merged = sorted((min(root(a), root(b)), max(root(a), root(b)), r)
                    for a, b, r in edges if r > 0 and root(a) != root(b))
    return merged, {k: root(v) for k, v in ports.items()}


def native_network(geo, ports, tech, *, kit_version=None):
    pya = extract._pya()
    native_ports, keys = defaultdict(list), {}
    for port in ports:
        validate_port(port, lambda layer, rect: layer in geo and
            (pya.Region(pya.Box(*rect))-geo[layer]).is_empty())
        layer = tech['layers'][port.layer]['id']
        keys[port.key] = (layer, len(native_ports[layer]))
        native_ports[layer].append(pya.Polygon(pya.Box(*port.rect)))
    network, by_port = extract.native_port_nodes(geo, native_ports, tech, kit_version=kit_version)
    nodes = list(network.each_node())
    # No process-specific pointer IDs enter ordering or the written netlist.
    def key(n):
        box = n.location()
        return (n.layer(), n.type() == getattr(pya.RNode, 'Internal'), n.port_index(),
                box.left, box.bottom, box.right, box.top)
    nodes.sort(key=key)
    ids = {n.object_id(): j for j, n in enumerate(nodes)}
    edges = [(ids[e.a().object_id()], ids[e.b().object_id()], e.resistance())
             for e in network.each_element()]
    edges, port_nodes = merge_network(range(len(nodes)), edges,
                                      {k: ids[by_port[v]] for k, v in keys.items()})
    adjacency = defaultdict(set)
    for a, b, _ in edges:
        adjacency[a].add(b)
        adjacency[b].add(a)
    seen, pending = {next(iter(port_nodes.values()))}, [next(iter(port_nodes.values()))]
    while pending:
        for other in adjacency[pending.pop()] - seen:
            seen.add(other)
            pending.append(other)
    if not set(port_nodes.values()) <= seen:
        raise extract.OpenCircuit('no path between ports')
    return edges, port_nodes


def capacitances(nets, stack, tech):
    conductors = sorted((n for n, v in tech['layers'].items() if v['type'] == 'conductor'),
                        key=lambda n: tech['layers'][n]['id'])
    pya = extract._pya()
    empty = pya.Region()
    rows = []
    for a in sorted(nets):
        for b in sorted(nets):
            if a == b:
                continue
            for i, lower in enumerate(conductors):
                for j in range(i+1, len(conductors)):
                    upper = conductors[j]
                    shields = [geo.get(n, empty) for geo in nets.values()
                               for n in conductors[i+1:j]]
                    c = extract.plate_capacitance_regions(nets[a].get(lower, empty),
                        nets[b].get(upper, empty), shields,
                        extract.plate_coefficient(stack, lower, upper, tech))
                    if c > 0:
                        rows.append({'a': a, 'b': b, 'lower': lower, 'upper': upper, 'farads': c})
    return rows


def capacitor_lines(caps):
    return [f'C{k} {r["a"]} {r["b"]} {r["farads"]:.17g}' for k, r in enumerate(caps)]


def _device_cards(design, root):
    """Resolve the shared schematic and symbol readers before validating PEX.

    The layout supports core MOS only. Keep the symbol's pin order and
    parameter expansion, leaving the extracted node names to be filled in.
    """
    expected = netlist.specification(design)
    cs = {c['name']: c for c in contracts(root)}
    cards = []
    for dev in expected['devices']:
        terminals = {t: t for t in dev['terminals']}
        line = instance_line(cs[dev['device']], dev['parameters'], root, terminals)
        _, *pins, suffix = line.split(' ', len(terminals)+1)
        cards.append((dev['name'], pins, suffix))
    return expected['circuit'], cards


def render(design, networks, caps, root=ROOT, *, kit_version=None, device_cards=None):
    """Pure serializer; device mapping comes only from instance_line."""
    circuit, cards = device_cards if device_cards is not None else _device_cards(design, root)
    aliases, edges = {}, []
    used = {n.casefold() for n in design['nets']}
    def node_name(net_index, node):
        name = f'px{net_index}_{node}'
        while name.casefold() in used:
            name = 'p'+name
        return name
    for i, net in enumerate(design['nets']):
        rs, ps = networks[net]
        pin = ps['pin.'+net]
        names = {v: net if v == pin else node_name(i, v)
                 for v in {n for a, b, _ in rs for n in (a, b)} | set(ps.values())}
        aliases.update({k: names[v] for k, v in ps.items()})
        edges.extend((names[a], names[b], r) for a, b, r in rs)
    if kit_version is None:
        kit_version = selected_version(Path(root)/'tech')
    port_model = 'polygon ports' if kit_version >= (6, 0) else 'landing-centre ports'
    lines = [f'* Predictive metal/via R and wire C; {port_model}',
             '.subckt '+' '.join([circuit]+design['pins'])]
    for name, pins, suffix in cards:
        nodes = [aliases[name+'.'+t] for t in pins]
        if any(not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', node) for node in nodes):
            raise ValueError('invalid net')
        lines.append(' '.join(['X'+name, *nodes, suffix]))
    lines.extend(f'R{k} {a} {b} {r:.17g}' for k, (a, b, r) in enumerate(edges))
    lines.extend(capacitor_lines(caps))
    lines.extend(['.ends '+circuit, ''])
    return '\n'.join(lines), aliases


def validate_wire_model(wire_model, *, installed_root=None):
    if wire_model not in ('present','complete'):
        raise ValueError(f'Unknown wire model {wire_model!r}')
    if installed_root is None:
        return
    if wire_model == 'complete':
        from checks.pex.complete_record import installed_record
        _, _, kit_version = installed_record(installed_root, return_snapshot=True)
        return kit_version
    return selected_version(Path(installed_root)/'tech')


def write(design, gds, destination, tech=None, root=ROOT, *, section_limit=5000, area_only=False, section_store=None, wire_model='present'):
    """Validate/extract everything before opening destination; return audit data."""
    cards = _device_cards(design, root) if design.get('devices') else None
    kit_version = validate_wire_model(wire_model, installed_root=root)
    if area_only and wire_model != 'present':
        raise ValueError('Area-only extraction requires the present wire model')
    substrate=None if area_only else substrate_net(design)
    audit, rectangles = _prepare(design, gds, tech, root, kit_version=kit_version)
    if area_only:
        caps=capacitances(audit['nets'],extract.load_stack(Path(root)/'tech/stack.json'),audit['tech'])
        report={}
    else:
        caps,report=field_capacitances(audit['nets'],audit['tech'],substrate,root,
                                     rectangles,section_limit,section_store,wire_model,
                                     work=Path(destination).parent,kit_version=kit_version)
    return _write_netlist(design,destination,audit,caps,report,root,kit_version=kit_version,device_cards=cards)


def write_many(layouts, root=ROOT, *, audit_area=False, section_store=None, audit_sections=False, wire_model='present'):
    """Write several layouts in one numerical process with a shared section cache."""
    layouts = [(design, gds, destination, _device_cards(design, root))
               for design, gds, destination in layouts]
    kit_version = validate_wire_model(wire_model, installed_root=root)
    prepared=[]
    requests=[]
    for design,gds,destination,cards in layouts:
        substrate=substrate_net(design)
        audit,rectangles=_prepare(design,gds,None,root,kit_version=kit_version)
        request=field_request(audit['nets'],audit['tech'],substrate,root,rectangles,
                              wire_model=wire_model,kit_version=kit_version)
        request['audit_area']=audit_area
        if audit_sections:
            request['audit_sections']=True
        prepared.append((design,destination,audit,cards))
        requests.append(request)
    work = Path(prepared[0][1]).parent if prepared else None
    results=solve_field_requests(requests,root,section_store,work=work)
    return [_write_netlist(design,destination,audit,result['caps'],result['report'],root,
                           kit_version=kit_version,device_cards=cards)
            for (design,destination,audit,cards),result in zip(prepared,results)]


def _prepare(design, gds, tech, root, *, kit_version=None):
    if kit_version is None:
        kit_version = selected_version(Path(root)/'tech')
    tech = metal_technology(tech, kit_version=kit_version)
    geo, labels, pins, rectangles = read_layout(gds, tech, root)
    nets = connected_nets(geo, labels, design, tech)
    ports = terminal_ports(design, root=root, rectangles=rectangles)
    ports = pin_ports(design, labels, pins, tech)+ports
    networks = {n: native_network(nets[n], [p for p in ports if p.net == n], tech,
                                  kit_version=kit_version)
                for n in design['nets']}
    return dict(nets=nets,ports=ports,networks=networks,tech=tech),rectangles


def _write_netlist(design, destination, audit, caps, report, root, *, kit_version, device_cards):
    text, aliases = render(design, audit['networks'], caps, root, kit_version=kit_version,
                           device_cards=device_cards)
    write_text(destination,text,report)
    return dict(audit,caps=caps,aliases=aliases,capacitance_report=report)


def write_text(destination, text, report):
    if report.get('wire_model') == 'complete':
        import sys
        summary = f"Complete wire sections using the present model: {report['fallback_count']}"
        if report.get('memory_guard_count'):
            summary += (f" (memory guard: {report['memory_guard_count']}, "
                        f"envelope: {report['envelope_fallback_count']})")
        print(summary, file=sys.stderr)
        text = '* '+summary+'\n'+text
    if len(text.encode()) >= NETLIST_BYTE_LIMIT:
        raise ValueError('netlist exceeds project size limit')
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding='utf-8')


def substrate_net(design):
    """Select the single common nMOS body net for substrate capacitance."""
    bodies=[d.get('terminals',{}).get('B') for d in design['devices'] if d['device']=='nfet_core']
    if (not bodies or any(not isinstance(n,str) or not n for n in bodies)
            or len(set(bodies))!=1 or bodies[0] not in design['nets']):
        raise ValueError('Wire capacitance requires every nMOS body to name exactly one substrate net')
    return bodies[0]


def field_geometry(nets, rectangles, tech, root=ROOT):
    """Attach actual drawn poly through contacts, preserving it as a shield."""
    pya=extract._pya()
    inputs=Inputs(root)
    regions={name:pya.Region() for name in ('poly','contact','active')}
    names={inputs.layers[name]['gds_layer']:name for name in regions}
    for rect in rectangles:
        name=names.get(rect.layer)
        if name is not None and rect.datatype==inputs.layers[name]['purposes']['drawing']:
            regions[name].insert(pya.Box(rect.x1,rect.y1,rect.x2,rect.y2))
    poly=regions['poly'].merged()
    connected={net:dict(geo) for net,geo in nets.items()}
    count=0
    for polygon in poly.each():
        region=pya.Region(polygon)
        contacts=region & regions['contact']
        owners=[net for net,geo in nets.items()
                if not (contacts & geo.get('metal1',pya.Region())).is_empty()]
        if len(owners)!=1:
            raise ValueError('Each drawn poly conductor must connect through contacts to exactly one labelled metal net')
        connected[owners[0]].setdefault('poly',pya.Region()).insert(polygon)
        count+=1
    return connected,regions['active'].merged(),count


def field_capacitances(nets,tech,substrate,root=ROOT,rectangles=(),section_limit=5000,section_store=None,
                       wire_model='present',*,work=None,kit_version=None):
    """Rectangular wire coefficients, with device capacitances left to models."""
    request=field_request(nets,tech,substrate,root,rectangles,section_limit,wire_model,kit_version=kit_version)
    result,=solve_field_requests([request],root,section_store,work=work)
    return result['caps'],result['report']


def field_request(nets,tech,substrate,root=ROOT,rectangles=(),section_limit=5000,wire_model='present',
                  *,kit_version=None):
    if not rectangles:
        raise ValueError('Field extraction requires the actual drawn poly, contacts and active regions')
    nets,active,poly_count=field_geometry(nets,rectangles,tech,root)
    return region_request(nets,active,poly_count,tech,substrate,root,section_limit,wire_model,
                          kit_version=kit_version)


def region_request(nets, active, poly_count, tech, substrate, root=ROOT, section_limit=5000,
                   wire_model='present', *, kit_version=None):
    """Describe labelled KLayout conductor regions in the numerical process units."""
    validate_wire_model(wire_model)
    from generators.pex.capacitance import polygon_rectangles
    def rects(region):
        result=[]
        for polygon in region.each():
            rings=[[(p.x*tech['dbu_nm'],p.y*tech['dbu_nm']) for p in polygon.each_point_hull()]]
            rings += [[(p.x*tech['dbu_nm'],p.y*tech['dbu_nm']) for p in polygon.each_point_hole(i)] for i in range(polygon.holes())]
            result.extend(polygon_rectangles(rings))
        return result
    shapes=[]
    for net,geo in nets.items():
        for layer,region in geo.items():
            if layer!='poly' and tech['layers'][layer]['type']!='conductor': continue
            shapes.extend(dict(net=net,layer=layer,rect=r) for r in rects(region))
    order=[r['name'] for r in extract.load_stack(Path(root)/'tech/stack.json')['rows'] if r['type']=='conductor']
    extra = {}
    if kit_version is None:
        kit_version = selected_version(Path(root)/'tech')
    if kit_version >= (6, 0):
        extra['kit_version'] = kit_version
    if wire_model == 'complete':
        device_poly = []
        for geo in nets.values():
            if 'poly' in geo:
                device_poly.extend(rects(geo['poly'].interacting(active)))
        extra.update(wire_model=wire_model, device_poly=device_poly)
    return dict(**extra,shapes=shapes,substrate=substrate,order=order,device_regions=rects(active),
                section_limit=section_limit,poly_count=poly_count)


def solve_field_requests(requests,root,section_store=None,*,work=None):
    # KLayout embeds its own Python. Numerical processes use the pinned Python
    # executable, so NumPy/SciPy versions and process startup are controlled.
    import os, subprocess, tempfile
    from generators.klayout.manifest import executable
    python=Path(executable('klayout')).parent/'python'
    if work is not None:
        work = Path(work).resolve()
        work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='pex-field-',dir=work) as folder:
        request=Path(folder)/'request.json'; output=Path(folder)/'result.json'
        complete = any(r.get('wire_model') == 'complete' for r in requests)
        request.write_text(json.dumps(dict(layouts=requests, monitor_memory=complete)))
        argv = [str(python),'-m','generators.pex.solve_layout',
                '--input',str(request),'--output',str(output),
                *(['--section-store',str(Path(section_store).resolve())] if section_store is not None else [])]
        env = {**os.environ,'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1','MKL_NUM_THREADS':'1'}
        if complete:
            from generators.pex.complete_memory import GuardReached, monitored_run
            activity = Path(folder)/'active'
            activity.mkdir()
            guarded = {}
            while True:
                try:
                    process = monitored_run(argv, Path(folder), activity, env, root)
                    if output.exists() and process.returncode:
                        failure = json.loads(output.read_text())
                        if 'memory_guard' in failure:
                            raise GuardReached(*failure['memory_guard'])
                    break
                except GuardReached as stop:
                    if stop.key in guarded:
                        raise
                    guarded[stop.key] = dict(section=stop.section, key=stop.key, peak=stop.peak, limit=stop.limit)
                    for marker in activity.iterdir():
                        marker.unlink(missing_ok=True)
                    output.unlink(missing_ok=True)
                    request.write_text(json.dumps(dict(layouts=requests, monitor_memory=True,
                                                       guarded=guarded)))

        else:
            process = subprocess.run(argv,cwd=root,env=env,capture_output=True,text=True)
        if not output.exists():
            reason=process.stderr.strip().splitlines()
            raise ValueError('Field extraction process failed: '+(reason[-1] if reason else 'no result returned'))
        result=json.loads(output.read_text())
        if process.returncode:raise ValueError(result['error'])
    results=result['layouts']
    if len(results)!=len(requests):
        raise ValueError('Field extraction process returned the wrong number of layouts')
    for request,layout in zip(requests,results):
        layout['report']['connected_poly_components']=request['poly_count']
    return results
