# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Two-terminal sheet-and-cut resistance estimates for rectangular supply pads."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from heapq import heapify, heappop, heappush
from itertools import combinations, count, pairwise
from math import inf

from generators.digital.stdcells.lef import box, intersection
from generators.pcells.tapvia import Inputs, ROOT
from generators.pex.rules import build_rule_table, load_stack, number

from .frame import CORE_METAL, PAD_METAL, RAIL_METAL, SUPPLIES

SUPPLY_PATH_LIMIT_OHM = 5  # Project value, for each plate-to-port path.
MAX_TILE_NM = 500
CORE_MAX_TILE_NM = 150  # Resolve current spreading between via1 and the core contact.


def _span(edges, low, high):
    return range(bisect_right(edges, low) - 1, bisect_left(edges, high))


def _inside(edges, low, high):
    return [low, *edges[bisect_right(edges, low):bisect_left(edges, high)], high]


def _add_link(graph, a, b, conductance):
    if a != b:
        total = graph[a].get(b, 0) + conductance
        graph[a][b] = graph[b][a] = total


def _mesh_edges(bounds, axis, max_tile):
    edges = sorted({r[i] for r in bounds for i in (axis, axis + 2)})
    if not edges:
        return []
    refined = [edges[0]]
    for low, high in pairwise(edges):
        length = high - low
        pieces = (length + max_tile - 1) // max_tile
        refined.extend(low + length * i // pieces for i in range(1, pieces + 1))
    return refined


def _sheet(rectangles, cuts, contact, sheet_ohm, graph, ids, max_tile):
    """Mesh the drawn union, retaining all cut, port and metal edges."""
    bounds = rectangles + cuts + ([contact[0]] if contact else [])
    xs = _mesh_edges(bounds, 0, max_tile)
    ys = _mesh_edges(bounds, 1, max_tile)
    tiles = {(i, j) for x1, y1, x2, y2 in rectangles
             for i in _span(xs, x1, x2) for j in _span(ys, y1, y2)}
    nodes = {}
    if contact:
        (x1, y1, x2, y2), terminal = contact
        electrode = {(i, j) for i in _span(xs, x1, x2) for j in _span(ys, y1, y2)}
        if not electrode <= tiles:
            raise ValueError('Supply pad port extends off its drawn metal')
        nodes.update(dict.fromkeys(electrode, terminal))
    for tile in sorted(tiles - nodes.keys()):
        nodes[tile] = next(ids)

    widths = [b - a for a, b in pairwise(xs)]
    heights = [b - a for a, b in pairwise(ys)]
    for (i, j), node in nodes.items():
        if (i + 1, j) in nodes:
            distance = (widths[i] + widths[i + 1]) / 2
            _add_link(graph, node, nodes[i + 1, j], heights[j] / (distance * sheet_ohm))
        if (i, j + 1) in nodes:
            distance = (heights[j] + heights[j + 1]) / 2
            _add_link(graph, node, nodes[i, j + 1], widths[i] / (distance * sheet_ohm))
    return xs, ys, nodes


def _link_cut(graph, lower, upper, rect, cut_ohm):
    """Distribute one cut's conductance by area over the two adjacent meshes."""
    lx, ly, lower_nodes = lower
    ux, uy, upper_nodes = upper
    x1, y1, x2, y2 = rect
    xs = sorted(set(_inside(lx, x1, x2) + _inside(ux, x1, x2)))
    ys = sorted(set(_inside(ly, y1, y2) + _inside(uy, y1, y2)))
    area = (x2 - x1) * (y2 - y1)
    for left, right in pairwise(xs):
        i, k = (bisect_right(edges, left) - 1 for edges in (lx, ux))
        for bottom, top in pairwise(ys):
            j, m = (bisect_right(edges, bottom) - 1 for edges in (ly, uy))
            if (i, j) in lower_nodes and (k, m) in upper_nodes:
                _add_link(graph, lower_nodes[i, j], upper_nodes[k, m],
                          (right - left) * (top - bottom) / (area * cut_ohm))


def _effective_resistance(graph, source, sink):
    """Eliminate internal nodes by Kirchhoff's current law, low degree first."""
    pending = [(len(neighbors), node) for node, neighbors in graph.items()
               if node not in (source, sink)]
    heapify(pending)
    while pending:
        degree, node = heappop(pending)
        if node not in graph or len(graph[node]) != degree:
            continue
        branches = list(graph.pop(node).items())
        total = sum(g for _, g in branches)
        for i, (a, ga) in enumerate(branches):
            del graph[a][node]
            for b, gb in branches[i + 1:]:
                _add_link(graph, a, b, ga * gb / total)
        for neighbor, _ in branches:
            if neighbor not in (source, sink):
                heappush(pending, (len(graph[neighbor]), neighbor))
    conductance = graph[source].get(sink, 0)
    return 1 / conductance if conductance else inf


def supply_resistances(cell, *, root=ROOT):
    """Return ohms from the plate port to each of the matching core and rail ports.

    The two selected port shapes are ideal contacts. The other port is open.
    The model uses in-plane sheet resistors between adjacent tile centers and
    nominal per-cut resistors between sheets. Both tile dimensions are bounded,
    with a finer mesh on metal1. A disconnected path returns inf.
    """
    if cell.name not in {f'IO_{net}' for net in SUPPLIES}:
        raise ValueError('Expected an IO supply pad')
    pin, = (pin for pin in cell.terminals if pin.name == cell.name.removeprefix('IO_'))
    ports = {port.layer: box(port.shape) for port in pin.ports}
    inputs = Inputs(root)
    rows = build_rule_table(load_stack(inputs.root / 'tech/stack.json'))['rows']
    metal1 = next(i for i, row in enumerate(rows) if row['layer'] == CORE_METAL)
    metals = {r['layer']: number(r['sheet_res_ohm_sq'], r['layer'])
              for r in rows[metal1::2]}
    max_tile = int(MAX_TILE_NM / inputs.dbu_nm)
    core_tile = int(CORE_MAX_TILE_NM / inputs.dbu_nm)
    vias = [(lo['layer'], via['layer'], hi['layer'], number(via['res_per_cut_ohm'], via['layer']))
            for lo, via, hi in zip(rows[metal1::2], rows[metal1 + 1::2], rows[metal1 + 2::2])]
    shapes = defaultdict(list)
    drawing_layers = {(layer['gds_layer'], layer['purposes']['drawing']): name
                      for name, layer in inputs.layers.items() if 'drawing' in layer['purposes']}
    for rect in cell.rectangles:
        layer = drawing_layers.get((rect.layer, rect.datatype))
        if layer is not None:
            shapes[layer].append(box(rect))
    cuts = defaultdict(list)
    for lower, via, upper, _ in vias:
        via_cuts = shapes[via]
        if any(intersection(a, b) for a, b in combinations(via_cuts, 2)):
            raise ValueError(f'Overlapping supply pad cuts on {via}')
        cuts[lower].extend(via_cuts)
        cuts[upper].extend(via_cuts)

    def measure(layer):
        contacts = {PAD_METAL: (ports[PAD_METAL], 0), layer: (ports[layer], 1)}
        graph = defaultdict(dict)
        ids = count(2)
        sheets = {metal: _sheet(shapes[metal], cuts[metal], contacts.get(metal), ohms,
                                graph, ids, core_tile if metal == CORE_METAL else max_tile)
                  for metal, ohms in metals.items()}
        for lower, via, upper, ohms in vias:
            for rect in shapes[via]:
                _link_cut(graph, sheets[lower], sheets[upper], rect, ohms)
        return _effective_resistance(graph, 0, 1)

    return {'core': measure(CORE_METAL), 'rail': measure(RAIL_METAL)}
