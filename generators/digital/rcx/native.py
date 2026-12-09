# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bridge to the shared resistance solver in the pinned KLayout application."""

from collections import defaultdict
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from generators.pex import extract, layout_rc, spice_writer


def node_coordinates(db, nodes, ids, roots, polygons, layer_names, um):
    """Place each root at its node centre; move colliding polygon ports apart."""
    coordinates, anchors = {}, []
    for node in nodes:
        point = node.location().center()  # micrometres
        xyz = [round(point.x / um), round(point.y / um), layer_names[node.layer()]]
        root = roots[ids[node.object_id()]]
        coordinates.setdefault(root, xyz)
        anchors.append([root, xyz])
    occupied = defaultdict(set)
    for root, xyz in coordinates.items():
        occupied[tuple(xyz)].add(root)
    colliding = set().union(*(group for group in occupied.values() if len(group) > 1))
    moves, claims = [], defaultdict(set)
    for slot, node in enumerate(nodes):
        root = anchors[slot][0]
        if root in colliding and node.type() == db.RNode.PolygonPort:
            centre = polygons[node.layer()][node.port_index()].bbox().center()  # DBU
            target = (int(centre.x), int(centre.y), layer_names[node.layer()])
            if target not in occupied:
                moves.append((slot, root, target))
                claims[target].add(root)
    # A spot that two roots claim goes to neither, so the serializer still fails.
    moved = set()
    for slot, root, target in moves:
        if root not in moved and len(claims[target]) == 1:
            moved.add(root)
            coordinates[root] = anchors[slot][1] = list(target)
    return coordinates, anchors


def resistance(db, geo, pins, vertices, tech):
    """Keep native anchor locations and contract verified pin equivalences."""
    extract.validate_regions(geo, tech)
    layer_names = {row['id']: name for name, row in tech['layers'].items()}
    um = tech['dbu_nm'] / 1000
    polygons, points = defaultdict(list), defaultdict(list)
    for layer, x, y in vertices:
        points[tech['layers'][layer]['id']].append(db.Point(x, y))
    keys = defaultdict(list)
    for pin, records in sorted(pins.items()):
        for layer, shape in records:
            lid = tech['layers'][layer]['id']
            if isinstance(shape, db.Point):
                if not any(poly.inside(shape) for poly in geo[layer].each()):
                    raise ValueError(f'Port outside its conductor: {pin}')
                if shape not in points[lid]:
                    points[lid].append(shape)
                keys[pin].append((db.RNode.VertexPort, lid, points[lid].index(shape)))
            else:
                if not (db.Region(shape) - geo[layer]).is_empty():
                    raise ValueError(f'Port outside its conductor: {pin}')
                keys[pin].append((db.RNode.PolygonPort, lid, len(polygons[lid])))
                polygons[lid].append(shape)
    network = db.RNetExtractor(um).extract(
        extract.native_technology(tech),
        {tech['layers'][name]['id']: region for name, region in geo.items()},
        dict(points), dict(polygons))
    internal_node = getattr(db.RNode, 'Internal')
    nodes = sorted(network.each_node(), key=lambda n: (
        n.layer(), n.type() == internal_node, n.type() == db.RNode.PolygonPort,
        n.port_index(), n.location().left, n.location().bottom,
        n.location().right, n.location().top))
    ids = {node.object_id(): index for index, node in enumerate(nodes, 1)}
    ports = {(node.type(), node.layer(), node.port_index()): ids[node.object_id()]
             for node in nodes if node.type() != internal_node}
    edges = [(ids[e.a().object_id()], ids[e.b().object_id()], e.resistance())
             for e in network.each_element()]
    aliases = {}
    for pin, refs in keys.items():
        if any(key not in ports for key in refs):
            raise extract.OpenCircuit(f'Native network omitted pin {pin}')
        first, *others = [ports[key] for key in refs]
        aliases[pin] = first
        edges.extend((first, other, 0.) for other in others)
    for (layer, x, y) in vertices:
        lid = tech['layers'][layer]['id']
        expected = (db.RNode.VertexPort, lid, points[lid].index(db.Point(x, y)))
        if expected not in ports:
            raise extract.OpenCircuit(f'Native network omitted wire node {layer} ({x}, {y})')
    reduced, roots = spice_writer.merge_network(ids.values(), edges, {i: i for i in ids.values()})
    coordinates, anchors = node_coordinates(db, nodes, ids, roots, polygons, layer_names, um)
    return dict(resistors=reduced, points=coordinates, anchors=anchors,
                landings={pin: roots[index] for pin, index in aliases.items()})


def run(request):
    import pya
    extract.application_version(pya.Application.instance().version())
    job = json.loads(Path(request).read_text())
    corner = layout_rc.selected_corner(Path(job['pdk']), job['corner'])
    tech = spice_writer.metal_technology()
    factors = {'conductor': float(corner.metal_sheet_r_multiplier),
               'via': float(corner.via_r_per_cut_multiplier)}
    for layer in tech['layers'].values():
        layer['resistance'] *= factors[layer['type']]
    results = {}
    for name, shapes in job['regions'].items():
        geo = {layer: pya.Region([pya.Polygon.from_s(p) for p in items])
               for layer, items in shapes.items()}
        pins = {pin: [(layer, pya.Point(*shape) if isinstance(shape, list) else pya.Polygon.from_s(shape))
                      for layer, shape in records]
                for pin, records in job['pins'][name].items()}
        results[name] = resistance(pya, geo, pins, job['vertices'][name], tech)
    Path(job['result']).write_text(json.dumps(results, allow_nan=False))


if 'request' in globals():
    run(request)
