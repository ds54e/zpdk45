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
from bisect import bisect_left
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, replace
import errno
from functools import cache
from hashlib import blake2b, file_digest, sha256
from heapq import merge
from itertools import groupby, pairwise
from math import ceil, fsum, isfinite, isqrt
import json
import multiprocessing
import os
import re
import resource
import subprocess
import tempfile
import time

from checks.digital.routed_spef.reader import read_spef
from generators.digital.flow.physical import inventory as saved_inventory, placement_rows, terminal_boxes
from generators.digital.flow.scripts import tap_master
from generators.digital.rcx import geometry, routed, spef, wire
from generators.klayout import manifest
from generators.pex import corners, extract, layout_rc
from generators.pex.coefficients import Coefficients

ROOT = Path(__file__).resolve().parents[1]
HALO_NM = 3000
ACCURACY_PCT = 2.0
DEFAULT_TRUNC_PCT = 10.0
MESH_TOL = 0.015
AT_FDCWD = -100
RENAME_NOREPLACE = 1
EXTRACTOR = 'zpdk45-stage0-spef-probe'
SUBSTRATE = -1
OPEN = -2
BENCHMARK_LIMITS = ((25_000, 60), (100_000, 75))


@dataclass(frozen=True, slots=True)
class Segment:
    net: str
    layer: int
    box: tuple[int, int, int, int]
    via: bool = False


@dataclass
class Design:
    segments: list[Segment]
    inventory: spef.Inventory
    nets: dict[str, spef.RoutedNet]
    units: int
    route_sha: str
    anchors: dict
    boundaries: dict | None = None


def intersects(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def bounds(boxes):
    first, *rest = boxes
    x0, y0, x1, y1 = first
    for a, b, c, d in rest:
        x0, y0, x1, y1 = min(x0, a), min(y0, b), max(x1, c), max(y1, d)
    return x0, y0, x1, y1


class BoxIndex:
    """Pack a balanced tree of 2D bounds for overlap and nearest-point queries."""

    def __init__(self, rows):
        x_order = sorted(rows, key=lambda row: row[0][0] + row[0][2])
        y_order = sorted(x_order, key=lambda row: row[0][1] + row[0][3])
        self.root = self._pack(x_order, y_order)

    @classmethod
    def _pack(cls, x_order, y_order):
        if len(x_order) == 1:
            return x_order[0]
        if len(x_order) <= 16:
            return bounds(box for box, _ in x_order), x_order

        middle = len(x_order) // 2

        def split_overlap(rows, axis):
            first, last = rows[0][0], rows[-1][0]
            spread = last[axis] + last[axis + 2] - first[axis] - first[axis + 2]
            if not spread:
                return float('inf')
            left_end = max(box[axis + 2] for box, _ in rows[:middle])
            right_start = min(box[axis] for box, _ in rows[middle:])
            return (left_end - right_start) / spread

        # Compare the extents of the proposed child groups. Even a few long
        # wires can keep both X envelopes overlapping across parallel tracks.
        split_y = split_overlap(y_order, 1) < split_overlap(x_order, 0)
        primary, secondary = (y_order, x_order) if split_y else (x_order, y_order)
        left, right = primary[:middle], primary[middle:]
        left_rows = set(left)
        left_other, right_other = [], []
        for row in secondary:
            (left_other if row in left_rows else right_other).append(row)
        if split_y:
            children = cls._pack(left_other, left), cls._pack(right_other, right)
        else:
            children = cls._pack(left, left_other), cls._pack(right, right_other)
        return bounds(box for box, _ in children), children

    def query(self, box):
        pending = [self.root]
        while pending:
            envelope, entry = pending.pop()
            if intersects(envelope, box):
                if isinstance(entry, int):
                    yield entry
                else:
                    pending.extend(entry)

    def nearest(self, x, y, dbu):
        def distance(box):
            dx = max(box[0] * dbu - x, x - box[2] * dbu, 0)
            dy = max(box[1] * dbu - y, y - box[3] * dbu, 0)
            return dx**2 + dy**2

        best = float('inf'), float('inf')
        pending = [(distance(self.root[0]), self.root)]
        while pending:
            separation, (_, entry) = pending.pop()
            if separation > best[0]:
                continue
            if isinstance(entry, int):
                best = min(best, (separation, entry))
            else:
                children = [(distance(box), (box, child)) for box, child in entry]
                pending.extend(sorted(children, key=lambda row: row[0], reverse=True))
        return best[1]


class Scanline(BoxIndex):
    def __init__(self, segments, numbers=None):
        if numbers is None:
            numbers = range(len(segments))
        super().__init__((segments[number].box, number) for number in numbers)


def exposed_boundaries(segments):
    """Cancel internal tile sides and coalesce collinear exposed intervals."""
    events = defaultdict(lambda: defaultdict(int))
    for segment in segments:
        box = segment.box
        for axis in (0, 1):
            for side, normal in ((1 - axis, -1), (3 - axis, 1)):
                row = events[segment.net, segment.layer, axis, box[side]]
                row[box[axis]] += normal
                row[box[axis + 2]] -= normal
    result = {}
    for key, row in events.items():
        normal = 0
        start = None
        sides = {-1: [], 1: []}
        for position, delta in sorted(row.items()):
            if not delta:
                continue
            if normal:
                sides[normal].append((start, position))
            normal += delta
            if abs(normal) > 1:
                raise ValueError(f'Overlapping normalized conductor on {key[0]}')
            start = position
        for sign, runs in sides.items():
            if runs:
                result[(*key, sign)] = runs
    return result


def segment_sides(segment, boundary):
    for axis in (0, 1):
        lo, hi = segment.box[axis], segment.box[axis + 2]
        for side, sign in ((1 - axis, -1), (3 - axis, 1)):
            across = segment.box[side]
            if boundary is None:
                yield axis, across, lo, hi, sign, hi - lo
                continue
            runs = boundary.get((segment.net, segment.layer, axis, across, sign), ())
            start = bisect_left(runs, (lo,))
            for index in range(max(0, start - 1), len(runs)):
                a, b = runs[index]
                if a >= hi:
                    break
                if b > lo:
                    yield axis, across, max(lo, a), min(hi, b), sign, b - a


def relative_box(box, x, y):
    return box[0] - x, box[1] - y, box[2] - x, box[3] - y


class UncappedCoefficients(Coefficients):
    """Use the installed section equations without the batch admission cap."""

    def __init__(self, reuse_native_store):
        super().__init__()
        self.store = None
        if reuse_native_store:
            from generators.pex.section_store import SectionStore

            store = SectionStore(ROOT / 'build/routed-rc-sections')
            if store.directory is not None:
                self.store = store

    def _check_limit(self):
        # The probe solves on demand and retains just the sections it uses.
        pass

    def _value(self, env, widths, spacing):
        if self.store is None:
            return super()._value(env, widths, spacing)
        reverse = len(widths) == 2 and widths[0] > widths[1]
        ordered = tuple(reversed(widths)) if reverse else tuple(widths)
        key = env, ordered, spacing
        if key not in self.cache:
            values, _, _, _ = self.store.sections([key], jobs=1)
            self.cache[key], = values
        value = self.cache[key]
        if reverse:
            return {**value, 'edge': value['edge'][::-1],
                    'matched_isolated_edge': value['matched_isolated_edge'][::-1]}
        return value

    @cache
    def environment(self, layer, lower='substrate', upper='open'):
        return super().environment(layer, lower, upper)

    @cache
    def isolated(self, layer, width, lower='substrate', upper='open'):
        return super().isolated(layer, width, lower, upper)

    @cache
    def pair(self, layer, width, other_width, spacing, lower='substrate', upper='open'):
        return super().pair(layer, width, other_width, spacing, lower, upper)

    @cache
    def bracket(self, layer, width, lower, upper, neighbor=0, gap=0):
        """Return open and grounded plane and mutual terms in F/m."""
        from generators.pex.field_solver import Rectangle, graded_axis, solve

        _, _, env = self.environment(layer, lower, upper)
        metal_top = env.height + env.thickness
        top = metal_top + (HALO_NM if env.upper is None else env.upper)
        band_end = env.bands[-1][0]
        bands = (*env.bands[:-1], (band_end, top, env.bands[-1][2]))
        path = [Rectangle('wire', 0, env.height, width, metal_top)]
        x_min, x_max = -HALO_NM, width + HALO_NM
        if neighbor:
            left = width + gap
            path.append(Rectangle('neighbor', left, env.height, left + neighbor, metal_top))
            # Keep the boundary outside any local conductor that crosses the window.
            x_max = max(x_max, path[1].right + gap)
        features = [width, env.height, env.thickness, *(b - a for a, b, _ in bands)]
        if neighbor:
            features.extend((neighbor, gap))
        step = min(features) / 10
        x = graded_axis([x_min, x_max, *(v for rect in path for v in (rect.left, rect.right))],
                        step, 1.2)
        y = graded_axis([0, env.height, metal_top, top, *(b for _, b, _ in bands)], step, 1.2)
        faces = {'bottom': 'lower'}
        if env.upper is not None:
            faces['top'] = 'upper'
        # Add grounded side electrodes at the original wall coordinates.
        # Leave one end cell at each physical plane to keep its return
        # charge separately measurable from the exterior electrode.
        ext_x = [x_min - step, *x, x_max + step]
        walls = [Rectangle('exterior', a, y[1], b, y[-2] if env.upper is not None else top)
                 for a, b in ((ext_x[0], x_min), (x_max, ext_x[-1]))]
        grounded_faces = faces if env.upper is not None else {**faces, 'top': 'exterior'}

        def values(grid, conductors, boundaries):
            solution = solve(grid, y, conductors, bands, boundaries)
            wire_index = solution.terminals.index('wire')
            row = solution.matrix_F_per_m[wire_index]
            return tuple(-float(row[solution.terminals.index(target)])
                         if target in solution.terminals else 0.0
                         for target in ('lower', 'upper', 'exterior', 'neighbor'))

        open_values = values(x, path, faces)
        grounded_values = values(ext_x, path + walls, grounded_faces)
        if not neighbor:
            return open_values, grounded_values
        # Match the isolated control to the pair mesh, as in Coefficients.pair.
        open_control = values(x, path[:1], faces)
        grounded_control = values(ext_x, path[:1] + walls, grounded_faces)
        return tuple(tuple(value - base for value, base in zip(result, control))
                     for result, control in ((open_values, open_control),
                                             (grounded_values, grounded_control)))


class TransverseRuns:
    """Maintain contiguous runs over the fixed transverse order of the tiles."""

    def __init__(self, rows):
        self.rows = sorted(rows)
        self.ranks = {row[2]: i for i, row in enumerate(self.rows)}
        self.size = 1 << (max(1, len(self.rows)) - 1).bit_length()
        self.tree = [None] * (2 * self.size)

    @staticmethod
    def _join(left, right):
        if left is None or right is None:
            return right if left is None else left
        first, last_left, left_contiguous, left_valid = left
        first_right, last, right_contiguous, right_valid = right
        end, start = last_left[1], first_right[0]
        joined = end == start and last_left[3] == first_right[3]
        valid = left_valid and right_valid and (joined or end < start)
        return first, last, joined and left_contiguous and right_contiguous, valid

    def update(self, index, entering):
        rank = self.ranks[index]
        node = self.size + rank
        tile = self.rows[rank]
        self.tree[node] = (tile, tile, True, True) if entering else None
        while node > 1:
            node //= 2
            self.tree[node] = self._join(self.tree[2 * node], self.tree[2 * node + 1])

    def runs(self):
        root = self.tree[1]
        if root is not None and not root[3]:
            raise ValueError('Touching or overlapping conductors in a local scanline')
        runs = []
        pending = [1]
        while pending:
            node = pending.pop()
            summary = self.tree[node]
            if summary is None:
                continue
            first, last, contiguous, _ = summary
            if not contiguous:
                pending.extend((2 * node + 1, 2 * node))
                continue
            lo, _, index, net = first
            hi = last[1]
            if runs and lo == runs[-1][1]:
                a, _, previous, prior_net = runs[-1]
                runs[-1] = a, hi, previous, prior_net
            else:
                runs.append((lo, hi, index, net))
        return runs


def plane_name(level):
    if level == SUBSTRATE:
        return 'substrate'
    if level == OPEN:
        return 'open'
    return f'metal{level}'


class PlateCoverage:
    """Track cumulative unshielded area over compressed Y intervals."""

    def __init__(self, coordinates):
        self.y = coordinates
        size = 4 * (len(coordinates) - 1)
        self.covers = [0] * size
        self.blocked = [0] * size
        self.clock = [0] * size
        self.exposed = [0] * size
        self.area = [0] * size

    def visit(self, low, high, x, delta):
        """Update shield coverage or sample cumulative area when delta is zero."""
        return self._visit(low, high, delta, 1, 0, len(self.y) - 1, x)

    def _visit(self, low, high, delta, node, start, end, clock):
        span = self.y[end] - self.y[start]
        elapsed = clock - self.clock[node]
        self.clock[node] = clock
        self.area[node] += elapsed * (span - self.blocked[node])
        # Pass down only the X distance during which this span was free
        # of shields covering the whole node. The children track partial shields.
        if not self.covers[node]:
            self.exposed[node] += elapsed

        left, right = 2 * node, 2 * node + 1
        area = 0
        if low <= start and end <= high:
            if not delta:
                return self.area[node]
            self.covers[node] += delta
        else:
            middle = (start + end) // 2
            child_clock = self.exposed[node]
            if low < middle:
                area += self._visit(low, high, delta, left, start, middle, child_clock)
            if high > middle:
                area += self._visit(low, high, delta, right, middle, end, child_clock)
        below = self.blocked[left] + self.blocked[right] if end - start > 1 else 0
        self.blocked[node] = span if self.covers[node] else below
        return area


def unshielded_areas(targets, shields):
    """Measure projected target areas after higher-layer rectangles mask them."""
    if not shields:
        return {index: (x1 - x0) * (y1 - y0) for index, (x0, y0, x1, y1) in targets}
    coordinates = sorted({y for _, box in targets + shields for y in (box[1], box[3])})
    ranks = {y: index for index, y in enumerate(coordinates)}
    events = []
    for delta, rows in ((0, targets), (1, shields)):
        for index, (x0, y0, x1, y1) in rows:
            low, high = ranks[y0], ranks[y1]
            events.extend(((x0, delta, low, high, index, -1), (x1, -delta, low, high, index, 1)))
    coverage = PlateCoverage(coordinates)
    areas = defaultdict(int)
    for x, delta, low, high, index, sign in sorted(events):
        area = coverage.visit(low, high, x, delta)
        if not delta:
            areas[index] += sign * area
    return areas


def plate_terms(model, layer, width, height, entries, dbu_nm):
    layers = defaultdict(list)
    for index, (level, (x0, y0, x1, y1), _, _) in enumerate(entries):
        a, b, c, d = max(0, x0), max(0, y0), min(width, x1), min(height, y1)
        if level < layer and a < c and b < d:
            layers[level].append((index, (a, b, c, d)))

    bulk = defaultdict(float)
    shields = []
    substrate_area = width * height
    length = max(width, height)
    for level, targets in sorted(layers.items(), reverse=True):
        areas = unshielded_areas(targets, shields)
        _, _, env = model.environment(f'metal{layer}', plane_name(level), 'open')
        for index, area in areas.items():
            if area:
                bulk[index] = env.plates(area * dbu_nm / length)[0]
                substrate_area -= area
        shields.extend(targets)
    if substrate_area:
        _, _, env = model.environment(f'metal{layer}', plane_name(SUBSTRATE), 'open')
        bulk[SUBSTRATE] = env.plates(substrate_area * dbu_nm / length)[0]
    return bulk


def edge_sections(entries, layer, axis, across, sign, exposed, extensions):
    """Sweep one supporting line and emit sections within its exposed runs."""
    wire_rows, active_planes = [], set()
    low, high = exposed[0][0], exposed[-1][1]
    events = defaultdict(list, {point: [] for lo, hi, _ in exposed for point in (lo, hi)})
    for index, (level, box, net, _) in enumerate(entries):
        lo, hi = max(low, box[axis]), min(high, box[axis + 2])
        if lo >= hi:
            continue
        # Keep every projected endpoint so facing sides use the same cuts.
        leading, trailing = events[lo], events[hi]
        a, b = box[1 - axis], box[3 - axis]
        is_wire = level == layer
        if is_wire:
            wire_rows.append((a, b, index, net))
        elif not (a < across < b or (across == a and sign < 0) or (across == b and sign > 0)):
            continue
        leading.append((is_wire, index, True))
        trailing.append((is_wire, index, False))
    active_wires = TransverseRuns(wire_rows)

    width_events = defaultdict(list)
    for side, sections in enumerate(extensions):
        for start, end, endpoint in sections:
            lo, hi = max(low, start), min(high, end)
            if lo < hi:
                width_events[lo].append((side, endpoint))
                width_events[hi].append((side, None))

    fragments = iter(exposed)
    start, end, edge_length = next(fragments)
    points = sorted(events.keys() | width_events.keys() if width_events else events)
    wires_changed = False
    endpoints = [None, None]
    runs = ()
    for lo, hi in zip(points, points[1:]):
        if lo == end:
            start, end, edge_length = next(fragments)
        for is_wire, index, entering in events.get(lo, ()):
            if is_wire:
                active_wires.update(index, entering)
                wires_changed = True
            else:
                (active_planes.add if entering else active_planes.remove)(index)
        for side, endpoint in width_events.get(lo, ()):
            endpoints[side] = endpoint
            wires_changed = True
        if lo < start:
            continue
        if wires_changed:
            runs = active_wires.runs()
            # Only the outer runs can cross a transverse window limit. Keep
            # their bounded tile as the coupling target when restoring width.
            if endpoints[0] is not None:
                _, b, index, net = runs[0]
                runs[0] = endpoints[0], b, index, net
            if endpoints[1] is not None:
                a, _, index, net = runs[-1]
                runs[-1] = a, endpoints[1], index, net
            wires_changed = False
        lower, upper = (SUBSTRATE, SUBSTRATE), (11, OPEN)
        for index in active_planes:
            level = entries[index][0]
            if (level, -index) > (lower[0], -lower[1]) and level < layer:
                lower = level, index
            if (level, index) < upper and level > layer:
                upper = level, index
        yield lo, hi, edge_length, runs, lower, (OPEN, OPEN) if upper[1] == OPEN else upper


def stencil(model, layer, width, height, sides, entries, dbu_nm, extensions=((), ())):
    """Return local plate and edge terms in F/m of the segment's long axis."""
    length = max(width, height)
    plates = plate_terms(model, layer, width, height, entries, dbu_nm)
    bulk = tuple(plates.copy() for _ in range(3))
    layer_name = f'metal{layer}'
    facing = defaultdict(list)
    for (axis, across, sign), group in groupby(sides, lambda side: (side[0], side[1], side[4])):
        exposed = [(lo, hi, length) for _, _, lo, hi, _, length in group]
        for lo, hi, edge_length, runs, lower_face, upper_face in edge_sections(
                entries, layer, axis, across, sign, exposed, extensions[axis]):
            lower_level, lower_index = lower_face
            upper_level, upper_index = upper_face
            own_position = bisect_left(runs, (across,)) - (sign > 0)
            a, b, _, net = runs[own_position]
            if net != 0 or (b if sign > 0 else a) != across:
                raise ValueError('Exposed edge has no matching conductor in the scanline')
            own = a, b
            span = b - a
            if span > edge_length:
                continue
            lower, upper = plane_name(lower_level), plane_name(upper_level)
            scale = (hi - lo) / length
            wire_width = span * dbu_nm
            isolated = model.isolated(layer_name, wire_width, lower, upper)
            controls = model.bracket(layer_name, wire_width, lower, upper)
            plate = (*isolated['plate'], 0.0)
            fringes = [[value / 2 for value in isolated['edge']] + [0.0]]
            fringes.extend([(value - p) / 2 for value, p in zip(control, plate)]
                           for control in controls)
            neighbor = own_position + sign
            if 0 <= neighbor < len(runs):
                a, b, index, net = runs[neighbor]
                gap = (a - across if sign > 0 else across - b) * dbu_nm
                env = model.environment(layer_name, lower, upper)[0]
                if gap <= env['cutoff']:
                    other_width = (b - a) * dbu_nm
                    # A same-net notch is an equipotential cavity: query it at the minimum spacing.
                    query = gap if net else max(gap, env['minimum_spacing'])
                    pair = model.pair(layer_name, wire_width, other_width, query, lower, upper)
                    nominal = (*pair['delta'][0], 0.0, pair['mutual'])
                    # The exact-model correction beyond the field window is
                    # common to both exterior boundary conditions.
                    variants = (model.bracket(layer_name, wire_width, lower, upper, other_width, query)
                                if query <= HALO_NM else (nominal, nominal))
                    for terms, fringe, delta in zip(bulk, fringes, (nominal, *variants)):
                        for k in range(3):
                            fringe[k] += delta[k]
                        terms[index] += delta[3] * scale / 2
                    facing[axis, lo, hi, own].append(
                        (lower, upper, lower_index, upper_index, fringes, plate, scale))
            for terms, fringe in zip(bulk, fringes):
                for index, value in zip((lower_index, upper_index, SUBSTRATE), fringe):
                    if index != OPEN and value:
                        terms[index] += value * scale

    for side_pair in facing.values():
        if len(side_pair) != 2:
            continue
        first, second = side_pair
        for p in (0, 1):
            if first[p] == second[p] and first[p + 2] == second[p + 2] != OPEN:
                for terms, left, right in zip(bulk, first[4], second[4]):
                    residual = first[5][p] + left[p] + right[p]
                    if residual < 0:
                        terms[first[p + 2]] -= residual * first[6]
    return tuple((target, tuple(terms.get(target, 0.0) for terms in bulk))
                 for target in sorted(set().union(*bulk)))


def cross_section_indexes(segments, multi_tile_nets, boundaries):
    """Index complete transverse runs for nets that can span multiple tiles."""
    if not multi_tile_nets:
        return {}
    if not boundaries:
        boundaries = exposed_boundaries(s for s in segments if (s.net, s.layer) in multi_tile_nets)
    by_net = defaultdict(list)
    for (net, layer, axis, across, sign), runs in boundaries.items():
        if (net, layer) in multi_tile_nets:
            by_net[net, layer, axis].extend(((across, lo, hi), sign) for lo, hi in runs)

    by_layer = defaultdict(list)
    for (_, layer, axis), edges in by_net.items():
        boxes = by_layer[layer, axis]
        boxes.extend(coalesced_cross_sections(edges))
    return {key: (boxes, BoxIndex((box, i) for i, box in enumerate(boxes)))
            for key, boxes in by_layer.items()}


def window_extensions(indexes, owner, reach, sides):
    """Find the full endpoints of runs crossing a transverse window limit."""
    extensions = [(), ()]
    box = owner.box
    for axis in {side[0] for side in sides}:
        lookup = indexes.get((owner.layer, axis))
        if lookup is None:
            continue
        boxes, index = lookup
        lo, hi, across = box[axis], box[axis + 2], box[1 - axis]
        limits = across - reach, box[3 - axis] + reach
        ends = []
        for side, limit in enumerate(limits):
            cuts = []
            for number in index.query((limit, lo, limit, hi)):
                a, start, b, end = boxes[number]
                # The bounded query also admits tiles touching the limit.
                extends = a <= limit < b if side else a < limit <= b
                if extends and start < hi and lo < end:
                    cuts.append((max(lo, start) - lo, min(hi, end) - lo, (a, b)[side] - across))
            ends.append(tuple(sorted(cuts)))
        extensions[axis] = tuple(ends)
    return tuple(extensions)


def field_stripe(shared, owned):
    segments, index, layer_indexes, cross_sections, boundaries, dbu_nm, hash_bits, corner = shared
    model = UncappedCoefficients(reuse_native_store=boundaries is not None)
    halo = ceil(HALO_NM / dbu_nm)
    widest = defaultdict(float)
    for name, environment in model.data['mapping'].items():
        if name.startswith('metal'):
            number = int(name.split('/')[0].removeprefix('metal'))
            widest[number] = max(widest[number], environment['cutoff'])
    pair_halos = {layer: ceil(cutoff / dbu_nm) for layer, cutoff in widest.items()}
    cached, fingerprints, rows = {}, {}, []
    hits = 0
    for number in owned:
        segment = segments[number]
        layer, (x, y, x1, y1) = segment.layer, segment.box
        width, height = x1 - x, y1 - y
        local_box = (x - halo, y - halo, x1 + halo, y1 + halo)
        local, distant = [], []
        for other_id in index.query(local_box):
            other = segments[other_id]
            # In addition to the local ±2-layer occupancy, retain direct
            # projections through larger layer gaps for plate shielding.
            if abs(other.layer - layer) > 2 and not intersects(segment.box, other.box):
                continue
            local.append((other.layer, relative_box(other.box, x, y), other.via, other_id))
            if (other_id != number and other.layer == layer and other.net != segment.net
                    and intersects(segment.box, other.box)):
                raise ValueError(f'Distinct nets touch on metal{layer}')
        reach = pair_halos[layer]
        if reach > halo:
            for other_id in layer_indexes[layer].query((x - reach, y - reach, x1 + reach, y1 + reach)):
                other = segments[other_id]
                a, b, c, d = other.box
                if (not intersects(local_box, other.box)
                        and (max(x, a) < min(x1, c) or max(y, b) < min(y1, d))):
                    distant.append((layer, relative_box(other.box, x, y), other.via, other_id))
        local.sort()
        distant.sort()
        nearby = local + distant
        names = {segment.net: 0}
        entries = tuple((level, box, names.setdefault(segments[other_id].net, len(names)), via)
                        for level, box, via, other_id in nearby)
        sides = tuple((axis, across - (y, x)[axis], lo - (x, y)[axis], hi - (x, y)[axis], sign, length)
                      for axis, across, lo, hi, sign, length in segment_sides(segment, boundaries))
        extensions = window_extensions(cross_sections, segment, max(reach, halo), sides) if cross_sections else ((), ())
        signature = (corner, layer, width, height, segment.via, sides, entries, extensions)
        digest = fingerprints.get(signature)
        if digest is None:
            # Integer DBU coordinates quantize the ±3 µm occupancy. Keep
            # full feature extents as well, so clipped widths never alias.
            along_x = width >= height
            occupancy = []
            for level, (a, b, c, d), net, via in entries[:len(local)]:
                crossing = (level != layer and along_x != (c - a >= d - b)
                            and max(0, a) < min(width, c) and max(0, b) < min(height, d))
                start, end, length = (a, c, width) if along_x else (b, d, height)
                end_caps = (-halo <= start <= length + halo, -halo <= end <= length + halo)
                occupancy.append((level, (max(-halo, a), max(-halo, b),
                                           min(width + halo, c), min(height + halo, d)),
                                  net, via, crossing, end_caps))
            digest = blake2b(repr((occupancy, signature)).encode('ascii'), digest_size=hash_bits // 8).digest()
            fingerprints[signature] = digest
            terms = stencil(model, layer, width, height, sides, entries, dbu_nm, extensions)
            cached.setdefault(digest, {})[signature] = terms
        else:
            hits += 1
            terms = cached[digest][signature]
        length_m = max(width, height) * dbu_nm * 1e-9
        translated = tuple((SUBSTRATE if target == SUBSTRATE else nearby[target][-1],
                            tuple(rate * length_m for rate in rates))
                           for target, rates in terms)
        rows.append((number, translated))
    # Clear the per-model memoized coefficients before the next extraction.
    for method in (model.environment, model.isolated, model.pair, model.bracket):
        method.cache_clear()
    return rows, hits


_STRIPE_INPUT = None


def run_stripe(owned):
    return field_stripe(_STRIPE_INPUT, owned)


def scan_field(design, stripes, hash_bits, corner):
    global _STRIPE_INPUT
    segments = design.segments
    if not segments:
        raise ValueError('No routed metal segments')
    layers, net_sizes = defaultdict(list), Counter()
    for number, segment in enumerate(segments):
        layers[segment.layer].append(number)
        net_sizes[segment.net, segment.layer] += 1
    layer_indexes = {layer: Scanline(segments, numbers) for layer, numbers in layers.items()}
    cross_sections = cross_section_indexes(segments, {key for key, size in net_sizes.items() if size > 1},
                                           design.boundaries)
    del net_sizes
    shared = (segments, Scanline(segments), layer_indexes, cross_sections, design.boundaries,
              1000 / design.units, hash_bits, corner)
    if stripes == 1:
        contributions, hits = field_stripe(shared, range(len(segments)))
        return contributions, hits

    ymin = min(s.box[1] for s in segments)
    ymax = max(s.box[3] for s in segments)
    owners = [[] for _ in range(stripes)]
    # Query the complete local halo and analytic pair reach of each owner's
    # shape, including long shapes that straddle a boundary. Only the owning tile
    # integrates the shape.
    for index, segment in enumerate(segments):
        owner = (segment.box[1] + segment.box[3] - 2 * ymin) * stripes // (2 * (ymax - ymin))
        owners[owner].append(index)
    _STRIPE_INPUT = shared
    try:
        with ProcessPoolExecutor(max_workers=stripes, mp_context=multiprocessing.get_context('fork')) as pool:
            result = list(pool.map(run_stripe, owners))
    finally:
        _STRIPE_INPUT = None
    return merge(*(rows for rows, _ in result), key=lambda row: row[0]), sum(hits for _, hits in result)


def corner_for(selector):
    path = ROOT / 'tech' / corners.FILENAME
    table = corners.parse_corners(path.read_bytes(), path.name)
    if selector not in table:
        raise ValueError(f'Unsupported wire corner {selector}')
    return table[selector]


def temperature_factor(temp_c, tc1):
    if not isfinite(temp_c) or temp_c < -273.15 or not isfinite(tc1) or tc1 < 0:
        raise ValueError('Temperature must be finite and at least absolute zero, and TC1 finite and nonnegative')
    factor = 1 + tc1 * (temp_c - corners.REFERENCE_TEMPERATURE_C)
    if not isfinite(factor) or factor <= 0:
        raise ValueError('TC1 and temperature must produce a positive finite resistance factor')
    return factor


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
            positions = (((x0, (y0 + y1) // 2), (x1, (y0 + y1) // 2)) if axis == 0
                         else (((x0 + x1) // 2, y0), ((x0 + x1) // 2, y1)))
            nodes = {index: spef.Point(*point, f'metal{layer}')
                     for index, point in enumerate(positions, 1)}
            ohms = layers[layer]['resistance'] * rc_factor * (box[axis + 2] - box[axis]) / widths[layer]
            nets[name] = spef.RoutedNet('signal', nodes, {t.name: i for i, t in enumerate(terminals, 1)},
                                       resistors=(spef.Resistor(1, 2, ohms),))
    identity = sha256(f'grid-v1:{cells}:{stack}:{long_crossings}:{units}'.encode('ascii')).hexdigest()
    return Design(segments, spef.Inventory('routed_grid', logical), nets, units, identity, {})


def polygon_edges(rings):
    """Collect vertical edges in X order and all nonzero edges' Y levels."""
    edges = []
    levels = set()
    for ring in rings:
        if len(ring) < 4:
            raise ValueError('Capacitance requires Manhattan polygons')
        x0, y0 = ring[-1]
        for x1, y1 in ring:
            if y0 != y1:
                if x0 != x1:
                    raise ValueError('Capacitance solver cannot represent non-Manhattan shapes')
                edges.append((x0, min(y0, y1), max(y0, y1)))
                levels.update((y0, y1))
            elif x0 != x1:
                levels.add(y0)
            x0, y0 = x1, y1
    return sorted(edges), sorted(levels)


def sweep_edges(edges, levels, *, track_changes=False):
    """Maintain a linked list of active edges in transverse order."""
    events = defaultdict(list)
    for edge, (_, lo, hi) in enumerate(edges, 1):
        events[lo].append((edge, True))
        events[hi].append((edge, False))

    # Each tree node stores its rightmost active edge. The left siblings on
    # the path from an updated leaf give its predecessor in X order.
    size = 1 << (len(edges) - 1).bit_length()
    rightmost = [0] * (2 * size)
    # Keep active edges linked so emitting a band visits only its crossings.
    # Index zero holds the head link and marks the end of the chain.
    following = [0] * (len(edges) + 1)
    for level in levels:
        changed = set() if track_changes else None
        for edge, entering in events.get(level, ()):
            node = size + edge - 1
            rightmost[node] = edge if entering else 0
            previous = 0
            while node > 1:
                if node % 2:
                    previous = max(previous, rightmost[node - 1])
                node //= 2
                rightmost[node] = max(rightmost[2 * node], rightmost[2 * node + 1])
            if entering:
                following[edge] = following[previous]
                following[previous] = edge
            else:
                following[previous] = following[edge]
                following[edge] = 0
            if changed is not None:
                changed.update((previous, edge))
        yield following, changed


def coalesced_cross_sections(rows):
    """Emit maximal runs, visiting only pairs changed by a boundary event."""
    edges, signs = zip(*sorted(rows))
    levels = sorted({level for _, lo, hi in edges for level in (lo, hi)})
    active = {}
    for level, (following, changed) in zip(levels, sweep_edges(edges, levels, track_changes=True)):
        for left in changed:
            if not left or signs[left - 1] > 0:
                continue
            right = following[left]
            if left in active:
                previous, start = active[left]
                if previous == right:
                    continue
                yield edges[left - 1][0], start, edges[previous - 1][0], level
                del active[left]
            if right:
                active[left] = right, level


def polygon_rectangles(rings):
    """Yield exact Manhattan rectangles in O(N log N + R) for N edges and R crossing pairs."""
    edges, levels = polygon_edges(rings)
    if not edges:
        return

    for (lo, hi), (following, _) in zip(pairwise(levels), sweep_edges(edges, levels)):
        left = following[0]
        while left:
            right = following[left]
            if not right:
                raise ValueError('Invalid Manhattan polygon boundary')
            x0, x1 = edges[left - 1][0], edges[right - 1][0]
            if x0 < x1:
                yield x0, lo, x1, hi
            left = following[right]


def region_rectangles(region):
    for polygon in region.each():
        if polygon.num_points_hull() == 4 and polygon.is_box():
            box = polygon.bbox()
            yield box.left, box.bottom, box.right, box.top
            continue
        rings = [[(point.x, point.y) for point in polygon.each_point_hull()]]
        rings.extend([(point.x, point.y) for point in polygon.each_point_hole(hole)]
                     for hole in range(polygon.holes()))
        yield from polygon_rectangles(rings)


def conductor_segments(name, metal, region, geo):
    # Merged via masks can contain nonrectangular polygons. Tile them so
    # the index preserves the full cut geometry and counts boundary contact.
    cut_boxes = [box for via in (f'via{metal - 1}', f'via{metal}') if via in geo
                 for box in region_rectangles(geo[via])]
    cuts = BoxIndex((box, number) for number, box in enumerate(cut_boxes)) if cut_boxes else None
    for box in region_rectangles(region):
        has_via = cuts is not None and next(cuts.query(box), None) is not None
        yield Segment(name, metal, box, has_via)


def box_coordinates(box):
    return box.left, box.bottom, box.right, box.top


def mask_indexes(regions):
    """Index occupied rectangles, retaining their net or component ownership."""
    layers = defaultdict(list)
    for owner, masks in regions:
        for layer, region in masks.items():
            layers[layer].extend((owner, box) for box in region_rectangles(region))
    return {layer: (rows, BoxIndex((box, i) for i, (_, box) in enumerate(rows)))
            for layer, rows in layers.items() if rows}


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


def indexed_contacts(route, regions, tech, db, *, edge_access_instance=None, masks=None):
    """Check exact mask contact and bind pins through spatially pruned candidates."""
    def interacting(box, foreign):
        return not db.Region(db.Box(*box)).interacting(db.Region(db.Box(*foreign))).is_empty()

    if masks is None:
        masks = mask_indexes(regions.items())
    for layer, (rows, index) in masks.items():
        for number, (name, box) in enumerate(rows):
            for candidate in index.query(box):
                other, foreign = rows[candidate]
                if candidate < number and name != other and interacting(box, foreign):
                    raise ValueError(f'Short between {name} and {other} on {layer}')

    result = {}
    for name, net in route.nets.items():
        components = geometry._components(regions[name], tech, db)
        component_masks = mask_indexes(enumerate(components)) if len(components) > 1 else {}
        lands = result[name] = {}
        links = defaultdict(list)
        for terminal, (_, boxes) in net.pins.items():
            areas = geometry.mask_regions(boxes, db)
            local = defaultdict(lambda: defaultdict(set))
            for layer, area in areas.items():
                if layer not in masks:
                    continue
                rows, index = masks[layer]
                for box in region_rectangles(area):
                    for candidate in index.query(box):
                        other, tile = rows[candidate]
                        if name == other:
                            if len(components) == 1:
                                local[0][layer].add(tile)
                        elif interacting(box, tile):
                            raise ValueError(f'Wrong net {other} contacts {terminal} on {name}')
                    if layer in component_masks:
                        tiles, component_index = component_masks[layer]
                        for candidate in component_index.query(box):
                            owner, tile = tiles[candidate]
                            local[owner][layer].add(tile)
            indices, hits = set(), []
            for index, local_layers in sorted(local.items()):
                for layer, tiles in local_layers.items():
                    # The inclusive query also retains tiles touching the pin
                    # at its edge. Merge away internal tile seams for edge tests.
                    mask = db.Region([db.Box(*tile) for tile in sorted(tiles)])
                    area = areas[layer]
                    common = mask & area
                    if common.is_empty():
                        if terminal.rpartition('/')[0] == edge_access_instance:
                            shared = mask.merged().edges() & area.edges()
                            for edge in shared.each():
                                if edge.length() > 0:
                                    indices.add(index)
                                    hits.append((layer, db.Box(edge.p1, edge.p2).center()))
                        continue
                    indices.add(index)
                    for polygon in common.merged().each():
                        pieces = [polygon] if polygon.is_convex() else polygon.decompose_trapezoids(
                            db.Polygon.TD_htrapezoids)
                        hits.extend((layer, poly) for poly in pieces)
            if not indices:
                raise ValueError(f'Open connection on {name}: {terminal} has no routed contact')
            if '/' not in terminal and len(indices) != 1:
                raise ValueError(f'Split port {terminal}')
            lands[terminal] = hits
            first, *others = sorted(indices)
            links[first].extend(others)
            for other in others:
                links[other].append(first)
        if not links:
            raise ValueError(f'Unbound net {name}')
        # A pin touching multiple routed components makes those components
        # electrically equivalent. Visit each such link once.
        pending = [next(iter(links))]
        reached = set(pending)
        for index in pending:
            for other in links[index]:
                if other not in reached:
                    reached.add(other)
                    pending.append(other)
        if len(reached) != len(links):
            raise ValueError(f'Disconnected terminal component on {name}')
        if len(reached) != len(components):
            raise ValueError(f'Unbound routed mask component on {name}')
    return result


def indexed_segment_sites(records, pins, db):
    """Keep saved wire centers that are outside the same-layer pin landings."""
    shapes = defaultdict(list)
    for hits in pins.values():
        for layer, shape in hits:
            box = (shape.x, shape.y, shape.x, shape.y) if isinstance(shape, db.Point) else box_coordinates(shape.bbox())
            shapes[layer].append((box, shape))
    indexes = {layer: BoxIndex((box, i) for i, (box, _) in enumerate(rows)) for layer, rows in shapes.items()}
    sites = set()
    for layer, left, bottom, right, top in records:
        center = db.Box(left, bottom, right, top).center()
        if layer in indexes:
            point = center.x, center.y, center.x, center.y
            candidates = (shapes[layer][i][1] for i in indexes[layer].query(point))
            if any(center == shape if isinstance(shape, db.Point) else shape.inside(center)
                   for shape in candidates):
                continue
        sites.add((layer, center.x, center.y))
    return sorted(sites)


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


class CapacitanceNodes:
    """Cache each contributing segment's closest native anchor."""

    def __init__(self, design):
        self.design = design
        self.dbu = 1000 / design.units
        self.groups = {}
        self.indexes = {}
        self.nodes = {}

    def node(self, number):
        segment = self.design.segments[number]
        name = segment.net
        if name not in self.design.anchors:
            return 1
        if number in self.nodes:
            return self.nodes[number]

        if name not in self.groups:
            by_layer = defaultdict(dict)
            for node, (x, y, layer) in self.design.anchors[name]:
                points = by_layer[layer]
                points[x, y] = min(points.get((x, y), node), node)
            self.groups[name] = by_layer
        groups = self.groups[name]
        layer = f'metal{segment.layer}'
        # If native reduction eliminated this layer, search all net anchors.
        layer = layer if layer in groups else None
        key = name, layer
        if key not in self.indexes:
            if layer is None:
                # Coincident anchors have equal distance. Keep the lowest node.
                points = {}
                for layer_points in groups.values():
                    for point, node in layer_points.items():
                        points[point] = min(points.get(point, node), node)
            else:
                points = groups[layer]
            self.indexes[key] = BoxIndex(((x, y, x, y), node) for (x, y), node in points.items())
        x0, y0, x1, y1 = segment.box
        node = self.indexes[key].nearest((x0 + x1) * self.dbu / 2, (y0 + y1) * self.dbu / 2, self.dbu)
        self.nodes[number] = node
        return node


def bracket_metrics(ground, mutual, opened, grounded):
    open_ground, open_mutual = opened
    grounded_ground, grounded_mutual = grounded
    bounds = ((open_ground, ground, grounded_ground), (grounded_mutual, mutual, open_mutual))
    spread = sum(abs(lower - upper) for lower, _, upper in bounds)
    total = ground + mutual
    within = all(all(isfinite(v) and v >= 0 for v in (lower, value, upper))
                 and lower <= upper
                 and lower - MESH_TOL * value <= value <= upper + MESH_TOL * value
                 for lower, value, upper in bounds)
    if not total and spread:
        raise ValueError('Cannot normalize a nonzero truncation bound on zero capacitance')
    return within, 100 * spread / total if total else 0.0


def compute(design, corner, *, stripes=1, hash_bits=128, temp_c=27.0, tc1=0.0,
            trunc_pct=DEFAULT_TRUNC_PCT):
    if stripes not in (1, 4) or hash_bits not in (64, 128):
        raise ValueError('Use 1 or 4 stripes and a 64- or 128-bit occupancy hash')
    if not isfinite(trunc_pct) or trunc_pct < 0:
        raise ValueError('Truncation threshold must be finite and nonnegative')
    temp_factor = temperature_factor(temp_c, tc1)
    contributions, hits = scan_field(design, stripes, hash_bits, corner.selector)
    segments = design.segments
    cap_factor = float(corner.interconnect_c_multiplier)
    pairs = {}
    for number, terms in contributions:
        segment = segments[number]
        name = segment.net
        for target, (term, opened, grounded) in terms:
            other = segments[target].net if target != SUBSTRATE else None
            if name == other or not (term or opened or grounded):
                continue
            if other is None or name < other:
                pair, landings = (name, other), (number, target)
            else:
                pair, landings = (other, name), (target, number)
            value, lo, hi, weight, location = pairs.get(pair, (0.0, 0.0, 0.0, -1.0, landings))
            if term > weight:
                weight, location = term, landings
            pairs[pair] = value + term, lo + opened, hi + grounded, weight, location

    ground, coupling = defaultdict(list), defaultdict(float)
    boundary_ground = defaultdict(lambda: [0.0, 0.0])
    boundary_mutual = defaultdict(lambda: [0.0, 0.0])
    nodes = CapacitanceNodes(design)
    mutual = []
    for pair, (value, opened, grounded, max_weight, positions) in pairs.items():
        if value < -max_weight * 1e-12:
            raise ValueError(f'Negative local capacitance for {pair}')
        value *= cap_factor
        opened *= cap_factor
        grounded *= cap_factor
        included = [index for index, name in enumerate(pair) if name is not None
                    and design.nets[name].exclusion is None]
        if not included:
            continue
        if len(included) == 1:
            if value > 0 and any(name is not None and design.nets[name].exclusion == 'one-terminal-stub'
                                 for name in pair):
                raise ValueError(f'Coupling to an excluded non-supply net on {pair}')
            index, = included
            name = pair[index]
            boundary_ground[name][0] += opened
            boundary_ground[name][1] += grounded
            if value > 0:
                node = nodes.node(positions[index])
                ground[name].append(spef.Ground(node, value))
        else:
            a, b = pair
            for name in pair:
                boundary_mutual[name][0] += opened
                boundary_mutual[name][1] += grounded
            if value > 0:
                anode, bnode = (nodes.node(index) for index in positions)
                mutual.append(spef.Mutual((a, anode), (b, bnode), value))
                coupling[a] += value
                coupling[b] += value

    nets, totals, annotations = {}, {}, {}
    violations = []
    for name, net in design.nets.items():
        if net.exclusion is not None:
            nets[name] = net
            continue
        resistors = net.resistors
        if temp_factor != 1:
            resistors = tuple(replace(edge, ohms=edge.ohms * temp_factor) for edge in resistors)
        caps = tuple(ground.pop(name, ()))
        nets[name] = replace(net, ground=caps, resistors=resistors)
        if name in design.anchors:
            # SPEF combines parallel edges after contracting ideal aliases.
            # Report the resistance of the emitted graph, as compare-exact does.
            terminals = {t.name: t for t in design.inventory.nets[name].terminals}
            emitted = spef._wire(name, nets[name], terminals, {})
            resistance_sum = fsum(ohms for _, _, ohms in emitted.resistors)
        else:
            resistance_sum = fsum(edge.ohms for edge in resistors)
        gnd, couple = fsum(cap.farads for cap in caps), coupling[name]
        open_gnd, grounded_gnd = boundary_ground[name]
        open_mutual, grounded_mutual = boundary_mutual[name]
        within, pct = bracket_metrics(gnd, couple, (open_gnd, open_mutual), (grounded_gnd, grounded_mutual))
        if not within:
            violations.append(name)
        totals[name] = dict(ground_F=gnd, incident_mutual_F=couple,
                           resistance_edge_sum_ohm=resistance_sum,
                           open_vacuum=dict(ground_lower_F=open_gnd, mutual_upper_F=open_mutual),
                           grounded_boundary=dict(ground_upper_F=grounded_gnd, mutual_lower_F=grounded_mutual),
                           u_trunc_pct=pct)
        annotations[name] = sorted(net.landings)
    worst = max((row['u_trunc_pct'] for row in totals.values()), default=0.0)
    provenance = spef.Provenance('extracted' if design.anchors else 'synthetic',
                                 EXTRACTOR, corner.selector, design.route_sha)
    report = dict(schema_version=1, top=design.inventory.top, route_sha256=design.route_sha,
                  rc_corner=corner.selector, temp_c=temp_c, tc1_per_c=tc1, temperature_factor=temp_factor,
                  halo_um=HALO_NM / 1000, stripes=stripes, occupancy_hash_bits=hash_bits,
                  segment_count=len(segments), cache_hits=hits, cache_hit_pct=100 * hits / len(segments),
                  u_trunc_pct=worst, u_trunc_limit_pct=trunc_pct,
                  mesh_tol=MESH_TOL, bracket_violations=violations,
                  accepted=not violations and worst <= trunc_pct,
                  annotations=annotations, net_totals=totals,
                  exclusions={name: net.exclusion for name, net in nets.items() if net.exclusion})
    network = spef.Network(spef.SCHEMA, design.inventory.top, design.units, provenance, nets, tuple(mutual))
    return network, report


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


def compare_spef(candidate, exact):
    actual, expected = spef_metrics(candidate), spef_metrics(exact)
    pins, exact_pins = coverage(candidate), coverage(exact)
    fields = ('ground_F', 'incident_mutual_F', 'resistance_edge_sum_ohm')
    errors = {name: {key: relative_pct(actual[name][key], expected[name][key]) for key in fields}
              for name in sorted(actual.keys() & expected.keys())}
    maxima = {key: max((row[key] for row in errors.values()), default=0.0) for key in fields}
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
                and all(value <= ACCURACY_PCT for value in maxima.values()))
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
    routed.run(pdk, flow, args.rc_corner, exact_dir, macro_manifest=macro)
    candidate_path = candidate_dir / 'routed.spef'
    candidate = read_spef(candidate_path.read_text(encoding='ascii'))
    exact = read_spef((exact_dir / 'routed.spef').read_text(encoding='ascii'))
    report = compare_spef(candidate, exact)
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


if __name__ == '__main__':
    raise SystemExit(main())
