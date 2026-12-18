#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Probe local 2.5D routed capacitance and write deterministic SPEF."""

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python

require_python()

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import ctypes
from decimal import Decimal, localcontext
import errno
from fractions import Fraction
from hashlib import file_digest, sha256
from heapq import heapify, heappop, heappush
from itertools import combinations
from math import fsum, isfinite, isqrt, ulp
import json
import os
import re
import resource
import subprocess
import tempfile
import time
from types import ModuleType

from checks.digital.routed_spef.reader import _alias_labels, read_spef
from generators.digital.flow.physical import inventory as saved_inventory, placement_rows, terminal_boxes
from generators.digital.flow.scripts import tap_master
from generators.digital.rcx import geometry, routed, spef, wire
from generators.klayout import manifest
from generators.pex import corners, extract, layout_rc
from tools import field_rc
# The extractor itself is a permanent helper; these names are re-exports.
from tools.field_rc import (
    DEFAULT_TRUNC_PCT, EXTRACTOR, HALO_NM, MESH_TOL, OPEN, SUBSTRATE, BoxIndex, CapacitanceNodes,
    Coefficients, Design, PlateCoverage, Scanline, Segment, TransverseRuns, UncappedCoefficients,
    blake2b, bounds, box_coordinates, bracket_metrics, coalesced_cross_sections, compute,
    conductor_segments, cross_section_indexes, edge_sections, exposed_boundaries, field_stripe,
    indexed_contacts, indexed_segment_sites, intersects, mask_indexes, plane_name, plate_terms,
    polygon_edges, polygon_rectangles, region_rectangles, relative_box, run_stripe, scan_field,
    segment_sides, stencil, sweep_edges, temperature_factor, unshielded_areas, window_extensions,
)

ROOT = Path(__file__).resolve().parents[1]
ACCURACY_PCT = 2.0
ELMORE_MIN_DELAY_S = 1e-14
AT_FDCWD = -100
RENAME_NOREPLACE = 1
BENCHMARK_LIMITS = ((25_000, 60), (100_000, 75))


def corner_for(selector):
    path = ROOT / 'tech' / corners.FILENAME
    table = corners.parse_corners(path.read_bytes(), path.name)
    if selector not in table:
        raise ValueError(f'Unsupported wire corner {selector}')
    return table[selector]


def synthetic(cells, corner, *, stack=False, long_crossings=False):
    """Repeat routed cells with facing lower wires and orthogonal upper wires."""
    if type(cells) is not int or cells < 1:
        raise ValueError('Cell count must be a positive integer')
    tech = extract.technology()
    dbu = tech['dbu_nm']
    units = round(1000 / dbu)
    pitch = 14 * units
    columns = isqrt(cells - 1) + 1
    segments, logical, nets = [], {}, {}
    layers = {n: tech['layers'][f'metal{n}'] for n in range(1, 11)}
    widths = {n: round(row['min_width_nm'] / dbu) for n, row in layers.items()}
    rc_factor = float(corner.metal_sheet_r_multiplier)
    for cell in range(cells):
        row, col = divmod(cell, columns)
        low = 1 + cell % 9 if stack else 1
        high = low + 1
        x, y = col * pitch, row * pitch
        a, b = widths[low], widths[high]
        length = 4 * units
        low_pitch = max(3 * a, units)
        crosses_stripe = long_crossings and row == 0
        high_end = y + (pitch + 2 * units if crosses_stripe else 4 * units)
        high_x = x + (2 * units if crosses_stripe else units)
        shapes = ((low, (x, y, x + length, y + a), 0),
                  (low, (x, y + low_pitch, x + length, y + low_pitch + a), 0),
                  (high, (high_x, y - units, high_x + b, high_end), 1))
        for wire_index, (layer, box, axis) in enumerate(shapes):
            name = f'n{cell:08d}_{wire_index}'
            terminals = (spef.Terminal(f'{name}_in', 'I'), spef.Terminal(f'{name}_out', 'O'))
            logical[name] = spef.LogicalNet('signal', terminals)
            segments.append(Segment(name, layer, box))
            x0, y0, x1, y1 = box
            mid = (x0 + x1) // 2, (y0 + y1) // 2
            positions = ((x0, mid[1]), mid, (x1, mid[1])) if axis == 0 else (
                (mid[0], y0), mid, (mid[0], y1))
            nodes = {index: spef.Point(*point, f'metal{layer}')
                     for index, point in enumerate(positions, 1)}
            ohms = layers[layer]['resistance'] * rc_factor * (box[axis + 2] - box[axis]) / widths[layer]
            nets[name] = spef.RoutedNet('signal', nodes, {terminals[0].name: 1, terminals[1].name: 3},
                                       resistors=(spef.Resistor(1, 2, ohms / 2),
                                                  spef.Resistor(2, 3, ohms / 2)))
    identity = sha256(f'grid-v1:{cells}:{stack}:{long_crossings}:{units}'.encode('ascii')).hexdigest()
    return Design(segments, spef.Inventory('routed_grid', logical), nets, units, identity, {})


def indexed_accesses(layout, top, cells, layers, route, masks, db, *, hierarchical=()):
    """Audit named accesses and check nearby M1 for unowned master contact."""
    # Use the native label, transform, and marker checks. With no routed
    # masks supplied, its foreign-metal loop has no pairs to check.
    geometry.verify_accesses(layout, top, cells, layers, route, {}, db, hierarchical=hierarchical)
    if 'metal1' not in masks:
        return

    owned = defaultdict(list)
    for name, net in route.nets.items():
        for terminal, (_, boxes) in net.pins.items():
            instance, sep, _ = terminal.rpartition('/')
            if sep:
                owned[instance, name].extend(db.Box(*box) for layer, *box in boxes if layer == 'metal1')

    m1 = layers['metal1']
    drawing_layer = m1['gds_layer'], m1['purposes']['drawing']
    drawings = {master: db.Region(geometry._shape_set(layout, cell, drawing_layer)).merged()
                for master, cell in cells.items() if master not in hierarchical}
    rows, index = masks['metal1']
    for instance, (master, orient, x, y) in route.instances.items():
        if master in hierarchical or drawings[master].is_empty():
            continue
        transform = geometry.cell_transform(db, orient, x, y)
        drawing = drawings[master].transformed(transform)
        nearby = defaultdict(list)
        for candidate in index.query(box_coordinates(drawing.bbox())):
            name, box = rows[candidate]
            nearby[name].append(db.Box(*box))
        for name, boxes in nearby.items():
            foreign = drawing - db.Region(owned.get((instance, name), []))
            if not db.Region(boxes).interacting(foreign).is_empty():
                raise ValueError(f'Route {name} contacts unowned master metal on {instance}')


def indexed_route_geometry(pdk, flow, work, top, tech, db, *, macro=None):
    """Run the native route and mask audits before indexed contact validation."""
    # The native entry point combines these audits with its contact search.
    # Keep the same input checks and use indexed_contacts for this probe.
    routed.native_command([manifest.executable('openroad'), '-exit', str(routed.HERE / 'read_odb.tcl')],
                          work, ZPDK45_ROUTED_ODB=str(flow / 'routed.odb'))
    if routed.digest(work / 'reopened.def') != routed.digest(flow / 'routed.def'):
        raise ValueError('Reopened ODB does not reproduce the bound DEF')
    route = geometry.read_odb_geometry((work / 'geometry.tsv').read_text())
    if route.top != top or route.units != round(1000 / tech['dbu_nm']):
        raise ValueError('OpenDB top or DBU differs from the flow or installed technology')
    library = pdk / 'libs.ref/zpdk45_std'
    masters = geometry.lef_ports((library / 'lef/zpdk45_std.lef').read_text())
    extra_gds, hierarchical, physical_only = {}, (), None
    if macro:
        for master, lef in zip((macro['master'], macro['driver']), macro['lef'], strict=True):
            extra = geometry.lef_ports(lef.read_text())
            if extra.keys() != {master} or master in masters:
                raise ValueError(f'Unexpected macro LEF master inventory: {master}')
            masters.update(extra)
        extra_gds = dict(zip((macro['master'], macro['driver']), macro['gds'], strict=True))
        hierarchical = (macro['master'],)
        physical_only = tap_master(pdk / 'libs.tech/openroad')
    inventory = geometry.logical_inventory((flow / 'routed.v').read_text(), masters, route,
                                           physical_only=physical_only)
    cells, connections, ports, counts = saved_inventory(flow / 'inventory.tsv')
    expected = {name: {} for name in route.instances}
    accesses = []
    instance_accesses = {}
    for name, net in route.nets.items():
        for terminal, (_, boxes) in net.pins.items():
            instance, sep, pin = terminal.rpartition('/')
            if sep:
                expected[instance][pin] = name
                instance_accesses[instance, pin] = Counter((layer, tuple(rect)) for layer, *rect in boxes)
            else:
                accesses.extend((pin, layer, tuple(rect)) for layer, *rect in boxes)
    if (counts['UNITS'] != route.units or counts['NETS'] != len(route.nets) or counts['UNWIRED']
            or cells != {n: row[0] for n, row in route.instances.items()}
            or connections != expected or Counter(ports) != Counter(accesses)):
        raise ValueError('Reopened route differs from the bound physical inventory')
    if macro:
        boxes = terminal_boxes(flow / 'terminal-boxes.tsv')
        placements = placement_rows(flow / 'placements.tsv')
        placed = {name: (cells[name], orient, x, y)
                  for name, (orient, _, x, y, *_) in placements.items()}
        if instance_accesses != {pin: Counter(boxes[pin]) for pin in boxes} or placed != route.instances:
            raise ValueError('Reopened route differs from the bound terminal boxes or placements')
    layers = {row['name']: row for row in json.loads((pdk / 'tech/layers.json').read_text())['layers']}
    regions = {name: masks for name, masks, _ in geometry.route_regions(route, tech, db, macro_route=bool(macro))}
    layout, cell, cells, masks = geometry.read_gds(flow / 'merged.gds', route, layers, library, db,
                                                   extra_gds=extra_gds, hierarchical=hierarchical)
    geometry.verify_masks(masks, regions, db)
    geometry.verify_cuts(layout, cell, route, tech)
    indexed_masks = mask_indexes(regions.items())
    indexed_accesses(layout, cell, cells, layers, route, indexed_masks, db, hierarchical=hierarchical)
    contacts = indexed_contacts(route, regions, tech, db, edge_access_instance=macro['instance'] if macro else None,
                                masks=indexed_masks)
    return route, inventory, regions, contacts


def native_design(pdk, flow, corner, work, macro_manifest=None):
    """Use the verified OpenDB normalization and native pin resistance graph."""
    import klayout.db as db
    from generators.digital.flow.validate import macro_plan

    layout_rc.selected_corner(pdk, corner.selector)
    pin = manifest.validate_manifest()
    manifest.check_python(pin)
    manifest.check_version(db.__version__, pin['tools']['klayout']['version'])
    top, inputs, route_sha, installed = routed.completed_flow(flow, pdk, macro_manifest=macro_manifest)
    saved = routed.snapshot_route(flow, work, inputs)
    macro = macro_plan(macro_manifest, pdk) if macro_manifest else None
    tech = extract.technology()
    route, inventory, regions, contacts = indexed_route_geometry(
        pdk, saved, work, top, tech, db, macro=macro)
    routed.width_limits(route, regions, tech)
    included = {n for n, net in inventory.nets.items() if net.kind != 'pg' and len(net.terminals) > 1}
    pins = {n: contacts[n] for n in sorted(included)}
    vertices = {n: indexed_segment_sites(route.nets[n].masks, pins[n], db) for n in pins}
    native = routed.solve_resistance(pdk, corner.selector, work, {n: regions[n] for n in pins}, pins, vertices)
    segments = []
    for name in sorted(regions):
        geo = regions[name]
        for layer, region in geo.items():
            if tech['layers'][layer]['type'] != 'conductor':
                continue
            metal = int(layer.removeprefix('metal'))
            segments.extend(conductor_segments(name, metal, region, geo))
    segments.sort(key=lambda s: (s.net, s.layer, s.box))
    if routed.completed_flow(flow, pdk, macro_manifest=macro_manifest) != (top, inputs, route_sha, installed):
        raise ValueError('Route or installed kit changed during extraction')
    return Design(segments, inventory, wire.network_elements(inventory, native), route.units,
                  route_sha, {n: row['anchors'] for n, row in native.items()}, exposed_boundaries(segments))


def file_sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def write_json(path, data):
    with path.open('w') as stream:
        json.dump(data, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write('\n')


def fresh_output(out):
    if out.is_symlink() or out.exists():
        raise FileExistsError(f'Output already exists: {out}')
    if out.name in ('', '..'):
        raise ValueError(f'Invalid output directory: {out}')
    # Resolve the parent only. A competing writer may create the leaf after
    # the check, and that leaf must never redirect publication.
    return out.parent.resolve() / out.name


@contextmanager
def staged_output(out):
    out = fresh_output(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.p3-', dir=out.parent) as work:
        staged = Path(work) / 'complete'
        staged.mkdir()
        yield staged
        rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
        if rename is None:
            raise OSError(errno.ENOSYS, 'Atomic probe publication requires renameat2')
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        rename.restype = ctypes.c_int
        if rename(AT_FDCWD, os.fsencode(staged), AT_FDCWD, os.fsencode(out), RENAME_NOREPLACE):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), out)


def publish(out, design, network, report):
    with staged_output(out) as staged:
        if report['accepted']:
            output = staged / 'routed.spef'
            output.write_text(spef.serialize(network, design.inventory), encoding='ascii')
            report['spef_sha256'] = file_sha(output)
        report['rss_high_water_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        write_json(staged / 'extraction.json', report)
    return report


def spef_metrics(decoded):
    owners = {node: name for name, net in decoded.wires.items() for node in net.nodes}
    mutual = defaultdict(list)
    for (a, b), value in decoded.mutual.items():
        mutual[owners[a]].append(float(value))
        mutual[owners[b]].append(float(value))
    return {name: dict(ground_F=fsum(map(float, net.ground.values())),
                       incident_mutual_F=fsum(mutual[name]),
                       resistance_edge_sum_ohm=fsum(float(value) for _, _, value in net.resistors))
            for name, net in decoded.wires.items()}


def coverage(decoded):
    return {name: sorted(net.terminals) for name, net in decoded.wires.items()}


def tree_elmore_moments(nodes, branches, capacitance, source):
    neighbors = {node: [] for node in nodes}
    for a, b, resistance in branches:
        neighbors[a].append((b, resistance))
        neighbors[b].append((a, resistance))
    traversal = [(source, None, 0)]
    for node, parent, _ in traversal:
        traversal.extend((neighbor, node, resistance) for neighbor, resistance in neighbors[node]
                         if neighbor != parent)

    downstream = {node: sum(map(Fraction, capacitance[node])) for node in nodes}
    drops = {}
    for node, parent, resistance in reversed(traversal[1:]):
        downstream[parent] += downstream[node]
        drops[node] = Fraction(resistance) * downstream[node]
    moments = {source: 0}
    for node, parent, _ in traversal[1:]:
        moments[node] = moments[parent] + drops[node]
    return moments


def mesh_elmore_moments(nodes, branches, capacitance, source):
    # Eliminate conductances by replacing each star with a mesh. All updates
    # add positive terms, even when a branch is nearly a short circuit.
    with localcontext(prec=50):
        neighbors = {node: defaultdict(Decimal) for node in nodes}
        for a, b, resistance in branches:
            neighbors[a][b] += 1 / resistance
            neighbors[b][a] = neighbors[a][b]
        loads = {node: sum(capacitance[node]) for node in nodes if node != source}
        pending = [(len(neighbors[node]), node) for node in loads]
        heapify(pending)
        eliminated = []
        while pending:
            degree, node = heappop(pending)
            if node not in neighbors or len(neighbors[node]) != degree:
                continue
            links = neighbors.pop(node)
            total = sum(links.values())
            moment = loads[node] / total
            weights = {neighbor: conductance / total for neighbor, conductance in links.items()}
            eliminated.append((node, moment, weights))
            for neighbor, conductance in links.items():
                del neighbors[neighbor][node]
                if neighbor != source:
                    loads[neighbor] += conductance * moment
            for a, b in combinations(links, 2):
                neighbors[a][b] += weights[a] * links[b]
                neighbors[b][a] = neighbors[a][b]
            for neighbor in links:
                if neighbor != source:
                    heappush(pending, (len(neighbors[neighbor]), neighbor))

        moments = {source: Decimal(0)}
        for node, moment, weights in reversed(eliminated):
            moments[node] = moment + sum(weight * moments[neighbor] for neighbor, weight in weights.items())
        return moments


def elmore_delays(wire):
    """Solve the first moment at each sink with all drivers held fixed."""
    driver_pins, sink_pins = [], []
    for pin, (direction, *device) in wire.terminals.items():
        # A top port's direction is relative to the design boundary.
        if direction == ('O' if device else 'I'):
            driver_pins.append(pin)
        elif direction == ('I' if device else 'O'):
            sink_pins.append(pin)
    labels = _alias_labels(wire)
    drivers = {labels[pin] for pin in driver_pins}
    if not drivers or not sink_pins:
        return {}
    # Drivers are all held at the same fixed potential.
    source = min(drivers)
    labels = {node: source if label in drivers else label for node, label in labels.items()}
    nodes = set(labels.values())
    branches = [(labels[a], labels[b], resistance) for a, b, resistance in wire.resistors
                if labels[a] != labels[b]]

    capacitance = defaultdict(list)
    for node, value in wire.ground.items():
        capacitance[labels[node]].append(value)
    for (node, _), value in wire.mutual.items():
        capacitance[labels[node]].append(value)

    if len(branches) == len(nodes) - 1:
        moments = tree_elmore_moments(nodes, branches, capacitance, source)
    else:
        moments = mesh_elmore_moments(nodes, branches, capacitance, source)
    try:
        delays = {node: float(moment) for node, moment in moments.items()}
    except OverflowError as error:
        raise ValueError('Invalid Elmore delay from SPEF conductance solve') from error
    if any(not isfinite(value) or value < 0 for value in delays.values()):
        raise ValueError('Invalid Elmore delay from SPEF conductance solve')
    return {pin: delays[labels[pin]] for pin in sink_pins}


def elmore_error(candidate, exact, factor=1.0):
    actual, expected = elmore_delays(candidate), elmore_delays(exact)
    errors = []
    accepted = True
    for pin in actual.keys() | expected.keys():
        delay, reference = actual.get(pin, 0.0), expected.get(pin, 0.0) * factor
        peak_delay = max(delay, reference)
        if peak_delay < ELMORE_MIN_DELAY_S:
            continue
        errors.append(relative_pct(delay, reference))
        # Account for rounding the two moments to float at their own scale.
        limit = (ACCURACY_PCT / 100) * reference
        accepted &= abs(delay - reference) <= limit + 2 * ulp(peak_delay)
    return max(errors, default=0.0), accepted


def compare_spef(candidate, exact, *, temp_c=corners.REFERENCE_TEMPERATURE_C, tc1=0.0):
    """Compare a temperature-scaled candidate with a reference SPEF at 27 °C."""
    factor = temperature_factor(temp_c, tc1)
    actual, expected = spef_metrics(candidate), spef_metrics(exact)
    for row in expected.values():
        row['resistance_edge_sum_ohm'] *= factor
    pins, exact_pins = coverage(candidate), coverage(exact)
    fields = ('ground_F', 'incident_mutual_F', 'resistance_edge_sum_ohm')
    errors = {name: {key: relative_pct(actual[name][key], expected[name][key]) for key in fields}
              for name in sorted(actual.keys() & expected.keys())}
    elmore_accepted = True
    for name, row in errors.items():
        if exact.identity['nets'].get(name) == 'signal':
            row['elmore_delay_s'], within_limit = elmore_error(candidate.wires[name], exact.wires[name], factor)
            elmore_accepted &= within_limit
        else:
            row['elmore_delay_s'] = 0.0
    maxima = {key: max((row[key] for row in errors.values()), default=0.0)
              for key in (*fields, 'elmore_delay_s')}
    missing = sorted(expected.keys() - actual.keys())
    extra = sorted(actual.keys() - expected.keys())
    missing_pins = sorted((name, pin) for name, terms in exact_pins.items()
                          for pin in set(terms) - set(pins.get(name, ())))
    extra_pins = sorted((name, pin) for name, terms in pins.items()
                        for pin in set(terms) - set(exact_pins.get(name, ())))
    identity_match = (candidate.design == exact.design and candidate.ports == exact.ports
                      and candidate.identity['provenance']['route'] == exact.identity['provenance']['route']
                      and candidate.identity['provenance']['corner'] == exact.identity['provenance']['corner']
                      and candidate.identity['nets'] == exact.identity['nets']
                      and candidate.identity['exclusions'] == exact.identity['exclusions'])
    accepted = (identity_match and not (missing or extra or missing_pins or extra_pins)
                and elmore_accepted and all(maxima[key] <= ACCURACY_PCT for key in fields))
    for row in [maxima, *errors.values()]:
        for key, value in row.items():
            if not isfinite(value):
                row[key] = None  # The reference was zero and the probe was nonzero.
    return dict(accepted=accepted, tolerance_pct=ACCURACY_PCT, identity_match=identity_match,
                missing_nets=missing, extra_nets=extra, missing_pins=missing_pins, extra_pins=extra_pins,
                max_relative_error_pct=maxima, net_relative_error_pct=errors)


def relative_pct(actual, expected):
    if expected:
        return 100 * abs(actual - expected) / abs(expected)
    return 0.0 if actual == 0 else float('inf')


def verify(out):
    receipt = json.loads((out / 'extraction.json').read_text())
    path = out / 'routed.spef'
    if (receipt.get('schema_version') != 1 or receipt.get('accepted') is not True
            or file_sha(path) != receipt.get('spef_sha256')):
        raise ValueError('Extraction was rejected or the SPEF digest differs from its receipt')
    decoded = read_spef(path.read_text(encoding='ascii'))
    provenance = decoded.identity['provenance']
    if (decoded.design != receipt['top'] or provenance['extractor'] != EXTRACTOR
            or provenance['corner'] != receipt['rc_corner'] or provenance['route'] != receipt['route_sha256']
            or coverage(decoded) != receipt['annotations'] or decoded.identity['exclusions'] != receipt['exclusions']):
        raise ValueError('SPEF identity or terminals differ from the extraction receipt')
    values = spef_metrics(decoded)
    corner_for(receipt['rc_corner'])
    if receipt['temperature_factor'] != temperature_factor(receipt['temp_c'], receipt['tc1_per_c']):
        raise ValueError('Temperature factor differs from the declared TC1 and temperature')
    limit = receipt['u_trunc_limit_pct']
    if (not isfinite(limit) or limit < 0 or values.keys() != receipt['net_totals'].keys()
            or receipt['mesh_tol'] != MESH_TOL or receipt['bracket_violations'] != []):
        raise ValueError('Invalid truncation limit or net coverage')
    peak = 0.0
    for name, terms in values.items():
        row = receipt['net_totals'][name]
        if any(not isfinite(row[key]) or row[key] < 0 for key in terms):
            raise ValueError(f'Invalid SPEF totals in the extraction receipt on {name}')
        spread = row['u_trunc_pct']
        gnd, couple = row['ground_F'], row['incident_mutual_F']
        open_limit, closed_limit = row['open_vacuum'], row['grounded_boundary']
        within, measured_spread = bracket_metrics(
            gnd, couple, (open_limit['ground_lower_F'], open_limit['mutual_upper_F']),
            (closed_limit['ground_upper_F'], closed_limit['mutual_lower_F']))
        if (not isfinite(spread) or not 0 <= spread <= limit or abs(spread - measured_spread) > 1e-10
                or not within
                or any(relative_pct(value, row[key]) > 1e-9 for key, value in terms.items())):
            raise ValueError(f'SPEF totals or truncation bound differ on {name}')
        peak = max(peak, spread)
    if peak != receipt['u_trunc_pct']:
        raise ValueError('Worst-case truncation bound differs from the per-net measurements')
    return receipt


def sta_load(pdk, flow, spef_path, top, work, macro_manifest=None):
    from checks.digital.routed_spef.check import _annotation
    from generators.digital.flow import scripts
    from generators.digital.flow.validate import macro_plan
    from generators.digital.library import LIBERTY_PATH, read

    libraries = [read(pdk / LIBERTY_PATH).path('tt')]
    if macro_manifest:
        libraries.extend(macro_plan(macro_manifest, pdk)['liberty_max'])
    script = work / 'annotate.tcl'
    commands = [f'read_liberty {scripts.quote(lib)}' for lib in libraries]
    commands.extend((f'read_verilog {scripts.quote(flow / "routed.v")}', f'link_design {top}',
                     f'read_spef -coupling_reduction_factor 1.0 {scripts.quote(spef_path)}',
                     'puts @ANNOTATION', 'report_parasitic_annotation -report_unannotated', 'puts @END'))
    script.write_text('\n'.join(commands) + '\n')
    result = subprocess.run([manifest.executable('sta'), '-threads', '1', '-exit', str(script)],
                            cwd=work, capture_output=True, text=True)
    (work / 'opensta.log').write_text(result.stdout + result.stderr)
    diagnostics = [line for line in (result.stdout + result.stderr).splitlines()
                   if re.search(r'\b(?:warning|error)[: ]', line, re.I)]
    if result.returncode or '@ANNOTATION\n' not in result.stdout or '@END\n' not in result.stdout:
        raise ValueError('OpenSTA did not complete SPEF readback')
    payload = result.stdout.split('@ANNOTATION\n', 1)[1].split('@END\n', 1)[0].strip('\n')
    missing, partial = _annotation(payload)
    return dict(accepted=not (diagnostics or missing or partial), warnings=len(diagnostics),
                diagnostics=diagnostics, unannotated=missing, partially_annotated=partial)


def compare_exact(args):
    out = fresh_output(args.out)
    pdk, flow = args.pdk.resolve(), args.flow_dir.resolve()
    macro = args.macro_manifest.resolve() if args.macro_manifest else None
    if any(out == path or out in path.parents or path in out.parents for path in (pdk, flow)):
        raise ValueError('Output and input directories must be separate')
    with staged_output(out) as staged:
        return compare_route(args, staged, pdk, flow, macro)


def compare_route(args, out, pdk, flow, macro):
    exact_dir = out / 'exact'
    if args.candidate is None:
        candidate_dir = out / 'probe'
        receipt = run_extraction(args, candidate_dir)
        if not receipt['accepted']:
            write_json(out / 'comparison.json', dict(accepted=False, u_trunc_pct=receipt['u_trunc_pct'],
                                                     bracket_violations=receipt['bracket_violations']))
            return False
    else:
        candidate_dir = args.candidate.resolve()
        receipt = verify(candidate_dir)
        temp_c, tc1 = receipt['temp_c'], receipt['tc1_per_c']
        if (temp_c, tc1) != (args.temp_c, args.tc1):
            raise ValueError(f'Candidate temperature provenance mismatch. Receipt has {temp_c} °C and TC1 {tc1}, '
                             f'requested {args.temp_c} °C and TC1 {args.tc1}.')
    candidate_path = candidate_dir / 'routed.spef'
    candidate = read_spef(candidate_path.read_text(encoding='ascii'))
    routed.run(pdk, flow, args.rc_corner, exact_dir, macro_manifest=macro)
    exact = read_spef((exact_dir / 'routed.spef').read_text(encoding='ascii'))
    report = compare_spef(candidate, exact, temp_c=args.temp_c, tc1=args.tc1)
    report['opensta'] = sta_load(pdk, flow, candidate_path, exact.design, out, macro)
    report['accepted'] = report['accepted'] and report['opensta']['accepted']
    write_json(out / 'comparison.json', report)
    return report['accepted']


def process_tree_rss(pid):
    """Sample total Linux RSS across an extraction process and its stripe processes."""
    pending, rss = [pid], 0
    while pending:
        process = pending.pop()
        proc = Path('/proc') / str(process)
        try:
            status = (proc / 'status').read_text()
            match = re.search(r'^VmRSS:\s+(\d+)', status, re.M)
            if match:
                rss += int(match[1])
            pending.extend(map(int, (proc / 'task' / str(process) / 'children').read_text().split()))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return rss


def benchmark_run(out, cells, stripes, args):
    destination = out / f'cells-{cells}-stripes-{stripes}'
    command = [sys.executable, '-B', str(Path(__file__).resolve()), 'extract',
               '--cells', str(cells), '--stripes', str(stripes), '--out', str(destination),
               '--rc-corner', args.rc_corner, '--temp-c', str(args.temp_c), '--tc1', str(args.tc1),
               '--u-trunc-max-pct', str(args.u_trunc_max_pct), '--hash-bits', str(args.hash_bits)]
    if args.all_layers:
        command.append('--all-layers')
    log = out / (destination.name + '.log')
    with log.open('wb') as stream:
        start = time.monotonic()
        peak = 0
        with subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT) as process:
            while process.poll() is None:
                peak = max(peak, process_tree_rss(process.pid))
                time.sleep(0.05)
    elapsed = time.monotonic() - start
    receipt = destination / 'extraction.json'
    if not receipt.exists():
        detail = log.read_text(errors='replace').strip()
        raise ValueError(f'Benchmark extraction failed for {destination.name}\n{detail}')
    data = json.loads(receipt.read_text())
    fields = ('segment_count', 'cache_hit_pct', 'u_trunc_pct', 'spef_sha256')
    return dict(cells=cells, stripes=stripes, wall_seconds=elapsed, accepted=process.returncode == 0,
                peak_rss_mb=max(peak, data.pop('rss_high_water_kib', 0)) * 1024 / 1e6,
                **{key: data[key] for key in fields if key in data})


def benchmark(args):
    out = fresh_output(args.out)
    if args.cells and (len(set(args.cells)) != len(args.cells) or min(args.cells) <= 0):
        raise ValueError('Benchmark cell counts must be distinct and positive')
    with staged_output(out) as staged:
        return benchmark_grid(args, staged)


def benchmark_grid(args, out):
    sizes = args.cells or [cells for cells, _ in BENCHMARK_LIMITS]
    runs = []
    parity = {}
    for cells in sizes:
        serial = benchmark_run(out, cells, 1, args)
        runs.append(serial)
        if args.stripes == 4:
            parallel = benchmark_run(out, cells, 4, args)
            runs.append(parallel)
            parity[str(cells)] = (serial['accepted'] and parallel['accepted']
                                  and serial['spef_sha256'] == parallel['spef_sha256'])
    limits = dict(BENCHMARK_LIMITS)
    trigger = any(row['peak_rss_mb'] > 6144 or row['wall_seconds'] > limits.get(row['cells'], float('inf'))
                  for row in runs if row['stripes'] == 1)
    report = dict(accepted=all(row['accepted'] for row in runs) and all(parity.values()),
                  ks6_trigger=trigger, runs=runs, stripe_sha256_parity=parity)
    write_json(out / 'benchmark.json', report)
    return report['accepted']


def run_extraction(args, out):
    out = fresh_output(out)
    corner = corner_for(args.rc_corner)
    if args.stripes > int(os.environ.get('ZPDK45_JOBS', '6')):
        raise ValueError('Stripe process count exceeds ZPDK45_JOBS')
    if args.flow_dir is not None:
        if getattr(args, 'all_layers', False):
            raise ValueError('--all-layers requires a synthetic grid')
        pdk, flow = args.pdk.resolve(), args.flow_dir.resolve()
        if any(out == path or out in path.parents or path in out.parents for path in (pdk, flow)):
            raise ValueError('Output and input directories must be separate')
        macro = args.macro_manifest.resolve() if args.macro_manifest else None
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.p3-route-', dir=out.parent) as work:
            design = native_design(pdk, flow, corner, Path(work), macro)
    else:
        if args.macro_manifest is not None:
            raise ValueError('A macro manifest requires routed flow input')
        design = synthetic(args.cells, corner, stack=args.all_layers)
    network, report = compute(design, corner, stripes=args.stripes, hash_bits=args.hash_bits,
                              temp_c=args.temp_c, tc1=args.tc1, trunc_pct=args.u_trunc_max_pct)
    return publish(out, design, network, report)


def extraction_options(parser):
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--rc-corner', choices=('low', 'typ', 'high'), default='typ')
    parser.add_argument('--stripes', choices=(1, 4), type=int, default=1)
    parser.add_argument('--hash-bits', choices=(64, 128), type=int, default=128)
    parser.add_argument('--temp-c', type=float, default=27.0)
    parser.add_argument('--tc1', type=float, help='Declare the wire resistance coefficient per °C')
    parser.add_argument('--u-trunc-max-pct', type=float, default=DEFAULT_TRUNC_PCT)


def route_options(parser):
    parser.add_argument('--pdk', type=Path, default=ROOT / 'build/pdk')
    parser.add_argument('--macro-manifest', type=Path)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = cli.add_subparsers(dest='operation', required=True)
    extraction = sub.add_parser('extract', help='write SPEF and extraction.json')
    extraction_options(extraction)
    route_options(extraction)
    sources = extraction.add_mutually_exclusive_group(required=True)
    sources.add_argument('--flow-dir', type=Path)
    sources.add_argument('--cells', type=int, help='number of cells in a synthetic crossing grid')
    extraction.add_argument('--all-layers', action='store_true', help='use M1–M10 in the synthetic grid')
    comparison = sub.add_parser('compare-exact', help='compare a small routed probe with native routed RC and OpenSTA')
    extraction_options(comparison)
    route_options(comparison)
    comparison.add_argument('--flow-dir', type=Path, required=True)
    comparison.add_argument('--candidate', type=Path, help='compare an existing SPEF output directory')
    scaling = sub.add_parser('benchmark', help='measure independent 25k- and 100k-cell synthetic runs')
    extraction_options(scaling)
    scaling.add_argument('--cells', type=int, nargs='+', help='override the benchmark cell counts')
    scaling.add_argument('--all-layers', action='store_true', help='use M1–M10 in the synthetic grid')
    verification = sub.add_parser('verify', help='verify the SPEF identity, RC totals and truncation receipt')
    verification.add_argument('--out', type=Path, required=True)
    args = cli.parse_args(argv)
    try:
        if args.operation != 'verify' and args.tc1 is None:
            if args.temp_c != corners.REFERENCE_TEMPERATURE_C:
                raise ValueError('Declare --tc1 when changing the reference temperature')
            args.tc1 = 0.0
        if args.operation == 'extract':
            report = run_extraction(args, args.out)
            accepted = report['accepted']
            if report['bracket_violations']:
                print(f'Capacitance violates the boundary bracket on '
                      f'{len(report["bracket_violations"])} net(s)', file=sys.stderr)
            if report['u_trunc_pct'] > report['u_trunc_limit_pct']:
                print(f'Truncation bound {report["u_trunc_pct"]:.6g}% exceeds '
                      f'{report["u_trunc_limit_pct"]:.6g}%', file=sys.stderr)
        elif args.operation == 'compare-exact':
            accepted = compare_exact(args)
        elif args.operation == 'benchmark':
            accepted = benchmark(args)
        else:
            verify(args.out.resolve())
            accepted = True
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, ArithmeticError, AssertionError) as error:
        print(f'SPEF probe refused: {error}', file=sys.stderr)
        return 2
    return 0 if accepted else 2


class _Reexports(ModuleType):
    """Substituting a re-exported name here also substitutes it inside the helper."""

    def __setattr__(self, name, value):
        if name in field_rc.__dict__ and not name.startswith('__'):
            setattr(field_rc, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _Reexports


if __name__ == '__main__':
    raise SystemExit(main())
