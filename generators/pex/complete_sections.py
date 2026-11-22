# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Ownership and reciprocal lumping for complete parallel wire sections."""
from collections import defaultdict
from dataclasses import dataclass
import math

from generators.pex.capacitance import _crossings, edges, grouped_geometry
from generators.pex.complete_memory import PROCESS_LIMIT, guard_threshold


# Complete windows use one measured upper rate across both grids. Retain
# the separate conductor caps for the qualified finite-bus families.
CONDUCTOR_LIMITS = {1:63, 2:58, 3:63, 4:128, 5:128}
BYTES_PER_UNKNOWN = 2179


def unknown_limit(levels, physical):
    return (guard_threshold(PROCESS_LIMIT) - 1) // BYTES_PER_UNKNOWN


def outside(wires, unknowns=None, physical=False):
    levels = len({layer for layer, _, _ in wires})
    if levels not in CONDUCTOR_LIMITS:
        return 'occupied layers'
    if len(wires) > CONDUCTOR_LIMITS[levels]:
        return 'conductors'
    if unknowns is not None and unknowns > unknown_limit(levels, physical):
        return 'grid unknowns'
    return None


@dataclass(frozen=True)
class Run:
    layer: str
    low: float
    high: float
    net: str

    @property
    def wire(self):
        return self.layer, self.low, self.high


def windows(runs, cutoffs):
    return [tuple(j for j, other in enumerate(runs)
                  if max(0, own.low-other.high, other.low-own.high)
                  <= min(cutoffs[own.layer], cutoffs[other.layer])) for own in runs]


def components(neighbors):
    """A reciprocal interaction cannot straddle two ownership rules."""
    remaining = set(range(len(neighbors)))
    while remaining:
        pending = [min(remaining)]
        group = set()
        while pending:
            i = pending.pop()
            if i in remaining:
                remaining.remove(i)
                group.add(i)
                pending.extend(neighbors[i])
        yield sorted(group)


@dataclass(frozen=True)
class Stretch:
    axis: int
    lo: float
    hi: float
    owner: Run

    @property
    def name(self):
        r = self.owner
        return f'{r.net}/{r.layer} {"xy"[self.axis]}[{self.lo:g},{self.hi:g}] across[{r.low:g},{r.high:g}]'

    @property
    def rect(self):
        r = self.owner
        if self.axis == 0:
            return self.lo, r.low, self.hi, r.high
        return r.low, self.lo, r.high, self.hi


def intersects(a, b):
    return all(max(a[i], b[i]) < min(a[i+2], b[i+2]) for i in (0,1))


class Ownership:
    def __init__(self):
        self.sections = defaultdict(list)

    def add(self, stretch):
        others = self.sections[stretch.owner.layer, stretch.owner.net]
        if any(intersects(stretch.rect, other.rect) for other in others):
            raise ValueError(f'Duplicate stretch ownership: {stretch.name}')
        others.append(stretch)

    def overlaps(self, shape):
        return [s.rect for s in self.sections[shape.layer,shape.net] if intersects(s.rect,shape.rect)]

    def owns_edge(self, edge, mid, interval):
        return any(s.axis == edge.axis and s.lo < mid < s.hi and
                   interval == (s.owner.low, s.owner.high)
                   for s in self.sections[edge.layer,edge.net])


def strips(shapes, order, device_regions, cutoffs, device_poly=(), retained=None):
    """Partition by physical edges. A long wire needs two continuous opposing sides."""
    grouped = grouped_geometry(shapes, order, device_regions)
    boundaries = defaultdict(list)
    for layer, items in grouped.items():
        for e in edges(items):
            boundaries[layer,e.net,e.axis,e.coordinate,e.normal].append((e.low,e.high))
    for axis in (0, 1):
        points = sorted({v for layer in grouped.values() for s in layer
                         for v in (s.rect[axis], s.rect[axis+2])} |
                        {v for r in device_regions for v in (r[axis],r[axis+2])} |
                        {v for r in device_poly for v in (r[axis],r[axis+2])})
        for lo, hi in zip(points, points[1:]):
            mid = (lo+hi)/2
            runs = [Run(layer, a, b, n) for layer, items in grouped.items()
                    for a,b,n in _crossings(items, axis, mid)]
            neighbors = windows(runs, cutoffs)
            def parallel(r):
                if any(box[axis] < mid < box[axis+2] and
                       max(box[1-axis],r.low) < min(box[3-axis],r.high) for box in (
                           (*device_regions,*device_poly) if r.layer == 'poly' else device_regions)):
                    return False
                sides = [next(((a,b) for a,b in boundaries[r.layer,r.net,axis,c,n]
                               if a < mid < b), None) for c,n in ((r.low,-1),(r.high,1))]
                return all(sides) and min(b for a,b in sides)-max(a for a,b in sides) > r.high-r.low
            for group in components(neighbors):
                parallel_indices = [i for i in group if parallel(runs[i])]
                if len(parallel_indices) == len(group):
                    yield [(Stretch(axis,lo,hi,runs[i]), tuple(runs[j] for j in neighbors[i]))
                           for i in group]
                elif retained is not None:
                    retained.extend(Stretch(axis, lo, hi, runs[i]).name for i in parallel_indices)


@dataclass
class Flux:
    total: float
    substrate: float
    mutual: dict


def assemble(rows, substrate, emit):
    """Check owner excitation columns before merging any physical terminals by net."""
    exempt = 0
    worst = None
    for stretch, flux in rows.items():
        owner = stretch.owner
        length = (stretch.hi-stretch.lo)*1e-9
        def check(value, target):
            if not math.isfinite(value) or value < 0:
                raise ValueError(f'{stretch.name}: invalid or negative capacitance {owner.net}/{target}: {value}')
        check(flux.substrate, substrate)
        emit(owner.net, substrate, flux.substrate*length)
        for neighbor, value in flux.mutual.items():
            check(value, neighbor.net)
            other = Stretch(stretch.axis, stretch.lo, stretch.hi, neighbor)
            reverse = rows[other].mutual[owner]
            if (owner.layer,owner.low,owner.high) >= (neighbor.layer,neighbor.low,neighbor.high):
                continue
            check(reverse, neighbor.net)
            mean = (value+reverse)/2
            if mean < .01*min(flux.total, rows[other].total):
                exempt += 1
            else:
                error = abs(value-reverse)/mean
                if error > .10:
                    raise ValueError(f'{stretch.name} and {other.name}: asymmetric mutual '
                                     f'{owner.net}/{neighbor.net}: {value}, {reverse} ({error:.3%} of mean)')
                if worst is None or error > worst['relative']:
                    worst = dict(section=stretch.name, other=other.name, relative=error)
            emit(owner.net,neighbor.net,mean*length)
    return exempt, worst
