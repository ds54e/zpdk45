# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Local 2.5D routed capacitance: segment geometry, field scan and SPEF network."""

import sys
from pathlib import Path

sys.dont_write_bytecode = True

from env.python_requirement import require_python

require_python()

from bisect import bisect_left
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from functools import cache
from hashlib import blake2b
from heapq import merge
from itertools import groupby, pairwise
from math import ceil, fsum, isfinite
import multiprocessing
import os
from threading import Lock

from generators.digital.rcx import geometry, spef
from generators.pex import corners
from generators.pex.coefficients import Coefficients

ROOT = Path(__file__).resolve().parents[1]
HALO_NM = 3000
DEFAULT_TRUNC_PCT = 10.0
MESH_TOL = 0.015
# Recorded in every SPEF header; changing it would change the emitted bytes.
EXTRACTOR = 'zpdk45-stage0-spef-probe'
SUBSTRATE = -1
OPEN = -2
STRIPE_SPAWN_LOCK = Lock()
STRIPE_THREAD_LIMITS = dict.fromkeys(
    ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'OMP_THREAD_LIMIT'), '1')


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
        from generators.pex.section_store import matrix_key, obtain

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
            mesh = grid, y, conductors, bands, boundaries
            if self.store is None:
                solution = solve(*mesh)
            else:
                key = matrix_key(self.store.identity, mesh)
                solution, _, _ = obtain(self.store.directory, (key, mesh))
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


def run_stripe(item):
    shared, owned = item
    return field_stripe(shared, owned)


def scan_field(design, stripes, hash_bits, corner):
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
    # shape, including long shapes that straddle a boundary. Only the owner
    # integrates the shape.
    for index, segment in enumerate(segments):
        owner = (segment.box[1] + segment.box[3] - 2 * ymin) * stripes // (2 * (ymax - ymin))
        owners[owner].append(index)
    with ProcessPoolExecutor(max_workers=stripes, mp_context=multiprocessing.get_context('spawn')) as pool:
        # Spawn inherits the environment before Python imports NumPy in each child.
        with STRIPE_SPAWN_LOCK:
            previous = {name: os.environ.get(name) for name in STRIPE_THREAD_LIMITS}
            try:
                os.environ.update(STRIPE_THREAD_LIMITS)
                pending = [pool.submit(run_stripe, (shared, owner)) for owner in owners]
            finally:
                for name, value in previous.items():
                    if value is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = value
        result = [future.result() for future in pending]
    return merge(*(rows for rows, _ in result), key=lambda row: row[0]), sum(hits for _, hits in result)


def temperature_factor(temp_c, tc1):
    if not isfinite(temp_c) or temp_c < -273.15 or not isfinite(tc1) or tc1 < 0:
        raise ValueError('Temperature must be finite and at least absolute zero, and TC1 finite and nonnegative')
    factor = 1 + tc1 * (temp_c - corners.REFERENCE_TEMPERATURE_C)
    if not isfinite(factor) or factor <= 0:
        raise ValueError('TC1 and temperature must produce a positive finite resistance factor')
    return factor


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


def longitudinal_axis(box):
    x0, y0, x1, y1 = box
    return 0 if x1 - x0 >= y1 - y0 else 1


class CapacitanceNodes:
    """Find routed nodes at the ends of a segment or its coupling span."""

    def __init__(self, design):
        self.design = design
        self.groups = {}
        self.indexes = {}
        self.nodes = {}

    def index(self, name, layer):
        if name not in self.groups:
            net = self.design.nets[name]
            anchors = self.design.anchors.get(name)
            if not anchors:
                anchors = ((node, (p.x, p.y, p.layer)) for node, p in net.nodes.items())
            roots = {}
            if net.joins:
                terminals = {t.name: t for t in self.design.inventory.nets[name].terminals}
                roots = spef._wire(name, net, terminals, {}).roots
            by_layer = defaultdict(dict)
            for node, (x, y, level) in anchors:
                node = roots.get(node, node)
                points = by_layer[level]
                points[x, y] = min(points.get((x, y), node), node)
            self.groups[name] = by_layer
        groups = self.groups[name]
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
        return self.indexes[key]

    def span_nodes(self, segment, other_box=None):
        box = segment.box
        axis = longitudinal_axis(box)
        across = (box[1 - axis] + box[3 - axis]) / 2
        start, end = box[axis], box[axis + 2]
        if other_box is not None:
            low, high = other_box[axis], other_box[axis + 2]
            if axis != longitudinal_axis(other_box):
                # The other centerline crosses this axis at one coordinate.
                low = high = (low + high) / 2
            # Intersect parallel spans or use the closest end beyond the span.
            start, end = max(start, min(end, low)), max(start, min(end, high))
        points = ((across, start), (across, end)) if axis else ((start, across), (end, across))
        index = self.index(segment.net, f'metal{segment.layer}')
        first = index.nearest(*points[0], 1)
        return first, first if start == end else index.nearest(*points[1], 1)

    def ends(self, number):
        if number not in self.nodes:
            self.nodes[number] = self.span_nodes(self.design.segments[number])
        return self.nodes[number]

    def paired_ends(self, first, second):
        a, b = self.design.segments[first], self.design.segments[second]
        return zip(self.span_nodes(a, b.box), self.span_nodes(b, a.box))


def capacitance_shares(placements, total):
    # Field corrections can be signed. Apply them at their landing first,
    # then absorb any remaining negative shares into the pair's positive ones.
    positive = [(ends, value) for ends, value in placements.items() if value > 0]
    scale = total / fsum(value for _, value in positive)
    return ((ends, value * scale) for ends, value in positive)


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
    pairs, placements = {}, defaultdict(lambda: defaultdict(float))
    nodes = CapacitanceNodes(design)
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
            value, lo, hi, weight = pairs.get(pair, (0.0, 0.0, 0.0, -1.0))
            pairs[pair] = value + term, lo + opened, hi + grounded, max(weight, term)
            if term:
                active = [landing for net, landing in zip(pair, landings)
                          if net is not None and design.nets[net].exclusion is None]
                if len(active) == 1:
                    ends = ((node,) for node in nodes.ends(active[0]))
                elif len(active) == 2:
                    ends = nodes.paired_ends(*active)
                else:
                    continue
                bucket = placements[pair]
                for end in ends:
                    bucket[end] += term * 0.5

    ground, ground_totals, coupling = defaultdict(lambda: defaultdict(float)), defaultdict(list), defaultdict(float)
    boundary_ground = defaultdict(lambda: [0.0, 0.0])
    boundary_mutual = defaultdict(lambda: [0.0, 0.0])
    mutual = []
    for pair, (value, opened, grounded, max_weight) in pairs.items():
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
                for (node,), farads in capacitance_shares(placements.pop(pair), value):
                    ground[name][node] += farads
                ground_totals[name].append(value)
        else:
            a, b = pair
            for name in pair:
                boundary_mutual[name][0] += opened
                boundary_mutual[name][1] += grounded
            if value > 0:
                for (anode, bnode), farads in capacitance_shares(placements.pop(pair), value):
                    mutual.append(spef.Mutual((a, anode), (b, bnode), farads))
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
        caps = tuple(spef.Ground(node, value) for node, value in ground.pop(name, {}).items())
        nets[name] = replace(net, ground=caps, resistors=resistors)
        if name in design.anchors:
            # SPEF combines parallel edges after contracting ideal aliases.
            # Report the resistance of the emitted graph, as compare-exact does.
            terminals = {t.name: t for t in design.inventory.nets[name].terminals}
            emitted = spef._wire(name, nets[name], terminals, {})
            resistance_sum = fsum(ohms for _, _, ohms in emitted.resistors)
        else:
            resistance_sum = fsum(edge.ohms for edge in resistors)
        gnd, couple = fsum(ground_totals.get(name, ())), coupling[name]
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
