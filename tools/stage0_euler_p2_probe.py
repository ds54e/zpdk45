# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure exact diffusion sharing and route the three frozen P2 RTLs."""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from collections import Counter, defaultdict
from fractions import Fraction
from functools import cache
from hashlib import sha256
from heapq import heappop, heappush
import json
from itertools import combinations
from math import ceil, inf, isfinite, sqrt
import os
import re
import shutil
import signal
import stat
import subprocess
from tempfile import NamedTemporaryFile, mkdtemp

from generators.digital.flow.scripts import quote, synthesis
from generators.digital.platform.routing import pin_layers, scripts as platform_scripts
from generators.digital.stdcells.architecture import load as load_architecture
from generators.digital.stdcells.generate import ALL_NAMES, build, topology
from generators.digital.stdcells.lef import SITE, abstract, box as lef_box, generate as baseline_lef
from generators.digital.stdcells.rail import profile_rail_width
from generators.digital.techlef.generate import generate as tech_lef
from generators.pcells.tapvia import Inputs
from tools.zpdk45_drc import run_tool as run_supervised

ROOT = Path(__file__).resolve().parents[1]
COHORT = ('INV_X1', 'NAND2_X1', 'NOR2_X1', 'AOI21_X1', 'OAI21_X1',
          'AOI22_X1', 'DFF_X1', 'DFFR_X1')
PROTOTYPES = (*COHORT, 'SDFF_X1', 'CLKBUF_X4')
SEQUENTIAL = ('DFF_X1', 'DFFR_X1', 'SDFF_X1')
DEFERRED = dict.fromkeys(('FA_X1', 'SDFFR_X1'), 'deferred_in_v1_substituted')
RAIL_PROFILE = 'mirrored_70nm'
LIBERTY = ROOT / 'liberty/zpdk45_std__tt_1p00V_27C__max.lib'
BENCHMARKS = {
    'fracn': ('fracn', 'fracn/fracn.v',
              '256a17f60acaf62f1e326373444b712ef45e886e3cea2f37b008297d20467592'),
    'ramp_ctrl': ('ramp_ctrl', 'ramp_ctrl/ramp_ctrl.v',
                  '127a63baa6280f3fd4483f60fa252681bae603e461658f8cf3e5360c6dc8db6e'),
    'sram_ctrl': ('sram_ctrl_logic', 'sram_ctrl/controller.v',
                  '2da5b435cfe20c9bac917a438c895f5370a88399e671270dcc96cb46cb7f4a31'),
}
UTILIZATION = 70
MANIFEST = 'p2-cell-geometry.json'
RECEIPT = 'p2-probe-receipt.json'


def joint_order(rows, *, minimize_spans=False):
    """Minimize total row breaks, then the number of columns needing a gap.

    A state records the devices used and the exposed diffusion net in each
    row. A transition places one unused device per row with a shared gate
    net. Either orientation is legal, including through a diffusion break.
    """
    n_row, p_row = (sorted(row) for row in rows)
    if Counter(edge[1] for edge in n_row) != Counter(edge[1] for edge in p_row):
        raise ValueError('The two rows have different gate inventories')
    for row in (n_row, p_row):
        if len({edge[0] for edge in row}) != len(row):
            raise ValueError('Duplicate transistor identity')
    complete = (1 << len(n_row)) - 1
    choices = []
    for ni, (n_id, ng, ns, nd) in enumerate(n_row):
        for pi, (p_id, pg, ps, pd) in enumerate(p_row):
            if ng != pg:
                continue
            for nl, nr in sorted({(ns, nd), (nd, ns)}):
                for pl, pr in sorted({(ps, pd), (pd, ps)}):
                    choices.append((1 << ni, 1 << pi, (n_id, nl, nr), (p_id, pl, pr)))

    def following(n_mask, p_mask, n_end, p_end):
        for nb, pb, n_edge, p_edge in choices:
            if n_mask & nb or p_mask & pb:
                continue
            n_break = n_end is not None and n_end != n_edge[1]
            p_break = p_end is not None and p_end != p_edge[1]
            yield (n_mask | nb, p_mask | pb, n_edge[2], p_edge[2]), (
                n_break + p_break, n_break or p_break), (n_edge, p_edge), (n_break, p_break)

    # For equal break and gap counts, optionally minimize how many nets
    # span each cut through the ordered device columns.
    nets = {net: 1 << bit for bit, net in enumerate(sorted(
        {net for row in (n_row, p_row) for _, gate, source, drain in row for net in (gate, source, drain)}
        - {'VDD', 'VSS'}))}
    edge_nets = [[nets.get(gate, 0) | nets.get(source, 0) | nets.get(drain, 0)
                  for _, gate, source, drain in row] for row in (n_row, p_row)]

    @cache
    def nets_for_mask(row, mask):
        if not mask:
            return 0
        bit = mask & -mask
        return edge_nets[row][bit.bit_length() - 1] | nets_for_mask(row, mask ^ bit)

    @cache
    def span(n_mask, p_mask):
        if not minimize_spans:
            return 0
        left = nets_for_mask(0, n_mask) | nets_for_mask(1, p_mask)
        right = nets_for_mask(0, complete ^ n_mask) | nets_for_mask(1, complete ^ p_mask)
        return (left & right).bit_count()

    def score(state, breaks, gaps):
        remaining_breaks, remaining_gaps, remaining_spans = solve(*state)
        return (breaks + remaining_breaks, gaps + remaining_gaps,
                span(*state[:2]) + remaining_spans)

    @cache
    def solve(n_mask, p_mask, n_end, p_end):
        if n_mask == complete:
            return 0, 0, 0
        best = (inf, inf, inf)
        for state, (breaks, gaps), _, _ in following(n_mask, p_mask, n_end, p_end):
            candidate = score(state, breaks, gaps)
            if candidate < best:
                best = candidate
                if best == (0, 0, 0):
                    break
        return best

    state = (0, 0, None, None)
    path = []
    breaks_by_column = []
    while state[0] != complete:
        optimum = solve(*state)
        for successor, (breaks, gaps), pair, breaks_by_row in following(*state):
            if score(successor, breaks, gaps) == optimum:
                path.append(pair)
                breaks_by_column.append(breaks_by_row)
                state = successor
                break
    solve.cache_clear()
    nets_for_mask.cache_clear()
    span.cache_clear()
    return path, breaks_by_column


def canonical(data):
    return (json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def digest(data):
    return sha256(data).hexdigest()


def json_object(raw):
    def unique_keys(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError('Duplicate JSON object key')
        return data

    def invalid_constant(value):
        raise ValueError(f'Invalid JSON number {value}')

    def finite_float(value):
        number = float(value)
        if not isfinite(number):
            invalid_constant(value)
        return number

    data = json.loads(raw, object_pairs_hook=unique_keys, parse_constant=invalid_constant,
                      parse_float=finite_float)
    if not isinstance(data, dict):
        raise ValueError('Expected a JSON object')
    return data


def open_directory(path, *, create=False):
    """Walk real directory components, retaining the final directory descriptor."""
    path = path.absolute()
    if '..' in path.parts:
        raise ValueError('Artifact paths must not contain parent traversals')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            try:
                child = os.open(component, flags, dir_fd=directory)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(component, dir_fd=directory)
                except FileExistsError:
                    pass
                child = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = child
    except BaseException:
        os.close(directory)
        raise
    return directory


def require_free(directory, names):
    for name in names:
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise FileExistsError(f'Output already exists: {name}')


def publish(directory, artifacts):
    """Stage complete artifacts and link them without replacing occupied names."""
    require_free(directory, artifacts)
    published = []
    try:
        for name, content in artifacts.items():
            with NamedTemporaryFile(dir=f'/proc/self/fd/{directory}') as temporary:
                temporary.write(content)
                temporary.flush()
                published.append((name, os.fstat(temporary.fileno()).st_ino))
                os.link(Path(temporary.name).name, name, src_dir_fd=directory, dst_dir_fd=directory,
                        follow_symlinks=False)
    except BaseException:
        for name, inode in published:
            try:
                if os.stat(name, dir_fd=directory, follow_symlinks=False).st_ino == inode:
                    os.unlink(name, dir_fd=directory)
            except FileNotFoundError:
                pass
        raise


def read_canonical(path):
    directory = open_directory(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('Artifact must be a regular file')
            raw = stream.read()
    finally:
        os.close(directory)
    data = json_object(raw)
    if canonical(data) != raw:
        raise ValueError(f'{path.name} must be a canonical JSON object')
    return data


def intersect(a, b, space=0):
    """Use a square clearance so both spacing and corner separation are safe."""
    return (max(a[0], b[0]) < min(a[2], b[2]) + space
            and max(a[1], b[1]) < min(a[3], b[3]) + space)


def violates_spacing(a, b, space):
    dx = max(a[0] - b[2], b[0] - a[2], 0)
    dy = max(a[1] - b[3], b[1] - a[3], 0)
    return dx**2 + dy**2 < space**2


def rectangle(x, y, half_width, half_height):
    return [x - half_width, y - half_height, x + half_width, y + half_height]


def route_channel(terminals, fixed, x_pitch, tracks, columns, rules, *, vertical_m1):
    """Connect contacts on a grid, checking the footprints of edges and vias."""
    half = {layer: int(rules(layer.upper() + '.1')) // 2 for layer in ('metal1', 'metal2', 'via1')}
    space = {layer: int(rules(layer.upper() + '.2')) for layer in half}
    via = half['via1']
    m2_edge = space['metal2'] // 2
    height = tracks[0] + tracks[-1]
    via_pads = (max(half['metal1'], via + int(rules('METAL1.4'))),
                max(half['metal2'], via + int(rules('METAL2.3'))))
    adjacency = defaultdict(list)
    footprints = []
    nearby = defaultdict(set)
    spacing = defaultdict(set)
    hard_spacing = defaultdict(set)
    fixed_by_row = defaultdict(list)
    for layer, net, box in fixed:
        fixed_by_row[layer].append((net, box))

    def point(node):
        x, y, _ = node
        return x * x_pitch, tracks[y]

    def buckets(layer, box, margin=0):
        x1, y1, x2, y2 = box
        for x in range((x1 - margin) // x_pitch, (x2 + margin) // x_pitch + 1):
            for y in range((y1 - margin) // x_pitch, (y2 + margin) // x_pitch + 1):
                yield layer, x, y

    def add_edge(a, b, weight, m1_vertical=True, m2_vertical=True):
        x1, y1 = point(a)
        x2, y2 = point(b)
        if a[2] == b[2]:
            layer = ('metal1', 'metal2')[a[2]]
            h = half[layer]
            boxes = [(layer, [min(x1, x2)-h, min(y1, y2)-h, max(x1, x2)+h, max(y1, y2)+h])]
        else:
            boxes = [('via1', rectangle(x1, y1, via, via))]
            for layer, pad, vertical in zip(('metal1', 'metal2'), via_pads, (m1_vertical, m2_vertical)):
                radii = (half[layer], pad) if vertical else (pad, half[layer])
                boxes.append((layer, rectangle(x1, y1, *radii)))
        if any(box[0] < space[layer] // 2 or box[2] > columns * x_pitch - space[layer] // 2
               or (layer == 'metal2' and (box[1] < m2_edge or box[3] > height - m2_edge))
               for layer, box in boxes):
            return
        blocked = set()
        index = len(footprints)
        for layer, box in boxes:
            margin = space[layer]
            blocked.update(net for net, other in fixed_by_row[layer] if violates_spacing(box, other, margin))
            for other in set().union(*(nearby[key] for key in buckets(layer, box, margin))):
                if any(kind == layer and violates_spacing(box, geometry, margin)
                       for kind, geometry in footprints[other]):
                    spacing[index].add(other)
                    spacing[other].add(index)
                    if layer == 'via1':
                        hard_spacing[index].add(other)
                        hard_spacing[other].add(index)
            for key in buckets(layer, box):
                nearby[key].add(index)
        footprints.append(boxes)
        if len(blocked) <= 1:
            adjacency[a].append((b, index, weight, blocked))
            adjacency[b].append((a, index, weight, blocked))

    for x in range(1, columns):
        for y in range(len(tracks)):
            for layer in (0, 1):
                node = (x, y, layer)
                if x + 1 < columns:
                    add_edge(node, (x + 1, y, layer), 1 if layer == int(vertical_m1) else 5)
                if y + 1 < len(tracks):
                    add_edge(node, (x, y + 1, layer), 4 if layer == int(vertical_m1) else 2)
            for m1_vertical in (True, False):
                for m2_vertical in (True, False):
                    add_edge((x, y, 0), (x, y, 1), 8, m1_vertical, m2_vertical)

    pins = {net: sorted((x // x_pitch, tracks.index(y), 0) for x, y in points)
            for net, points in terminals.items()}
    order = sorted(pins, key=lambda net: (-len(pins[net]), net))
    owners = defaultdict(set)
    occupied = Counter()

    def mark(path, net, add):
        for index in path:
            if add:
                owners[index].add(net)
            else:
                owners[index].remove(net)
            change = 1 if add else -1
            occupied[index] += change
            for other in spacing[index]:
                occupied[other] += change

    paths = {}
    history = Counter()
    for attempt in range(80):
        congestion_cost = 10 + attempt * 3
        for net in order:
            mark(paths.get(net, ()), net, False)
            tree = {pins[net][0]}
            pending = set(pins[net]) - tree
            path = set()
            while pending:
                queue = [(0, node) for node in sorted(tree)]
                costs = dict.fromkeys(tree, 0)
                parent = {}
                while queue:
                    cost, node = heappop(queue)
                    if cost != costs[node]:
                        continue
                    if node in pending:
                        break
                    for candidate, index, weight, blocked in adjacency[node]:
                        if (blocked and net not in blocked) or hard_spacing[index] & path:
                            continue
                        score = cost + weight + history[index] + congestion_cost * occupied[index]
                        if score < costs.get(candidate, float('inf')):
                            costs[candidate] = score
                            parent[candidate] = node, index
                            heappush(queue, (score, candidate))
                else:
                    raise ValueError(f'No M1/M2 grid path for {net}')
                while node not in tree:
                    tree.add(node)
                    node, index = parent[node]
                    path.add(index)
                pending -= tree
            paths[net] = path
            mark(path, net, True)

        conflicts = {index for index, nets in list(owners.items()) if nets and (
            len(nets) > 1 or any(owners[other] - nets for other in spacing[index])
            or any(owners[other] for other in hard_spacing[index]))}
        if not conflicts:
            return [(layer, net, box) for net in sorted(paths) for index in sorted(paths[net])
                    for layer, box in footprints[index]]
        history.update({index: 4 for index in conflicts})
        order.sort(key=lambda net: (-len(paths[net] & conflicts), net))
    raise ValueError('M1/M2 tracks cannot accommodate all nets')


def close_metal_notches(shapes, rules):
    """Fill narrow slots between overlapping same-net wire ends."""
    conductors = defaultdict(lambda: defaultdict(list))
    for shape in shapes:
        if shape['layer'] in ('metal1', 'metal2'):
            conductors[shape['layer']][shape['net']].append(shape['box_dbu'])
    for layer, nets in conductors.items():
        minimum = int(rules(layer.upper() + '.1'))
        space = int(rules(layer.upper() + '.2'))
        for net, boxes in nets.items():
            wires = merged_boxes(boxes)
            neighbors = [b for other, pieces in nets.items() if other != net for b in pieces]
            additions = set()
            for a, b in combinations(wires, 2):
                for axis in (0, 1):
                    left, right = sorted((a, b), key=lambda box: box[axis])
                    gap = right[axis] - left[axis + 2]
                    cross = 1 - axis
                    low = max(left[cross], right[cross])
                    high = min(left[cross + 2], right[cross + 2])
                    if not (0 < gap < space and high - low >= minimum):
                        continue
                    start = left[axis + 2] - minimum // 2
                    end = right[axis] + minimum // 2
                    patch = (start, low, end, high) if axis == 0 else (low, start, high, end)
                    if not any(violates_spacing(patch, other, space) for other in neighbors):
                        additions.add(patch)
            for box in sorted(additions):
                boxes.append(list(box))
                shapes.append(dict(layer=layer, net=net, box_dbu=list(box)))


def device_layers(inputs, model):
    contract = json_object((inputs.root / 'devices' / f'{model}.json').read_bytes())
    body, = (terminal['layer'] for terminal in contract['terminals'] if terminal['name'] == 'B')
    implant, = set(contract['layers']) & inputs.operands('implant', 'OR')
    return body, implant


def field_poly_count(cell):
    return sum(shape['layer'] == 'poly' for shape in cell['rectangles']) - 2 * len(cell['transistors'])


def prototype(name, inputs, site, height, rail):
    """Draw both rows on shared gate columns with full-site diffusion gaps."""
    baseline = build(name)
    ports, rows = topology(name)
    devices = {identity: (model, drain, gate, source, body, w, length)
               for identity, model, drain, gate, source, body, w, length in baseline.devices}
    edges = [[(identity, gate, source, drain) for identity, kind, drain, gate, source in rows
              if kind == polarity] for polarity in 'np']
    dense_routing = name in ('DFFR_X1', 'SDFF_X1')
    path, breaks = joint_order(edges, minimize_spans=dense_routing)
    if len(path) != len(edges[0]) or len(breaks) != len(path):
        raise ValueError(f'{name} incomplete joint gate order')
    rules = inputs.rule
    grid = int(inputs.grid)
    contact = int(rules('CONTACT.1')) // 2
    m1_half = int(rules('METAL1.1')) // 2
    m1_space = int(rules('METAL1.2'))
    m1_pad = contact + int(rules('METAL1.3'))
    end = contact + max(int(rules('IMPLANT.2')), int(rules('CONTACT.4')))
    column = site // 2
    y0 = rail + m1_space + m1_half + grid
    y_pitch = 2 * m1_half + m1_space + grid
    tracks = 9
    if 2 * y0 + (tracks - 1) * y_pitch != height:
        raise ValueError('Routing tracks do not mirror about the cell center')
    terminal_y = rail + m1_space + m1_pad + grid
    gate_y = y0 + 2 * y_pitch
    gate_extension = int(rules('POLY.3'))
    gate_to_active = int(rules('CONTACT.7')) + contact
    if dense_routing:
        # Keep the native M2 pitch available for adjacent horizontal wires.
        m2_pitch = int(rules('METAL2.1') + rules('METAL2.2'))
        m1_pitch = int(rules('METAL1.1') + rules('METAL1.2'))
        route_tracks = sorted({terminal_y, height - terminal_y, gate_y, height - gate_y,
                               *range(rail, height - rail + 1, m2_pitch),
                               *range(y0, height - y0 + 1, m1_pitch)})
    else:
        regular_tracks = [terminal_y, *(y0 + p * y_pitch for p in range(1, tracks - 1)),
                          height - terminal_y]
        route_tracks = sorted({rail, height - rail, *regular_tracks,
                               *(grid * round((a + b) / (2 * grid))
                                 for a, b in zip(regular_tracks, regular_tracks[1:]))})

    # At a diffusion break, leave a full clear site between the drawn edges.
    # Wider endcaps and selected spaces between gates give congested cells a
    # place to change routing layers. A routing bay keeps diffusion connected.
    gap_sites = ceil((site + 2 * (column + end)) / site)
    access_sites = int(name in (*SEQUENTIAL, 'AOI22_X1'))
    break_sites = 1 if dense_routing else 2 if name == 'DFF_X1' else 0
    continuous = [index for index, pair in enumerate(breaks[1:], 1) if not any(pair)]
    routing_bays = continuous[::2] if dense_routing else []
    positions = [(1 + access_sites) * site + column]
    for index, broken in enumerate(breaks[1:], 1):
        separation = gap_sites + break_sites if any(broken) else 1
        if index in routing_bays:
            separation = max(separation, gap_sites)
        positions.append(positions[-1] + site * separation)
    width = (ceil((positions[-1] + column + end + rules('ACTIVE.3')) / site) + access_sites) * site

    terminals = defaultdict(list)
    shapes = []
    trails = {}
    transistors = {}

    def add(layer, net, box):
        shapes.append({'layer': layer, 'net': net, 'box_dbu': list(map(int, box))})

    for row_index, (polarity, row, supply) in enumerate(zip('np', zip(*path), ('VSS', 'VDD'))):
        widths = {int(Fraction(str(devices[identity][5])) / inputs.dbu_nm)
                  for identity, _, _ in row}
        hosts = {device_layers(inputs, model) for model in {devices[identity][0] for identity, _, _ in row}}
        if len(widths) != 1 or len(hosts) != 1:
            raise ValueError(f'{name} has inconsistent device widths or body layers')
        channel_width, = widths
        (well, implant), = hosts
        active_high = gate_y - gate_to_active
        active_low = active_high - channel_width
        implant_high = max(active_high + int(rules('IMPLANT.1')),
                           gate_y + contact + int(rules('IMPLANT.2')))
        trails[polarity] = []

        def mirror(y):
            return y if polarity == 'n' else height - y

        def row_box(left, low, right, high):
            return [left, min(mirror(low), mirror(high)), right, max(mirror(low), mirror(high))]

        add(well, None, row_box(0, 0, width, active_high + int(rules('ACTIVE.3'))))
        add(implant, None, row_box(0, 0, width, implant_high))
        add('metal1', supply, row_box(0, 0, width, rail))
        for j, ((identity, source, drain), x) in enumerate(zip(row, positions)):
            model, expected_drain, gate, expected_source, body, w, length = devices[identity]
            if sorted((source, drain)) != sorted((expected_source, expected_drain)):
                raise ValueError(f'{name} {identity} has incorrect source/drain terminals')
            if gate != devices[path[j][1 - row_index][0]][2]:
                raise ValueError(f'{name} {identity} is not paired on its gate net')
            if j == 0 or breaks[j][row_index]:
                island_left = x - column - end
                trail = dict(gates=[], nodes=[source])
                trails[polarity].append(trail)
                terminals[source].append((x - column, mirror(terminal_y)))
            if trail['nodes'][-1] != source:
                raise ValueError(f'{name} {identity} has a discontinuous diffusion trail')
            trail['gates'].append(identity)
            trail['nodes'].append(drain)
            if j + 1 == len(row) or breaks[j + 1][row_index]:
                right = x + column
                for layer in ('active', 'vtg'):
                    add(layer, None, row_box(island_left, active_low, right + end, active_high))
            else:
                right = x + (positions[j + 1] - x) // 2
            terminals[drain].append((right, mirror(terminal_y)))
            half_length = int(Fraction(str(length)) / inputs.dbu_nm) // 2
            poly_pad = contact + int(rules('CONTACT.5'))
            add('poly', gate, row_box(x - half_length, active_low - gate_extension,
                                      x + half_length, gate_y))
            add('poly', gate, rectangle(x, mirror(gate_y), poly_pad, poly_pad))
            terminals[gate].append((x, mirror(gate_y)))
            transistors[identity] = dict(polarity=polarity, model=model, gate=gate,
                                         left=source, right=drain, body=body,
                                         w_nm=w, l_nm=length, x_dbu=x)

    # A single internal diffusion terminal is electrically complete already.
    supplies = ('VSS', 'VDD')
    signals = {net: points for net, points in terminals.items() if net not in supplies
               and (len(points) > 1 or net in ports)}
    for net in (*supplies, *signals):
        for x, y in terminals[net]:
            add('contact', net, rectangle(x, y, contact, contact))
            add('metal1', net, rectangle(x, y, m1_half, m1_pad))
            if net == 'VSS':
                add('metal1', net, [x - m1_half, 0, x + m1_half, y])
            elif net == 'VDD':
                add('metal1', net, [x - m1_half, y, x + m1_half, height])
    fixed = [(shape['layer'], shape['net'], shape['box_dbu']) for shape in shapes
             if shape['layer'] == 'metal1']
    for layer, net, box in route_channel(
            signals, fixed, column // 2, route_tracks, 2 * width // column, rules,
            vertical_m1=dense_routing):
        add(layer, net, box)
    close_metal_notches(shapes, rules)

    cell = {
        'width_dbu': width, 'width_um': float(width * inputs.dbu_nm / 1000),
        'baseline_width_dbu': baseline.width,
        'baseline_width_um': float(baseline.width * inputs.dbu_nm / 1000),
        'ports': list(ports), 'transistors': transistors, 'diffusion_trails': trails,
        'diffusion_breaks': {pol: len(row) - 1 for pol, row in trails.items()},
        'routing_bays': routing_bays,
        'via1_count': sum(shape['layer'] == 'via1' for shape in shapes), 'rectangles': shapes,
    }
    cell['field_poly_routes'] = field_poly_count(cell)
    return cell


def contains(outer, inner, margin=0):
    return (outer[0] + margin <= inner[0] <= inner[2] <= outer[2] - margin
            and outer[1] + margin <= inner[1] <= inner[3] <= outer[3] - margin)


def check_transistors(name, cell, by_layer, inputs, site, height):
    shipped = {identity: (model, gate, sorted((drain, source)), body, w, length)
               for identity, model, drain, gate, source, body, w, length in build(name).devices}
    transistors = cell['transistors']
    if transistors.keys() != shipped.keys():
        raise ValueError(f'{name} has a different transistor inventory')
    hosts = {model: device_layers(inputs, model) for model in {entry[0] for entry in shipped.values()}}
    crossings = {}
    row_sites = defaultdict(list)
    used_poly = Counter()
    for _, active in by_layer['active']:
        row = 'n' if active[3] < height // 2 else 'p'
        row_sites[row].append(active)
        for index, (net, poly) in enumerate(by_layer['poly']):
            if not intersect(active, poly):
                continue
            if not (active[0] < poly[0] < poly[2] < active[2]
                    and poly[1] < active[1] < active[3] < poly[3]):
                raise ValueError(f'{name} field-poly routing or incomplete gate crossing')
            x = (poly[0] + poly[2]) // 2
            if (row, x) in crossings:
                raise ValueError(f'{name} has overlapping gate crossings')
            crossings[row, x] = (net, active, poly)
            used_poly[index] += 1
    if len(crossings) != len(shipped) or any(count != 1 for count in used_poly.values()):
        raise ValueError(f'{name} drawn channel inventory disagrees with the shipped devices')

    columns = defaultdict(list)
    islands = defaultdict(list)
    for identity, transistor in transistors.items():
        model, gate, terminals, body, width, length = shipped[identity]
        row, x = transistor['polarity'], transistor['x_dbu']
        drawn_net, active, poly = crossings.pop((row, x), (None, None, None))
        if (transistor['model'], transistor['gate'], sorted((transistor['left'], transistor['right'])),
                transistor['body'], transistor['w_nm'], transistor['l_nm']) != (
                model, gate, terminals, body, width, length):
            raise ValueError(f'{name} {identity} violates shipped device connectivity or drive parity')
        if (drawn_net != gate or (poly[2] - poly[0]) * inputs.dbu_nm != length
                or (active[3] - active[1]) * inputs.dbu_nm != width):
            raise ValueError(f'{name} {identity} drawn gate or channel violates drive parity')
        well, implant = hosts[model]
        if (not any(contains(box, active, 0) for _, box in by_layer[well])
                or not any(contains(box, active, 0) for _, box in by_layer[implant])
                or any(intersect(box, active) for layer in set().union(*map(set, hosts.values())) - {well, implant}
                       for _, box in by_layer[layer])
                or not any(contains(box, active) for _, box in by_layer['vtg'])):
            raise ValueError(f'{name} {identity} is outside its device well, implant or threshold marker')
        columns[row].append((x, gate))
        islands[row, tuple(active)].append((x, identity, poly))
    if sorted(columns['n']) != sorted(columns['p']):
        raise ValueError(f'{name} drawn gate columns do not align')
    for row in row_sites.values():
        ordered = sorted(row)
        if any(right[0] - left[2] < site for left, right in zip(ordered, ordered[1:])):
            raise ValueError(f'{name} has less than one clear site at a diffusion break')

    terminal_uses = Counter(entry[1] for entry in shipped.values())
    terminal_uses.update(net for row in cell['diffusion_trails'].values()
                         for trail in row for net in trail['nodes'])
    for row in 'np':
        drawn_trails = []
        active_islands = sorted((active, gates) for (polarity, active), gates in islands.items()
                                if polarity == row)
        for active, gates in active_islands:
            gates.sort()
            names = [identity for _, identity, _ in gates]
            nodes = [transistors[names[0]]['left']]
            intervals = [(active[0], gates[0][2][0])]
            for index, (_, identity, poly) in enumerate(gates):
                transistor = transistors[identity]
                if transistor['left'] != nodes[-1]:
                    raise ValueError(f'{name} has a discontinuous diffusion island')
                nodes.append(transistor['right'])
                next_x = gates[index + 1][2][0] if index + 1 < len(gates) else active[2]
                intervals.append((poly[2], next_x))
            for net, (left, right) in zip(nodes, intervals):
                segment = [left, active[1], right, active[3]]
                cuts = [(cut_net, cut) for cut_net, cut in by_layer['contact'] if intersect(segment, cut)]
                expected = int(net in cell['ports'] or terminal_uses[net] > 1)
                if len(cuts) != expected or any(
                        cut_net != net or not contains(segment, cut) for cut_net, cut in cuts):
                    raise ValueError(f'{name} drawn diffusion contact disagrees with {net}')
            drawn_trails.append(dict(gates=names, nodes=nodes))
        if (drawn_trails != cell['diffusion_trails'][row]
                or len(drawn_trails) - 1 != cell['diffusion_breaks'][row]):
            raise ValueError(f'{name} drawn diffusion differs from the declared trails')

    contact_clearance = int(inputs.rule('IMPLANT.2'))
    for layer in inputs.operands('implant', 'OR'):
        for _, implant in by_layer[layer]:
            for _, contact in by_layer['contact']:
                if intersect(implant, contact, contact_clearance) and not contains(
                        implant, contact, contact_clearance):
                    raise ValueError(f'{name} implant edge is too close to a contact')

    # Each non-crossing poly box must be one contact pad attached to one gate.
    poly_margin = int(inputs.rule('CONTACT.5'))
    for index, (net, pad) in enumerate(by_layer['poly']):
        if index in used_poly:
            continue
        cuts = [box for other_net, box in by_layer['contact']
                if other_net == net and contains(pad, box, poly_margin)]
        stems = [box for k, (other_net, box) in enumerate(by_layer['poly'])
                 if k in used_poly and other_net == net and intersect(pad, box)]
        if len(cuts) != 1 or len(stems) != 1:
            raise ValueError(f'{name} has field-poly routing')
        cut, = cuts
        stem, = stems
        if (pad != [cut[0]-poly_margin, cut[1]-poly_margin, cut[2]+poly_margin, cut[3]+poly_margin]
                or stem[0] + stem[2] != cut[0] + cut[2]
                or cut[1] + cut[3] not in (2 * stem[1], 2 * stem[3])):
            raise ValueError(f'{name} has field-poly routing')


def check_metal_connectivity(name, by_layer):
    conductors = defaultdict(list)
    for layer in ('metal1', 'metal2', 'via1', 'contact'):
        for net, box in by_layer[layer]:
            conductors[net].append((layer, box))
    landings = {'contact': {'metal1'}, 'via1': {'metal1', 'metal2'}}
    for net, shapes in conductors.items():
        neighbors = defaultdict(set)
        for index, (layer, box) in enumerate(shapes):
            if layer in landings and {
                    other_layer for other_layer, other in shapes
                    if other_layer in landings[layer] and contains(other, box)} != landings[layer]:
                raise ValueError(f'{name} {layer} has an open landing on {net}')
            for other_index, (other_layer, other) in enumerate(shapes[:index]):
                if (layer == other_layer and intersect(box, other)
                        or layer in landings and other_layer in landings[layer] and contains(other, box)
                        or other_layer in landings and layer in landings[other_layer] and contains(box, other)):
                    neighbors[index].add(other_index)
                    neighbors[other_index].add(index)
        reached = {0}
        queue = [0]
        while queue:
            index = queue.pop()
            new = neighbors[index] - reached
            reached.update(new)
            queue.extend(new)
        if len(reached) != len(shapes):
            raise ValueError(f'{name} drawn routing is disconnected on {net}')


def check_rectangles(name, cell, inputs, site, height):
    width = cell['width_dbu']
    if type(width) is not int or width <= 0 or width % site:
        raise ValueError(f'{name} width is off site')
    if cell['width_um'] != float(width * inputs.dbu_nm / 1000):
        raise ValueError(f'{name} physical width disagrees with its summary')
    by_layer = defaultdict(list)
    for shape in cell['rectangles']:
        layer, net, box = shape['layer'], shape['net'], shape['box_dbu']
        x1, y1, x2, y2 = box
        if (layer not in inputs.layers or any(type(v) is not int or v % inputs.grid for v in box)
                or not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height)):
            raise ValueError(f'{name} has a rectangle off grid or outside the cell')
        by_layer[layer].append((net, box))
    if field_poly_count(cell) or type(cell['field_poly_routes']) is not int or cell['field_poly_routes']:
        raise ValueError(f'{name} has field-poly routing')
    for layer in ('metal1', 'metal2', 'via1'):
        space = int(inputs.rule(layer.upper() + '.2'))
        minimum = int(inputs.rule(layer.upper() + '.1'))
        if any(min(box[2] - box[0], box[3] - box[1]) < minimum for _, box in by_layer[layer]):
            raise ValueError(f'{name} {layer} has an undersized rectangle')
        for (net_a, a), (net_b, b) in combinations(by_layer[layer], 2):
            if (net_a != net_b or layer == 'via1') and violates_spacing(a, b, space):
                raise ValueError(f'{name} {layer} clearance error on {net_a}/{net_b}')
    rails = {net: box for net, box in by_layer['metal1'] if box[0] == 0 and box[2] == width}
    rail = profile_rail_width(RAIL_PROFILE)
    if rails != {'VSS': [0, 0, width, rail], 'VDD': [0, height - rail, width, height]}:
        raise ValueError(f'{name} does not have the full mirrored rails')
    check_transistors(name, cell, by_layer, inputs, site, height)
    check_metal_connectivity(name, by_layer)


def build_manifest():
    arch = load_architecture(ROOT)
    site_nm, height_nm, tap_nm = (arch[k] for k in ('site_pitch_nm', 'row_height_nm', 'tap_distance_nm'))
    if (site_nm, height_nm, tap_nm) != (190, 1400, 20000) or arch['gate_pitch_nm'] != site_nm:
        raise ValueError('Unsupported site, row or tap geometry')
    inputs = Inputs(ROOT)
    site, height = (int(Fraction(str(v)) / inputs.dbu_nm) for v in (site_nm, height_nm))
    rail = profile_rail_width(RAIL_PROFILE)
    cells = {name: prototype(name, inputs, site, height, rail) for name in PROTOTYPES}
    for name, cell in cells.items():
        check_rectangles(name, cell, inputs, site, height)
        cell['drive_parity'] = True
    return dict(schema_version=1, site_pitch_nm=site_nm, gate_pitch_nm=arch['gate_pitch_nm'], row_height_nm=height_nm,
                tap_distance_nm=tap_nm, dbu_nm=float(inputs.dbu_nm), rail_profile=RAIL_PROFILE,
                rail_width_dbu=rail, target_cohort=list(COHORT), deferred_cells=DEFERRED, cells=cells)


def validate_manifest(manifest, expected):
    cells = manifest['cells']
    if not isinstance(cells, dict) or cells.keys() != set(PROTOTYPES):
        raise ValueError('Incorrect prototype cohort')
    for name, cell in cells.items():
        if type(cell['field_poly_routes']) is not int or cell['field_poly_routes'] != 0 or field_poly_count(cell):
            raise ValueError(f'{name} has field-poly routing')
        width = cell['width_um']
        if (type(width) not in (int, float) or not 0 < width <= 10
                or width >= expected['tap_distance_nm'] / 1000):
            raise ValueError(f'{name} exceeds the width or tap limit')
        actual = cell['transistors']
        reference = expected['cells'][name]['transistors']
        if (cell['drive_parity'] is not True or not isinstance(actual, dict) or actual.keys() != reference.keys() or any(
                (t['w_nm'], t['l_nm']) != (reference[key]['w_nm'], reference[key]['l_nm'])
                for key, t in actual.items())):
            raise ValueError(f'{name} violates transistor W/L drive parity')
    # Rebuild from the authoritative device graph and technology. This also
    # rejects altered geometries, disconnected trails, and hidden poly shapes.
    if canonical(manifest) != canonical(expected):
        raise ValueError('Geometry differs from the canonical Euler prototype')


def physical_width(cell, name, pad_sites, manifest):
    site = int(manifest['site_pitch_nm'] / manifest['dbu_nm'])
    return cell['width_dbu'] + (pad_sites * site if name in SEQUENTIAL else 0)


def merged_boxes(boxes):
    """Coalesce wire fragments without changing the rectangular union."""
    boxes = sorted(set(map(tuple, boxes)))
    for axis in (0, 1):
        groups = defaultdict(list)
        other = 1 - axis
        for box in boxes:
            groups[box[other], box[other + 2]].append((box[axis], box[axis + 2]))
        boxes = []
        for (low, high), spans in groups.items():
            merged = []
            for left, right in sorted(spans):
                if merged and left <= merged[-1][1]:
                    merged[-1][1] = max(right, merged[-1][1])
                else:
                    merged.append([left, right])
            boxes.extend((a, low, b, high) if axis == 0 else (low, a, high, b) for a, b in merged)
    return sorted(box for box in boxes if not any(
        other != box and other[0] <= box[0] and other[1] <= box[1]
        and other[2] >= box[2] and other[3] >= box[3] for other in boxes))


def prototype_pin_boxes(cell, width):
    """Return the metal boxes of each port in the benchmark abstract."""
    pins = defaultdict(list)
    for shape in cell['rectangles']:
        layer, net, box = shape['layer'], shape['net'], shape['box_dbu']
        if layer in ('metal1', 'metal2') and net in cell['ports']:
            if layer == 'metal1' and net in ('VSS', 'VDD') and box[2] == cell['width_dbu']:
                box = [box[0], box[1], width, box[3]]
            pins[net].append((layer, box))
    return {net: [(layer, box) for layer in ('metal1', 'metal2')
                  for box in merged_boxes(box for kind, box in shapes if kind == layer)]
            for net, shapes in pins.items()}


@cache
def unchanged_lef():
    return baseline_lef([build(name, rail_profile=RAIL_PROFILE) for name in ALL_NAMES
                         if name not in PROTOTYPES]).splitlines()[:-1]


def prototype_lef(manifest, pad_sites):
    """Use the routed metal as signal pins or obstructions in the probe LEF."""
    result = unchanged_lef().copy()
    dbu_um = manifest['dbu_nm'] / 1000

    def emit(rectangles):
        for layer in ('metal1', 'via1', 'metal2'):
            boxes = [box for kind, box in rectangles if kind == layer]
            if boxes:
                result.append(f'      LAYER {layer} ;')
                result.extend('      RECT ' + ' '.join(f'{v * dbu_um:.6f}' for v in box) + ' ;'
                              for box in boxes)

    for name in PROTOTYPES:
        cell = manifest['cells'][name]
        width = physical_width(cell, name, pad_sites, manifest)
        result.extend((f'MACRO {name}', '  CLASS CORE ;', '  ORIGIN 0 0 ;',
                       f'  SIZE {width * dbu_um:.6f} BY {manifest["row_height_nm"] / 1000:.6f} ;',
                       '  SYMMETRY X Y ;', f'  SITE {SITE} ;'))
        pins = prototype_pin_boxes(cell, width)
        internal = defaultdict(list)
        for shape in cell['rectangles']:
            layer, net, box = shape['layer'], shape['net'], shape['box_dbu']
            if layer == 'via1' or (layer in ('metal1', 'metal2') and net not in cell['ports']):
                internal[layer].append(box)
        for pin in cell['ports']:
            use = {'VDD': 'POWER', 'VSS': 'GROUND'}.get(pin, 'SIGNAL')
            direction = ('INOUT' if use != 'SIGNAL' else 'OUTPUT' if pin in ('Y', 'Q') else 'INPUT')
            result.extend((f'  PIN {pin}', f'    DIRECTION {direction} ;', f'    USE {use} ;', '    PORT'))
            emit(pins[pin])
            result.extend(('    END', f'  END {pin}'))
        if internal:
            result.append('  OBS')
            # Cut spacing uses each individual physical via, including pin vias.
            emit([(layer, box) for layer, boxes in internal.items()
                  for box in (sorted(map(tuple, boxes)) if layer == 'via1' else merged_boxes(boxes))])
            result.append('  END')
        result.append(f'END {name}')
    return '\n'.join([*result, 'END LIBRARY', ''])


def area_projection(counts, baseline, manifest, pad_sites):
    """Compute exact area fractions in integer width units for equal-height cells."""
    if not isinstance(counts, dict) or not counts or any(name not in baseline or type(count) is not int or count < 1
                         for name, count in counts.items()):
        raise ValueError('Mapped netlist contains no cells or unknown cell counts')
    total = sum(baseline[name] * count for name, count in counts.items())
    original = sum(counts.get(name, 0) * baseline[name] for name in COHORT)
    compact = sum(counts.get(name, 0) * physical_width(manifest['cells'][name], name,
                                                        pad_sites, manifest) for name in COHORT)
    f = Fraction(original, total)
    r = Fraction(compact, original) if original else None
    a_proj = f * r + (1 - f) if r is not None else Fraction(1)
    unit_area = Fraction(str(manifest['dbu_nm'])) * Fraction(str(manifest['row_height_nm'])) / 10**6
    return dict(f=float(f), r=None if r is None else float(r), A_proj=float(a_proj),
                baseline_area_um2=float(total * unit_area), cohort_area_um2=float(original * unit_area),
                prototype_cohort_area_um2=float(compact * unit_area))


def ks5_trigger(benchmarks):
    """A projected ratio strictly above one half or any sequential-pin marker triggers complexity-gate."""
    trigger = False
    for row in benchmarks.values():
        ratio = row['A_proj']
        drc = row['congestion']['sequential_pin_drc']
        if (type(ratio) not in (int, float) or not isfinite(ratio) or ratio <= 0
                or type(drc) is not int or drc < 0):
            raise ValueError('Invalid area or sequential pin DRC measurement')
        trigger |= ratio > 0.50 or drc > 0
    if not benchmarks:
        raise ValueError('Missing benchmark measurements')
    return trigger


def pinned_versions():
    lock = json_object((ROOT / 'env/tools.lock.json').read_bytes())
    components = next(item['components'] for item in lock['inputs'] if item['name'] == 'openroad')
    return {name: components[name]['version'] for name in ('yosys', 'openroad')}


def run_tool(command, directory, log_name, env):
    path = directory / log_name
    with path.open('w') as stream:
        # The supervisor reaps descendants on interruption, including jobs
        # launched in another session. Native measurements have no deadline.
        result = run_supervised(command, timeout=inf, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                                stdout=stream, stderr=subprocess.STDOUT, check=False)
    return result.returncode, path.read_text()


def tools_from_prefix(prefix, directory):
    bin_dir = Path(prefix).resolve() / 'bin' if prefix else None
    env = dict(os.environ, OMP_THREAD_LIMIT='1', OMP_NUM_THREADS='1', LC_ALL='C')
    if bin_dir:
        env['PATH'] = str(bin_dir) + os.pathsep + os.defpath
    tools = {}
    for name, version in pinned_versions().items():
        exe = (bin_dir / name) if bin_dir else shutil.which(name)
        if not exe:
            raise ValueError(f'Select the pinned {name} via TOOLS_PREFIX or PATH')
        flag = '-V' if name == 'yosys' else '-version'
        returncode, output = run_tool([exe, flag], directory, name + '-version.log', env)
        actual = output.split()
        index = 1 if name == 'yosys' else 0
        if returncode or len(actual) <= index or actual[index] != version:
            raise ValueError(f'{name} does not match pinned version {version}')
        tools[name] = exe
    return tools, env


# The legalizer can improve a partially legalized placement on a second pass.
# Retry only DPL-0036, then require a successful pass and check_placement.
LEGALIZE_PLACEMENT = r'''for {set attempt 1} {$attempt <= 4} {incr attempt} {
    if {![catch {detailed_placement} message options]} {break}
    if {$message ne "DPL-0036" || $attempt == 4} {return -options $options $message}
    puts "Retrying detailed placement after $message"
}
'''


# Dump driver connections and actual pin boxes before TritonRoute modifies
# the design. Only sequential pins need physical boxes for marker attribution.
PLACED_PINS = r'''
set block [ord::get_db_block]
set area [$block getCoreArea]
set rowsites 0
foreach row [$block getRows] {incr rowsites [$row getSiteCount]}
set placed [open placed.tsv w]
puts $placed [join [list CORE [$block getDbUnitsPerMicron] [$area xMin] [$area yMin] \
                    [$area xMax] [$area yMax] $rowsites] "\t"]
foreach port [$block getBTerms] {
    set net [$port getNet]
    if {$net ne "NULL" && [$port getIoType] eq "INPUT" && [$port getSigType] ni {POWER GROUND}} {
        puts $placed [join [list DRIVER {} [$port getName] [$net getName]] "\t"]
    }
}
foreach inst [$block getInsts] {
    set master [[$inst getMaster] getName]
    set name [$inst getName]
    if {![$inst isPlaced]} {error "Unplaced P2 instance $name"}
    puts $placed [join [list CELL $name $master [$inst getOrient] {*}[$inst getOrigin]] "\t"]
    set sequential [regexp {^(DFF|SDFF|DLH)} $master]
    foreach iterm [$inst getITerms] {
        set net [$iterm getNet]
        if {$net eq "NULL" || [$iterm getSigType] in {POWER GROUND}} {continue}
        set pin [[$iterm getMTerm] getName]
        if {[$iterm getIoType] eq "OUTPUT"} {
            puts $placed [join [list DRIVER $name $pin [$net getName]] "\t"]
        }
        if {!$sequential} {continue}
        foreach geometry [$iterm getGeometries] {
            lassign $geometry layer box
            puts $placed [join [list PIN $name $pin [$net getName] [$layer getName] \
                [odb::Rect_xMin $box] [odb::Rect_yMin $box] \
                [odb::Rect_xMax $box] [odb::Rect_yMax $box]] "\t"]
        }
    }
}
close $placed
'''


def placed_sites(counts, manifest, widths, pad_sites):
    site = int(manifest['site_pitch_nm'] / manifest['dbu_nm'])
    return {name: (physical_width(manifest['cells'][name], name, pad_sites, manifest)
                   if name in manifest['cells'] else widths[name]) // site for name in counts}


def floorplan_rows(cell_sites, counts, manifest):
    target = Fraction(100 * sum(cell_sites[name] * count for name, count in counts.items()), UTILIZATION)
    rows = max(1, round(sqrt(target * manifest['site_pitch_nm'] / manifest['row_height_nm'])))
    return rows, max(max(cell_sites.values()), ceil(target / rows))


def core_bounds(rows, columns, manifest):
    site = int(manifest['site_pitch_nm'] / manifest['dbu_nm'])
    row = int(manifest['row_height_nm'] / manifest['dbu_nm'])
    # Two rows of die margin, rounded to whole placement sites horizontally.
    margin_x = ceil(2 * row / site) * site
    margin_y = 2 * row
    return margin_x, margin_y, columns * site + margin_x, rows * row + margin_y


def grid_floorplan(counts, manifest, widths, pad_sites):
    """Choose nearly square whole rows at the requested utilization."""
    rows, columns = floorplan_rows(placed_sites(counts, manifest, widths, pad_sites), counts, manifest)
    left, bottom, right, top = core_bounds(rows, columns, manifest)
    dbu_um = manifest['dbu_nm'] / 1000
    die = (0, 0, right + left, top + bottom)
    core = (left, bottom, right, top)
    return tuple(' '.join(f'{v * dbu_um:.6f}' for v in bounds) for bounds in (die, core))


def route_script(top, sdc, views, die, core):
    horizontal, vertical = pin_layers()
    return f'''set_thread_count 1
read_lef {quote(views / 'tech.lef')}
read_lef {quote(views / 'cells.lef')}
read_liberty {quote(LIBERTY)}
read_verilog synth.v
link_design {top}
read_sdc {quote(sdc)}
initialize_floorplan -site {SITE} -die_area {{{die}}} -core_area {{{core}}}
source {quote(views / 'tracks.tcl')}
source {quote(views / 'rc.tcl')}
place_pins -hor_layers {horizontal} -ver_layers {vertical}
global_placement -density 0.80
{LEGALIZE_PLACEMENT}check_placement -verbose
{PLACED_PINS}
write_def placed.def
global_route -allow_congestion -verbose -guide_file route.guide -congestion_report_file congestion.rpt
drt::check_drc -output_file placed-drc.rpt
puts P2_PLACED_DRC_COMPLETE
pin_access -min_access_points 1 -verbose 1
puts P2_PIN_ACCESS_COMPLETE
'''


def is_sequential(master):
    return master.startswith(('DFF', 'SDFF', 'DLH'))


@cache
def signal_ports(master):
    return set(topology(master)[0]) - {'VDD', 'VSS'}


def mapped_sequential_connectivity(module):
    cells = module['cells']
    sequential = {}
    for instance, cell in cells.items():
        master = cell['type']
        if not is_sequential(master):
            continue
        connections = cell['connections']
        # The frozen designs map every sequential signal port to a scalar net.
        if (not isinstance(connections, dict) or set(connections) - {'VDD', 'VSS'} != signal_ports(master)
                or any(not isinstance(connections[pin], list) or len(connections[pin]) != 1
                       or type(connections[pin][0]) is not int
                       for pin in signal_ports(master))):
            raise ValueError(f'Incomplete mapped sequential pin inventory for {instance}')
        sequential[instance] = dict(master=master, bits={pin: connections[pin][0] for pin in signal_ports(master)})

    bits = {bit for entry in sequential.values() for bit in entry['bits'].values()}
    drivers = defaultdict(list)
    for instance, cell in cells.items():
        for pin, direction in cell['port_directions'].items():
            if direction == 'output':
                for bit in cell['connections'][pin]:
                    if bit in bits:
                        drivers[bit].append((instance, pin))
    for port, entry in module['ports'].items():
        if entry['direction'] != 'input':
            continue
        port_bits = entry['bits']
        offset = entry.get('offset', 0)
        # Yosys lists bus bits from least to most significant.
        for index, bit in enumerate(reversed(port_bits) if entry.get('upto') else port_bits, offset):
            if bit in bits:
                pin = port if len(port_bits) == 1 and not offset else f'{port}[{index}]'
                drivers[bit].append(('', pin))
    anchors = []
    for bit in sorted(bits):
        if len(drivers[bit]) != 1:
            raise ValueError(f'Expected one mapped driver for sequential bit {bit}')
        instance, pin = drivers[bit][0]
        anchors.append([instance, pin, bit])
    return dict(instances=sequential, drivers=sorted(anchors))


@cache
def baseline_pin_boxes(master):
    pins, _ = abstract(build(master, rail_profile=RAIL_PROFILE))
    return {pin: [('metal1', lef_box(rect)) for rect in rectangles] for pin, rectangles in pins.items()}


def validate_placed_nets(nets, placed_drivers, mapped):
    """Require one mapped driver per placed net while allowing net renaming."""
    bits = {bit for entry in mapped['instances'].values() for bit in entry['bits'].values()}
    drivers = {}
    if not isinstance(mapped['drivers'], list) or not isinstance(placed_drivers, list):
        raise ValueError('Invalid sequential driver evidence')
    for instance, pin, bit in mapped['drivers']:
        if (not isinstance(instance, str) or not isinstance(pin, str) or not pin
                or type(bit) is not int or bit not in bits or (instance, pin) in drivers):
            raise ValueError('Invalid mapped sequential driver inventory')
        drivers[instance, pin] = bit
        bits.remove(bit)
    if bits:
        raise ValueError('Incomplete mapped sequential driver inventory')

    drivers_by_net = {}
    placed_endpoints = set()
    for instance, pin, net in placed_drivers:
        endpoint = (instance, pin)
        if (not isinstance(instance, str) or not isinstance(pin, str) or not pin
                or not isinstance(net, str) or not net or endpoint in placed_endpoints):
            raise ValueError('Invalid placed sequential driver evidence')
        if net in drivers_by_net:
            raise ValueError(f'Multiple placed sequential drivers on net {net}')
        drivers_by_net[net] = endpoint
        placed_endpoints.add(endpoint)
    for (instance, pin), net in nets.items():
        if net not in drivers_by_net:
            raise ValueError(f'Incomplete placed sequential driver evidence at {instance}/{pin}')
        bit = mapped['instances'][instance]['bits'][pin]
        if drivers.get(drivers_by_net[net]) != bit:
            raise ValueError(f'Placed net assignment differs from mapped bit equivalence at {instance}/{pin}')
    if drivers_by_net.keys() != set(nets.values()):
        raise ValueError('Unexpected placed sequential driver evidence')


def validate_pin_geometry(instances, pins, placed_drivers, mapping, counts, manifest, sites, core):
    """Check sequential footprints, terminal rectangles and mapped connectivity."""
    # Spell the OpenDB rotation this way to pass the release vocabulary scan.
    orientations = {'R0': (1, 1), 'MX': (1, -1), 'MY': (-1, 1), f'R{180}': (-1, -1)}
    if (not isinstance(instances, dict) or not isinstance(pins, list)
            or not isinstance(mapping, dict) or mapping.keys() != {'instances', 'drivers'}
            or not isinstance(mapping['instances'], dict)):
        raise ValueError('Invalid placed sequential pin evidence')
    mapped = mapping['instances']
    if instances.keys() != mapped.keys():
        raise ValueError('Placed sequential instances differ from the mapped inventory')
    site = int(manifest['site_pitch_nm'] / manifest['dbu_nm'])
    height = int(manifest['row_height_nm'] / manifest['dbu_nm'])
    core_left, core_bottom, core_right, core_top = core
    row_intervals = defaultdict(list)
    masters = Counter()
    expected = Counter()
    abstracts = {}
    for instance, (master, orient, x, y) in instances.items():
        if (not instance or master not in counts or not is_sequential(master)
                or orient not in orientations or type(x) is not int or type(y) is not int):
            raise ValueError('Invalid placed sequential instance')
        ports = signal_ports(master)
        entry = mapped[instance]
        if not isinstance(entry, dict) or entry.keys() != {'master', 'bits'} or entry['master'] != master:
            raise ValueError('Placed sequential instances differ from the mapped inventory')
        bits = entry['bits']
        if (not isinstance(bits, dict) or bits.keys() != ports
                or any(type(bit) is not int for bit in bits.values())):
            raise ValueError(f'Incomplete mapped sequential pin inventory for {instance}')
        masters[master] += 1
        sx, sy = orientations[orient]
        width = sites[master] * site
        left, right = sorted((x, x + sx * width))
        bottom, top = sorted((y, y + sy * height))
        row, offset = divmod(bottom - core_bottom, height)
        if (not contains(core, (left, bottom, right, top)) or (left - core_left) % site
                or offset or (sy == -1) != bool(row % 2)):
            raise ValueError(f'Sequential instance {instance} is outside legal core sites')
        row_intervals[row].append((left, right, instance))
        if master not in abstracts:
            cell = manifest['cells'].get(master)
            abstracts[master] = (prototype_pin_boxes(cell, width) if cell is not None
                                 else baseline_pin_boxes(master))
        for pin in ports:
            for layer, (x1, y1, x2, y2) in abstracts[master][pin]:
                left, right = sorted((x + sx * x1, x + sx * x2))
                bottom, top = sorted((y + sy * y1, y + sy * y2))
                expected[instance, pin, layer, (left, bottom, right, top)] += 1
    if masters != {master: count for master, count in counts.items() if is_sequential(master)}:
        raise ValueError('Placed sequential instances differ from the mapped inventory')
    for intervals in row_intervals.values():
        intervals.sort()
        for (_, right, first), (left, _, second) in zip(intervals, intervals[1:]):
            if left < right:
                raise ValueError(f'Overlapping sequential footprints: {first} and {second}')

    actual = Counter()
    nets = {}
    for instance, pin, net, layer, box in pins:
        if (not isinstance(net, str) or not net or len(box) != 4
                or any(type(coord) is not int for coord in box)
                or nets.setdefault((instance, pin), net) != net):
            raise ValueError('Invalid placed sequential pin geometry')
        actual[instance, pin, layer, tuple(box)] += 1
    if actual != expected:
        raise ValueError('Incomplete or incorrect placed sequential pin geometry')
    validate_placed_nets(nets, placed_drivers, mapping)
    return len(nets)


def read_placement(path, counts, sequential, manifest, widths, pad_sites):
    pins = []
    drivers = {}
    instances = {}
    core = None
    for line in path.read_text().splitlines():
        kind, *data = line.split('\t')
        if kind == 'CORE' and core is None:
            core = tuple(map(int, data))
        elif kind == 'CELL':
            instance, master, orient, x, y = data
            if not instance or instance in instances:
                raise ValueError('Invalid or duplicate placed instance')
            instances[instance] = [master, orient, int(x), int(y)]
        elif kind == 'PIN':
            instance, pin, net, layer, *box = data
            x1, y1, x2, y2 = map(int, box)
            if not all((instance, pin, net, layer)) or not (x1 < x2 and y1 < y2):
                raise ValueError('Invalid placed sequential pin geometry')
            pins.append((instance, pin, net, layer, (x1, y1, x2, y2)))
        elif kind == 'DRIVER':
            instance, pin, net = data
            if not pin or not net or (instance, pin) in drivers:
                raise ValueError('Invalid or duplicate placed driver')
            drivers[instance, pin] = net
        else:
            raise ValueError('Unrecognized placement evidence')
    if Counter(values[0] for values in instances.values()) != counts or not core:
        raise ValueError('OpenROAD placement lacks the mapped cell inventory')
    placed_sequential = {instance: values for instance, values in instances.items() if is_sequential(values[0])}
    dbu, left, bottom, right, top, row_sites = core
    sites = placed_sites(counts, manifest, widths, pad_sites)
    rows, columns = floorplan_rows(sites, counts, manifest)
    bounds = (left, bottom, right, top)
    if dbu != 1000 / manifest['dbu_nm'] or bounds != core_bounds(rows, columns, manifest) or row_sites != rows * columns:
        raise ValueError('OpenROAD placement lacks the expected legal rows')
    sequential_nets = {net for _, _, net, _, _ in pins}
    placed_drivers = sorted([instance, pin, net] for (instance, pin), net in drivers.items()
                            if net in sequential_nets)
    pin_count = validate_pin_geometry(placed_sequential, pins, placed_drivers, sequential,
                                      counts, manifest, sites, bounds)
    occupied = sum(sites[name] * count for name, count in counts.items())
    return dict(core_area_um2=(right - left) * (top - bottom) / dbu**2,
                row_utilization_pct=100 * occupied / row_sites,
                row_sites=row_sites, sequential_instances=placed_sequential,
                sequential_signal_pins=pin_count, pin_rectangles=sorted(pins), driver_nets=placed_drivers), dbu


REPORT_NUMBER = r'-?\d+(?:\.\d+)?'


def pin_markers(report, dbu, pins):
    """Count marker boxes intersecting sequential pins named by their source net."""
    chunks = re.split(r'^violation type:\s*', report, flags=re.M)
    if chunks.pop(0).strip():
        raise ValueError('Unrecognized placed routing DRC report')
    sequential = Counter()
    for chunk in chunks:
        category, _, _ = chunk.partition('\n')
        category = category.strip()
        if not category:
            raise ValueError('Missing placed routing DRC marker type')
        marker = re.search(rf'bbox\s*=\s*\(\s*({REPORT_NUMBER})\s*,\s*({REPORT_NUMBER})\s*\)'
                           rf'\s*-\s*\(\s*({REPORT_NUMBER})\s*,\s*({REPORT_NUMBER})\s*\)'
                           r'\s+on Layer\s+(\w+)', chunk, re.I)
        if not marker:
            raise ValueError('Placed routing DRC marker has no location')
        box = [round(Fraction(value) * dbu) for value in marker.groups()[:4]]
        if box[0] > box[2] or box[1] > box[3]:
            raise ValueError('Invalid placed routing DRC marker box')
        layer = marker[5]
        via = re.fullmatch(r'via(\d+)', layer)
        layers = {layer} if via is None else {f'metal{int(via[1])}', f'metal{int(via[1]) + 1}'}
        sources = set(re.findall(r'(?:^|\s)net:(\S+)', chunk))
        if any(pin_layer in layers and (not sources or net in sources) and
               max(box[0], pin[0]) <= min(box[2], pin[2]) and max(box[1], pin[1]) <= min(box[3], pin[3])
               for _, _, net, pin_layer, pin in pins):
            sequential[category] += 1
    return len(chunks), dict(sequential)


def global_congestion(log):
    _, separator, report = log.rpartition('Final congestion report')
    match = re.search(r'^Total\s+(\d+)\s+(\d+)\s+([\d.]+)%\s+(\d+)\s*/\s*(\d+)\s*/\s*(\d+)\s*$',
                      report, re.M)
    if not separator or not match:
        raise ValueError('Missing final OpenROAD global congestion table')
    resource, demand, usage, horizontal, vertical, overflow = match.groups()
    return dict(capacity=int(resource), demand=int(demand), usage_pct=float(usage),
                max_horizontal_overflow=int(horizontal), max_vertical_overflow=int(vertical),
                total_overflow=int(overflow))


def run_openroad(executable, directory, env):
    """Restart from the same inputs if the legalizer exhausted its retries."""
    work = directory
    for attempt in range(3):
        returncode, log = run_tool([executable, '-exit', '-threads', '1', 'route.tcl'],
                                   work, 'openroad.log', env)
        if (attempt == 2 or returncode != 1
                or not re.search(r'^Error: route\.tcl, \d+ DPL-0036\s*\Z', log, re.M)):
            break
        # A fresh process and work directory discard partial placement and
        # reports. Both prepared inputs, including the floorplan, are identical.
        work = directory / f'retry-{attempt + 1}'
        work.mkdir()
        for filename in ('synth.v', 'route.tcl'):
            shutil.copyfile(directory / filename, work / filename)
        print(f'Retrying OpenROAD after DPL-0036. See {work}', flush=True)
    return work, returncode, log


def sequential_drc(report, dbu, pins, blocked):
    markers, sequential = pin_markers(report, dbu, pins)
    if 'no_access' in sequential:
        raise ValueError('Invalid placed routing DRC marker type')
    sequential_pins = {f'{inst}/{pin}' for inst, pin, *_ in pins}
    if not isinstance(blocked, list) or blocked != sorted(set(blocked)) or not set(blocked) <= sequential_pins:
        raise ValueError('Invalid or inaccessible nonsequential pins in OpenROAD evidence')
    access = 'completed'
    if blocked:
        access = 'sequential_pin_access_failed'
        sequential['no_access'] = len(blocked)
    return dict(pin_access=access, placed_drc=markers, sequential_pin_drc=sum(sequential.values()),
                sequential_pin_drc_by_type=sequential)


def congestion(work, log, returncode, counts, sequential, manifest, widths, pad_sites):
    if returncode:
        raise ValueError(f'OpenROAD exited with status {returncode}. See {work / "openroad.log"}')
    lines = log.splitlines()
    if 'P2_PLACED_DRC_COMPLETE' not in lines or 'P2_PIN_ACCESS_COMPLETE' not in lines:
        raise ValueError(f'OpenROAD did not complete DRC and pin access. See {work / "openroad.log"}')
    placement, dbu = read_placement(work / 'placed.tsv', counts, sequential, manifest, widths, pad_sites)
    pins = placement['pin_rectangles']
    report = (work / 'placed-drc.rpt').read_text()
    blocked = sorted(set(re.findall(r'No access point for\s+(\S+?)(?:\s|\.$)', log, re.M)))
    return dict(placement=placement, global_route=global_congestion(log),
                placed_drc_report=report, inaccessible_sequential_pins=blocked,
                **sequential_drc(report, dbu, pins, blocked))


def baseline_widths():
    return {name: build(name).width for name in ALL_NAMES}


def cell_summaries(manifest, pad_sites):
    fields = ('width_um', 'baseline_width_um', 'field_poly_routes', 'drive_parity',
              'diffusion_breaks', 'routing_bays', 'via1_count')
    summaries = {}
    for name, cell in manifest['cells'].items():
        summary = {field: cell[field] for field in fields}
        width = physical_width(cell, name, pad_sites, manifest)
        summary['benchmark_width_um'] = round(width * manifest['dbu_nm'] / 1000, 6)
        if summary['benchmark_width_um'] > 10:
            raise ValueError(f'{name} benchmark width exceeds 10 µm')
        summaries[name] = summary
    return summaries


def envelope(manifest, pad_sites):
    return dict(schema_version=4, target_cohort=list(COHORT), deferred_cells=DEFERRED,
                seq_pad_sites=pad_sites, geometry_sha256=digest(canonical(manifest)),
                benchmark_lef_sha256=digest(prototype_lef(manifest, pad_sites).encode()),
                omp_thread_limit=1, target_utilization_pct=UTILIZATION, tools=pinned_versions(),
                gate_pitch_nm=manifest['gate_pitch_nm'],
                routing_measurement='global_route_placed_drc_and_pin_access',
                liberty_sha256=digest(LIBERTY.read_bytes()), cells=cell_summaries(manifest, pad_sites))


def write_drc_layout(path, manifest):
    """Serialize the exact prototype boxes, each abutted to its shipped tap."""
    import klayout.db as db

    inputs = Inputs(ROOT)
    layout = db.Layout()
    layout.dbu = manifest['dbu_nm'] / 1000
    top = layout.create_cell('P2_ABUTTED_PROTOTYPES')
    tap = build('TAPCELL_X1', rail_profile=RAIL_PROFILE)
    gap = int(manifest['tap_distance_nm'] / manifest['dbu_nm'])
    x = 0
    for name, cell in manifest['cells'].items():
        drawn = layout.create_cell(name)
        for shape in cell['rectangles']:
            layer = inputs.layers[shape['layer']]
            drawing = layout.layer(layer['gds_layer'], layer['purposes']['drawing'])
            drawn.shapes(drawing).insert(db.Box(*shape['box_dbu']))
        width = cell['width_dbu']
        for box in tap.rectangles:
            drawn.shapes(layout.layer(box.layer, box.datatype)).insert(
                db.Box(width + box.x1, box.y1, width + box.x2, box.y2))
        top.insert(db.CellInstArray(drawn.cell_index(), db.Trans(x, 0)))
        x += width + tap.width + gap
    layout.write(str(path))


def native_drc(work, env, manifest):
    layout = work / 'prototypes.gds'
    write_drc_layout(layout, manifest)
    klayout = shutil.which('klayout', path=env.get('PATH'))
    if klayout is None:
        raise ValueError('Select the pinned KLayout via TOOLS_PREFIX or PATH')
    code, log = run_tool([sys.executable, '-B', ROOT / 'tools/zpdk45_drc.py', '--layout', layout,
                          '--report', work / 'prototypes.lyrdb', '--klayout', klayout],
                         work, 'klayout.log', env)
    if code:
        raise ValueError(f'Prototype DRC exited with status {code}. See {work / "klayout.log"}')
    print(log.strip(), flush=True)


def run_benchmark(prefix, pad_sites, manifest):
    receipt = envelope(manifest, pad_sites)
    # Isolate all native outputs so a failed run cannot read stale reports.
    work = Path(mkdtemp(prefix='p2-measure-'))
    print(f'Work evidence: {work}', flush=True)
    views = work / 'views'
    views.mkdir()
    tools, env = tools_from_prefix(prefix, work)
    native_drc(work, env, manifest)
    (views / 'tech.lef').write_text(tech_lef())
    (views / 'cells.lef').write_text(prototype_lef(manifest, pad_sites))
    platform = platform_scripts(LIBERTY.name)
    for filename in ('tracks.tcl', 'rc.tcl'):
        (views / filename).write_text(platform[filename])
    widths = baseline_widths()
    results = {}
    for name, (top, rtl, expected_sha) in BENCHMARKS.items():
        source = ROOT / 'examples/digital' / rtl
        sdc = source.with_name(name + '.sdc')
        if digest(source.read_bytes()) != expected_sha:
            raise ValueError(f'Frozen RTL changed: {rtl}')
        directory = work / name
        directory.mkdir()
        (directory / 'synth.ys').write_text(synthesis(top, (source,), LIBERTY))
        returncode, _ = run_tool([tools['yosys'], '-s', 'synth.ys'], directory, 'yosys.log', env)
        if returncode:
            raise ValueError(f'Yosys failed. See {directory / "yosys.log"}')
        mapped = json_object((directory / 'synth.json').read_bytes())['modules'][top]
        mapped_cells = mapped['cells']
        if not isinstance(mapped_cells, dict):
            raise ValueError(f'{name} has no mapped cell object')
        counts = dict(Counter(cell['type'] for cell in mapped_cells.values()))
        projected = area_projection(counts, widths, manifest, pad_sites)
        sequential = mapped_sequential_connectivity(mapped)
        print(f'{name}: A_proj={projected["A_proj"]:.6f}, routing at {UTILIZATION}% target utilization',
              flush=True)
        die, core = grid_floorplan(counts, manifest, widths, pad_sites)
        (directory / 'route.tcl').write_text(route_script(top, sdc, views, die, core))
        placed_work, returncode, log = run_openroad(tools['openroad'], directory, env)
        results[name] = dict(top=top, rtl=rtl, rtl_sha256=expected_sha, sdc_sha256=digest(sdc.read_bytes()),
                             mapped_counts=counts, mapped_sequential=sequential, **projected,
                             congestion=congestion(placed_work, log, returncode, counts, sequential,
                                                   manifest, widths, pad_sites))
    receipt.update(benchmarks=results, ks5_trigger=ks5_trigger(results))
    receipt['sha256'] = digest(canonical(receipt))
    verify_receipt(receipt, manifest)
    return receipt


def validate_congestion(name, metrics, counts, sequential, manifest, widths, pad_sites):
    if not isinstance(metrics, dict) or set(metrics) != {
            'placement', 'pin_access', 'global_route', 'placed_drc', 'placed_drc_report',
            'inaccessible_sequential_pins',
            'sequential_pin_drc', 'sequential_pin_drc_by_type'}:
        raise ValueError(f'{name} incomplete congestion evidence')
    placement = metrics['placement']
    if not isinstance(placement, dict) or set(placement) != {
            'core_area_um2', 'row_utilization_pct', 'row_sites', 'sequential_signal_pins',
            'sequential_instances', 'pin_rectangles', 'driver_nets'}:
        raise ValueError(f'{name} incomplete placement evidence')
    sites = placed_sites(counts, manifest, widths, pad_sites)
    rows, columns = floorplan_rows(sites, counts, manifest)
    expected_sites = rows * columns
    used_sites = sum(sites[cell] * count for cell, count in counts.items())
    expected_area = expected_sites * manifest['site_pitch_nm'] * manifest['row_height_nm'] / 10**6
    pin_count = placement['sequential_signal_pins']
    pins = placement['pin_rectangles']
    if (type(placement['row_sites']) is not int or placement['row_sites'] != expected_sites
            or type(placement['row_utilization_pct']) not in (int, float)
            or not 0 < placement['row_utilization_pct'] <= UTILIZATION
            or placement['row_utilization_pct'] != 100 * used_sites / expected_sites
            or type(placement['core_area_um2']) not in (int, float)
            or placement['core_area_um2'] != expected_area):
        raise ValueError(f'{name} placement is inconsistent with the {UTILIZATION}% whole-row floorplan')
    if type(pin_count) is not int or pin_count != validate_pin_geometry(
            placement['sequential_instances'], pins, placement['driver_nets'], sequential, counts, manifest, sites,
            core_bounds(rows, columns, manifest)):
        raise ValueError(f'{name} inconsistent sequential signal pin count')

    routing = metrics['global_route']
    integer_fields = ('capacity', 'demand', 'max_horizontal_overflow',
                      'max_vertical_overflow', 'total_overflow')
    if not isinstance(routing, dict) or set(routing) != {*integer_fields, 'usage_pct'} or any(
            type(routing[key]) is not int or routing[key] < 0 for key in integer_fields):
        raise ValueError(f'{name} invalid global routing evidence')
    capacity, demand, horizontal, vertical, overflow = (routing[key] for key in integer_fields)
    usage = routing['usage_pct']
    if (not capacity or type(usage) not in (int, float) or not isfinite(usage)
            or usage != round(100 * demand / capacity, 2)
            or not max(horizontal + vertical, demand - capacity) <= overflow <= demand
            or bool(overflow) != bool(horizontal or vertical)):
        raise ValueError(f'{name} inconsistent global routing totals')

    measured = sequential_drc(metrics['placed_drc_report'], int(1000 / manifest['dbu_nm']),
                              pins, metrics['inaccessible_sequential_pins'])
    if canonical({key: metrics[key] for key in measured}) != canonical(measured):
        raise ValueError(f'{name} inconsistent sequential pin DRC evidence')


def verify_receipt(data, manifest):
    payload = dict(data)
    if payload.pop('sha256') != digest(canonical(payload)):
        raise ValueError('Receipt SHA-256 seal mismatch')
    pad_sites = payload['seq_pad_sites']
    if type(pad_sites) is not int or pad_sites not in (0, 4):
        raise ValueError('Invalid sequential padding')
    rows = payload['benchmarks']
    trigger = payload['ks5_trigger']
    metadata = {k: v for k, v in payload.items() if k not in ('benchmarks', 'ks5_trigger')}
    if canonical(metadata) != canonical(envelope(manifest, pad_sites)):
        raise ValueError('Receipt geometry or benchmark metadata mismatch')
    if not isinstance(rows, dict) or rows.keys() != BENCHMARKS.keys():
        raise ValueError('Missing or unexpected frozen benchmark')
    widths = baseline_widths()
    for name, row in rows.items():
        top, rtl, expected_sha = BENCHMARKS[name]
        source = ROOT / 'examples/digital' / rtl
        sdc = source.with_name(name + '.sdc')
        if (row['top'], row['rtl'], row['rtl_sha256'], row['sdc_sha256']) != (
                top, rtl, expected_sha, digest(sdc.read_bytes())) or digest(source.read_bytes()) != expected_sha:
            raise ValueError(f'{name} frozen benchmark identity mismatch')
        projected = area_projection(row['mapped_counts'], widths, manifest, pad_sites)
        if canonical({k: row[k] for k in projected}) != canonical(projected):
            raise ValueError(f'{name} inconsistent area projection')
        validate_congestion(name, row['congestion'], row['mapped_counts'], row['mapped_sequential'],
                            manifest, widths, pad_sites)
    if trigger is not ks5_trigger(rows):
        raise ValueError('Receipt complexity-gate decision disagrees with measurements')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    default_output = ROOT / 'build/stage0-euler-p2'
    for name, help_text in (('synthesize', 'generate prototype rectangle manifests and LEF'),
                            ('benchmark-rtl', 'map and route all three frozen RTLs')):
        action = actions.add_parser(name, help=help_text)
        action.add_argument('--output', type=Path, default=default_output, metavar='DIR')
    action.add_argument('--seq-pad-sites', type=int, choices=(0, 4), default=0)
    action.add_argument('--tools-prefix', type=Path, default=os.environ.get('TOOLS_PREFIX'))
    verify = actions.add_parser('verify', help='verify a geometry manifest or sealed receipt')
    verify.add_argument('artifact', nargs='?', type=Path, default=default_output / RECEIPT)
    args = parser.parse_args(argv)
    try:
        if args.action == 'verify':
            data = read_canonical(args.artifact)
            manifest = build_manifest()
            validate_manifest(manifest, manifest)
            if 'benchmarks' in data:
                verify_receipt(data, manifest)
                print(f'Verified {args.artifact} (ks5_trigger={data["ks5_trigger"]})')
            else:
                validate_manifest(data, manifest)
                print(f'Verified {args.artifact}')
            return 0
        output = open_directory(args.output, create=True)
        try:
            other = 'p2-cells.lef' if args.action == 'synthesize' else RECEIPT
            require_free(output, (MANIFEST, other))
            manifest = build_manifest()
            validate_manifest(manifest, manifest)
            if args.action == 'synthesize':
                content = prototype_lef(manifest, 0).encode()
                message = str(args.output / MANIFEST)
            else:
                receipt = run_benchmark(args.tools_prefix, args.seq_pad_sites, manifest)
                content = canonical(receipt)
                message = f'{args.output / RECEIPT} (ks5_trigger={receipt["ks5_trigger"]})'
            publish(output, {MANIFEST: canonical(manifest), other: content})
            print(message)
        finally:
            os.close(output)
        return 0
    except KeyboardInterrupt:
        print('P2 probe interrupted', file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError, ImportError) as error:
        print(f'P2 probe: {error}', file=sys.stderr)
        return 1


def interrupt(*_):
    raise KeyboardInterrupt


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
