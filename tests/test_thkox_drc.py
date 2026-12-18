# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent dimensions and rule-input checks for the hand-drawn IO coupons."""
from collections import defaultdict
from fractions import Fraction
from functools import lru_cache
from math import gcd, isqrt
from random import Random
import unittest
from unittest.mock import patch

from generators.klayout import release


# Reference geometry. Vertices are integer DBU. Split each original boundary
# at all crossings and classify each open interval by the winding number.
# Fraction is used only for points between grid vertices.
@lru_cache(maxsize=4096)
def filled_edges(loop):
    """Cancel retraced intervals, including a return split across several edges."""
    segments = [(a, b) for a, b in zip(loop, loop[1:] + loop[:1]) if a != b]
    counts = defaultdict(int)
    for a, b in segments:
        # Split only at collinear vertices, preserving integral endpoints.
        stops = sorted({p for p in loop if on_edge(p, a, b)})
        for lo, hi in zip(stops, stops[1:]):
            counts[lo, hi] += 1 if a < b else -1
    return tuple((lo, hi) if n > 0 else (hi, lo) for (lo, hi), n in counts.items() for _ in range(abs(n)))


def edges(loop):
    return filled_edges(tuple(loop))


def area2(loop):
    return sum(p[0]*q[1]-p[1]*q[0] for p, q in edges(loop))


def orient(a, b, p):
    return (b[0]-a[0])*(p[1]-a[1]) - (b[1]-a[1])*(p[0]-a[0])


def on_edge(p, a, b):
    return (orient(a, b, p) == 0 and all(min(x, y) <= z <= max(x, y) for x, y, z in zip(a, b, p)))


def location(p, loop):
    winding = 0
    for a, b in edges(loop):
        if on_edge(p, a, b):
            return 0
        if a[1] <= p[1] < b[1] and orient(a, b, p) > 0:
            winding += 1
        if b[1] <= p[1] < a[1] and orient(a, b, p) < 0:
            winding -= 1
    return 1 if winding else -1


def cuts(a, b, other):
    """Parameters on AB where another boundary crosses or coincides."""
    axis = int(a[0] == b[0])
    for c, d in edges(other):
        s, t = orient(c, d, a), orient(c, d, b)
        if s != t:
            if s*t <= 0 and orient(a, b, c)*orient(a, b, d) <= 0:
                yield Fraction(s, s-t)
        elif s == 0:
            for p in (c, d):
                if on_edge(p, a, b):
                    yield Fraction(p[axis]-a[axis], b[axis]-a[axis])


def boundary_intervals(subject, other):
    for a, b in edges(subject):
        stops = sorted({0, 1, *cuts(a, b, subject), *cuts(a, b, other)})
        for lo, hi in zip(stops, stops[1:]):
            t = Fraction(lo+hi, 2)
            yield a, b, tuple(x+t*(y-x) for x, y in zip(a, b))


def boundary_locations(subject, other):
    return (location(mid, other) for _, _, mid in boundary_intervals(subject, other))


def adjacent_faces(a, b, mid, loops):
    # Step along either normal, stopping before the next boundary crossing.
    for sign in (-1, 1):
        dx, dy = sign*(a[1]-b[1]), sign*(b[0]-a[0])
        tip = mid[0]+dx, mid[1]+dy
        crossings = (c for loop in loops for c in cuts(mid, tip, loop) if c > 0)
        step = min(crossings, default=1) * Fraction(1, 2)
        yield mid[0]+step*dx, mid[1]+step*dy


def positive_overlap(a, b):
    # After cancelling retraced intervals, every remaining edge separates
    # faces with different winding counts. Their signed areas may sum to zero.
    if not edges(a) or not edges(b):
        return False
    for p, q, mid in boundary_intervals(a, b):
        where = location(mid, b)
        if where > 0:
            return True
        if where == 0 and any(location(face, a) > 0 and location(face, b) > 0
                              for face in adjacent_faces(p, q, mid, (a, b))):
            return True
    return 1 in boundary_locations(b, a)


def contact(a, b):
    if not edges(a) or not edges(b):
        return False
    return (any(next(cuts(p, q, b), None) is not None for p, q in edges(a))
            or any(location(p, other) >= 0 for one, other in ((a, b), (b, a)) for p, _ in edges(one)))


def contained(subject, container):
    if not edges(subject):
        return True
    if not edges(container) or -1 in boundary_locations(subject, container):
        return False
    # A hole can be entirely inside the subject. Probe the open faces on
    # both sides of each container edge, including a retraced GDS cut line.
    # The first crossing along the normal bounds a step within the same face.
    for a, b, mid in boundary_intervals(container, subject):
        if location(mid, subject) < 0:
            continue
        if any(location(face, subject) > 0 and location(face, container) < 0
               for face in adjacent_faces(a, b, mid, (subject, container))):
            return False
    return True


def short_gap(a, b, limit):
    if not edges(a) or not edges(b):
        return False
    if contact(a, b):
        return True

    def point_near_edge(p, u, v):
        dx, dy = v[0]-u[0], v[1]-u[1]
        norm = dx*dx + dy*dy
        t = min(1, max(0, Fraction((p[0]-u[0])*dx + (p[1]-u[1])*dy, norm)))
        return (p[0]-u[0]-t*dx)**2 + (p[1]-u[1]-t*dy)**2 < limit**2
    return any(point_near_edge(p, u, v) for one, other in ((a, b), (b, a))
               for p, _ in edges(one) for u, v in edges(other))


def rectangle(left, bottom, right, top):
    return [(left, bottom), (right, bottom), (right, top), (left, top)]


# Coupon coordinates below use 0.5 nm DBU. All drawn vertices are on the
# five-DBU manufacturing grid. The native adapter writes these very polygons.
def dbu_points(nm_points):
    points = [(2*x, 2*y) for x, y in nm_points]
    assert all(x % 5 == y % 5 == 0 for x, y in points)
    return [(int(x), int(y)) for x, y in points]


def nominal(well='pwell', extended=False):
    from checks.drc.thkox import device
    shapes = []
    device(lambda layer, *box: shapes.append((layer, dbu_points(rectangle(*box)))), well=well)
    marker = dbu_points(rectangle(-10, -10, 700 if extended else 190, 1010))
    shapes.append(('thkox', marker))
    return shapes, marker


def slanted_core_cases():
    """Oxide-free gate tips. The pinned thin-oxide deck accepts the small bevel."""
    random = Random(0x45C0)
    for i in range(33):
        well = 'nwell' if i % 2 else 'pwell'
        device, _ = nominal(well)
        shapes = [(layer, polygon) for layer, polygon in device if layer != 'thkox']
        reach, rise = (50, 5) if i == 0 else (random.randrange(16, 33)*2.5, random.choice((2.5, 5)))
        for shift in (0, -2.5, 2.5):
            top = 1000 + shift
            marker = dbu_points([(-20, -20), (300, -20), (300, top-rise),
                                 (180+reach-5, top-rise), (180-reach, top+rise), (-20, top+rise)])
            # At zero shift these five tips also produced coverage markers in
            # the frozen native deck. Keep its slanted-edge decisions.
            refused = shift < 0 or (shift == 0 and (reach, rise) in ((40, 5), (42.5, 5), (47.5, 5)))
            expected = {'PRJ.VT.1'} if refused else set()
            yield f'core-bevel-{i:02d}-{int(2*shift)}', shapes + [('vtg', marker)], expected


def bevel(left, right):
    # Retain the well and tap on the left, changing only the far upper edge.
    return (dbu_points([(-800, -1000), (1100, -1000)]) +
            [(2200, right[1]), right, left, (left[0], 4200), (-1600, 4200)])


def untapped_opposite_well_rules():
    """Active crossing into an untapped opposite well also violates both well boundaries."""
    return {'ACTIVE.3', 'ACTIVE.4', 'PRJ.WELL.TAP.2'} if release.kit_version() >= (6, 0) else set()


def drawing_verdicts():
    return {
        'absolute-mag-case': {'PRJ.THKOX.7'}, 'absolute-angle-case': {'PRJ.THKOX.7'},
        'raw-near-case': {'PRJ.THKOX.7'}, 'import-near-case': {'PRJ.THKOX.7'},
        'offgrid-array': {'PRJ.THKOX.7'}, 'inexact-path': {'PRJ.THKOX.7'},
        'mirrored': set(), 'quarter-turn': set(), 'on-grid-array': set(),
        'exact-path': set(), 'exact-path-short': {'PRJ.THKOX.2'}, 'diagonal-exact': set(),
        'distant-peer': set(), 'unrelated-purpose': set(), 'drawing-text': {'PRJ.THKOX.7'},
        'round-end': {'PRJ.THKOX.7', 'GRID.1'}, 'absolute-width': {'PRJ.THKOX.7'},
        'absolute-width-scaled': {'PRJ.THKOX.7'}, 'relative-width-scaled': set(),
        'abs-point-touch': {'PRJ.THKOX.7', 'GRID.1'}, 'abs-point-clear': {'GRID.1'},
        'flush-scaled-path': set(), 'flush-scaled-box': set(),
        'point-square-path': {'PRJ.THKOX.7'}, 'point-square-box': set(),
        'point-square-path-short': {'PRJ.THKOX.7'}, 'point-square-box-short': {'PRJ.THKOX.2'},
        'nested-array-touch': {'PRJ.THKOX.7'}, 'nested-array-clear': set(),
        'composed-angle': {'PRJ.THKOX.7'}, 'mirror-raw': {'PRJ.THKOX.7'},
        'well-chain': {'PRJ.THKOX.7'}, 'active-chain': {'PRJ.THKOX.7'} | untapped_opposite_well_rules(),
        'margin-touch': {'PRJ.THKOX.7'},
        'margin-clear': {'PRJ.THKOX.5'}, 'refused-shape': {'PRJ.THKOX.7'},
        **{'scaled-'+layer: {'PRJ.THKOX.7'} for layer in
           ('thkox', 'vtg', 'vth', 'poly', 'active', 'nwell', 'pwell', 'nimplant', 'pimplant')},
    }


def review_cases():
    from checks.lvs.devices.slanted_fixtures import LOST_OVERLAP
    nominal_gate = dbu_points(rectangle(0, 0, 180, 1000))
    shapes, marker = nominal()
    intruder = dbu_points([(180+x, 1000+y) for x, y in [(-50, 5), (45, -5), (145, 95), (50, 105)]])
    assert positive_overlap(nominal_gate, intruder)
    yield 'clip-gate', shapes + [('vtg', intruder)], {'PRJ.VT.1'}
    notch = dbu_points([(430, 1005), (525, 995), (580, 995), (580, 1100), (430, 1100)])
    for well, channel, body in [('pwell', 'nimplant', 'pimplant'), ('nwell', 'pimplant', 'nimplant')]:
        shapes, _ = nominal(well)
        active = next(p for layer, p in shapes if layer == 'active')
        assert positive_overlap(active, notch)
        shapes = [(layer, p) for layer, p in shapes if layer != channel]
        remainder = dbu_points([(-400, -100), (580, -100), (580, 995),
                                (525, 995), (430, 1005), (430, 1100), (-400, 1100)])
        yield 'notch-'+well, shapes+[(channel, remainder), (body, notch)], {'PRJ.VT.1'}
        shapes, marker = nominal(well, extended=True)
        boundary = bevel(*dbu_points([(650, 1015), (745, 1005)]))
        assert not contained(marker, boundary)
        yield 'bevel-'+well, [(l, boundary if l == well else p) for l, p in shapes], {'PRJ.THKOX.5'}
    shapes, marker = nominal(extended=True)
    island = dbu_points([(775, 935), (625, 1085), (775, 1235), (925, 1085)])
    assert contact(marker, island) and not positive_overlap(marker, island)
    yield 'touch-tap', shapes + [('active', island), ('pimplant', dbu_points(rectangle(600, 900, 975, 1300)))], {'PRJ.THKOX.4'}
    shapes, marker = nominal()
    pair = [(layer, [(385+x, 2045+y) for x, y in loop]) for layer, loop in zip(('vth', 'vtg'), LOST_OVERLAP)]
    assert short_gap(marker, pair[1][1], 40)
    yield 'peer-pair', shapes+pair, {'PRJ.THKOX.2', 'PRJ.VTH.1', 'PRJ.VTH.2'}
    for shift in (0, 2.5):
        tip = dbu_points([(x+shift, y+shift) for x, y in [(202.5, 1022.5), (277.5, 1102.5), (352.5, 1162.5)]])
        close = short_gap(marker, tip, 40)
        assert close == (shift == 0)
        yield 'tip-'+('near' if close else 'far'), shapes+[('vtg', tip)], {'PRJ.THKOX.2'} if close else set()


def raw_gate_cases():
    # Both rectangles use perpendicular directions (20,-1) and (1,20),
    # in manufacturing-grid units. A horizontal one-step shift of active
    # changes the rightmost gate vertex by just 1/401 of a grid step.
    def rotated(x, y, width, height):
        return [(5*(x+20*u+v), 5*(y-u+20*v)) for u, v in rectangle(0, 0, width, height)]
    poly = rotated(0, -40, 3, 27)
    marker = dbu_points(rectangle(-10, -25, 215, 1025))
    peer = dbu_points(rectangle(205, 940, 315, 1040))
    for index, shift in enumerate((-1, 0, 1)):
        shapes, _ = nominal()
        active = rotated(-118+shift, 6, 16, 20)
        original_active = next(p for l, p in shapes if l == 'active')
        modified = []
        for layer, polygon in shapes:
            if layer == 'poly':
                polygon = poly
            elif layer == 'thkox':
                polygon = marker
            elif layer == 'active' and polygon == original_active:
                polygon = active
            elif layer in ('contact', 'metal1') and 2200 <= polygon[0][1] <= 2400:
                polygon = [(x+100, y) for x, y in polygon]
            modified.append((layer, polygon))
        # Intersect the two parallel pairs of boundary lines exactly.
        gate = []
        for corner, top in ((0, False), (1, False), (1, True), (0, True)):
            x, y = poly[corner]
            ax, ay = active[3 if top else 0]
            t = Fraction((ax-x)+20*(ay-y), 401)
            gate.append((x+t, y+20*t))
        right = max(x for x, y in gate)
        assert right == 410+Fraction(5*shift, 401)
        margin = marker[1][0] - right
        # The existing field-poly rule uses a snapped difference. At these
        # off-grid crossings it leaves a sub-DBU gap at one end of the gate.
        # Include its spacing category in both arrays, as on the original deck.
        base = {'POLY.5'} if right.denominator != 1 else set()
        yield f'raw-enclosure-{index}', modified, base | ({'PRJ.THKOX.3'} if margin < 20 else set())
        rules = {'PRJ.VT.1'} if positive_overlap(gate, peer) else {'PRJ.THKOX.2'}
        yield f'raw-exclusion-{index}', modified+[('vtg', peer)], base | rules
    # One connected gate and one fully covered source/drain island can each
    # be assembled from two drawings meeting along a slanted internal seam.
    shapes, _ = nominal()
    for layer in ('active', 'nimplant'):
        idx = next(i for i, (name, _) in enumerate(shapes) if name == layer)
        a, b, c, d = shapes.pop(idx)[1]
        shapes.extend([(layer, [a, b, c]), (layer, [c, d, a])])
    yield 'joined-active-and-implant', shapes, set()


def well_and_contour_cases():
    for well in ('pwell', 'nwell'):
        shapes, marker = nominal(well, extended=True)
        outer = next(p for layer, p in shapes if layer == well)
        other = [(layer, p) for layer, p in shapes if layer != well]
        a, b, c, d = outer
        # The first diagonal crosses diffusion and gate. The second clips
        # only the extended marker; no individual drawing contains it.
        lo, hi = (b[0], 600), (0, c[1])
        gate = dbu_points(rectangle(0, 0, 180, 1000))
        for label, halves in [('gate', ([a, b, c], [c, d, a])), ('overhang', ([a, b, lo, hi, d], [lo, c, hi]))]:
            assert sum(abs(area2(h)) for h in halves) == abs(area2(outer))
            assert not positive_overlap(*halves)
            assert not any(contained(marker, h) for h in halves)
            assert any(contained(gate, h) for h in halves) == (label == 'overhang')
            yield f'well-seam-{label}-{well}', other+[(well, p) for p in halves], set()
        cut = dbu_points([(1100, 800), (630, 800), (580, 750), (550, 820), (630, 800), (1100, 800)])
        hole = [a, b, *cut, c, d]
        assert all(side >= 0 for side in boundary_locations(marker, hole))
        assert not contained(marker, hole)
        yield 'well-hole-'+well, other+[(well, hole)], {'PRJ.THKOX.5', 'WELL.3'}
    shapes, marker = nominal()
    spur = dbu_points([(300, 400), (500, 400), (500, 600), (300, 600), (300, 500), (100, 500), (300, 500)])
    gate = dbu_points(rectangle(0, 0, 180, 1000))
    assert not positive_overlap(gate, spur) and not short_gap(marker, spur, 40)
    yield 'retraced-peer', shapes+[('vtg', spur)], set()
    repeated = marker + marker[:1]
    yield 'repeated-vertex', [(l, repeated if l == 'thkox' else p) for l, p in shapes], set()
    collapsed = dbu_points([(5, 5), (20, 20), (35, 35)])
    assert not positive_overlap(marker, collapsed) and not short_gap(marker, collapsed, 40)
    yield 'collapsed-exclusion', shapes+[('vtg', collapsed)], set()


def implant_cases():
    rng = Random(31906)
    crossing_rules = untapped_opposite_well_rules()
    for i, (dx, dy) in enumerate(rng.sample([(5*x, 5*y) for x in range(14, 23) for y in range(12, 21)], 72)):
        well = 'nwell' if i % 2 else 'pwell'
        channel, wrong = ('pimplant', 'nimplant') if well == 'nwell' else ('nimplant', 'pimplant')
        for step in (-1, 0, 1):
            shapes, _ = nominal(well)
            active = next(p for layer, p in shapes if layer == 'active')
            x, y = active[2]
            u, v = (x-dx, y+dy+5*step), (x+dx, y-dy+5*step)
            # The original channel implant remains intact. The control
            # still has an implant/implant overlap outside the active island.
            triangle = [u, v, (x+dy, y+dx+5*step)]
            # Both the undersized opposite well and the acute implant tips
            # carry their native rules independently of the threshold marker.
            opposite = 'pwell' if well == 'nwell' else 'nwell'
            overlap = {'PRJ.VT.1'} if positive_overlap(active, triangle) else set()
            well_rules = {'WELL.1', 'WELL.4'}
            # Only a positive-area crossing puts active in the untapped opposite well.
            if overlap:
                well_rules.update(crossing_rules)
            for family, layer, rules in (('overlay', wrong, {'IMPLANT.3', 'IMPLANT.5'}),
                                         ('oppositewell', opposite, well_rules)):
                yield f'{family}-{i:02d}-{step+1}', shapes+[(layer, triangle)], overlap | rules
            # No opposite implant near the drain. Truncate the channel at a
            # slanted line through the same corner, leaving its contact clear.
            base = next(p for layer, p in shapes if layer == channel)
            a, b, c, d = base
            coverage = [a, b, (b[0], v[1]), v, u, (u[0], d[1]), d]
            rules = set() if contained(active, coverage) else {'PRJ.VT.1', 'PRJ.IMPLANT.1'}
            yield f'coverage-{i:02d}-{step+1}', [(l, coverage if l == channel else p) for l, p in shapes], rules


def seeded_cases():
    rng = Random(450319)
    gate = dbu_points(rectangle(0, 0, 180, 1000))
    slopes = rng.sample([(5*x, 5*y) for x in range(9, 17) for y in range(8, 20)], 72)
    shallow = rng.sample([(5*x, 5*y) for x in range(18, 33) for y in range(1, 6)], 72)
    for sample, ((dx, dy), (other_dx, other_dy)) in enumerate(zip(slopes, shallow, strict=True)):
        # Translating an endpoint by one grid step changes the intersection
        # at the corner by a fraction of that step.
        a, b = rng.choice([(3, 4), (5, 12), (7, 24), (8, 15)]) if sample % 2 == 0 else (
            rng.randint(2, 16), rng.randint(2, 18))
        divisor = gcd(a, b)
        a, b = a//divisor, b//divisor
        well = 'pwell' if sample % 2 == 0 else 'nwell'
        body = 'pimplant' if well == 'pwell' else 'nimplant'
        # Independent dimensions also vary the length and angle of the
        # off-corner edges independently of the boundary perturbations.
        extension = 5*rng.randint(20, 52)
        lateral = 5*rng.randint(8, 28)
        ray = rng.choice([(5, 5), (3, 7), (7, 3), (6, 4), (4, 6)])
        reach = rng.randint(5, 12)
        for step in (-1, 0, 1):
            label = f'{sample:02d}-{step+1}'
            shapes, _ = nominal(well)
            if sample % 4 >= 2:
                # Fill the drain implant notch with the opposite polarity.
                channel = 'nimplant' if well == 'pwell' else 'pimplant'
                idx = next(i for i, (layer, _) in enumerate(shapes) if layer == channel)
                lower_left, lower_right, upper_right, upper_left = shapes.pop(idx)[1]
                # Leave a full-width horizontal ledge beyond the slanted end.
                lower_right = (1350, lower_right[1])
                upper_right = (1350, upper_right[1])
                left = (960-other_dx, 2000+other_dy)
                right = (960+other_dx+5*step, 2000-other_dy)
                end = (upper_right[0], right[1])
                top = (left[0], upper_right[1])
                notch = [left, right, end, upper_right, top]
                shapes.extend([(channel, [lower_left, lower_right, end, right, left, top, upper_left]),
                               (body, notch)])
                active = next(p for layer, p in shapes if layer == 'active')
                rules = {'PRJ.VT.1'} if positive_overlap(active, notch) else set()
            else:
                if sample % 3:
                    # An X perturbation on a shallow slope moves the crossing
                    # by less than one DBU.
                    u, v = (360+other_dx+5*step, 2000-other_dy), (360-other_dx, 2000+other_dy)
                else:
                    u, v = (360+dx, 2000-dy), (360-dx, 2000+dy+5*step)
                peer = [u, v, (v[0]+extension, v[1]+lateral), (u[0]+extension, u[1]+lateral)]
                shapes.append(('vtg', peer))
                rules = {'PRJ.VT.1'} if positive_overlap(gate, peer) else {'PRJ.THKOX.2'}
            yield 'overlap-'+label, shapes, rules
            shapes, marker = nominal(well, extended=True)
            sx, sy = dx+85, dy+85
            u, v = (1400+sx, 2020-sy), (1400-sx, 2020+sy+5*step)
            # A perpendicular pair of sides keeps the foreign active legal.
            ex, ey = v[1]-u[1], u[0]-v[0]
            island = [u, v, (v[0]+ex, v[1]+ey), (u[0]+ex, u[1]+ey)]
            shapes += [('active', island), (body, dbu_points(rectangle(600, 900, 1000, 1320)))]
            yield 'contact-'+label, shapes, {'PRJ.THKOX.4'} if contact(marker, island) else set()
            shapes, marker = nominal(well, extended=True)
            if sample % 2 == 0:
                boundary = bevel((1400-other_dx, 2020+other_dy), (1400+other_dx+5*step, 2020-other_dy))
                boundary[2] = (2200, 1900-lateral)
            else:
                # All four marker corners are in the well. A concave notch
                # can nevertheless cross the middle of the top marker edge.
                boundary = dbu_points(rectangle(-800, -1000, 1100, 2100))
                boundary[3:3] = [(1540+other_dx, 4200), (1380, 2020+5*step),
                                 (1100, 2020+5*step), (1080, 2300+other_dy+extension), (1080, 4200)]
            rules = set() if contained(marker, boundary) else {'PRJ.THKOX.5'}
            yield 'containment-'+label, [(l, boundary if l == well else p) for l, p in shapes], rules
            shapes, marker = nominal(well)
            if sample % 3 == 1:
                # The closest point is a sharp tip. Vary diagonal approaches
                # to the corner and vertical approaches to the marker edge.
                rx, ry = ray
                if step < 0:
                    tx, ty = 380+5*rx, 2020+5*ry
                elif step > 0:
                    tx, ty = 380+5*(rx+1), 2020+5*(ry+1)
                else:
                    tx, ty = 380-lateral, 2060
                tip = [(tx, ty), (tx+5*(reach*rx-1), ty+5*(reach*ry+1)), (tx+5*(2*reach*rx+1), ty+5*(2*reach*ry-2))]
            else:
                # In manufacturing-grid units the supporting line has equation
                # b*x + a*y = c, relative to the upper-right oxide corner.
                # Coprime normals give on-grid endpoints on either side of the
                # perpendicular foot. Pythagorean normals also test exact equality.
                c = isqrt(64*(a*a+b*b)) + step
                x = next(i for i in range(a) if (c-b*i) % a == 0)
                y = (c-b*x)//a
                arm = 2 + abs(y)//b
                tip = [(380+5*px, 2020+5*py) for px, py in [(x+a*arm, y-b*arm), (x-a*arm, y+b*arm), (x+20, y+20)]]
                tip[-1] = (tip[-1][0]+extension, tip[-1][1]+lateral)
            rules = {'PRJ.THKOX.2'} if short_gap(marker, tip, 40) else set()
            yield 'distance-'+label, shapes+[('vtg', tip)], rules


class ExactReferenceTests(unittest.TestCase):
    def test_boundary_topology(self):
        square = rectangle(0, 0, 40, 40)
        for peer, overlap, touches, inside, near in (
            (square[::-1], True, True, True, True), (rectangle(10, 10, 20, 20), True, True, True, True),
            ([(20, 60), (60, 20), (80, 70)], False, True, False, True),
            ([(20, 60), (60, 19), (80, 70)], True, True, False, True),
            (rectangle(80, 0, 90, 10), False, False, False, False),
            (rectangle(79, 0, 90, 10), False, False, False, True)):
            self.assertEqual((positive_overlap(peer, square), contact(peer, square),
                              contained(peer, square), short_gap(peer, square, 40)), (overlap, touches, inside, near))
        notch = [(0, 0), (50, 0), (50, 50), (21, 50), (20, 39), (19, 50), (0, 50)]
        self.assertTrue(all(location(p, notch) >= 0 for p in square))
        self.assertFalse(contained(square, notch))

    def test_holes_and_degenerate_contours(self):
        square = rectangle(0, 0, 40, 40)
        repeated = square + square[:1]
        collapsed = [(1, 1), (4, 4), (7, 7)]
        for predicate in (positive_overlap, contact, lambda a, b: short_gap(a, b, 40)):
            self.assertTrue(predicate(square, repeated))
            self.assertFalse(predicate(square, collapsed))
            self.assertFalse(predicate(collapsed, square))
        self.assertTrue(contained(repeated, square))
        self.assertTrue(contained(square, repeated))
        self.assertTrue(contained(collapsed, square))
        self.assertFalse(contained(square, collapsed))
        self.assertEqual(len(list(well_and_contour_cases())), 9)

    def test_retraced_spur_has_no_filled_boundary(self):
        body = rectangle(300, 400, 500, 600)
        spur = body + [(300, 500), (100, 500), (190, 500), (300, 500)]
        marker = rectangle(-10, -10, 190, 1010)
        for loop in (spur, spur[::-1], spur[-3:]+spur[:-3]):
            self.assertEqual(location((180, 500), loop), -1)
            self.assertEqual(location((300, 500), loop), 0)
            self.assertFalse(positive_overlap(marker, loop))
            self.assertFalse(contact(loop, marker))
            self.assertFalse(short_gap(loop, marker, 20))
            self.assertTrue(contained(loop, body))

    def test_oppositely_wound_filled_squares(self):
        # The negative-extension path and its boundary have this same outline.
        outline = [(150, 600), (150, 650), (250, 650), (250, 700), (200, 700), (200, 600)]
        self.assertEqual(area2(outline), 0)
        squares = rectangle(150, 600, 200, 650), rectangle(200, 650, 250, 700)
        self.assertTrue(contact(*squares))
        self.assertFalse(positive_overlap(*squares))
        for square in squares:
            self.assertTrue(positive_overlap(outline, square))
            self.assertTrue(positive_overlap(square, outline))
            self.assertTrue(contact(outline, square))
            self.assertTrue(short_gap(outline, square, 40))
            self.assertTrue(contained(square, outline))
            self.assertFalse(contained(outline, square))
        self.assertFalse(positive_overlap(outline, rectangle(150, 650, 200, 700)))

    def test_implant_and_well_families_isolate_both_polarities(self):
        groups = defaultdict(list)
        for name, shapes, expected in implant_cases():
            family, _, step = name.split('-')
            well = shapes[0][0]
            groups[family, well, int(step)].append('PRJ.VT.1' in expected)
        self.assertEqual(set(key[0] for key in groups), {'overlay', 'coverage', 'oppositewell'})
        self.assertEqual(len(groups), 18)
        for (_, _, step), verdicts in groups.items():
            self.assertEqual(verdicts, [step == 0]*36)

    def test_opposite_well_markers_at_release_six(self):
        extra = {'ACTIVE.3', 'ACTIVE.4', 'PRJ.WELL.TAP.2'}
        for selected in ((5, 5), (6, 0)):
            with patch.object(release, 'kit_version', return_value=selected):
                crossing = extra if selected == (6, 0) else set()
                streams = drawing_verdicts()
                self.assertEqual(streams['active-chain'], {'PRJ.THKOX.7'} | crossing)
                self.assertEqual(streams['well-chain'], {'PRJ.THKOX.7'})
                for name, _, expected in implant_cases():
                    if not name.startswith('oppositewell-'):
                        self.assertTrue(expected.isdisjoint(extra), (selected, name))
                        continue
                    rules = {'WELL.1', 'WELL.4'}
                    if name.endswith('-0'):
                        rules.update({'PRJ.VT.1'} | crossing)
                    self.assertEqual(expected, rules, (selected, name))

    def test_stored_path_widths_at_release_six(self):
        from checks.drc.thkox import stored_path_rules
        from generators.klayout.generate import load_tech

        for selected in ((5, 5), (6, 0)):
            doc = load_tech(projection=release.Projection(selected=selected))
            for layer, width, rules in (
                    ('vtg', 140, set()), ('vtg', 142, {'GRID.1'}), ('vtg', 145, {'GRID.1'}),
                    ('thkox', 200, {'PRJ.THKOX.1'}), ('thkox', 300, {'PRJ.THKOX.1'}),
                    ('thkox', 398, {'GRID.1', 'PRJ.THKOX.1'}), ('thkox', 400, set())):
                with self.subTest(selected=selected, layer=layer, width=width):
                    self.assertEqual(stored_path_rules(doc, layer, width), rules if selected == (6, 0) else set())

    def test_seeded_reference_covers_both_verdicts(self):
        outcomes = defaultdict(dict)
        for name, shapes, expected in seeded_cases():
            predicate = name.split('-')[0]
            geometry = tuple((layer, tuple(polygon)) for layer, polygon in shapes)
            outcomes[predicate][geometry] = frozenset(expected)
            for _, polygon in shapes:
                self.assertNotEqual(area2(polygon), 0, name)
            self.assertTrue(all(x % 5 == y % 5 == 0 for _, loop in shapes for x, y in loop))
        self.assertEqual(set(outcomes), {'overlap', 'contact', 'containment', 'distance'})
        targets = dict(overlap='PRJ.VT.1', contact='PRJ.THKOX.4', containment='PRJ.THKOX.5', distance='PRJ.THKOX.2')
        for predicate, masks in outcomes.items():
            self.assertGreaterEqual(len(masks), 200, predicate)
            self.assertEqual({targets[predicate] in ids for ids in masks.values()}, {False, True})
        self.assertEqual(len(list(review_cases())), 9)
