# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Adapt verified geometry and SI wire RC to the routed network contract."""

from collections import defaultdict
from dataclasses import replace
import json
from math import fsum, isfinite
from pathlib import Path

from generators.klayout import release
from generators.pex import corners, extract, layout_rc, spice_writer
from generators.pex.rules import number, positive


def installed_corner(pdk, selector):
    """Validate the approved corner table against the selected kit's release."""
    return corners._load_corner(selector, kit_root=pdk, checkout_root=pdk)


def installed_technology(pdk):
    """Build the native layer map from the selected kit's verified declarations."""
    table = release.read(pdk / 'libs.tech/pex/rules.json')
    extract.check_consistency(table, release.read(pdk / 'tech/stack.json'))
    layers = release.read(pdk / 'tech/layers.json')
    rules = release.read(pdk / 'tech/rules.json')['rules']
    names = {row['name']: row for row in layers['layers']}
    widths = {layer: row['value'] for row in rules if row['kind'] == 'width' for layer in row['layers']}
    grid = next(row['value'] for row in rules if row['id'] == 'GRID.1')
    tech = dict(dbu_nm=positive(layers['database_unit_nm']['value'], 'DBU'),
                grid_nm=positive(grid, 'manufacturing grid') / 1000, layers={})
    rows = table['rows']
    for i, row in enumerate(rows):
        name = row['layer']
        layer = names[name]
        item = dict(id=i, gds=[layer['gds_layer'], layer['purposes']['drawing']], type=row['type'])
        if row['type'] == 'conductor':
            item.update(resistance=number(row['sheet_res_ohm_sq'], name),
                        min_width_nm=positive(widths[name], name), algorithm='SquareCounting')
        else:
            size = number(row['via_size_nm'], name)
            item.update(resistance=number(row['res_per_cut_ohm'], name) * (size / 1000)**2,
                        cut_size_nm=size, min_width_nm=size, merge_distance=0,
                        bottom=rows[i - 1]['layer'], top=rows[i + 1]['layer'])
        tech['layers'][name] = item
    return tech


def resistance_request(regions, pins, vertices, *, pdk, corner, result):
    from klayout.db import Point as LayoutPoint

    return dict(pdk=str(pdk), corner=corner, result=str(result),
                regions={n: {l: [str(p) for p in r.each()] for l, r in geo.items()}
                         for n, geo in regions.items()},
                pins={n: {t: [(layer, (shape.x, shape.y) if isinstance(shape, LayoutPoint) else str(shape))
                              for layer, shape in items] for t, items in ps.items()}
                      for n, ps in pins.items()},
                vertices=vertices)


def run_native_resistance(request):
    """Decode the staged job inside KLayout and use the shared network solver."""
    import pya
    from .native import resistance

    extract.application_version(pya.Application.instance().version())
    job = release.read(Path(request))
    pdk = Path(job['pdk'])
    corner = installed_corner(pdk, job['corner'])
    tech = spice_writer.metal_technology(installed_technology(pdk))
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


def exclusion(logical):
    if logical.kind == 'pg':
        return 'power-ground'
    if len(logical.terminals) == 1:
        return 'one-terminal-stub'
    return None


def network_elements(inventory, resistance):
    # KLayout's embedded Python imports this module only for resistance extraction.
    from .spef import Point, Resistor, RoutedNet

    nets = {}
    for name, logical in inventory.nets.items():
        reason = exclusion(logical)
        if reason is not None:
            nets[name] = RoutedNet(logical.kind, exclusion=reason)
            continue
        native = resistance[name]
        nets[name] = RoutedNet(
            logical.kind, {int(index): Point(*point) for index, point in native['points'].items()},
            native['landings'], resistors=tuple(Resistor(*r) for r in native['resistors']))
    return nets


def assemble(inventory, resistance, request, field, corner, dbu_nm, *, pdk=None):
    """Keep stub coupling as a shunt and preserve mutuals between annotated nets."""
    from .allocation import cap_spans, closest
    from .spef import Ground, Mutual

    nets = network_elements(inventory, resistance)
    for name, logical in inventory.nets.items():
        if nets[name].exclusion != exclusion(logical):
            raise ValueError(f'{name}: exclusion differs from the logical inventory')
    report = field['report']
    widths = [notice for notice in report['notices'] if 'width beyond' in notice]
    if widths:
        raise ValueError(', '.join(widths))
    annotated = {name for name, net in nets.items() if net.exclusion is None}
    caps = layout_rc.scale_capacitances(field['caps'], corner)
    pairs = {(cap['a'], cap['b']) for cap in caps if cap['a'] in annotated or cap['b'] in annotated}
    sections = cap_spans(request, report, pdk=pdk, pairs=pairs)
    ground, mutual = defaultdict(list), defaultdict(list)
    ledger = []
    for cap in caps:
        a, b, farads = cap['a'], cap['b'], cap['farads']
        if not isfinite(farads) or farads <= 0:
            raise ValueError(f'Invalid field capacitance on {(a, b)}')
        pair = a, b
        unknown = set(pair) - nets.keys() - {request['substrate']}
        if unknown:
            raise ValueError(f'Unknown field capacitance nets: {sorted(unknown)}')
        included = sorted(annotated.intersection(pair))
        if not included:
            ledger.append({**cap, 'treatment': 'reference-only'})
            continue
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
