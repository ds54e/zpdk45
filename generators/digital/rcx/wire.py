# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Adapt verified geometry and SI wire RC to the routed network contract."""

from collections import defaultdict
from dataclasses import replace
from math import fsum

from .allocation import cap_spans, closest
from .spef import Ground, Mutual, Point, Resistor, RoutedNet
from generators.pex.layout_rc import scale_capacitances


def resistance_request(regions, pins, vertices, *, pdk, corner, result):
    from klayout.db import Point as LayoutPoint

    return dict(pdk=str(pdk), corner=corner, result=str(result),
                regions={n: {l: [str(p) for p in r.each()] for l, r in geo.items()}
                         for n, geo in regions.items()},
                pins={n: {t: [(layer, (shape.x, shape.y) if isinstance(shape, LayoutPoint) else str(shape))
                              for layer, shape in items] for t, items in ps.items()}
                      for n, ps in pins.items()},
                vertices=vertices)


def segment_sites(records, pins, db):
    """Keep a native vertex at each saved wire rectangle's longitudinal centre."""
    sites = set()
    by_layer = defaultdict(list)
    for shapes in pins.values():
        for layer, poly in shapes:
            by_layer[layer].append(poly)
    for layer, left, bottom, right, top in records:
        center = db.Box(left, bottom, right, top).center()
        if not any(center == shape if isinstance(shape, db.Point) else shape.inside(center)
                   for shape in by_layer[layer]):
            sites.add((layer, center.x, center.y))
    return sorted(sites)


def network_elements(inventory, resistance):
    nets = {}
    for name, logical in inventory.nets.items():
        if logical.kind == 'pg' or len(logical.terminals) == 1:
            reason = 'power-ground' if logical.kind == 'pg' else 'one-terminal-stub'
            nets[name] = RoutedNet(logical.kind, exclusion=reason)
            continue
        native = resistance[name]
        nets[name] = RoutedNet(
            logical.kind, {int(index): Point(*point) for index, point in native['points'].items()},
            native['landings'], resistors=tuple(Resistor(*r) for r in native['resistors']))
    return nets


def assemble(inventory, resistance, request, field, corner, dbu_nm):
    """Collapse return conductors to AC reference and preserve all other mutuals."""
    nets = network_elements(inventory, resistance)
    report = field['report']
    widths = [notice for notice in report['notices'] if 'width beyond' in notice]
    if widths:
        raise ValueError(', '.join(widths))
    sections = cap_spans(request, report)
    ground, mutual = defaultdict(list), defaultdict(list)
    ledger = []
    for cap in scale_capacitances(field['caps'], corner):
        a, b, farads = cap['a'], cap['b'], cap['farads']
        pair = a, b
        included = sorted(n for n in pair if n in nets and nets[n].exclusion is None)
        reduced = {**cap, 'treatment': 'reference-only'}
        if not included:
            ledger.append(reduced)
            continue
        if any(n != request['substrate'] and n not in included and nets[n].kind != 'pg' for n in pair):
            raise ValueError(f'Coupling to an excluded non-supply net on {pair}')
        locations = sections.get(pair)
        if not locations:
            raise ValueError(f'Missing capacitor locations on {pair}')
        shares = [(fraction, tuple((n, closest(resistance[n]['anchors'], positions[n], dbu_nm))
                                   for n in included)) for fraction, positions in locations]
        nodes = defaultdict(list)
        for fraction, ends in shares:
            nodes[ends].append(farads * fraction)
        bucket = ground if len(included) == 1 else mutual
        elements = []
        for ends, contributions in sorted(nodes.items()):
            value = fsum(contributions)
            if value > 0:
                bucket[ends].append(value)
                elements.append(dict(nodes=ends, farads=value))
        ledger.append({**cap, 'treatment': 'ground' if len(included) == 1 else 'mutual', 'nodes': elements})
    by_net = defaultdict(list)
    for ((name, node),), values in sorted(ground.items()):
        by_net[name].append(Ground(node, fsum(values)))
    nets = {name: replace(net, ground=tuple(by_net[name])) for name, net in nets.items()}
    mutuals = tuple(Mutual(a, b, fsum(values)) for (a, b), values in sorted(mutual.items()))
    return nets, mutuals, ledger
