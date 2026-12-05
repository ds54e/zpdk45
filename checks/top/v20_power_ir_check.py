# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check pad-to-load resistance on a separate representative supply grid."""

from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass, replace
from heapq import heapify, heappop, heappush
from itertools import combinations, count, pairwise
import json
from math import fsum, isfinite
from pathlib import Path
from shutil import copyfile
import sys
from tempfile import TemporaryDirectory

from generators.digital.stdcells.lef import box
from generators.io import resistance as mesh
from generators.io import segmented
from generators.io.frame import CORE_METAL
from generators.pcells.tapvia import Inputs, ROOT
from generators.pex import corners
from generators.pex.rules import build_rule_table, load_stack, number
from generators.top.routing import Routing


CORNERS = ('low', 'typ', 'high')
CORNER_ORDER = '0 < low < typ < high'
# Project values for nominal supply in V, peak current in mA and IR budget in mV.
DOMAINS = (
    ('core', ('VDDC', 'VSSC'), 1.0, 5, 50),
    ('io', ('VDDIO', 'VSSIO'), 1.8, 10, 90),
    ('analog', ('VDD_ANALOG',), 0.75, 0.5, 10),
)
PAD_RAILS = ('VSSC', 'VDDC', 'VDDIO', 'VSSIO')
MIN_VIA_CUTS = 4
TRUNK_TILE_NM = 1000


class Violation(ValueError):
    def __init__(self, guard, message):
        super().__init__(message)
        self.guard = guard


@dataclass(frozen=True)
class Contact:
    layer: str
    bounds: tuple


@dataclass(frozen=True)
class ViaArray:
    """Stack membership of the originally routed via cuts."""

    stack: str
    layer: str
    cuts: tuple


def pad_pin(cell, net):
    terminal, = (pin for pin in cell.terminals if pin.name == net)
    contact, = (port for port in terminal.ports if port.layer == CORE_METAL)
    return terminal, contact


def bounds(rect):
    return rect.left, rect.bottom, rect.right, rect.top


def pad_landing(net, pin, placement, point, shapes):
    """Intersect the emitted landing with the placed pin and project back to the cell."""
    import klayout.db as db

    pin_box = db.Box(*box(pin.shape)).transformed(placement)
    start = db.Point(*point)
    overlaps = (pin_box & db.Box(*rect) for layer, rect in shapes if layer == CORE_METAL)
    landing = max((rect for rect in overlaps if rect.contains(start)),
                  key=lambda rect: rect.area(), default=db.Box())
    if landing.area() <= 0:
        raise Violation('pad_contact', f'{net}: route misses its {CORE_METAL} pad contact at {point}')
    return Contact(CORE_METAL, bounds(landing)), bounds(landing.transformed(placement.inverted()))


def audit_isolation(occupied):
    """Audit closed boxes so edge and point contacts are also shorts."""
    import klayout.db as db

    for layer, shapes in occupied.items():
        for (net, a), (other, b) in combinations(shapes, 2):
            if net != other and db.Box(*a).touches(db.Box(*b)):
                raise Violation('domain_isolation', f'{net} and {other} touch on {layer}')


def add_stack(router, arrays, net, name, point, lower, upper, cuts):
    start = len(router.geometry[net])
    x, y = point
    for layer, (x1, y1, x2, y2) in router.stack(lower, upper, via_cuts=cuts):
        router.add(net, layer, (x+x1, y+y1, x+x2, y+y2))
    shapes = router.geometry[net][start:]
    by_layer = defaultdict(list)
    for layer, rect in shapes:
        by_layer[layer].append(rect)
    rows = router.inputs.stack
    first, last = (next(i for i, row in enumerate(rows) if row.get('layer') == f'metal{metal}')
                   for metal in (lower, upper))
    for row in rows[first+1:last:2]:
        via = row['via_layer']
        arrays[net].append(ViaArray(name, via, tuple(by_layer[via])))
    return shapes


def add_trace(router, net, points, layer, width):
    router.path(net, points, (layer,) * (len(points)-1), (layer, layer),
                width_multiple=width)


def end_contact(router, net, point, layer):
    """Use the trace-width square at the tip as the fixture block contact."""
    x, y = point
    grid = int(router.inputs.grid)
    _, (left, bottom, right, top) = router.geometry[net][-1]
    width = min(right-left, top-bottom)
    lo = width // (2*grid) * grid
    hi = width-lo
    return Contact(layer, (max(left, x-lo), max(bottom, y-lo),
                           min(right, x+hi), min(top, y+hi)))


def draw_fixture(inputs, cells, fault=None):
    """Place inward-facing pad pairs around core trunks and two IO rail loops."""
    import klayout.db as db

    # Project geometry in database units. Pad centers align with the feed
    # columns even though the masters have different local core pin positions.
    router = Routing(inputs, (960_000, 510_000))
    arrays, feeds, loads = defaultdict(list), defaultdict(dict), defaultdict(dict)
    columns = {net: 160_000 * i for i, net in enumerate(PAD_RAILS, 1)}
    y_south, y_north = 140_000, 360_000
    for net, x in columns.items():
        _, pin = pad_pin(cells[net], net)
        center = db.Box(*box(pin.shape)).center()
        for name, rotation, y, inward in (('south', 2, y_south, 1), ('north', 0, y_north, -1)):
            offset = db.Trans(rotation, False, 0, 0) * center
            placement = db.Trans(rotation, False, x-offset.x, y-offset.y)
            start, climb = (x, y), (x, y+inward*14_000)
            if fault == 'missed_contact' and (net, name) == ('VDDC', 'south'):
                start = (x, y+9_000)
            # Exit on metal1 before climbing across the pad's metal3 rail.
            # The broad stub remains inside the width of the core contact.
            add_trace(router, net, (start, climb), CORE_METAL, 104)
            landing = router.geometry[net][-1:]
            contact, local = pad_landing(net, pin, placement, start, landing)
            cuts = 24
            if (net, name) == ('VDDC', 'south'):
                cuts = 1 if fault == 'starved_via' else MIN_VIA_CUTS
            add_stack(router, arrays, net, name, climb, 1, 9, cuts)
            feeds[net][name] = (contact, local, climb)

        starts = tuple(feed[2] for feed in feeds[net].values())
        add_trace(router, net, starts, 'metal9', 12)
        if net in ('VDDC', 'VSSC'):
            for load, y in (('ramp_ctrl', 220_000), ('SRAM', 280_000)):
                start, end = (x, y), (x+64_000, y)
                target = (net, load) == ('VDDC', 'ramp_ctrl')
                add_stack(router, arrays, net, load, start, 9, 10, MIN_VIA_CUTS)
                points, width = (start, end), 8
                if target and fault == 'narrow_trunk':
                    points = (start, (x+12_000, y), (x+12_000, 152_000),
                              (x+20_000, 152_000), (x+20_000, 212_000),
                              (x+28_000, 212_000), (x+28_000, 152_000),
                              (x+36_000, 152_000), (x+36_000, 212_000),
                              (x+44_000, 212_000), (x+44_000, 152_000),
                              (end[0], 152_000), end)
                    width = 1
                add_trace(router, net, points, 'metal10', width)
                loads[net][load] = end_contact(router, net, end, 'metal10')
        else:
            left, right = x, x+42_000
            south, north = 200_000, 300_000
            sink = (right, 250_000)
            # The left edge of each loop is the feed column.
            add_trace(router, net, ((left, south), (right, south), sink), 'metal9', 8)
            loads[net]['active_io_ring'] = end_contact(router, net, sink, 'metal9')
            add_trace(router, net, (sink, (right, north), (left, north)), 'metal9', 8)

    net = 'VDD_ANALOG'
    a, b = (800_000, 230_000), (800_000, 280_000)
    source, sink = (770_000, a[1]), (830_000, b[1])
    add_trace(router, net, (a, source), 'metal8', 8)
    feeds[net]['LDO.VOUT'] = (end_contact(router, net, source, 'metal8'), None, source)
    add_stack(router, arrays, net, 'LDO', a, 8, 9, 8)
    add_trace(router, net, (a, b), 'metal9', 8)
    add_stack(router, arrays, net, 'COMPARATOR', b, 9, 10, 8)
    add_trace(router, net, (b, sink), 'metal10', 8)
    loads[net]['COMPARATOR.VDD'] = end_contact(router, net, sink, 'metal10')
    audit_isolation(router.occupied)
    return router, arrays, feeds, loads


def measure_pad(cell, base, net, stack_roots, cache, landing=None):
    """Adapt the segmented terminal name to the legacy solver's supply roles."""
    terminal, contact = pad_pin(cell, net)
    if landing is not None:
        shape = replace(contact.shape, **dict(zip(('x1', 'y1', 'x2', 'y2'), landing, strict=True)))
        terminal = replace(terminal, ports=tuple(replace(port, shape=shape) if port == contact
                                                 else port for port in terminal.ports))
    probe = replace(cell, name=base, terminals=(replace(terminal, name=base.removeprefix('IO_')),),
                    labels=(), devices=())
    if probe not in cache:
        cache[probe] = {name: mesh.supply_resistances(probe, root=stack_roots[name]) for name in CORNERS}
    return cache[probe]


def pad_rows(name, rows, path):
    values = [rows[corner][path] for corner in CORNERS]
    if any(not isfinite(value) or not 0 < value <= mesh.SUPPLY_PATH_LIMIT_OHM for value in values):
        raise Violation('pad_resistance', f'{name}: {path} exceeds the {mesh.SUPPLY_PATH_LIMIT_OHM} Ω pad limit')
    check_monotonic(f'{name}.{path}', values)


def check_monotonic(name, values):
    low, typ, high = values
    if not 0 < low < typ < high or not isfinite(high):
        raise Violation('corner_order', f'{name}: expected {CORNER_ORDER}, got {values}')


def make_corner_roots(inputs, stack, selections, work):
    """Provide scaled electrical inputs to the nominal-only pad solver."""
    roots = {'typ': inputs.root}
    for name in ('low', 'high'):
        corner = selections[name]
        document = deepcopy(stack)
        stated = {}
        for row in document['rows']:
            if row.get('layer', '').startswith('metal'):
                key, factor = 'sheet_res_ohm_sq', corner.metal_sheet_r_multiplier
            elif row.get('via_layer', '').startswith('via'):
                key, factor = 'via_res_ohm', corner.via_r_per_cut_multiplier
            else:
                continue
            row[key]['value'] *= float(factor)
            if key == 'via_res_ohm':
                stated[row['via_layer']] = row[key]['value']
        # The resistivity-formula diagnostic stays nominal. Scale only the
        # stated resistance, which the rule table uses for the actual cut.
        for exception in document['via_resistance_exceptions']:
            exception['stated_ohm'] = stated[exception['via_layer']]
        root = work/name
        tech = root/'tech'
        tech.mkdir(parents=True)
        for filename in ('layers.json', 'rules.json'):
            copyfile(inputs.root/'tech'/filename, tech/filename)
        (tech/'stack.json').write_text(json.dumps(document))
        roots[name] = root
    return roots


def conductor_mesh(routing, net, arrays, contacts, table):
    """Mesh the rectangle unions with ideal electrodes at ports and via arrays.

    All drawn cut footprints in one array share a terminal on each side,
    giving the mandated parallel-cut resistance. The sheet mesh retains the
    rest of the drawn metal, including spreading into and out of each array.
    """
    import klayout.db as db

    rows = table['rows']
    metal_ohms = {row['layer']: number(row['sheet_res_ohm_sq'], row['layer'])
                  for row in rows if row['layer'].startswith('metal')}
    vias = {via['layer']: (lower['layer'], upper['layer'], number(via['res_per_cut_ohm'], via['layer']))
            for lower, via, upper in zip(rows, rows[1:], rows[2:]) if via['layer'].startswith('via')}
    shapes = defaultdict(list)
    for layer, rect in routing.geometry[net]:
        shapes[layer].append(rect)
    recorded = Counter((array.layer, cut) for array in arrays for cut in array.cuts)
    drawn = Counter((layer, rect) for layer in vias for rect in shapes.get(layer, ()))
    for layer, rect in drawn:
        x1, y1, x2, y2 = rect
        if not (x2 > x1 and y2 > y1):
            raise Violation('via_geometry', f'{net}: {layer} cut {rect} has non-positive width or height')
    if (drawn.keys() - recorded.keys() or any(copies != 1 for copies in drawn.values())
            or any(copies != 1 for copies in recorded.values())):
        raise Violation('via_geometry', f'{net}: via arrays do not match unique emitted cuts')
    for layer in vias:
        if any(db.Box(*a).overlaps(db.Box(*b)) for a, b in combinations(shapes.get(layer, ()), 2)):
            raise Violation('via_geometry', f'{net}: overlapping cuts on {layer}')

    ids = count()
    terminals = {label: next(ids) for label in contacts}
    electrodes = defaultdict(list)
    for label, contact in contacts.items():
        electrodes[contact.layer].append((terminals[label], contact.bounds))

    edges = []
    via_counts = defaultdict(dict)
    for array in arrays:
        surviving_cuts = [cut for cut in array.cuts if (array.layer, cut) in drawn]
        n = len(surviving_cuts)
        if n < MIN_VIA_CUTS:
            raise Violation('via_count', f'{net}.{array.stack}: {array.layer} has {n} cuts, needs {MIN_VIA_CUTS}')
        via_counts[array.stack][array.layer] = n
        lower, upper, cut_ohms = vias[array.layer]
        lo, hi = next(ids), next(ids)
        for node, layer in ((lo, lower), (hi, upper)):
            electrodes[layer].extend((node, cut) for cut in surviving_cuts)
        edges.append((lo, hi, 'via', cut_ohms/n))

    # Contract tiles touching the same ideal electrode. Adjacent via levels
    # may share metal under their plates, which joins the two electrodes.
    parent = {}

    def node_root(node):
        while node in parent:
            node = parent[node]
        return node

    tile = int(TRUNK_TILE_NM/routing.inputs.dbu_nm)
    for layer, sheet_ohms in metal_ohms.items():
        plates = electrodes[layer]
        if layer not in shapes and not plates:
            continue
        edges.extend(sheet_edges(net, layer, shapes[layer], plates, sheet_ohms,
                                 ids, tile, parent, node_root))
    links = [(node_root(a), node_root(b), kind, ohms) for a, b, kind, ohms in edges]
    links = [(a, b, kind, ohms) for a, b, kind, ohms in links if a != b]
    terminals = {label: node_root(node) for label, node in terminals.items()}
    graph = defaultdict(set)
    for a, b, _, _ in links:
        graph[a].add(b)
        graph[b].add(a)
    reached = reachable(graph, next(iter(terminals.values())))
    if set(terminals.values()) - reached:
        raise Violation('open_trunk', f'{net}: disconnected trunk contact')
    return links, terminals, dict(via_counts)


def sheet_edges(net, layer, shapes, plates, sheet_ohms, ids, tile, parent, node_root):
    mesh_bounds = shapes + [rect for _, rect in plates]
    xs = mesh._mesh_edges(mesh_bounds, 0, tile)
    ys = mesh._mesh_edges(mesh_bounds, 1, tile)
    widths = [b-a for a, b in pairwise(xs)]
    heights = [b-a for a, b in pairwise(ys)]
    tiles = {(i, j) for x1, y1, x2, y2 in shapes
             for i in mesh._span(xs, x1, x2) for j in mesh._span(ys, y1, y2)}
    contacted = {}
    for electrode, (x1, y1, x2, y2) in plates:
        for i in mesh._span(xs, x1, x2):
            for j in mesh._span(ys, y1, y2):
                key = (i, j)
                if key not in tiles:
                    raise Violation('open_trunk', f'{net}: electrode extends off {layer}')
                if key in contacted:
                    a, b = node_root(contacted[key]), node_root(electrode)
                    if a != b:
                        parent[a] = b
                contacted[key] = electrode

    nodes = dict(contacted)
    nodes.update((key, next(ids)) for key in sorted(tiles-contacted.keys()))
    for (i, j), a in nodes.items():
        for key, steps, offset, across in (
            ((i+1, j), widths, i, heights[j]),
            ((i, j+1), heights, j, widths[i]),
        ):
            if key not in nodes:
                continue
            b = nodes[key]
            # An ideal contact fixes voltage at its boundary. Only the
            # non-electrode half tiles contribute to the sheet distance.
            distance = (steps[offset]*((i, j) not in contacted) +
                        steps[offset+1]*(key not in contacted))/2
            if distance:
                yield a, b, 'metal', sheet_ohms*distance/across
            else:
                a_root, b_root = node_root(a), node_root(b)
                if a_root != b_root:
                    parent[a_root] = b_root


def reachable(graph, source):
    seen, pending = {source}, [source]
    while pending:
        for neighbor in graph[pending.pop()]:
            if neighbor not in seen:
                seen.add(neighbor)
                pending.append(neighbor)
    return seen


def solve_path(edges, source, sink):
    """Kron-reduce to two ports, then recover branch currents for the breakdown."""
    graph = defaultdict(dict)
    for a, b, _, ohms in edges:
        mesh._add_link(graph, a, b, 1/ohms)
    if source == sink:
        raise Violation('open_trunk', 'Source and load must be distinct electrodes')
    seen = reachable(graph, source)
    if sink not in seen:
        raise Violation('open_trunk', 'No conducting path from source to load')

    queue = [(len(graph[node]), node) for node in seen - {source, sink}]
    heapify(queue)
    removed = []
    while queue:
        degree, node = heappop(queue)
        if node not in graph or len(graph[node]) != degree:
            continue
        links = tuple(graph.pop(node).items())
        total = fsum(g for _, g in links)
        removed.append((node, links, total))
        for i, (a, ga) in enumerate(links):
            del graph[a][node]
            for b, gb in links[i+1:]:
                mesh._add_link(graph, a, b, ga*gb/total)
        for a, _ in links:
            if a not in (source, sink):
                heappush(queue, (len(graph[a]), a))

    resistance = 1/graph[source][sink]
    volts = {source: resistance, sink: 0.0}
    for node, links, total in reversed(removed):
        volts[node] = fsum(volts[a]*g for a, g in links)/total
    # With 1 A at the source, dissipated power by element class equals
    # that class's contribution to the effective resistance.
    power = defaultdict(list)
    for a, b, kind, ohms in edges:
        if a in seen:
            power[kind].append((volts[a]-volts[b])**2/ohms)
    metal, via, pad = (fsum(power[kind]) for kind in ('metal', 'via', 'pad'))
    return dict(R_metal_ohm=metal, R_via_ohm=via, R_total_ohm=metal+via,
                R_pad_ohm=pad, R_plate_to_load_ohm=resistance)


def measure_fixture(fixture, cells, catalog, table, selections, stack_roots, cache):
    routing, arrays, feeds, loads = fixture
    pads, trunks = {}, {}
    for net, sources in feeds.items():
        contacts = {name: feed[0] for name, feed in sources.items()} | loads[net]
        edges, nodes, counts = conductor_mesh(routing, net, arrays[net], contacts, table)
        landings = {}
        if net in cells:
            cell = cells[net]
            base = catalog[cell.name].base
            whole = measure_pad(cell, base, net, stack_roots, cache)
            for path in ('core', 'rail'):
                pad_rows(cell.name, whole, path)
            for name, (_, local, _) in sources.items():
                landings[name] = measure_pad(cell, base, net, stack_roots, cache, local)
                pad_rows(f'{cell.name}.{name}', landings[name], 'core')
            pads[cell.name] = {
                corner: dict(plate_to_core_ohm=whole[corner]['core'],
                             plate_to_rail_ohm=whole[corner]['rail'],
                             plate_to_landing_ohm={name: rows[corner]['core']
                                                   for name, rows in landings.items()})
                for corner in CORNERS
            }

        results = {load: {} for load in loads[net]}
        for corner in CORNERS:
            selection = selections[corner]
            scale = {'metal': float(selection.metal_sheet_r_multiplier),
                     'via': float(selection.via_r_per_cut_multiplier)}
            scaled = [(a, b, kind, ohms*scale[kind]) for a, b, kind, ohms in edges]
            if landings:
                # All plates on a rail see the same ideal board supply. The
                # pad paths and their shared or parallel branches stay in the
                # same circuit, so current divides by the actual impedances.
                source = -1
                scaled.extend((source, nodes[name], 'pad', rows[corner]['core'])
                              for name, rows in landings.items())
            else:
                source = nodes[next(iter(sources))]
            for load in results:
                results[load][corner] = solve_path(scaled, source, nodes[load])
        for load, rows in results.items():
            for key in ('R_total_ohm', 'R_plate_to_load_ohm'):
                check_monotonic(f'{net}.{load}.{key}', [rows[corner][key] for corner in CORNERS])
        trunks[net] = dict(sources=tuple(sources), via_cut_counts=counts, loads=results)
    return pads, trunks


def domain_results(trunks):
    """Use the full domain current at each possible load and take the largest drop."""
    results = {}
    for domain, rails, voltage, peak_ma, limit_mv in DOMAINS:
        loads = trunks[rails[0]]['loads']
        keys = ('R_metal_ohm', 'R_via_ohm', 'R_total_ohm', 'R_pad_ohm', 'R_plate_to_load_ohm')
        rows = {}
        for corner in CORNERS:
            cases = {}
            for load in loads:
                parts = [trunks[net]['loads'][load][corner] for net in rails]
                cases[load] = {key: fsum(part[key] for part in parts) for key in keys}
            load = max(cases, key=lambda name: cases[name]['R_plate_to_load_ohm'])
            rows[corner] = dict(load=load, **cases[load],
                                ir_drop_mv=cases[load]['R_plate_to_load_ohm']*peak_ma)
        drops = [rows[corner]['ir_drop_mv'] for corner in CORNERS]
        check_monotonic(domain, drops)
        if drops[-1] > limit_mv:
            raise Violation('ir_drop', f'{domain}: {rows["high"]["load"]} high-corner IR drop '
                            f'{drops[-1]:.6f} mV exceeds {limit_mv} mV')
        results[domain] = dict(rails=rails, nominal_voltage_v=voltage, peak_current_ma=peak_ma,
                               limit_mv=limit_mv, worst_case_ir_drop_mv=drops[-1], corners=rows)
    return results


def check_short(router):
    """Route the planted IO spur alone, then test both checks against its geometry."""
    isolated = Routing(router.inputs, router.die)
    # The IO feed sits next to the core supply in the fixture.
    net, layer = 'VDDIO', 'metal9'
    add_trace(isolated, net, ((480_000, 245_000), (308_000, 245_000)), layer, 8)
    _, rect = isolated.geometry[net][0]
    try:
        router.occupy(net, layer, rect)
    except ValueError as exc:
        if 'Two nets VDDIO and VDDC on one point of metal9' not in str(exc):
            raise
        occupied_message = str(exc)
    else:
        raise ValueError('Routing.occupy accepted the cross-domain short')

    combined = router.occupied | {
        layer: router.occupied[layer] + isolated.occupied[layer],
    }
    try:
        audit_isolation(combined)
    except Violation as exc:
        if exc.guard != 'domain_isolation' or 'VDDC and VDDIO touch on metal9' not in str(exc):
            raise
        return dict(status='caught', guard=exc.guard, diagnostic=str(exc),
                    router_diagnostic=occupied_message)
    raise ValueError('Isolation audit accepted the cross-domain short')


def run_check(selections, *, root=ROOT):
    inputs = Inputs(root)
    catalog = segmented.catalog()
    cells = {net: segmented.build_cell(catalog[f'IO_{net}'], root=root) for net in PAD_RAILS}
    stack = load_stack(inputs.root/'tech/stack.json')
    table = build_rule_table(stack)
    build = inputs.root/'build'
    build.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=build) as scratch:
        stack_roots = make_corner_roots(inputs, stack, selections, Path(scratch))
        cache = {}

        def evaluate(fixture):
            pads, trunks = measure_fixture(fixture, cells, catalog, table, selections, stack_roots, cache)
            return pads, trunks, domain_results(trunks)

        baseline = draw_fixture(inputs, cells)
        pads, trunks, domains = evaluate(baseline)
        controls = {}
        for fault, guard in (('narrow_trunk', 'ir_drop'), ('starved_via', 'via_count'),
                             ('missed_contact', 'pad_contact')):
            try:
                evaluate(draw_fixture(inputs, cells, fault))
            except Violation as exc:
                if exc.guard != guard:
                    raise
                controls[fault] = dict(status='caught', guard=exc.guard, diagnostic=str(exc))
            else:
                raise ValueError(f'{fault}: control passed without triggering {guard}')
        controls['cross_domain_short'] = check_short(baseline[0])
    return dict(status='pass', corner_order=CORNER_ORDER, corner_monotonic=True,
                domain_isolation=True, pads=pads, trunks=trunks, domains=domains,
                negative_controls=controls)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    code = 0
    try:
        selections = {name: corners.load_corner(name, kit_root=ROOT/'build/pdk') for name in CORNERS}
        report = run_check(selections)
    except (ValueError, OSError) as exc:
        report = dict(status='fail', diagnostic=str(exc))
        print(str(exc), file=sys.stderr)
        code = 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False)+'\n')
    return code


if __name__ == '__main__':
    raise SystemExit(main())
