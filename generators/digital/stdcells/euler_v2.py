# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compile and audit diffusion-shared standard cells independently of the installed kit.

The pMOS and nMOS rows share an ordered set of gate columns. Gate poly
ends at a local contact pad, and metal connects the resulting terminals.
The edge-to-edge wells use the taps of a placed standard-cell row.
"""

from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import lru_cache
from hashlib import sha256
from heapq import heappop, heappush
from itertools import combinations, product
import multiprocessing
import os
import random
import struct

from generators.digital.liberty.config import FINAL_CELLS, switch_value
from generators.digital.platform.choices import STRAP_OFFSET_ROWS, STRAP_WIDTHS, TRACK_OFFSET_GRID_STEPS
from generators.digital.stdcells import gds, verilog
from generators.digital.stdcells.architecture import load
from generators.digital.stdcells.generate import (
    FILLERS, SRAM_CLOCK_PROTOTYPE, Cell, build, topology,
)
from generators.digital.stdcells.junction import aligned_junctions, decimal, finger_groups as strip_groups, strip
from generators.digital.stdcells.lef import SITE, abstract, box, difference, intersection
from generators.digital.stdcells.rail import profile_rail_width
from generators.digital.stdcells.scan import scan_topology
from generators.klayout.release import kit_version as selected_kit_version
from generators.pcells.tapvia import Inputs, Rectangle
from tools._receipt_io import canonical, open_directory, pinned_directory, read_file, rename_noreplace, safe_path
from tools.strict_io import parse_strict_json

RAILS = ('VDD', 'VSS')
PIN_LAYERS = {'metal1', 'metal2'}
POLARITIES = ('n', 'p')
NEW_CELLS = ('FA_X1', 'SDFFR_X1')
NAMES = tuple(name for name in FINAL_CELLS if name not in (*FILLERS, 'TAPCELL_X1')) + (
    SRAM_CLOCK_PROTOTYPE, *NEW_CELLS,
)
RAIL_PROFILE = 'mirrored_70nm'
MANIFEST = 'euler-v2-manifest.json'
# Start congested masters at the extra-site count found by compact-first
# routing. This only orders trials: all spacings still use the live router.
ROUTING_SITE_HINTS = {
    'DFF_X1': 5, 'DFF_X2': 6, 'DFF_X4': 8, 'DFFR_X1': 6, 'DFFR_X2': 11,
    'FA_X1': 6, 'NOR4_X2': 5, 'SDFF_X1': 10, 'SDFFR_X1': 26,
}


@dataclass(frozen=True)
class Fet:
    identity: str
    polarity: str
    gate: str
    left: str
    right: str
    width: Fraction
    length: Fraction
    model: str
    body: str
    origin: str

    def flipped(self):
        return replace(self, left=self.right, right=self.left)

    def device(self):
        return (self.identity, self.model, self.right, self.gate, self.left, self.body,
                self.width, self.length)


@dataclass(frozen=True)
class Source:
    ports: tuple
    fets: tuple
    v1_width: int | None

    @property
    def outputs(self):
        return self.ports[-4:-2] if 'CO' in self.ports else self.ports[-3:-2]

    @property
    def sequential(self):
        return 'Q' in self.ports


def full_adder():
    """Complementary CMOS for CO = AB + CI(A+B) and S = ABCI + !CO(A+B+CI)."""
    rows = []
    # The pMOS graph is the dual of the series/parallel nMOS graph.
    for out, branches in (
            ('COB', (('A', 'B'), ('CI', ('A', 'B')))),
            ('SB', (('A', 'B', 'CI'), ('COB', ('A', 'B', 'CI'))))):
        def network(parts, series, first, last, polarity):
            for index, part in enumerate(parts):
                next_net = last
                if series and index < len(parts) - 1:
                    next_net = f'{out}_{polarity}{len(rows)}'
                if isinstance(part, tuple):
                    network(part, not series, first, next_net, polarity)
                else:
                    rows.append((f'{polarity}{len(rows)}', polarity, next_net, part, first))
                if series:
                    first = next_net

        network(branches, False, 'VSS', out, 'n')
        network(branches, True, 'VDD', out, 'p')
        for identity, polarity, _, _, source in topology('INV_X1')[1]:
            rows.append((out + identity, polarity, out[:-1], out, source))
    return ('A', 'B', 'CI', 'S', 'CO', *RAILS), rows


@lru_cache(maxsize=None)
def source_cell(name):
    """Use the shipped device dimensions and source topology, checking their agreement."""
    if name not in NAMES:
        raise ValueError(f'Unsupported active cell {name}')
    if name in NEW_CELLS:
        ports, rows = (full_adder() if name == 'FA_X1'
                       else scan_topology(('DFFR_X1', 'D', 'SI', 'SE')))
        baseline = build('INV_X1')
        dimensions = {body: (model, w, length)
                      for _, model, _, _, _, body, w, length in baseline.devices}
        width = None
    else:
        ports, rows = topology(name)
        baseline = build(name)
        width = baseline.width
        drawn = {d[0]: d for d in baseline.devices}
        if drawn.keys() != {r[0] for r in rows}:
            raise ValueError(f'{name}: v1 topology and layout device inventory differ')
    fets = []
    for identity, polarity, drain, gate, source in rows:
        body = 'VSS' if polarity == 'n' else 'VDD'
        if name in NEW_CELLS:
            model, w, length = dimensions[body]
        else:
            _, model, d, g, s, b, w, length = drawn[identity]
            if (gate, body, sorted((drain, source))) != (g, b, sorted((d, s))):
                raise ValueError(f'{name}: v1 topology differs at {identity}')
        fets.append(Fet(identity, polarity, gate, source, drain, Fraction(str(w)),
                        Fraction(str(length)), model, body, identity))
    return Source(tuple(ports), tuple(fets), width)


class Architecture:
    def __init__(self):
        self.inputs = Inputs()
        arch = load()
        self.pitch = self.dbu(arch['site_pitch_nm'])
        self.height = self.dbu(arch['row_height_nm'])
        self.tap = self.dbu(arch['tap_distance_nm'])
        self.rail = profile_rail_width(RAIL_PROFILE)
        self.grid = int(self.inputs.grid)
        self.length = self.rule('POLY.1')
        self.cut = self.rule('CONTACT.1')
        self.m1 = self.rule('METAL1.1')
        self.m2 = self.rule('METAL2.1')
        self.edge_spacing = {layer: self.rule(rule) for layer, rule in (
            ('active', 'ACTIVE.2'), ('vtg', 'ACTIVE.2'), ('poly', 'POLY.6'),
            ('contact', 'CONTACT.2'), ('metal1', 'METAL1.2'), ('via1', 'VIA1.2'),
            ('metal2', 'METAL2.2'))}
        self.track = self.m2 + self.edge_spacing['metal2']
        upper_width = self.rule('METAL3.1')
        upper_spacing = self.rule('METAL3.2')
        self.upper_track = upper_width + upper_spacing
        # A pin provides a VIA2 landing to the horizontal M3 track in
        # either row orientation, even when its M2 center is between tracks.
        upper_cut = self.rule('VIA2.1')
        self.port_width = max(self.m2, upper_cut)
        self.upper_landing = max(upper_width, upper_cut + 2 * self.rule('METAL3.3')), max(upper_width, upper_cut)
        self.port_separation = self.upper_landing[0] + upper_spacing
        lower_landing = upper_cut + 2 * self.rule('METAL2.4')
        self.port_height = lower_landing + 2 * TRACK_OFFSET_GRID_STEPS * self.grid
        # A shared rail can carry a power stack through M2. Preserve room
        # for the intermediate metal at either the top or bottom seam.
        self.rail_keepout = max(2 * self.rail, lower_landing) // 2 + self.edge_spacing['metal2']
        # Clear the power-rail via stacks, plus the platform's metal3 straps
        # and their track rounding in either row orientation.
        strap_y = int(STRAP_OFFSET_ROWS[0] * self.height)
        strap_gap = (STRAP_WIDTHS * upper_width + upper_width) // 2 + upper_spacing + self.upper_track
        rail_gap = upper_cut + self.rule('VIA2.2') + TRACK_OFFSET_GRID_STEPS * self.grid
        self.pin_tracks = tuple(y for y in range(self.upper_track, self.height, self.upper_track)
                                if min(y, self.height - y) >= rail_gap
                                if min(abs(y - strap_y), abs(self.height - y - strap_y)) >= strap_gap)
        if (self.pitch, self.height, self.rail, self.tap) != tuple(map(self.dbu, (190, 1400, 70, 20000))):
            raise ValueError('Unsupported site, row, rail or tap dimensions')
        if self.height % self.upper_track:
            raise ValueError('Row height is not a multiple of the metal3 track pitch')
        self.diff_y = 3 * self.track // 2
        self.gate_y = 7 * self.track // 2
        self.active_floor = self.diff_y - self.cut // 2 - self.rule('IMPLANT.2')
        gate_clearance = max(self.rule('CONTACT.7'), self.rule('IMPLANT.1') + self.rule('IMPLANT.2'))
        self.max_finger = self.gate_y - self.cut // 2 - gate_clearance - self.active_floor
        implant_end = self.active_floor + self.max_finger + self.rule('IMPLANT.1')
        # Set the logic and filler implants back from shared rails so
        # mirrored rows cannot contact at an implant corner.
        setback = self.rule('IMPLANT.4')
        self.implants = {'nimplant': (setback, implant_end),
                         'pimplant': (self.height - implant_end, self.height - setback)}
        tap = build('TAPCELL_X1', rail_profile=RAIL_PROFILE)
        self.wells = {
            layer: next((r.y1, r.y2) for r in tap.rectangles
                        if r.layer == self.inputs.layers[layer]['gds_layer'])
            for layer in ('pwell', 'nwell')
        }
        self.p_active_floor = min(self.active_floor, self.height - self.wells['nwell'][0]
                                  - self.rule('ACTIVE.3') - self.max_finger)

    def dbu(self, nm):
        value = Fraction(str(nm)) / self.inputs.dbu_nm
        if value % self.inputs.grid:
            raise ValueError(f'Off-grid dimension {nm} nm')
        return int(value)

    def rule(self, name):
        return int(self.inputs.rule(name))

    def width(self, width):
        if not 0 < width < self.tap or width > self.dbu(10000):
            raise ValueError('Cell width exceeds the 10 µm tap envelope')
        if width % self.pitch:
            raise ValueError('Cell width is not an integer number of sites')


@lru_cache(maxsize=1)
def architecture():
    return Architecture()


def utility_cell(name):
    """Use the Euler implant bands on fillers and keep tap-local implants."""
    if name not in (*FILLERS, 'TAPCELL_X1'):
        raise ValueError(f'Unsupported utility cell {name}')
    cell = build(name, rail_profile=RAIL_PROFILE)
    if name not in FILLERS:
        return cell
    arch = architecture()
    bands = {arch.inputs.layers[layer]['gds_layer']: bounds
             for layer, bounds in arch.implants.items()}
    rectangles = tuple(replace(r, y1=bands[r.layer][0], y2=bands[r.layer][1])
                       if r.layer in bands else r for r in cell.rectangles)
    return replace(cell, rectangles=rectangles)


def fold(fets, arch):
    """Fold wide devices on the manufacturing grid, preserving each v1 device."""
    result = []
    for fet in fets:
        w = arch.dbu(fet.width)
        # Shipped large drives already enumerate parallel fingers. Keep their
        # individual branch identities and split only a finger that exceeds the band.
        count = -(-w // arch.max_finger)
        narrow, extra = divmod(w // arch.grid, count)
        for index in range(count):
            width = (narrow + (index < extra)) * arch.grid * arch.inputs.dbu_nm
            identity = fet.identity if count == 1 else f'{fet.identity}_{index}'
            result.append(replace(fet, identity=identity, width=width))
    return tuple(result)


def endpoint(fet, net):
    return net, fet.width


def shared(previous, following):
    return endpoint(previous, previous.right) == endpoint(following, following.left)


def break_sites(columns):
    return tuple(index for index, pair in enumerate(zip(columns, columns[1:]), 1)
                 if any(not shared(first, second) for first, second in zip(*pair, strict=True)))


def solve(fets):
    """Exact common column order minimizing sites broken in either diffusion row.

    The remaining transistor subsets and the open diffusion endpoints are a
    sufficient DP state. Iterate the break budget from zero and cache failed
    states. Interchangeable parallel copies need only one representative.
    """
    rows = tuple(tuple(sorted((f for f in fets if f.polarity == polarity),
                              key=lambda f: (f.gate, f.identity))) for polarity in POLARITIES)
    if not rows[0] or Counter(f.gate for f in rows[0]) != Counter(f.gate for f in rows[1]):
        raise ValueError('The two diffusion rows must have equal gate multiplicities')
    size = len(rows[0])
    full = (1 << size) - 1
    choices = tuple(tuple(j for j, p in enumerate(rows[1]) if p.gate == n.gate)
                    for n in rows[0])

    @lru_cache(maxsize=None)
    def options(row, mask):
        result = {}
        for index, fet in enumerate(rows[row]):
            if mask & (1 << index):
                signature = fet.gate, fet.width, tuple(sorted((fet.left, fet.right)))
                result.setdefault(signature, (index, fet))
        return tuple(result.values())

    @lru_cache(maxsize=None)
    def trail_bound(row, mask):
        # Every trail accounts for two odd vertices or one even component.
        adjacent = defaultdict(list)
        for index, fet in enumerate(rows[row]):
            if mask & (1 << index):
                a, b = endpoint(fet, fet.left), endpoint(fet, fet.right)
                adjacent[a].append(b)
                adjacent[b].append(a)
        unseen = set(adjacent)
        starts = set()
        bound = 0
        while unseen:
            stack = [unseen.pop()]
            vertices = []
            while stack:
                node = stack.pop()
                vertices.append(node)
                for other in adjacent[node]:
                    if other in unseen:
                        unseen.remove(other)
                        stack.append(other)
            odd = [node for node in vertices if len(adjacent[node]) % 2]
            bound += max(1, len(odd) // 2)
            starts.update(odd or vertices)
        return bound, starts

    def minimum(row, mask, opened):
        bound, starts = trail_bound(row, mask)
        return bound - (opened is None or opened in starts)

    def orientations(fet):
        return (fet,) if fet.left == fet.right else (fet, fet.flipped())

    @lru_cache(maxsize=None)
    def search(nmask, pmask, nend, pend, budget):
        if not nmask:
            return ()
        if minimum(0, nmask, nend) > budget or minimum(1, pmask, pend) > budget:
            return None
        p_options = dict(options(1, pmask))
        deferred = []
        for ni, n in options(0, nmask):
            for pi in choices[ni]:
                if pi not in p_options:
                    continue
                for a, b in product(orientations(n), orientations(p_options[pi])):
                    args = (nmask ^ (1 << ni), pmask ^ (1 << pi),
                            endpoint(a, a.right), endpoint(b, b.right))
                    if nend is not None and (endpoint(a, a.left) != nend
                                             or endpoint(b, b.left) != pend):
                        if budget:
                            deferred.append((a, b, args))
                    elif (tail := search(*args, budget)) is not None:
                        return ((a, b), *tail)
        for a, b, args in deferred:
            if (tail := search(*args, budget - 1)) is not None:
                return ((a, b), *tail)
        return None

    for budget in range(size):
        if (columns := search(full, full, None, None, budget)) is not None:
            return columns
    raise ValueError('No aligned Euler placement')


def centered(x, y, width, height):
    return x - width // 2, y - height // 2, x + width // 2, y + height // 2


def edge_gap(bounds, width):
    return min(bounds[0], width - bounds[2])


def clearance(a, b):
    dx = max(0, a[0] - b[2], b[0] - a[2])
    dy = max(0, a[1] - b[3], b[1] - a[3])
    return dx * dx + dy * dy


def close_notches(shapes, spacing):
    """Fill aligned gaps within one routed net on a single metal layer."""
    rects = set(shapes)
    while True:
        patches = set()
        for a, b in combinations(sorted(rects), 2):
            x1, y1 = max(a[0], b[0]), max(a[1], b[1])
            x2, y2 = min(a[2], b[2]), min(a[3], b[3])
            if x1 < x2 and 0 < y1 - y2 < spacing:
                patches.add((x1, y2, x2, y1))
            if y1 < y2 and 0 < x1 - x2 < spacing:
                patches.add((x2, y1, x1, y2))
        additions = set()
        for patch in sorted(patches - rects):
            if difference([patch], (r for r in rects if intersection(r, patch))):
                additions.add(patch)
        if not additions:
            return tuple(sorted(rects - set(shapes)))
        rects.update(additions)


def diagonal_notch(shapes, spacing):
    """Find opposing exposed corners with a sub-rule gap on one metal net."""
    def covered(x, y):
        return any(x1 < x < x2 and y1 < y < y2 for x1, y1, x2, y2 in shapes)

    corners = {(x, y, sx, sy) for x1, y1, x2, y2 in shapes
               for (x, sx), (y, sy) in product(((x1, -1), (x2, 1)), ((y1, -1), (y2, 1)))}
    exposed = defaultdict(list)
    for x, y, sx, sy in sorted(corners):
        # A corner inside the union of the metal rectangles is irrelevant.
        if not (covered(x + sx, y + sy) or covered(x - sx, y + sy) or covered(x + sx, y - sy)):
            exposed[sx, sy].append((x, y))
    for direction in (-1, 1):
        for x, y in exposed[direction, 1]:
            for other_x, other_y in exposed[-direction, -1]:
                dx, dy = direction * (other_x - x), other_y - y
                if dx > 0 and dy > 0 and dx * dx + dy * dy < spacing * spacing:
                    gap = min(x, other_x), y, max(x, other_x), other_y
                    if not any(intersection(gap, rect) for rect in shapes):
                        return gap
    return None


def fill_metal_notches(fixed, routed, width, arch):
    patches = []
    for layer, rule in (('metal1', 'METAL1.2'), ('metal2', 'METAL2.2')):
        planes = {net: set(bounds for plane, bounds in (*fixed.get(net, ()), *routed.get(net, ()))
                           if plane == layer) for net in fixed}
        spacing = arch.rule(rule)
        for net, shapes in planes.items():
            foreign = set().union(*(rects for n, rects in planes.items() if n != net))
            additions = set(close_notches(shapes, spacing))
            if layer == 'metal2':
                while gap := diagonal_notch(shapes | additions, spacing):
                    x1, y1, x2, y2 = gap
                    # Overlap both corners by a wire width to avoid forming
                    # a narrow connection where the two shapes meet.
                    patch = x1 - arch.m2, y1 - arch.m2, x2 + arch.m2, y2 + arch.m2
                    if (2 * edge_gap(patch, width) < spacing
                            or min(patch[1], arch.height - patch[3]) < arch.rail_keepout):
                        return None
                    additions.add(patch)
                    additions.update(close_notches(shapes | additions, spacing))
            if any(clearance(a, b) < spacing ** 2 for a in additions for b in foreign):
                return None
            patches.extend((layer, bounds) for bounds in sorted(additions))
            shapes.update(additions)
    return patches


class RoutingGrid:
    """Two-layer maze routing with rule-derived wire, via and spacing footprints."""

    def __init__(self, sites, arch):
        self.adjacent = defaultdict(list)
        self.edges = []
        self.buckets = defaultdict(set)
        self.step = arch.pitch
        self.width = arch.pitch * sites
        self.height = arch.height
        self.rail_keepout = arch.rail_keepout
        self.port_separation = arch.port_separation
        via = arch.rule('VIA1.1')
        enc1, enc2 = arch.rule('METAL1.4'), arch.rule('METAL2.3')
        self.spacing = {layer: arch.edge_spacing[layer] for layer in ('metal1', 'metal2', 'via1')}
        self.spacing['metal3'] = arch.rule('METAL3.2')
        step_x = arch.pitch // 4
        step_y = arch.track // 4
        tracks_x = self.tracks_x = range(arch.pitch // 2, self.width - step_x, step_x)
        tracks_y = self.tracks_y = range(2 * step_y, arch.height - step_y, step_y)
        for x, y in product(tracks_x, tracks_y):
            for horizontal in (True, False):
                m2_width = via + 2 * enc2
                dims = (m2_width, max(arch.m2, via))
                if not horizontal:
                    dims = dims[::-1]
                self.add((x, y, 'metal1'), (x, y, 'metal2'), 8, (
                    ('metal1', centered(x, y, max(arch.m1, via), via + 2 * enc1)),
                    ('metal2', centered(x, y, *dims)),
                    ('via1', centered(x, y, via, via))))
            for layer, width in (('metal1', arch.m1), ('metal2', arch.m2)):
                for dx, dy in ((step_x, 0), (0, step_y)):
                    end_x, end_y = x + dx, y + dy
                    if end_x not in tracks_x or end_y not in tracks_y:
                        continue
                    bounds = centered(x, y, width, width)
                    bounds = (*bounds[:2], bounds[2] + dx, bounds[3] + dy)
                    cost = 1 if bool(dy) == (layer == 'metal1') else 2
                    self.add((x, y, layer), (end_x, end_y, layer), cost, ((layer, bounds),))
        # Reserve the upper via landing during routing. It is a clearance
        # footprint for chip routing and is never drawn in a cell master.
        self.pin_nodes = {}
        for x, y in product(tracks_x, arch.pin_tracks):
            target = (x, y, 'pin')
            landing = centered(x, y, arch.port_width, arch.port_height)
            self.add((x, y, 'metal2'), target, 4, (
                ('metal2', landing), ('metal3', centered(x, y, *arch.upper_landing))))
            if target in self.adjacent:
                self.pin_nodes[target] = landing
        self.conflicts = {}

    def tiles(self, bounds, margin=0):
        x1, y1, x2, y2 = bounds
        return product(range((x1 - margin) // self.step, (x2 + margin) // self.step + 1),
                       range((y1 - margin) // self.step, (y2 + margin) // self.step + 1))

    def add(self, first, second, cost, footprint):
        # Reserve half the spacing on each side of an abutment. Check the
        # full footprint so wide via pads move inward without losing narrow access.
        if any(2 * edge_gap(bounds, self.width) < self.spacing[layer]
               for layer, bounds in footprint):
            return
        if any(layer == 'metal2' and min(bounds[1], self.height - bounds[3]) < self.rail_keepout
               for layer, bounds in footprint):
            return
        index = len(self.edges)
        self.edges.append(dict(footprint))
        self.adjacent[first].append((cost, second, index))
        self.adjacent[second].append((cost, first, index))
        for layer, bounds in footprint:
            for tile in self.tiles(bounds):
                self.buckets[layer, tile].add(index)

    def blocked_by(self, layer, bounds):
        distance = self.spacing[layer]
        nearby = set().union(*(self.buckets.get((layer, tile), ())
                               for tile in self.tiles(bounds, distance)))
        return {edge for edge in nearby
                if clearance(bounds, self.edges[edge][layer]) < distance ** 2}

    def find_path(self, tree, targets, blocked, penalty):
        heap = []
        paths = {node: (0, None, None) for node in tree}
        for node in tree:
            heappush(heap, (0, node))
        while heap:
            cost, current = heappop(heap)
            if paths[current][0] != cost:
                continue
            if current in targets:
                path = []
                while current not in tree:
                    _, previous, edge = paths[current]
                    path.append((current, edge))
                    current = previous
                return path
            for extra, neighbor, edge in self.adjacent[current]:
                if edge in blocked or (neighbor[2] == 'pin' and neighbor not in targets):
                    continue
                extra += penalty.get(edge, 0)
                if neighbor in paths and paths[neighbor][0] <= cost + extra:
                    continue
                paths[neighbor] = cost + extra, current, edge
                heappush(heap, (cost + extra, neighbor))
        return None

    def blockage(self, used):
        result = set()
        for edge in used:
            if edge not in self.conflicts:
                self.conflicts[edge] = set().union(*(
                    self.blocked_by(layer, bounds) for layer, bounds in self.edges[edge].items()))
            result.update(self.conflicts[edge])
        return result

    def landing_nodes(self, layer, bounds):
        def interior(tracks, low, high):
            return tracks[bisect_right(tracks, low):bisect_left(tracks, high)]

        x1, y1, x2, y2 = bounds
        return frozenset(node for node in product(interior(self.tracks_x, x1, x2),
                                                 interior(self.tracks_y, y1, y2), (layer,))
                         if node in self.adjacent)

    def route(self, terminals, fixed, ports, attempts, seed, pin_offset):
        if pin_offset:
            reserved = self.reserve_ports(ports, terminals, fixed, pin_offset)
            if reserved is None:
                return None
            pending = {net: [frozenset({point}) for point in points]
                       for net, points in terminals.items() if len(points) > 1}
            ports = ()
        else:
            reserved = {}
            pending = {net: [self.landing_nodes(layer, bounds) for layer, bounds in fixed[net]]
                       for net, points in terminals.items() if len(points) > 1 or net in ports}
        if any(not all(groups) for groups in pending.values()):
            return None
        fixed_blocks = {net: set().union(*(self.blocked_by(layer, bounds)
                                         for layer, bounds in shapes))
                        for net, shapes in fixed.items()}
        obstacles = {net: set().union(*(b for n, b in fixed_blocks.items() if n != net))
                     for net in pending}

        def span(net):
            points = terminals[net]
            return max(x for x, _, _ in points) - min(x for x, _, _ in points)

        order = sorted(pending, key=lambda n: (span(n), -len(pending[n]), n))
        rng = random.Random(190 + seed)
        if seed:
            rng.shuffle(order)
        used, footprints = {}, {}
        occupation, history = Counter(), Counter()
        for attempt in range(attempts):
            conflicts = {}
            for net in order:
                for edge in footprints.get(net, ()):
                    occupation[edge] -= 1
                groups = sorted(pending[net], key=min)
                tree = set(groups.pop(0))
                path_edges = set()
                penalty = {edge: count * (100 + 5 * attempt) + history[edge]
                           for edge, count in occupation.items() if count or history[edge]}
                # All track points inside a fixed landing already conduct
                # to each other. Reach any of them to join the whole landing.
                needs_port = net in ports
                while groups or needs_port:
                    attach_port = needs_port and (seed % 2 or not groups)
                    targets = self.pin_nodes if attach_port else set().union(*groups)
                    path = self.find_path(tree, targets, obstacles[net], penalty)
                    if path is None:
                        return None
                    tree.update(point for point, _ in path)
                    path_edges.update(edge for _, edge in path)
                    if attach_port:
                        target, edge = path[0]
                        tree.remove(target)
                        tree.update(self.landing_nodes('metal2', self.edges[edge]['metal2']))
                        needs_port = False
                    reached = [group for group in groups if not tree.isdisjoint(group)]
                    tree.update(*reached)
                    groups = [group for group in groups if group not in reached]
                used[net] = path_edges
                footprints[net] = self.blockage(path_edges)
                occupation.update(footprints[net])
            for net, edges in used.items():
                conflicts[net] = {edge for edge in edges if occupation[edge] > 1}
            if not any(conflicts.values()):
                routed = {net: tuple((layer, bounds) for edge in sorted(edges)
                                     for layer, bounds in self.edges[edge].items() if layer != 'metal3')
                          for net, edges in sorted(used.items())}
                pins = {net: self.edges[edge]['metal2'] for net, edges in used.items()
                        for edge in edges if 'metal3' in self.edges[edge]}
                return routed, reserved | pins
            for edges in conflicts.values():
                for edge in self.blockage(edges):
                    history[edge] += 4
            # Reconsider the crowded nets early, with a reproducible tie order.
            rng.shuffle(order)
            order.sort(key=lambda n: -len(conflicts[n]))
        return None

    def reserve_ports(self, ports, terminals, fixed, offset):
        """Spread fixed pin landings to alternate sides of dense contact groups."""
        selected = {}
        positions = []
        spacing = self.spacing['metal2']
        for index, net in enumerate(ports):
            shift = offset if index % 2 else -offset
            candidates = ((min(abs(x - tx - shift) + abs(y - ty) for tx, ty, _ in terminals[net]),
                           x, y, bounds) for (x, y, _), bounds in self.pin_nodes.items()
                          if all(y != py or abs(x - px) >= self.port_separation for px, py in positions)
                          if all(clearance(bounds, other) >= spacing ** 2 for other in selected.values()))
            best = min(candidates, default=None)
            if best is None:
                return None
            _, x, y, selected[net] = best
            positions.append((x, y))
            terminals[net].add((x, y, 'metal2'))
            fixed[net].append(('metal2', selected[net]))
        return selected


@lru_cache(maxsize=24)
def routing_grid(sites):
    return RoutingGrid(sites, architecture())


def gate_centers(columns, spacers, arch):
    breaks = set(break_sites(columns))
    start = arch.pitch
    xs = [start]
    for index, extra in enumerate(spacers, 1):
        xs.append(xs[-1] + (1 + (index in breaks) + extra) * arch.pitch)
    return tuple(xs)


def row_geometry(columns, centers, arch):
    """Draw one active strip per row run and retain any added routing pitch."""
    for polarity, row in zip(POLARITIES, zip(*columns, strict=True), strict=True):
        first = 0
        for stop in range(1, len(row) + 1):
            if stop < len(row) and shared(row[stop - 1], row[stop]):
                continue
            fets = row[first:stop]
            xs = centers[first:stop]
            half = arch.pitch // 2
            # At a break the center-to-center distance is two pitches. Each
            # strip keeps its own gate-to-end diffusion/contact enclosure.
            end = max(arch.cut // 2 + arch.rule('CONTACT.4'),
                      arch.length // 2 + arch.rule('POLY.4') - half)
            low = arch.active_floor if polarity == 'n' else arch.p_active_floor
            high = low + arch.dbu(fets[0].width)
            y1, y2 = (low, high) if polarity == 'n' else (arch.height - high, arch.height - low)
            bounds = (xs[0] - half - end, y1, xs[-1] + half + end, y2)
            yield polarity, fets, xs, bounds
            first = stop


def diffusion_segments(bounds, centers, arch):
    x1, y1, x2, y2 = bounds
    half = arch.length // 2
    edges = [x1, *(v for x in centers for v in (x - half, x + half)), x2]
    return tuple((left, y1, right, y2) for left, right in zip(edges[::2], edges[1::2], strict=True))


def gate_shapes(arch, x, bounds, polarity):
    _, y1, _, y2 = bounds
    y = arch.gate_y if polarity == 'n' else arch.height - arch.gate_y
    end = arch.rule('POLY.3')
    access = arch.cut + 2 * arch.rule('CONTACT.5')
    pad = centered(x, y, access, access)
    gate = (x - arch.length // 2, min(y1 - end, y - arch.grid),
            x + arch.length // 2, max(y2 + end, y + arch.grid))
    return gate, pad, y


@dataclass(frozen=True)
class Placement:
    cell: Cell
    columns: tuple
    sites: int
    routing_sites: int
    centers: tuple


def place(name, seq_pad_sites=0):
    src = source_cell(name)
    if type(seq_pad_sites) is not int or seq_pad_sites < 0:
        raise ValueError('Sequential padding must be a nonnegative site count')
    layout = base_placement(name)
    return pad_sequential(layout, seq_pad_sites, architecture()) if seq_pad_sites and src.sequential else layout


@lru_cache(maxsize=None)
def base_placement(name):
    src = source_cell(name)
    arch = architecture()
    columns = aligned_columns(name)
    breaks = set(break_sites(columns))
    sites = len(columns) + len(breaks) + 1
    gaps = range(1, len(columns))
    options = dict.fromkeys((tuple(0 for _ in gaps), tuple(int(index in breaks) for index in gaps),
                             tuple(1 for _ in gaps), tuple(2 for _ in gaps)))
    # Try partial expansions before giving every gap a routing site.
    # Stagger the extra sites so successive trials open different crossings.
    partial = {1, len(gaps) // 3, len(gaps) // 2, 2 * len(gaps) // 3,
               (2 * len(gaps) + 2) // 3, len(gaps) - 1}
    for count in sorted(partial.intersection(range(1, len(gaps)))):
        shifts = (len(gaps) // 2, 0, len(gaps) - 1)
        for shift in shifts:
            spaced = {1 + (index * len(gaps) + shift) // count for index in range(count)}
            options[tuple(int(index in spaced) for index in gaps)] = None
    # Extra routing sites leave shared strips continuous. If the hinted
    # width fails, resume the compact-first search over the remaining widths.
    preferred = ROUTING_SITE_HINTS.get(name, 0)
    for spacers in sorted(options, key=lambda gaps: (sum(gaps) != preferred, sum(gaps))):
        routing_sites = sum(spacers)
        width_sites = sites + routing_sites
        if width_sites * arch.pitch > arch.dbu(10000):
            continue
        centers = gate_centers(columns, spacers, arch)
        attempts = 15 if routing_sites < len(gaps) else 60
        trials = [(seed, 0) for seed in range(4)]
        # If routing needs a full row of extra spaces, also try reserving
        # access before internal routing to keep the longest crossings free.
        if routing_sites and routing_sites == len(gaps):
            trials.insert(0, (0, arch.pitch // 2))
        elif routing_sites and routing_sites == 2 * len(gaps):
            trials.insert(0, (0, arch.pitch // 4))
        for seed, offset in trials:
            cell = draw_cell(name, src, columns, centers, width_sites, arch, attempts, seed, offset)
            if cell is not None:
                return Placement(cell, columns, sites, routing_sites, centers)
    raise ValueError(f'{name}: metal routing exceeds the tap envelope')


def pin_layer(net):
    return 'metal1' if net in RAILS else 'metal2'


def draw_cell(name, src, columns, centers, sites, arch, attempts, seed, pin_offset):
    rects, junctions = [], []
    terminals, fixed = defaultdict(set), defaultdict(list)
    contacts = defaultdict(list)
    diffusion = []

    for polarity, fets, xs, bounds in row_geometry(columns, centers, arch):
        rects.extend((('active', bounds), ('vtg', bounds)))
        junctions.extend(strip(bounds, [x - arch.length // 2 for x in xs], arch.length,
                               [f.identity for f in fets], arch.inputs.dbu_nm))
        for x, fet in zip(xs, fets, strict=True):
            gate, pad, y = gate_shapes(arch, x, bounds, polarity)
            rects.extend((('poly', gate), ('poly', pad)))
            contacts[fet.gate].append((x, y))
        y = arch.diff_y if polarity == 'n' else arch.height - arch.diff_y
        nodes = (fets[0].left, *(fet.right for fet in fets))
        points = (xs[0] - arch.pitch // 2, *(x + arch.pitch // 2 for x in xs))
        segments = diffusion_segments(bounds, xs, arch)
        diffusion.extend((net, x, y, segment)
                         for net, x, segment in zip(nodes, points, segments, strict=True))

    # A buried series junction needs no contact. Every other diffusion
    # component remains accessible to the metal router.
    counts = Counter(net for net, _, _, _ in diffusion)
    buried = {}
    for net, x, y, bounds in diffusion:
        if counts[net] > 1 or net in src.ports or net in contacts:
            contacts[net].append((x, y))
        else:
            buried[net] = bounds

    enc = arch.rule('METAL1.3')
    for net, points in contacts.items():
        for x, y in points:
            rects.append(('contact', centered(x, y, arch.cut, arch.cut)))
            landing = centered(x, y, arch.m1, arch.cut + 2 * enc)
            if net == 'VSS':
                landing = (landing[0], 0, *landing[2:])
            elif net == 'VDD':
                landing = (*landing[:3], arch.height)
            else:
                terminals[net].add((x, y, 'metal1'))
            fixed[net].append(('metal1', landing))

    width = sites * arch.pitch
    arch.width(width)
    rails = {'VSS': (0, 0, width, arch.rail),
             'VDD': (0, arch.height - arch.rail, width, arch.height)}
    for net, bounds in rails.items():
        fixed[net].append(('metal1', bounds))
    ports = tuple(net for net in src.ports if net not in rails)
    physical = routing_grid(sites).route(terminals, fixed, ports, attempts, seed, pin_offset)
    if physical is None:
        return None
    routed, pins = physical
    if (patches := fill_metal_notches(fixed, routed, width, arch)) is None:
        return None

    rects.extend((layer, (0, low, width, high))
                 for layer, (low, high) in (arch.wells | arch.implants).items())
    pin_boxes = rails | pins
    i = arch.inputs
    pin_rects, labels = [], []
    for net in src.ports:
        layer = pin_layer(net)
        pin_rects.append(replace(i.rectangle(layer, pin_boxes[net]),
                                 datatype=i.layers[layer]['purposes']['pin']))
    for net, shapes in fixed.items():
        layer, bounds = ((pin_layer(net), pin_boxes[net]) if net in pin_boxes else shapes[0])
        entry = i.layers[layer]
        labels.append((entry['gds_layer'], entry['purposes']['label'], net,
                       bounds[0] + arch.grid, bounds[1] + arch.grid))
    for shapes in (*fixed.values(), *routed.values()):
        rects.extend(shapes)
    rects.extend(patches)
    # The native LVS comparator uses labels for internal nets too. A
    # diffusion-only node can carry a label without a cut or routing metal.
    text = i.layers['text']
    blockers = [bounds for layer, bounds in rects if layer in ('poly', 'metal1', 'metal2')]
    for net, bounds in buried.items():
        anchor = diffusion_anchor(bounds, blockers, arch.grid)
        if anchor is None:
            return None
        labels.append((text['gds_layer'], text['purposes']['drawing'], net, *anchor))
    rectangles = tuple(i.rectangle(layer, bounds) for layer, bounds in dict.fromkeys(rects))
    devices = tuple(fet.device() for column in columns for fet in column)
    cell = Cell(name, width, arch.height, rectangles, tuple(labels), tuple(pin_rects), devices, (), tuple(junctions))
    return space_via_cuts(cell, columns, arch)


def space_via_cuts(cell, columns, arch):
    """Keep one cut where overlapping routes made redundant via connections."""
    layer = arch.inputs.layers['via1']['gds_layer']
    cuts = [rect for rect in cell.rectangles if rect.layer == layer]
    spacing = arch.edge_spacing['via1']
    removed = set()
    for first, second in combinations(cuts, 2):
        if first in removed or second in removed or clearance(box(first), box(second)) >= spacing ** 2:
            continue
        # Both metal landings remain. Only discard a cut if extraction
        # proves that every transistor, pin and internal net stays connected.
        for cut in (second, first):
            candidate = replace(cell, rectangles=tuple(r for r in cell.rectangles if r != cut))
            try:
                audit_geometry(candidate, columns)
            except ValueError:
                continue
            cell = candidate
            removed.add(cut)
            break
        else:
            return None
    return cell


def diffusion_anchor(bounds, blockers, grid):
    x1, y1, x2, y2 = bounds
    nearby = [other for other in blockers if intersection(bounds, other)]
    for x, y in product(range(x1 + grid, x2, grid), range(y1 + grid, y2, grid)):
        if not any(contains(other, (x, y, x, y)) for other in nearby):
            return x, y
    return None


def pad_sequential(layout, padding, arch):
    cell = layout.cell
    width = cell.width + padding * arch.pitch
    arch.width(width)
    edge_layers = {arch.inputs.layers[layer]['gds_layer'] for layer in
                   ('pwell', 'nwell', 'nimplant', 'pimplant', 'metal1')}

    def extend(rect):
        if rect.x1 == 0 and rect.x2 == cell.width and rect.layer in edge_layers:
            return replace(rect, x2=width)
        return rect

    cell = replace(cell, width=width, rectangles=tuple(map(extend, cell.rectangles)),
                   pins=tuple(map(extend, cell.pins)))
    return replace(layout, cell=cell)


@lru_cache(maxsize=None)
def aligned_columns(name):
    return solve(fold(source_cell(name).fets, architecture()))


def verify_devices(name, columns, devices):
    """Check exact W and L for each original device, retaining series topology."""
    original = {fet.identity: fet for fet in source_cell(name).fets}
    fingers = {fet.identity: fet for column in columns for fet in column}
    effective = Counter()
    seen = set()
    for identity, model, drain, gate, source, body, w, length in devices:
        if identity not in fingers or identity in seen:
            raise ValueError(f'{name}: unexpected or repeated finger {identity}')
        seen.add(identity)
        finger = fingers[identity]
        expected = original[finger.origin]
        if (w, length) != (finger.width, expected.length):
            raise ValueError(f'{name}: drive-strength parity failure at {identity}')
        if (model, gate, body) != (expected.model, expected.gate, expected.body):
            raise ValueError(f'{name}: transistor topology mismatch at {identity}')
        if ((source, drain) != (finger.left, finger.right)
                or sorted((drain, source)) != sorted((expected.left, expected.right))):
            raise ValueError(f'{name}: D/S abutment net mismatch at {identity}')
        effective[finger.origin] += w
    if seen != fingers.keys() or effective != {n: fet.width for n, fet in original.items()}:
        raise ValueError(f'{name}: drive-strength parity failure in effective width')


DRAW_LAYERS = ('active', 'poly', 'vtg', 'pwell', 'nwell', 'nimplant', 'pimplant',
               'contact', 'metal1', 'via1', 'metal2')


def decode_gds(name, raw):
    """Read the flat, rectangular GDS subset emitted by the kit writer."""
    arch = architecture()
    empty = Cell(name, 0, 0, (), (), (), (), ())
    template = gds.encode(empty)
    header, footer = template[:-8], template[-8:]
    if not raw.startswith(header) or not raw.endswith(footer):
        raise ValueError(f'{name}: GDS cell name, units or structure mismatch')
    pos = len(header)
    end = len(raw) - len(footer)

    def read(kind, datatype, size=None):
        nonlocal pos
        if pos + 4 > end:
            raise ValueError(f'{name}: truncated GDS record')
        length, actual, dtype = struct.unpack_from('>HBB', raw, pos)
        if ((actual, dtype) != (kind, datatype) or length < 4 or length % 2
                or pos + length > end or (size is not None and length != size + 4)):
            raise ValueError(f'{name}: unsupported GDS geometry or record')
        payload = raw[pos + 4:pos + length]
        pos += length
        return payload

    drawing, pins, labels = [], [], []
    pin_purposes = {(entry['gds_layer'], entry['purposes']['pin'])
                    for entry in (arch.inputs.layers[layer] for layer in PIN_LAYERS)}
    poly_layer = arch.inputs.layers['poly']['gds_layer']
    while pos < end:
        kind = raw[pos + 2] if pos + 4 <= end else None
        if kind not in (8, 12):
            raise ValueError(f'{name}: expected GDS boundary or text')
        read(kind, 0, 0)
        layer, = struct.unpack('>h', read(13, 2, 2))
        purpose, = struct.unpack('>h', read(14 if kind == 8 else 22, 2, 2))
        if kind == 8:
            label = 'field-poly polygon' if layer == poly_layer else 'GDS rectangle'
            payload = read(16, 3)
            if len(payload) != 40:
                raise ValueError(f'{name}: invalid {label}')
            xy = tuple(struct.iter_unpack('>ii', payload))
            xs, ys = (sorted({point[k] for point in xy}) for k in (0, 1))
            if (xy[0] != xy[-1] or len(xs) != 2 or len(ys) != 2
                    or set(xy[:-1]) != set(product(xs, ys))
                    or any((a == c) == (b == d) for (a, b), (c, d) in zip(xy, xy[1:]))):
                raise ValueError(f'{name}: invalid {label}')
            bounds = Rectangle(layer, purpose, xs[0], ys[0], xs[1], ys[1])
            target = pins if (layer, purpose) in pin_purposes else drawing
            target.append(bounds)
        else:
            x, y = struct.unpack('>ii', read(16, 3, 8))
            text = read(25, 6).rstrip(b'\0').decode('ascii')
            labels.append((layer, purpose, text, x, y))
        read(17, 0, 0)
    width = max((r.x2 for r in drawing), default=0)
    height = max((r.y2 for r in drawing), default=0)
    return replace(empty, width=width, height=height, rectangles=tuple(drawing),
                   pins=tuple(pins), labels=tuple(labels))


def contains(outer, inner):
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


def drawing_masks(cell, arch):
    arch.width(cell.width)
    if cell.height != arch.height:
        raise ValueError(f'{cell.name}: expected one 1400 nm row')
    layers = {(arch.inputs.layers[layer]['gds_layer'],
               arch.inputs.layers[layer]['purposes']['drawing']): layer for layer in DRAW_LAYERS}
    masks = {layer: [] for layer in DRAW_LAYERS}
    for r in cell.rectangles:
        layer = layers.get((r.layer, r.datatype))
        if layer is None:
            raise ValueError(f'{cell.name}: unsupported GDS drawing layer or purpose')
        if (any(type(v) is not int or v % arch.grid for v in box(r))
                or not (0 <= r.x1 < r.x2 <= cell.width and 0 <= r.y1 < r.y2 <= cell.height)):
            raise ValueError(f'{cell.name}: rectangle outside cell bounds or manufacturing grid')
        masks[layer].append(box(r))
    for layer, boxes in masks.items():
        if len(set(boxes)) != len(boxes):
            raise ValueError(f'{cell.name}: duplicate {layer} rectangle')
    return masks


def read_pins(cell, ports, masks, arch):
    labelled = {}
    positions = []
    if len(cell.pins) != len(ports):
        raise ValueError(f'{cell.name}: unexpected number of GDS pins')
    for layer, purpose, name, x, y in cell.labels:
        if name not in ports:
            continue
        plane = pin_layer(name)
        entry = arch.inputs.layers[plane]
        if ((layer, purpose) != (entry['gds_layer'], entry['purposes']['label'])
                or name in labelled or x % arch.grid or y % arch.grid):
            raise ValueError(f'{cell.name}: unexpected GDS pin label {name}')
        matches = [box(pin) for pin in cell.pins
                   if (pin.layer, pin.datatype) == (layer, entry['purposes']['pin'])
                   and pin.x1 < x < pin.x2 and pin.y1 < y < pin.y2]
        if len(matches) != 1 or matches[0] not in masks[plane] or matches[0] in labelled.values():
            raise ValueError(f'{cell.name}: invalid pin-purpose geometry for {name}')
        labelled[name] = matches[0]
        if plane == 'metal2':
            x1, y1, x2, y2 = matches[0]
            x, y = (x1 + x2) // 2, (y1 + y2) // 2
            if (x2 - x1 != arch.port_width or y2 - y1 != arch.port_height
                    or y not in arch.pin_tracks or 2 * min(x, cell.width - x) < arch.port_separation
                    or any(y == py and abs(x - px) < arch.port_separation for px, py in positions)):
                raise ValueError(f'{cell.name}: {name} has no track-aligned pin landing')
            positions.append((x, y))
    if labelled.keys() != set(ports):
        raise ValueError(f'{cell.name}: missing GDS port label')
    rails = ((0, arch.height - arch.rail, cell.width, arch.height),
             (0, 0, cell.width, arch.rail))
    if tuple(labelled[net] for net in RAILS) != rails:
        raise ValueError(f'{cell.name}: mirrored rails differ from cell boundary')
    return {name: labelled[name] for name in ports}


class Connectivity:
    """Extract conductor components across actual diffusion, poly and metal cuts."""

    def __init__(self, masks, diffusion, name, arch):
        conductors = {'diffusion': diffusion,
                      **{layer: masks[layer] for layer in ('poly', 'metal1', 'metal2')}}
        self.nodes = {layer: {rect: (layer, index) for index, rect in enumerate(rects)}
                      for layer, rects in conductors.items()}
        self.parents = {key: key for nodes in self.nodes.values() for key in nodes.values()}
        # Index conductor candidates by site-sized tiles. A metal path
        # can span several tiles and still represents a single rectangle.
        self.step = arch.pitch
        index = {layer: defaultdict(set) for layer in conductors}
        for layer, nodes in self.nodes.items():
            for rect, node in nodes.items():
                for other in self.nearby(rect, index[layer]):
                    if clearance(rect, other) == 0:
                        self.join(node, nodes[other])
                for tile in self.tiles(rect):
                    index[layer][tile].add(rect)
        for layer, bottom, top, size in (
                ('contact', ('diffusion', 'poly'), 'metal1', arch.cut),
                ('via1', ('metal1',), 'metal2', arch.rule('VIA1.1'))):
            for cut in masks[layer]:
                if cut[2] - cut[0] != size or cut[3] - cut[1] != size:
                    raise ValueError(f'{name}: wrong {layer} dimensions')
                lower = [self.nodes[plane][bounds] for plane in bottom
                         for bounds in self.nearby(cut, index[plane]) if contains(bounds, cut)]
                upper = [self.nodes[top][bounds] for bounds in self.nearby(cut, index[top])
                         if contains(bounds, cut)]
                if len({self.root(node) for node in lower}) != 1 or not upper:
                    raise ValueError(f'{name}: open or ambiguous {layer} connection')
                for target in upper:
                    self.join(lower[0], target)

    def tiles(self, rect):
        x1, y1, x2, y2 = (value // self.step for value in rect)
        return product(range(x1, x2 + 1), range(y1, y2 + 1))

    def nearby(self, rect, index):
        return set().union(*(index.get(tile, ()) for tile in self.tiles(rect)))

    def root(self, node):
        while self.parents[node] != node:
            self.parents[node] = self.parents[self.parents[node]]
            node = self.parents[node]
        return node

    def join(self, first, second):
        self.parents[self.root(second)] = self.root(first)


def measured_centers(masks, columns, name, arch):
    # Every vertical gate crosses one active strip. Field-only additions are
    # audited separately against the exact channel, end-cap and contact pads.
    xs = [left + arch.length // 2 for left, y1, right, y2 in masks['poly']
          if right - left == arch.length and y2 <= arch.height // 2
          and any(intersection((left, y1, right, y2), active) for active in masks['active'])]
    centers = tuple(sorted(xs))
    minimum = gate_centers(columns, (0,) * (len(columns) - 1), arch)
    if (len(centers) != len(minimum) or centers[0] != arch.pitch
            or any(x % arch.pitch for x in centers)
            or any(b - a < d - c for a, b, c, d in
                   zip(centers, centers[1:], minimum, minimum[1:]))):
        raise ValueError(f'{name}: field-poly route or invalid aligned gate pitch')
    return centers


def audit_geometry(cell, columns=None):
    """Verify emitted gate-only poly, exact channel dimensions and extracted nets."""
    arch = architecture()
    src = source_cell(cell.name)
    columns = aligned_columns(cell.name) if columns is None else columns
    if cell.devices:
        verify_devices(cell.name, columns, cell.devices)
    masks = drawing_masks(cell, arch)
    centers = measured_centers(masks, columns, cell.name, arch)
    active, poly, diffusion, expected_nets = [], [], [], []
    for polarity, fets, xs, bounds in row_geometry(columns, centers, arch):
        active.append(bounds)
        for j, segment in enumerate(diffusion_segments(bounds, xs, arch)):
            diffusion.append(segment)
            expected_nets.append(('diffusion', segment, fets[j - 1].right if j else fets[0].left))
        for x, fet in zip(xs, fets, strict=True):
            gate, pad, _ = gate_shapes(arch, x, bounds, polarity)
            channel = intersection(gate, bounds)
            if ((channel[2] - channel[0]) * arch.inputs.dbu_nm,
                (channel[3] - channel[1]) * arch.inputs.dbu_nm) != (fet.length, fet.width):
                raise ValueError(f'{cell.name}: drawn drive-strength parity failure')
            poly.extend((gate, pad))
            expected_nets.append(('poly', gate, fet.gate))
    if Counter(masks['poly']) != Counter(poly):
        raise ValueError(f'{cell.name}: field-poly route or incorrect gate access geometry')
    if any(Counter(masks[layer]) != Counter(active) for layer in ('active', 'vtg')):
        raise ValueError(f'{cell.name}: active geometry differs from Euler abutments')
    for layer, (low, high) in (arch.wells | arch.implants).items():
        if masks[layer] != [(0, low, cell.width, high)]:
            raise ValueError(f'{cell.name}: wrong body or implant geometry')
    pins = read_pins(cell, src.ports, masks, arch)
    # The body masks above and the supply rails join their neighbors at
    # the boundary. All other drawing must leave room for a reflected copy.
    rail_boxes = {pins[net] for net in RAILS}
    for layer, spacing in arch.edge_spacing.items():
        for bounds in masks[layer]:
            if layer == 'metal1' and bounds in rail_boxes:
                continue
            if 2 * edge_gap(bounds, cell.width) < spacing:
                raise ValueError(f'{cell.name}: {layer} violates cell edge spacing')
            if layer == 'metal2' and min(bounds[1], cell.height - bounds[3]) < arch.rail_keepout:
                raise ValueError(f'{cell.name}: metal2 violates power-rail clearance')
    expected_nets.extend((pin_layer(name), bounds, name) for name, bounds in pins.items())
    conn = Connectivity(masks, diffusion, cell.name, arch)
    components, nets = {}, {}
    for layer, bounds, name in expected_nets:
        root = conn.root(conn.nodes[layer][bounds])
        if components.setdefault(root, name) != name or nets.setdefault(name, root) != root:
            raise ValueError(f'{cell.name}: geometry open or short at {name}')
    if set(components) != {conn.root(node) for node in conn.parents}:
        raise ValueError(f'{cell.name}: floating conductor geometry')
    metal2_nets = {bounds: components[conn.root(node)] for bounds, node in conn.nodes['metal2'].items()}
    spacing = arch.edge_spacing['metal2']
    for net, landing in pins.items():
        if pin_layer(net) == 'metal2' and any(
                clearance(landing, bounds) < spacing ** 2 for bounds, owner in metal2_nets.items() if owner != net):
            raise ValueError(f'{cell.name}: metal2 violates pin clearance at {net}')
    audit_internal_labels(cell, pins, conn, nets, arch)
    return pins, masks, centers


def audit_internal_labels(cell, pins, conn, nets, arch):
    m1, text = (arch.inputs.layers[layer] for layer in ('metal1', 'text'))
    layers = {(m1['gds_layer'], m1['purposes']['label']): ('metal1',),
              (text['gds_layer'], text['purposes']['drawing']): tuple(conn.nodes)}
    seen = set()
    for layer, purpose, net, x, y in cell.labels:
        if net in pins:
            continue
        if net not in nets or net in seen or x % arch.grid or y % arch.grid:
            raise ValueError(f'{cell.name}: unexpected internal GDS label {net}')
        roots = {conn.root(node) for plane in layers.get((layer, purpose), ())
                 for bounds, node in conn.nodes[plane].items() if contains(bounds, (x, y, x, y))}
        if roots != {nets[net]}:
            raise ValueError(f'{cell.name}: misplaced internal GDS label {net}')
        seen.add(net)
    if seen != nets.keys() - pins.keys():
        raise ValueError(f'{cell.name}: missing internal GDS labels')


def junctions_for(columns, centers):
    arch = architecture()
    return tuple(entry for _, fets, xs, bounds in row_geometry(columns, centers, arch)
                 for entry in strip(bounds, [x - arch.length // 2 for x in xs], arch.length,
                                    [f.identity for f in fets], arch.inputs.dbu_nm))


def finger_groups(columns, centers):
    """Group identical parallel channels on the same continuous active strip."""
    return tuple(fingers for fingers, _ in cdl_groups(columns, centers, ()))


def cdl_groups(columns, centers, kit_version=None):
    selected = selected_kit_version() if kit_version is None else kit_version
    order = {fet.identity: index for index, fet in enumerate(f for column in columns for f in column)}
    return strip_groups(row_geometry(columns, centers, architecture()), order, contiguous=selected >= (6, 0))


def cdl_text(name, columns, centers, *, kit_version=None):
    src = source_cell(name)
    lines = ['* Project-generated predictive standard cell.',
             f'.subckt {name} ' + ' '.join(src.ports)]
    junctions = {identity: values for identity, *values in junctions_for(columns, centers)}
    for fingers, nf in cdl_groups(columns, centers, kit_version):
        identity, model, drain, gate, source, body, w, length = fingers[0].device()
        m = len(fingers) // nf
        # Width and aligned junctions are per instance, before applying M.
        terms = ' '.join(f'{key}={decimal(value)}' for key, value in
                         zip(('AS', 'AD', 'PS', 'PD'), aligned_junctions(fingers, junctions, m), strict=True))
        lines.append(f'M{identity} {drain} {gate} {source} {body} {model} '
                     f'W={decimal(w * nf)}n L={decimal(length)}n {terms} NF={nf} M={m}')
    return '\n'.join([*lines, f'.ends {name}', ''])


def audit_cdl(name, raw, columns, centers, *, kit_version=None):
    groups = {fingers[0].identity: (fingers, nf) for fingers, nf in cdl_groups(columns, centers, kit_version)}
    devices = []
    for line in raw.splitlines():
        if line.startswith('M'):
            fields = line.split()
            if (len(fields) != 14 or not fields[6].startswith('W=') or not fields[7].startswith('L=')
                    or not fields[12].startswith('NF=') or not fields[13].startswith('M=')):
                raise ValueError(f'{name}: invalid CDL transistor')
            identity, drain, gate, source, body, model, w, length = fields[:8]
            if not all(value.endswith('n') for value in (w, length)):
                raise ValueError(f'{name}: expected CDL dimensions in nm')
            if identity[1:] not in groups:
                raise ValueError(f'{name}: unexpected CDL transistor group {identity}')
            fingers, expected_nf = groups[identity[1:]]
            nf = int(fields[12][3:])
            if nf != expected_nf or int(fields[13][2:]) != len(fingers) // nf:
                raise ValueError(f'{name}: drive-strength parity failure in folded finger count')
            width = Fraction(w[2:-1]) / nf
            gate_length = Fraction(length[2:-1])
            for fet in fingers:
                reversed_terminals = (fet.left, fet.right) != (fingers[0].left, fingers[0].right)
                d, s = (source, drain) if reversed_terminals else (drain, source)
                devices.append((fet.identity, model, d, gate, s, body, width, gate_length))
    verify_devices(name, columns, devices)
    if raw != cdl_text(name, columns, centers, kit_version=kit_version):
        raise ValueError(f'{name}: inconsistent CDL pins, junctions or parameters')


def um(dbu):
    return decimal(Fraction(dbu) * architecture().inputs.dbu_nm / 1000)


def lef_text(cell, pins, masks, *, kit_version=(6, 0)):
    arch = architecture()
    kind = ' WELLTAP' if cell.name == 'TAPCELL_X1' else ' SPACER' if cell.name in FILLERS else ''
    site = RAIL_PROFILE if kind or kit_version >= (6, 0) else SITE
    symmetry = 'X Y' if site == RAIL_PROFILE else 'Y'
    if kind:
        ports, outputs = RAILS, ()
        masks = drawing_masks(cell, arch)
        pin_metal, _ = abstract(cell)
        pins = {name: tuple(map(box, pin_metal[name])) for name in ports}
    else:
        src = source_cell(cell.name)
        ports, outputs = src.ports, src.outputs
        pins = {name: (bounds,) for name, bounds in pins.items()}

    def rect(bounds):
        return '      RECT ' + ' '.join(map(um, bounds)) + ' ;'

    out = ['# Project-generated predictive cell abstract.', 'VERSION 5.8 ;',
           'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;',
           'UNITS', f'  DATABASE MICRONS {int(1000 / arch.inputs.dbu_nm)} ;', 'END UNITS',
           f'SITE {site}', '  CLASS CORE ;', f'  SYMMETRY {symmetry} ;',
           f'  SIZE {um(arch.pitch)} BY {um(arch.height)} ;', f'END {site}',
           f'MACRO {cell.name}', f'  CLASS CORE{kind} ;', '  ORIGIN 0 0 ;',
           f'  SIZE {um(cell.width)} BY {um(cell.height)} ;', '  SYMMETRY X Y ;', f'  SITE {site} ;']
    for name in ports:
        use = {'VDD': 'POWER', 'VSS': 'GROUND'}.get(name, 'SIGNAL')
        direction = 'INOUT' if name in RAILS else 'OUTPUT' if name in outputs else 'INPUT'
        out += [f'  PIN {name}', f'    DIRECTION {direction} ;', f'    USE {use} ;',
                '    PORT', f'      LAYER {pin_layer(name)} ;', *map(rect, pins[name]), '    END', f'  END {name}']
    obstacles = {
        layer: difference(sorted(masks[layer]), [bounds for net, boxes in pins.items()
                                                 if pin_layer(net) == layer for bounds in boxes])
        for layer in ('metal1', 'via1', 'metal2')
    }
    if any(obstacles.values()):
        out.append('  OBS')
        for layer, rectangles in obstacles.items():
            if rectangles:
                out.extend([f'    LAYER {layer} ;', *map(rect, sorted(set(rectangles)))])
        out.append('  END')
    return '\n'.join([*out, f'END {cell.name}', 'END LIBRARY', ''])


@lru_cache(maxsize=None)
def verilog_text(name):
    if name not in NEW_CELLS:
        return verilog.render((name,))
    src = source_cell(name)
    inputs = tuple(pin for pin in src.ports if pin not in (*src.outputs, *RAILS))
    declarations = [f'  input {pin}' for pin in inputs]
    if name == 'SDFFR_X1':
        declarations.append('  output reg Q')
        body = ['  always @(posedge CLK or negedge RN)', "    if (!RN) Q <= 1'b0;",
                '    else Q <= SE ? SI : D;']
    else:
        declarations.extend(f'  output wire {pin}' for pin in src.outputs)
        rows = [(f.identity, f.polarity, f.right, f.gate, f.left) for f in src.fets]
        body = []
        for output in src.outputs:
            table = [(bits, switch_value(rows, dict(zip(inputs, bits, strict=True)), output))
                     for bits in product((0, 1), repeat=len(inputs))]
            body.append(f'  assign {output} = {verilog.expression(inputs, table)};')
    return verilog.HEADER + '\n'.join([f'module {name}(', ',\n'.join(declarations),
                                       '`ifdef USE_POWER_PINS', '  , inout VDD, inout VSS',
                                       '`endif', ');', *body, 'endmodule', ''])


SUFFIXES = ('gds', 'lef', 'cdl', 'v')
ARTIFACTS = tuple(f'{name}.{suffix}' for name in NAMES for suffix in SUFFIXES)
ARTIFACT_LIMIT = 4 * 1024 * 1024


def manifest_row(name, artifacts, seq_pad_sites, *, kit_version=None):
    """Audit the four views of one cell against its source and return its manifest entry."""
    kit_version = selected_kit_version() if kit_version is None else kit_version
    arch = architecture()
    src = source_cell(name)
    paths = tuple(f'{name}.{suffix}' for suffix in SUFFIXES)
    raw_gds, raw_lef, raw_cdl, raw_verilog = (artifacts[path] for path in paths)
    columns = aligned_columns(name)
    cell = decode_gds(name, raw_gds)
    pins, masks, centers = audit_geometry(cell, columns)
    audit_cdl(name, raw_cdl.decode('ascii'), columns, centers, kit_version=kit_version)
    if raw_lef.decode('ascii') != lef_text(cell, pins, masks, kit_version=kit_version):
        raise ValueError(f'{name}: LEF differs from GDS geometry or pins')
    if raw_verilog.decode('ascii') != verilog_text(name):
        raise ValueError(f'{name}: Verilog differs from source logic or interface')
    breaks = break_sites(columns)
    sites = cell.width // arch.pitch
    pad = seq_pad_sites if src.sequential else 0
    routing_sites = centers[-1] // arch.pitch - len(columns) - len(breaks)
    geometry = [r for layer in ('active', 'contact', 'poly', 'via1', 'metal2')
                for r in masks[layer]]
    geometry.extend(r for r in masks['metal1'] if r not in (pins['VDD'], pins['VSS']))
    used_width = max(r[2] for r in geometry)
    if sites != centers[-1] // arch.pitch + 1 + pad or used_width > cell.width - pad * arch.pitch:
        raise ValueError(f'{name}: inconsistent site, end-cap, route or sequential padding')
    drive = {}
    for polarity in POLARITIES:
        devices = [fet for fet in src.fets if fet.polarity == polarity]
        drive[polarity] = {
            'total_finger_width_nm': float(sum(fet.width for fet in devices)),
            'gate_lengths_nm': sorted({float(fet.length) for fet in devices}),
            'sum_w_over_l': float(sum(fet.width / fet.length for fet in devices)),
        }
    return {
        'v1_width_um': float(um(src.v1_width)) if src.v1_width is not None else None,
        'v1_sites': src.v1_width // arch.pitch if src.v1_width is not None else None,
        'width_um': float(um(cell.width)), 'sites': sites,
        'columns': len(columns), 'end_cap_sites': 1, 'routing_sites': routing_sites,
        'sequential_pad_sites': pad, 'diffusion_breaks': len(breaks),
        'row_breaks': {pol: sum(not shared(a[i], b[i]) for a, b in zip(columns, columns[1:]))
                       for i, pol in enumerate(POLARITIES)},
        'field_poly_routes': 0, 'drive_parity': True, 'drive': drive,
        'sha256': {path: sha256(artifacts[path]).hexdigest() for path in paths},
    }


def _manifest(rows, seq_pad_sites):
    return {'schema_version': 1, 'site_pitch_nm': 190, 'row_height_nm': 1400,
            'tap_distance_nm': 20000, 'rail_profile': RAIL_PROFILE,
            'seq_pad_sites': seq_pad_sites, 'cells': rows}


def manifest_table(artifacts, seq_pad_sites, *, kit_version=None):
    if type(seq_pad_sites) is not int or seq_pad_sites < 0:
        raise ValueError('Sequential padding must be a nonnegative site count')
    selected = selected_kit_version() if kit_version is None else kit_version
    rows = {name: manifest_row(name, artifacts, seq_pad_sites, kit_version=selected) for name in NAMES}
    return _manifest(rows, seq_pad_sites)


def _compile_cell(item):
    """Compile and audit one cell; a top-level function so that a process pool can call it.

    The audit stays with the placement: each needs the same column search, which dominates the run time.
    """
    name, seq_pad_sites, selected = item
    arch = architecture()
    layout = place(name, seq_pad_sites)
    masks = drawing_masks(layout.cell, arch)
    pins = read_pins(layout.cell, source_cell(name).ports, masks, arch)
    views = {
        f'{name}.gds': gds.encode(layout.cell),
        f'{name}.lef': lef_text(layout.cell, pins, masks, kit_version=selected).encode('ascii'),
        f'{name}.cdl': cdl_text(name, layout.columns, layout.centers, kit_version=selected).encode('ascii'),
        f'{name}.v': verilog_text(name).encode('ascii'),
    }
    return name, views, manifest_row(name, views, seq_pad_sites, kit_version=selected)


def compile_library(seq_pad_sites=0, *, kit_version=None):
    selected = selected_kit_version() if kit_version is None else kit_version
    jobs = os.environ.get('ZPDK45_JOBS')
    processes = max(1, min(int(jobs) if jobs else os.cpu_count() or 1, 8))
    items = [(name, seq_pad_sites, selected) for name in NAMES]
    if processes == 1:
        compiled = list(map(_compile_cell, items))
    else:
        with ProcessPoolExecutor(max_workers=processes, mp_context=multiprocessing.get_context('spawn')) as pool:
            compiled = list(pool.map(_compile_cell, items))
    artifacts, rows = {}, {}
    for name, views, row in compiled:           # `map` keeps the order of NAMES
        artifacts.update(views)
        rows[name] = row
    return artifacts, _manifest(rows, seq_pad_sites)


def synthesize(out, seq_pad_sites=0):
    """Compile all views before atomically publishing a new directory."""
    out = safe_path(out)
    if out.exists():
        raise FileExistsError(f'Output already exists: {out}')
    artifacts, manifest = compile_library(seq_pad_sites)
    with open_directory(out.parent, create=True) as parent:
        with TemporaryDirectory(prefix='.euler-v2-', dir=f'/proc/self/fd/{parent}') as stage:
            for path, data in (*artifacts.items(), (MANIFEST, canonical(manifest))):
                with (Path(stage) / path).open('xb') as stream:
                    stream.write(data)
            if not os.path.samestat(out.parent.stat(), os.fstat(parent)) or safe_path(out) != out:
                raise ValueError('Output path changed during publication')
            rename_noreplace(parent, Path(stage).name, out.name)
    return manifest


def verify(out):
    """Read published artifacts and recompute the canonical manifest from their contents."""
    out = safe_path(out)
    with open_directory(out.parent) as parent, pinned_directory(parent, out.name) as directory:
        if set(os.listdir(directory)) != {*ARTIFACTS, MANIFEST}:
            raise ValueError('Unexpected or missing Euler v2 artifact')
        raw = read_file(directory, MANIFEST, limit=ARTIFACT_LIMIT)
        artifacts = {path: read_file(directory, path, limit=ARTIFACT_LIMIT) for path in ARTIFACTS}
    data = parse_strict_json(raw, MANIFEST)
    if not isinstance(data, dict) or 'seq_pad_sites' not in data:
        raise ValueError('Invalid Euler v2 manifest')
    actual = manifest_table(artifacts, data['seq_pad_sites'])
    if raw != canonical(actual):
        raise ValueError('Manifest or artifact SHA-256 mismatch')
    return actual


def area_table(manifest):
    lines = ['| Cell | v1 area (µm²) | v2 area (µm²) | Reduction |',
             '| --- | ---: | ---: | ---: |']
    height = Fraction(manifest['row_height_nm'], 1000)
    total_old = total_new = 0
    for name, row in sorted(manifest['cells'].items()):
        v2 = Fraction(str(row['width_um'])) * height
        v1 = row['v1_width_um']
        if v1 is None:
            lines.append(f'| {name} | — | {v2:.4f} | — |')
            continue
        v1 = Fraction(str(v1)) * height
        lines.append(f'| {name} | {v1:.4f} | {v2:.4f} | {1 - v2 / v1:.1%} |')
        total_old += v1
        total_new += v2
    lines.append(f'| Cells with a v1 view | {total_old:.4f} | {total_new:.4f} | '
                 f'{1 - total_new / total_old:.1%} |')
    return '\n'.join(lines)


if __name__ == '__main__':
    sys.exit('Run python -m generators.digital.stdcells.euler_publish to write, verify or tabulate the views')
