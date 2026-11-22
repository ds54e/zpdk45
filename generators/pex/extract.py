# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Predictive, area-only PEX. Pure input generation; lazy native pya execution.

All distances in the input rectangles are nm. Native Regions/Polygons use the
DBU in the generated tech mapping; capacitance coefficients are F/um**2.
"""
from collections import defaultdict
import json
import math
import re

from generators.pex.rules import (ROOT, check_consistency, load_stack, number,
                                  plate_capacitance, positive)


def application_version(label):
    """Validate the pinned version, allowing the application's name prefix."""
    match = re.fullmatch(r'(?:KLayout )?(0\.30\.7)', label)
    if match is None:
        raise ValueError('expected the pinned KLayout 0.30.7 application')
    return match.group(1)


def load_inputs():
    table = json.loads((ROOT / 'generators/pex/rules.json').read_text())
    stack = load_stack()
    check_consistency(table, stack)
    return table, stack


def technology(table=None):
    """Generate native-independent mapping, including via area resistances."""
    if table is None:
        table, _ = load_inputs()
    layers = json.loads((ROOT / 'tech/layers.json').read_text())
    rules = json.loads((ROOT / 'tech/rules.json').read_text())['rules']
    names = {r['name']: r for r in layers['layers']}
    widths = {layer: r['value'] for r in rules if r['kind'] == 'width'
              for layer in r['layers']}
    grid = next(r['value'] / 1000 for r in rules if r['id'] == 'GRID.1')
    result = {'dbu_nm': layers['database_unit_nm']['value'], 'grid_nm': grid,
              'layers': {}}
    rows = table['rows']
    for i, row in enumerate(rows):
        name = row['layer']
        item = {'id': i, 'gds': [names[name]['gds_layer'],
                                names[name]['purposes']['drawing']],
                'type': row['type']}
        if row['type'] == 'conductor':
            item.update(resistance=number(row['sheet_res_ohm_sq'], name),
                        min_width_nm=widths[name], algorithm='SquareCounting')
        else:
            size = number(row['via_size_nm'], name)
            item.update(resistance=number(row['res_per_cut_ohm'], name) * (size / 1000)**2,
                        cut_size_nm=size, min_width_nm=size, merge_distance=0,
                        bottom=rows[i-1]['layer'], top=rows[i+1]['layer'])
        result['layers'][name] = item
    return result


def layer_info(tech, layer):
    try:
        return tech['layers'][layer]
    except (KeyError, TypeError):
        raise ValueError(f'unknown PEX layer: {layer}') from None


def validate_rect(layer, rect, tech, port=False):
    info = layer_info(tech, layer)
    if not isinstance(rect, (tuple, list)) or len(rect) != 4:
        raise ValueError('expected rectangle (x0, y0, x1, y1) in nm')
    for value in rect:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value % tech['grid_nm'] != 0):
            raise ValueError('vertex outside manufacturing grid')
    x0, y0, x1, y1 = rect
    if x1 <= x0 or y1 <= y0:
        raise ValueError('non-positive rectangle size')
    if not port and min(x1-x0, y1-y0) < info['min_width_nm']:
        raise ValueError(f'{layer}: width below minimum')


def validate_geometry(geometry, tech):
    for layer, rects in geometry['layers'].items():
        layer_info(tech, layer)
        for rect in rects:
            validate_rect(layer, rect, tech)
    for layer, rect in geometry.get('ports', []):
        if layer_info(tech, layer)['type'] != 'conductor':
            raise ValueError('port must be on a conductor')
        validate_rect(layer, rect, tech, port=True)


def coupon_geometry(coupon, tech):
    """Build rectangles from a coupon's dimensions, never its expected value."""
    if coupon['status'] != 'EVALUABLE':
        raise ValueError('STI MISSING: substrate geometry is not evaluable')
    spec = coupon['geometry']
    layers, ports, straps = defaultdict(list), [], []
    if coupon['kind'] == 'wire_resistance':
        layer = spec['layer']
        length, width = positive(spec['length_nm'], 'length'), positive(spec['width_nm'], 'width')
        ports = [(layer, [-width, 0, 0, width]),
                 (layer, [length, 0, length+width, width])]
        layers[layer] = [[0, 0, length, width]] + [p[1] for p in ports]
    elif coupon['kind'] == 'via_chain_resistance':
        layer = spec['layer']
        via = layer_info(tech, layer)
        if via['type'] != 'via':
            raise ValueError('chain requires a via layer')
        size = positive(spec['cut_size_nm'], 'cut size')
        if size != via['cut_size_nm']:
            raise ValueError('cut size differs from rule table')
        count = spec['cuts_in_series']
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError('cuts_in_series must be a positive integer')
        bottom, top = via['bottom'], via['top']
        width = max(size, *(layer_info(tech, n)['min_width_nm'] for n in (bottom, top)))
        pitch = 4 * width
        cuts = [[i*pitch, 0, i*pitch+size, size] for i in range(count)]
        layers[layer] = cuts
        for i in range(count-1):
            conductor = top if i % 2 == 0 else bottom
            rect = [i*pitch, 0, (i+1)*pitch+size, width]
            layers[conductor].append(rect)
            straps.append({'layer': conductor, 'rect': rect, 'ports': [cuts[i], cuts[i+1]]})
        end_layer = top if count % 2 else bottom
        for conductor, cut in [(bottom, cuts[0]), (end_layer, cuts[-1])]:
            layers[conductor].append([cut[0], 0, cut[0]+width, width])
            ports.append((conductor, cut))
    elif coupon['kind'] == 'plate_capacitance':
        length, width = positive(spec['length_nm'], 'length'), positive(spec['width_nm'], 'width')
        lower, upper = spec['lower'], spec['upper']
        if (layer_info(tech, lower)['type'] != 'conductor'
                or layer_info(tech, upper)['type'] != 'conductor'
                or layer_info(tech, lower)['id'] >= layer_info(tech, upper)['id']):
            raise ValueError('plates must be conductors in stack order')
        layers[lower].append([0, 0, length, width])
        layers[upper].append([0, 0, length, width])
    else:
        raise ValueError('unknown coupon kind')
    geometry = {'layers': dict(layers), 'ports': ports, 'straps': straps}
    validate_geometry(geometry, tech)
    return geometry


def _pya():
    import pya  # Only in the pinned KLayout application, never the wheel.
    return pya


def native_technology(tech):
    pya = _pya()
    native = pya.RExtractorTech()
    for name, item in tech['layers'].items():
        if item['type'] == 'conductor':
            obj = pya.RExtractorTechConductor()
            obj.layer = item['id']
            obj.resistance = item['resistance']
            obj.algorithm = pya.RExtractorTechConductor.SquareCounting
            native.add_conductor(obj)
        else:
            obj = pya.RExtractorTechVia()
            obj.cut_layer = item['id']
            obj.bottom_conductor = layer_info(tech, item['bottom'])['id']
            obj.top_conductor = layer_info(tech, item['top'])['id']
            obj.resistance = item['resistance']
            obj.merge_distance = item['merge_distance']
            native.add_via(obj)
    return native


def polygon(rect, tech):
    return _pya().Polygon(_pya().Box(*(int(v / tech['dbu_nm']) for v in rect)))


def regions(geometry, tech):
    validate_geometry(geometry, tech)
    return {name: _pya().Region([polygon(r, tech) for r in rects]).merged()
            for name, rects in geometry['layers'].items()}


def validate_regions(geo, tech):
    for name, region in geo.items():
        info = layer_info(tech, name)
        for poly in region.each():
            for point in poly.each_point_hull():
                if any((v * tech['dbu_nm']) % tech['grid_nm'] != 0 for v in (point.x, point.y)):
                    raise ValueError('vertex outside manufacturing grid')
            for hole in range(poly.holes()):
                for point in poly.each_point_hole(hole):
                    if any((v * tech['dbu_nm']) % tech['grid_nm'] != 0 for v in (point.x, point.y)):
                        raise ValueError('hole vertex outside manufacturing grid')
        minimum = int(info['min_width_nm'] / tech['dbu_nm'])
        if not region.width_check(minimum).is_empty():
            raise ValueError(f'{name}: width below minimum')


def write_gds(geometry, path, tech):
    """Validate every shape before creating the output file."""
    validate_geometry(geometry, tech)
    geo = regions(geometry, tech)
    validate_regions(geo, tech)
    layout = _pya().Layout()
    layout.dbu = tech['dbu_nm'] / 1000
    cell = layout.create_cell('PEX')
    for name, region in geo.items():
        cell.shapes(layout.layer(*layer_info(tech, name)['gds'])).insert(region)
    layout.write(str(path))


def read_gds(path, tech):
    layout = _pya().Layout()
    layout.read(str(path))
    if not math.isclose(layout.dbu, tech['dbu_nm']/1000, rel_tol=0, abs_tol=1e-15):
        raise ValueError('GDS DBU differs from tech')
    if len(list(layout.top_cells())) != 1:
        raise ValueError('expected exactly one top cell')
    mapping = {tuple(v['gds']): k for k, v in tech['layers'].items()}
    geo = {}
    for index in layout.layer_indexes():
        info = layout.get_info(index)
        name = mapping.get((info.layer, info.datatype))
        if name is None:
            raise ValueError('GDS layer outside PEX rule table')
        iterator = layout.top_cell().begin_shapes_rec(index)
        # The iterator-backed singleton Region can retain a weak reference
        # to layout storage, even after merged(). Copy polygons into an owned
        # flat Region before this function releases the Layout.
        owned = _pya().Region()
        borrowed = _pya().Region(iterator)
        for poly in borrowed.each():
            owned.insert(poly)
        geo[name] = owned.merged()
    validate_regions(geo, tech)
    return geo


class OpenCircuit(ValueError):
    """Native extracted network has no path between the requested ports."""


def _network_resistance(network, terminals):
    """Solve the native network with a 1 A source, using standard-library LU.

    Contract zero-ohm edges first; ignore components disconnected from the
    source. No sheet/cut formula or coupon reference enters this solver.
    """
    nodes = list(network.each_node())
    parent = {n.object_id(): n.object_id() for n in nodes}

    def root(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    edges = [(e.a().object_id(), e.b().object_id(), e.resistance()) for e in network.each_element()]
    for a, b, resistance in edges:
        if not math.isfinite(resistance) or resistance < 0:
            raise ValueError('invalid native resistance')
        if resistance == 0:
            parent[root(a)] = root(b)
    a, b = (root(n) for n in terminals)
    if a == b:
        return 0.0
    adjacency = defaultdict(dict)
    for u, v, resistance in edges:
        u, v = root(u), root(v)
        if u != v:
            g = 1 / resistance
            adjacency[u][v] = adjacency[u].get(v, 0) + g
            adjacency[v][u] = adjacency[v].get(u, 0) + g
    seen, pending = {a}, [a]
    while pending:
        for neighbor in adjacency[pending.pop()]:
            if neighbor not in seen:
                seen.add(neighbor)
                pending.append(neighbor)
    if b not in seen:
        raise OpenCircuit('no path between ports')
    order = sorted(seen - {b})
    matrix = [[(sum(adjacency[u].values()) if u == v else -adjacency[u].get(v, 0))
               for v in order] + [float(u == a)] for u in order]
    for col in range(len(order)):
        pivot = max(range(col, len(order)), key=lambda i: abs(matrix[i][col]))
        matrix[col], matrix[pivot] = matrix[pivot], matrix[col]
        if matrix[col][col] == 0:
            raise ValueError('singular native resistance network')
        for row in range(col+1, len(order)):
            factor = matrix[row][col] / matrix[col][col]
            for j in range(col, len(order)+1):
                matrix[row][j] -= factor * matrix[col][j]
    volts = [0.0] * len(order)
    for row in reversed(range(len(order))):
        volts[row] = (matrix[row][-1] - sum(matrix[row][j]*volts[j]
                      for j in range(row+1, len(order)))) / matrix[row][row]
    return volts[order.index(a)]


def net_resistance(geo, ports, tech):
    """Two-terminal R (ohm) for layer-name -> Region and [(layer, Polygon)]."""
    pya = _pya()
    validate_regions(geo, tech)
    if len(ports) != 2:
        raise ValueError('exactly two polygon ports required')
    native_ports, keys = defaultdict(list), []
    for name, poly in ports:
        info = layer_info(tech, name)
        if info['type'] != 'conductor' or name not in geo:
            raise ValueError('port requires a present conductor')
        validate_regions({name: pya.Region(poly)}, {**tech, 'layers': {
            **tech['layers'], name: {**info, 'min_width_nm': tech['grid_nm']}}})
        if poly.area() <= 0 or not (pya.Region(poly) - geo[name]).is_empty():
            raise ValueError('port must lie within its conductor')
        keys.append((info['id'], len(native_ports[info['id']])))
        native_ports[info['id']].append(poly)
    network = pya.RNetExtractor(tech['dbu_nm']/1000).extract(
        native_technology(tech), {layer_info(tech, n)['id']: r for n, r in geo.items()},
        {}, dict(native_ports))
    by_port = {(n.layer(), n.port_index()): n.object_id() for n in network.each_node()
               if n.type() == pya.RNode.PolygonPort}
    if any(k not in by_port for k in keys):
        raise OpenCircuit('native network omitted a port')
    return _network_resistance(network, [by_port[k] for k in keys])


def plate_capacitance_regions(a, b, shields, coeff):
    """Area-only C in F. coeff = {'f_per_um2': ..., 'dbu_um': ...}."""
    positive(coeff['f_per_um2'], 'area coefficient')
    positive(coeff['dbu_um'], 'DBU')
    overlap = a & b
    for shield in shields:
        overlap -= shield
    return overlap.area() * coeff['dbu_um']**2 * coeff['f_per_um2']


def plate_coefficient(stack, lower, upper, tech):
    return {'f_per_um2': plate_capacitance(stack, lower, upper, 1000, 1000),
            'dbu_um': tech['dbu_nm']/1000}
