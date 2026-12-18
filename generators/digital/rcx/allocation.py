# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Place the delivered field solver's net-pair totals on the native wire graph.

Use the overlap midpoint and length for facing parallel sides, and the
projected overlap midpoint and plate charge for vertical terms. Keep the locations
separate from the field calculation. In particular, redistribute a signed
plane correction within the pair's positive total, never as a negative
capacitor in the timing graph.
"""

from collections import defaultdict
from math import fsum

from generators.pex import capacitance
from generators.pex.coefficients import Coefficients


def _pair(a, b):
    return tuple(sorted((a, b)))


def _point(layer, axis, along, across):
    return (layer, along, across) if axis == 0 else (layer, across, along)


def lateral_spans(request, pairs, planes):
    """Find facing intervals of the nearest wire within the model's cutoff."""
    if not pairs:
        return {}
    order = request['order']
    shapes = [capacitance.Shape(s['net'], s['layer'], s['rect']) for s in request['shapes']]
    grouped = capacitance.grouped_geometry(shapes, order, ())
    geometry = [shape for layer in grouped.values() for shape in layer]
    spans = defaultdict(list)

    def covering(layer, axis, along, across, inward):
        for shape in grouped.get(layer, ()):
            box = shape.rect
            lo, hi = box[1-axis], box[3-axis]
            if box[axis] < along < box[axis+2] and (
                lo < across < hi or inward > 0 and across == lo or inward < 0 and across == hi
            ):
                return True
        return False

    for layer, wires in grouped.items():
        index = order.index(layer)
        for edge in capacitance.edges(wires):
            axis = edge.axis
            endpoints = sorted({edge.low, edge.high} | {
                v for shape in geometry for v in (shape.rect[axis], shape.rect[axis+2])
                if edge.low < v < edge.high})
            for low, high in zip(endpoints, endpoints[1:]):
                mid = (low + high) / 2
                cross = capacitance._crossings(wires, axis, mid)
                outside = [(a-edge.coordinate if edge.normal > 0 else edge.coordinate-b, a, b, net)
                           for a, b, net in cross
                           if (a > edge.coordinate if edge.normal > 0 else b < edge.coordinate)]
                if not outside:
                    continue
                gap, a, b, net = min(outside)
                pair = _pair(edge.net, net)
                if pair not in pairs:
                    continue
                own_left, own_right = next((left, right) for left, right, name in cross
                                           if name == edge.net and edge.coordinate ==
                                           (right if edge.normal > 0 else left))
                if own_right - own_left > edge.high - edge.low:
                    continue
                covers = lambda name: covering(name, axis, mid, edge.coordinate, -edge.normal)
                lower = next((name for name in reversed(order[:index]) if covers(name)), 'substrate')
                upper = next((name for name in order[index+1:] if covers(name)), 'open')
                settings, _, _ = planes.environment(layer, lower, upper)
                if gap <= settings['cutoff']:
                    sites = {edge.net: _point(layer, axis, mid, (own_left + own_right) / 2),
                             net: _point(layer, axis, mid, (a + b) / 2)}
                    spans[pair].append((high - low, sites))
    return spans


def cap_spans(request, report, *, pdk=None, pairs=None):
    """Use the solver's own audited vertical tiles and trace the lateral overlap."""
    terms = defaultdict(dict)
    for row in report['components']:
        pair = row['a'], row['b']
        if pairs is None or pair in pairs:
            terms[pair][row['kind']] = row['farads']
    if not terms:
        return {}
    planes = Coefficients(pdk) if pdk is not None else Coefficients()
    lateral = lateral_spans(request, {pair for pair, values in terms.items() if values.get('lateral', 0) > 0},
                            planes)
    vertical = defaultdict(list)
    substrate_edges = defaultdict(list)
    densities = {}
    for tile in report['area_tiles']:
        a, b = tile['a'], tile['b']
        pair = _pair(a, b)
        if pair not in terms:
            continue
        x0, y0, x1, y1 = tile['rect']
        x, y = (x0 + x1) / 2, (y0 + y1) / 2
        upper, lower = tile['upper'], tile['lower']
        if (upper, lower) not in densities:
            _, _, env = planes.environment(upper, lower, 'open')
            # plates(1) gives F/m for a 1 nm width. Convert to F/nm².
            densities[upper, lower] = env.plates(1)[0] * 1e-9
        farads = densities[upper, lower] * (x1 - x0) * (y1 - y0)
        vertical[pair].append((farads, {a: (upper, x, y), b: (lower, x, y)}))
    for edge in report['substrate_edges']:
        net = edge['net']
        pair = _pair(net, request['substrate'])
        if pair not in terms:
            continue
        span = edge['high'] - edge['low']
        point = _point(edge['layer'], edge['axis'], (edge['high'] + edge['low']) / 2, edge['coordinate'])
        substrate_edges[pair].append((span, {net: point}))

    result = {}
    for pair, values in terms.items():
        plane = fsum(value for kind, value in values.items() if kind != 'lateral')
        # A positive fringe term with audited substrate edges has its own
        # locations. A signed correction stays with the plate allocation.
        edges = substrate_edges.get(pair)
        edge_amount = min(plane, max(0.0, values.get('fringe', 0.0))) if edges else 0.0
        tiles = vertical.get(pair)
        if not tiles and edges:
            edge_amount = plane
        sides = ((values.get('lateral', 0.0), lateral.get(pair)),
                 (plane - edge_amount, tiles), (edge_amount, edges))
        sites = []
        for amount, spans in sides:
            if amount <= 0:
                continue
            if not spans:
                raise ValueError(f'Missing contributing capacitance overlap for {pair}')
            size = fsum(weight for weight, _ in spans)
            sites.extend((amount * weight / size, points) for weight, points in spans)
        if sites:
            weight = fsum(amount for amount, _ in sites)
            result[pair] = [(amount / weight, points) for amount, points in sites]
    return result


def closest(anchors, point, dbu_nm):
    layer, x, y = point
    candidates = [(node, xyz) for node, xyz in anchors if xyz[2] == layer]
    if not candidates:
        # The native reducer can eliminate a layer that contains only short
        # enclosures. The remaining same-net node nearest the projection
        # carries that enclosure charge.
        candidates = anchors
    return min(candidates, key=lambda item: (
        (item[1][0] * dbu_nm - x)**2 + (item[1][1] * dbu_nm - y)**2, item[0]))[0]
