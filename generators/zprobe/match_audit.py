# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Portable analog matching audit, calibrated against the ZPDK45 pair oracle.

A channel is the intersection of the caller's ``active`` and ``gate`` layers. The
roles file holds ``active`` and ``gate`` ([layer, datatype]), ``dbu_um`` and an
optional ``device_groups`` {"A": [...], "B": [...]} of cell names or
[x1, y1, x2, y2] boxes in um (channels are selected by centroid). The audit
reports the centroid separation dx = A - B and the first-order offset
gx*dx + gy*dy (mV/mm times um is uV). Three negative controls run on every
audit. ZPDK45 layer numbers appear only in the calibration helper.
"""
import argparse
from dataclasses import dataclass, field, replace
from fractions import Fraction
from itertools import combinations, islice
import math
import os
from pathlib import Path
import stat
import struct
import sys
from tempfile import TemporaryDirectory
import threading

from env.python_requirement import require_python

require_python()

from generators.zprobe.schema import validate_receipt
from tools.strict_io import atomic_write_file, canonical_json, parse_strict_json, safe_path

PROBE_SPEC = {"name": "match-audit", "domain": "analog", "schema_version": 1}
LIMIT_IDS = ["limit.checked-transistor-instances", "limit.analog-examples"]
CONSUMER_GATE = "v5.5 zprobe match-audit calibration proof"
EXIT_CODES = {"PASS": 0, "INCONCLUSIVE": 0, "FAIL": 1, "UNSUPPORTED": 2}
MAX_INPUT_BYTES = 1 << 28
MAX_CANDIDATES = 6
CALIBRATION_GRADIENT = (100.0, 0.0)
DBU_REL_TOL = 1e-12  # GDSII stores the unit as a 56-bit real; read-back noise is near 1e-16
_READ_LOCK = threading.Lock()


class _Refusal(Exception):
    def __init__(self, message, lever="Supply a layout and role map with channels in both groups"):
        super().__init__(message)
        self.lever = lever


class _EmptyChannels(_Refusal):
    """The active and gate roles form no channel at all."""


class _CliError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _CliError(message)


@dataclass(frozen=True)
class Channel:
    """Area-weighted centroid in um; turn is -1 for a vertical gate, 1 for a horizontal one, 0 if not determinable.

    shape is (polygon, (gate index, active index), origin) in the working frame, for the lazy gate-direction
    measurement; a channel built by translation has no shape.
    """
    area: Fraction
    x: Fraction
    y: Fraction
    turn: int
    shape: tuple = field(default=None, compare=False, repr=False)


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _exact(value):
    """Exact value of the decimal the user wrote (0.1 stays 1/10, not its binary neighbour)."""
    return Fraction(repr(value))


def _real(value):
    """Convert an exact value to float or refuse when it cannot be represented."""
    try:
        result = float(value)
    except OverflowError:
        raise _Refusal("A required metric is too large to represent",
                       "Declare a smaller gradient") from None
    if not math.isfinite(result):
        raise _Refusal("A required metric is too large to represent", "Declare a smaller gradient")
    return result


def _layer(value, label):
    if (type(value) is not list or len(value) != 2
            or any(type(v) is not int or not 0 <= v <= 65535 for v in value)):
        raise _Refusal(f"roles.{label}: expected [layer, datatype] integers in 0..65535")
    return tuple(value)


def _group(entries, label):
    if type(entries) is not list or not entries:
        raise _Refusal(f"roles.device_groups.{label}: expected a nonempty list")
    if all(type(e) is str and e for e in entries):
        return ("cells", set(entries))
    boxes = []
    for entry in entries:
        if type(entry) is not list or len(entry) != 4 or not all(map(_finite, entry)):
            raise _Refusal(f"roles.device_groups.{label}: use cell names or [x1, y1, x2, y2] boxes")
        x1, y1, x2, y2 = (Fraction(str(v)) for v in entry)
        boxes.append((min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)))
    return ("boxes", boxes)


def parse_roles(obj):
    """Validate a role map and return its normalized form."""
    required = {"active", "gate", "dbu_um"}
    if type(obj) is not dict or not required <= obj.keys() or obj.keys() - required - {"device_groups"}:
        raise _Refusal("roles: expected active, gate, dbu_um and optional device_groups",
                       "Provide exactly these role keys")
    dbu = obj["dbu_um"]
    if not _finite(dbu) or dbu <= 0:
        raise _Refusal("roles.dbu_um: expected a positive finite number")
    roles = {"active": _layer(obj["active"], "active"), "gate": _layer(obj["gate"], "gate"),
             "dbu": Fraction(str(dbu)), "groups": None}
    if roles["active"] == roles["gate"]:
        raise _Refusal("roles: active and gate must be different layers")
    if "device_groups" in obj:
        groups = obj["device_groups"]
        if type(groups) is not dict or groups.keys() != {"A", "B"}:
            raise _Refusal("roles.device_groups: expected exactly the keys A and B")
        parsed = {name: _group(groups[name], name) for name in "AB"}
        if parsed["A"][0] != parsed["B"][0]:
            raise _Refusal("roles.device_groups: A and B must both use cell names or both use boxes")
        if parsed["A"][0] == "cells" and parsed["A"][1] & parsed["B"][1]:
            raise _Refusal("roles.device_groups: A and B share a cell name")
        roles["groups"] = parsed
    return roles


def _regular_file(path):
    if ".." in Path(path).parts:
        raise ValueError("Parent-directory components are not accepted")
    path = safe_path(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_INPUT_BYTES:
        raise ValueError("Expected a regular file of bounded size")
    return path


def load_roles(path):
    return parse_roles(parse_strict_json(_regular_file(path).read_bytes(), "roles"))


def _lines(runs):
    """Set of (is_vertical, coordinate) of the axis-aligned segments, with None standing for any slanted one."""
    return {(e.p1.x == e.p2.x, e.p1.x if e.p1.x == e.p2.x else e.p1.y) if e.p1.x == e.p2.x or e.p1.y == e.p2.y
            else None for e in runs}


def _turn(polygon, layers):
    """Gate direction at one channel: -1 vertical, 1 horizontal, 0 unless it is a straight transistor channel.

    layers = (gate, active) near the channel. Only the channel and its interfaces are read, so nothing drawn
    outside the active area (a poly narrowing, a cutout of the diffusion) can change the answer. The source and
    drain of a straight gate are the channel-edge segments shared with active-only area: for a vertical gate they
    are vertical and lie on both the left and the right side of the channel's box and nowhere else (an opposing
    diffusion on each side, with or without poly overhang). Only these segments are classified: a poly-only run
    (a poly extension outside the active) may occupy another interval of the same side line and is ignored. A step
    in the diffusion outline leaves gate-only edges inside the box and changes nothing; a gate bent inside the
    active (L or Z) has source and drain segments elsewhere and is undetermined.
    """
    import klayout.db as db

    box, (gate, active) = polygon.bbox(), layers
    edges = db.Region(polygon).edges()
    drain = _lines((edges & (active - gate).edges()).each())
    for turn, vertical, low, high in ((-1, True, box.left, box.right), (1, False, box.bottom, box.top)):
        sides = {(vertical, low), (vertical, high)}
        if drain == sides:
            return turn
    return 0


def _index(region):
    """The polygons of a region in a spatial (R-tree) index."""
    import klayout.db as db

    shapes = db.Shapes()
    shapes.insert(region)
    return shapes


def _window(polygon, layers):
    """(gate, active) polygons of the indexed layers near the polygon's box grown by one DBU, by spatial query.

    The box only selects polygons: they are kept whole, because clipping would cut sloped edges at fractional
    coordinates and round their vertices.
    """
    import klayout.db as db

    box = polygon.bbox().enlarged(1, 1)
    return tuple(db.Region([s.polygon for s in index.each_touching(box)]) for index in layers)


def _oriented(channel):
    """The channel with its gate direction measured by the production classifier."""
    polygon, layers, _ = channel.shape
    return replace(channel, turn=_turn(polygon, _window(polygon, layers)))


def _rings(polygon, move=(0, 0)):
    """The hull and hole rings of a polygon as (x, y) points in DBU, translated by the exact vector move."""
    rings = [list(polygon.each_point_hull())] + [list(polygon.each_point_hole(i)) for i in range(polygon.holes())]
    return [[(p.x + move[0], p.y + move[1]) for p in points] for points in rings]


def _channel(polygon, dbu, layers, origin, move=(0, 0), turn=0):
    # Signed shoelace moments keep holes and fractional-DBU centroids exact; origin restores the working frame.
    # A nonzero move (exact DBU Fractions) measures the translated geometry itself, which has no integer polygon;
    # a pure translation keeps the gate direction, so the caller passes the source channel's measured turn.
    area2 = mx = my = 0
    for points in _rings(polygon, move):
        for a, b in zip(points, points[1:] + points[:1]):
            cross = a[0] * b[1] - b[0] * a[1]
            area2 += cross
            mx += (a[0] + b[0]) * cross
            my += (a[1] + b[1]) * cross
    if area2 == 0:
        return None
    return Channel(abs(Fraction(area2, 2)) * dbu**2, (Fraction(mx, 3 * area2) + origin[0]) * dbu,
                   (Fraction(my, 3 * area2) + origin[1]) * dbu, turn,
                   None if move != (0, 0) else (polygon, layers, origin))


def _exact_shapes(layout, cell, index):
    """Refuse a path the integer polygon conversion would reshape (odd width, round ends, slanted segments)."""
    iterator = cell.begin_shapes_rec(index)
    while not iterator.at_end():
        shape = iterator.shape()
        if shape.is_path():
            path = shape.path
            points = list(path.each_point())
            if (path.width % 2 or path.round or any(a.x != b.x and a.y != b.y for a, b in zip(points, points[1:]))):
                raise _Refusal("A path on the active or gate layer cannot be converted to the database grid exactly "
                               "(odd width, round ends or slanted segments)",
                               "Draw the shape as a polygon or box, or use a finer dbu_um with an even path width")
        iterator.next()


def _region(layout, cell, trans, layer):
    import klayout.db as db

    index = layout.find_layer(*layer)
    if index is None:
        return db.Region()
    _exact_shapes(layout, cell, index)
    return db.Region(cell.begin_shapes_rec(index), trans)


def _frame(layout, top, layers):
    """(origin, shift): the centre of the drawn extent and the transformation that moves it to (0, 0).

    All Booleans run in this frame. A layout that touches the signed 32-bit limits would otherwise make
    KLayout's Booleans fail or wrap, and Box.enlarged overflow; its extent is narrower than 2**31, so
    centred coordinates stay far from the limits. Centroids add the origin back in exact integers.
    """
    import klayout.db as db

    boxes = [top.bbox_per_layer(i) for i in (layout.find_layer(*l) for l in layers) if i is not None]
    boxes = [box for box in boxes if not box.empty()]
    if not boxes:
        return (0, 0), db.ICplxTrans()
    left, right = min(b.left for b in boxes), max(b.right for b in boxes)
    bottom, top_ = min(b.bottom for b in boxes), max(b.top for b in boxes)
    if right - left >= 1 << 31 or top_ - bottom >= 1 << 31:
        raise _Refusal("The active and gate geometry spans 2**31 database units or more: no interior "
                       "coordinate frame exists for the integer Booleans",
                       "Draw the audited devices closer together (less than 2**31 database units)")
    origin = ((left + right) // 2, (bottom + top_) // 2)
    return origin, db.ICplxTrans(db.Trans(-origin[0], -origin[1]))


def _holds(layout, index, layers):
    """True if the cell, with its whole hierarchy, draws on the active or gate layer."""
    cell = layout.cell(index)
    return any(i is not None and not cell.bbox_per_layer(i).empty() for i in (layout.find_layer(*l) for l in layers))


def _overlapping_instances(layout, top, layers, shift):
    """Refuse positive-area overlap between channel pieces that distinct placements contribute.

    Every cell's own shapes are one source (shapes drawn in one cell still merge), and every placement of a child,
    each array element on its own, adds that child's sources unmerged, so coincident placements stay countable at
    any depth. The active of every source under the gate of every source (itself included) forms the pieces of
    the channels. Two pieces that share area mean one channel was drawn twice, however the hierarchy splits it.
    Sources are merged only after the shift into the working frame, and candidate pairs come from a spatial query.
    """
    import klayout.db as db

    seen = {}

    def sources(cell):  # (active, gate) of the cell's own shapes and of every placement below, in its own frame
        if cell.cell_index() not in seen:
            drawn = tuple(db.Region() if i is None else db.Region(cell.shapes(i))
                          for i in (layout.find_layer(*l) for l in layers))
            found = [drawn]
            for instance in cell.each_inst():
                if _holds(layout, instance.cell_index, layers):
                    child = sources(layout.cell(instance.cell_index))
                    for step in instance.cell_inst.each_cplx_trans():
                        found += [(active.transformed(step), gate.transformed(step)) for active, gate in child]
            seen[cell.cell_index()] = found
        return seen[cell.cell_index()]

    found = [(active.transformed(shift).merged(), gate.transformed(shift).merged())
             for active, gate in sources(top) if not (active.is_empty() and gate.is_empty())]
    index, where = db.Shapes(), {}  # gate boxes by position: equal boxes are stored once
    for j, (_, gate) in enumerate(found):
        if not gate.bbox().empty():
            if gate.bbox() not in where:
                index.insert(gate.bbox())
            where.setdefault(gate.bbox(), []).append(j)
    pieces = [(active & found[j][1]).merged() for active, _ in found if not active.bbox().empty()
              for near in index.each_touching(active.bbox()) if active.bbox().overlaps(near.box)
              for j in where[near.box]]
    if _overlap(pieces):
        raise _Refusal("Selected cells share channel area (nested or overlapping instances)",
                       "Select disjoint cells so that each channel belongs to exactly one group")


def _check_transforms(layout, top, layers):
    """Refuse an instance of active or gate geometry that the integer flattening would round or wrap.

    Instances must be 90-degree rotations without magnification. The composed placement and the corners of
    the drawn shapes' bounding box are tracked from the top cell in exact integers and must stay inside the
    signed 32-bit database range, which KLayout's integer flattening would otherwise wrap silently.
    Instances whose hierarchy draws on neither layer cannot change a channel and are not examined.
    """
    import klayout.db as db

    low, high = -(1 << 31), (1 << 31) - 1
    refusal = _Refusal("A composed placement leaves the signed 32-bit database range: flattening would wrap it",
                       "Place the cells so that every composed coordinate fits in 32 bits (a finer dbu_um is not enough)")
    boxes = {}

    def walk(cell, at):  # at = (a, b, c, d, x, y): x' = a*x + b*y + x, y' = c*x + d*y + y
        a, b, c, d, x, y = at
        if cell.cell_index() not in boxes:
            own = db.Region()
            for found in (layout.find_layer(*l) for l in layers):
                own += db.Region() if found is None else db.Region(cell.shapes(found))
            box = own.bbox()
            boxes[cell.cell_index()] = None if box.empty() else (box.left, box.bottom, box.right, box.top)
        box = boxes[cell.cell_index()]
        points = [(0, 0)] + ([] if box is None else [(px, py) for px in box[::2] for py in box[1::2]])
        if not all(low <= v <= high for px, py in points for v in (a * px + b * py + x, c * px + d * py + y)):
            raise refusal
        for instance in cell.each_inst():
            if not _holds(layout, instance.cell_index, layers):
                continue
            for step in instance.cell_inst.each_cplx_trans():
                if step.is_mag() or not step.is_ortho():
                    raise _Refusal("Instances must use 90-degree rotations without magnification")
                o, linear = step * db.Point(0, 0), db.Trans(round(step.angle / 90) % 4, step.is_mirror(), 0, 0)
                (sa, sc), (sb, sd) = ((p.x, p.y) for p in (linear * db.Point(1, 0), linear * db.Point(0, 1)))
                walk(layout.cell(instance.cell_index),
                     (a * sa + b * sc, a * sb + b * sd, c * sa + d * sc, c * sb + d * sd,
                      a * o.x + b * o.y + x, c * o.x + d * o.y + y))

    walk(top, (1, 0, 0, 1, 0, 0))


def _records(data):
    """Yield (record type, data type, payload) of a strict GDSII stream: HEADER, BGNLIB ... ENDLIB, then only zeros.

    Anything else (OASIS, a truncated stream, an unframed or nonzero trailing byte) is refused, so the bytes
    scanned here are exactly a GDSII stream that KLayout then reads from the same snapshot. Zero bytes after
    ENDLIB are the standard GDSII block padding.
    """
    bad = _Refusal("The file is not a complete GDSII stream (OASIS, truncated or trailing bytes are not supported)",
                   "Provide a plain, complete GDSII stream")
    at, seen = 0, []
    while at + 4 <= len(data):
        size, kind, form = struct.unpack_from(">HBB", data, at)
        if size < 4 or at + size > len(data):
            raise bad
        seen.append((kind, form))
        if len(seen) <= 2 and seen != [(0, 2), (1, 2)][:len(seen)]:  # HEADER 0x0002, BGNLIB 0x0102
            raise bad
        yield kind, form, data[at + 4:at + size]
        at += size
        if kind == 4:  # ENDLIB
            if data[at:].strip(b"\0"):
                raise bad
            return
    raise bad


def _real8(load):
    """Exact value of a GDSII 8-byte real (excess-64 base-16 exponent, 56-bit mantissa), or None if too short."""
    if len(load) < 8:
        return None
    mantissa, exponent = int.from_bytes(load[1:8], "big"), (load[0] & 0x7F) - 64
    value = Fraction(mantissa, 1 << 56) * Fraction(16) ** exponent
    return -value if load[0] & 0x80 else value


def _unsafe_reference(element):
    """Reason KLayout's import would change a reference's geometry before the post-import guard sees it, or None."""
    if element.get("strans", 0) & 0x0006:
        return "Absolute angle or magnification (STRANS) is not supported: the importer ignores it"
    if element.get("mag", 1) != 1:
        return "Reference magnification is not exactly 1.0: the importer would round it"
    if "angle" in element and (element["angle"] is None or element["angle"] % 90 != 0):
        return "Reference ANGLE is not an exact multiple of 90 degrees: the importer would round it"
    if element["array"] and _array_off_grid(element):
        return "Array pitch is not a whole number of database units: the importer would round the placements"
    if element["array"] and _array_wraps(element):
        return "Array endpoints or element origins leave the signed 32-bit range: the importer would wrap the placements"
    return None


def _unsafe_references(data, layers):
    """(cell, reason) for cells holding a reference the importer would silently change.

    KLayout rounds an off-grid array pitch, a magnification near 1.0 and an angle near a multiple of 90, and ignores absolute angle and
    magnification flags, all while it reads the file, so none of it can be seen afterwards. The records are read
    directly. A reference counts only if the cell it places draws on the active or gate layer (directly or
    through its own references).
    """
    shapes, refs, name, element = {}, {}, None, {}
    for kind, _, load in _records(data):
        if kind == 6:
            name = load.rstrip(b"\0")
            shapes[name], refs[name] = set(), []
        elif kind in (8, 9, 45, 10, 11):
            element = {"array": kind == 11, "shape": kind in (8, 9, 45)}
        elif kind in (13, 14, 46):  # layer, datatype, boxtype
            # KLayout reads these identifiers as unsigned 16-bit values, like the role parser accepts them.
            element["layer" if kind == 13 else "type"] = struct.unpack(">H", load[:2])[0] if len(load) >= 2 else None
        elif kind == 26 and len(load) >= 2:
            element["strans"] = struct.unpack(">H", load[:2])[0]
        elif kind == 27:
            element["mag"] = _real8(load)
        elif kind == 28:
            element["angle"] = _real8(load)
        elif kind == 18:
            element["sname"] = load.rstrip(b"\0")
        elif kind == 19 and len(load) >= 4:
            element["grid"] = struct.unpack(">HH", load[:4])
        elif kind == 16 and len(load) % 4 == 0:
            element["xy"] = struct.unpack(f">{len(load) // 4}i", load)
        elif kind == 17 and name is not None:
            if element.get("shape"):
                shapes[name].add((element.get("layer"), element.get("type")))
            elif "sname" in element:
                refs[name].append((element["sname"], _unsafe_reference(element)))
            element = {}
    seen = {}

    def holds(cell, trail=()):
        if cell not in seen:
            seen[cell] = cell in trail or bool(shapes.get(cell, set()) & set(layers)) or any(
                holds(child, (*trail, cell)) for child, _ in refs.get(cell, ()))
        return seen[cell]

    return sorted((cell.decode("ascii", "replace"), why) for cell in refs
                  for child, why in refs[cell] if why and holds(child))


def _array_off_grid(element):
    (cols, rows), xy = element.get("grid", (0, 0)), element.get("xy", ())
    if not cols or not rows or len(xy) < 6:
        return False
    return any((xy[2 + i] - xy[i]) % cols or (xy[4 + i] - xy[i]) % rows for i in (0, 1))


def _array_wraps(element):
    """True if the importer's 32-bit arithmetic would wrap an array: an endpoint difference (done on 32-bit
    integers) or an element origin orig + i*col + j*row (the extremes are the four corner elements) is out of
    range. Exact integers from the raw record; the pitch is whole (checked first), so the divisions are exact.
    With every origin in range, the importer's expanded transforms are exact for the composed-range walk."""
    (cols, rows), xy = element.get("grid", (0, 0)), element.get("xy", ())
    if not cols or not rows or len(xy) < 6:
        return False
    low, high = -(1 << 31), (1 << 31) - 1
    col, row = [xy[2 + k] - xy[k] for k in (0, 1)], [xy[4 + k] - xy[k] for k in (0, 1)]
    return not all(low <= d <= high for d in col + row) or not all(
        low <= xy[k] + i * col[k] // cols + j * row[k] // rows <= high
        for k in (0, 1) for i in (0, cols - 1) for j in (0, rows - 1))


def _off_grid(edges):
    """True if two edges, at least one slanted, cross at a point that is not a whole number of DBU."""
    boxes = sorted(((min(a.x, b.x), max(a.x, b.x), min(a.y, b.y), max(a.y, b.y), a, b) for a, b in edges),
                   key=lambda e: e[:4])
    for i, (x1, x2, y1, y2, a, b) in enumerate(boxes):
        for cx1, cx2, cy1, cy2, c, d in boxes[i + 1:]:
            if cx1 > x2:
                break
            if cy2 < y1 or cy1 > y2 or (a.x == b.x or a.y == b.y) and (c.x == d.x or c.y == d.y):
                continue
            rx, ry, sx, sy = b.x - a.x, b.y - a.y, d.x - c.x, d.y - c.y
            det = rx * sy - ry * sx
            if det == 0:
                continue
            t, u = Fraction((c.x - a.x) * sy - (c.y - a.y) * sx, det), Fraction((c.x - a.x) * ry - (c.y - a.y) * rx, det)
            if 0 <= t <= 1 and 0 <= u <= 1 and ((a.x + t * rx).denominator != 1 or (a.y + t * ry).denominator != 1):
                return True
    return False


def _touching(region, seeds):
    """Raw polygons of region that are connected to seeds through shared area or edges, found one hop at a time."""
    found = region.interacting(seeds)
    while True:
        wider = region.interacting(found)
        if wider.count() == found.count():
            return found
        found = wider


def _snaps(on, over):
    """True if the integer Boolean of the two raw layers could move a vertex off its exact position.

    Result vertices are input vertices or edge crossings, so only a crossing that falls between grid
    points (needs a slanted edge) can change a measurement. The check reads the drawn polygons, not
    their merged union (merging rounds same-layer crossings before any edge could be compared). It covers
    every polygon chained to the other layer through same-layer contact.
    """
    import klayout.db as db

    on, over = on.dup(), over.dup()
    on.merged_semantics = over.merged_semantics = False
    close = db.Region()
    close.merged_semantics = False
    for polygon in (*_touching(on, over).each(), *_touching(over, on).each()):
        close.insert(polygon)
    slanted = db.Region()
    slanted.merged_semantics = False
    for polygon in close.each():
        if not polygon.is_rectilinear():
            slanted.insert(polygon)
    if slanted.is_empty():
        return False
    # An edge crossing needs polygons that touch, so only the neighbours of slanted polygons are compared.
    return _off_grid([(q.p1, q.p2) for p in close.interacting(slanted).each() for q in p.each_edge()])


def _channels(layout, cell, trans, active, gate, dbu, origin):
    on, over = _region(layout, cell, trans, active), _region(layout, cell, trans, gate)
    if _snaps(on, over):
        raise _Refusal("Active and gate edges cross between grid points: the integer Boolean would move the "
                       "channel boundary", "Move the crossing onto the database grid or use a finer dbu_um")
    merged, layers = (on & over).merged(), (_index(over), _index(on))
    channels = (_channel(p, dbu, layers, origin) for p in merged.each())
    return [c for c in channels if c is not None], merged, layers


def _hits(layout, cell, names, trans, found, layers):
    if cell.name in names:
        found.append((cell, trans))
        return
    for instance in cell.each_inst():
        child = layout.cell(instance.cell_index)
        for step in instance.cell_inst.each_cplx_trans():
            moved = trans * step
            if (moved.is_mag() or not moved.is_ortho()) and _holds(layout, instance.cell_index, layers):
                raise _Refusal("Instances must use 90-degree rotations without magnification")
            _hits(layout, child, names, moved, found, layers)


def _extract(layout, roles, gate=None):
    """Return ({"A": [...], "B": [...]} or None, all channels). Raise _Refusal for no data."""
    import klayout.db as db

    tops = layout.top_cells()
    if len(tops) != 1:
        raise _Refusal("GDS must have exactly one top cell")
    ghosts = sorted(cell.name for cell in layout.each_cell() if cell.is_ghost_cell())
    if ghosts:
        raise _Refusal(f"Referenced cells have no definition in the file: {ghosts[:5]}",
                       "Supply a GDS in which every referenced structure is defined")
    top, dbu, active = tops[0], roles["dbu"], roles["active"]
    gate = gate or roles["gate"]
    _check_transforms(layout, top, (active, gate))
    origin, shift = _frame(layout, top, (active, gate))
    everything, top_region, top_layers = _channels(layout, top, shift, active, gate, dbu, origin)
    everything.sort(key=lambda c: (c.x, c.y))
    if not everything:
        raise _EmptyChannels("0 channels extracted from the active and gate roles",
                             "Map the active and gate roles to the layers that cross in the transistors")
    _overlapping_instances(layout, top, (active, gate), shift)
    groups = roles["groups"]
    if groups is None:
        if len(everything) < 2:
            raise _Refusal("1 channel cannot form two groups")
        if len(everything) > 2:
            return None, everything
        return {"A": [_oriented(everything[0])], "B": [_oriented(everything[1])]}, everything
    kind = groups["A"][0]
    chosen, owned, parts, drawn = {}, {}, [], {}
    for name in "AB":
        if kind == "cells":
            found = []
            _hits(layout, top, groups[name][1], shift, found, (active, gate))
            seen = {cell.name for cell, _ in found}
            if seen != groups[name][1]:
                raise _Refusal(f"Group {name} cells not found: {sorted(groups[name][1] - seen)}")
            owned[name], drawn[name] = db.Region(), db.Region()
            for cell, trans in found:
                parts.append(_channels(layout, cell, trans, active, gate, dbu, origin)[1])
                owned[name] += parts[-1]
                drawn[name] += _region(layout, cell, trans, active) + _region(layout, cell, trans, gate)
            owned[name].merge()
            drawn[name].merge()
        else:
            chosen[name] = [c for c in everything
                            if any(x1 <= c.x <= x2 and y1 <= c.y <= y2 for x1, y1, x2, y2 in groups[name][1])]
    if kind == "boxes" and set(chosen["A"]) & set(chosen["B"]):
        raise _Refusal("Group boxes select the same channel")
    if kind == "cells":
        _assign_cells(top_region, top_layers, owned, drawn, parts, chosen, dbu, origin)
    for name in "AB":
        if not chosen[name]:
            raise _Refusal(f"0 channels extracted in group {name}")
    return {name: [_oriented(c) for c in chosen[name]] for name in "AB"}, everything


def _area2(region):
    """Exact doubled area in DBU^2 (Region.area() truncates half-DBU^2 slivers to zero)."""
    return sum(p.area2() for p in region.each())


def _overlap(parts):
    """True if the regions share positive area."""
    import klayout.db as db

    union = db.Region()
    for part in parts:
        union += part
    return _area2(union.merged()) != sum(map(_area2, parts))


def _assign_cells(top_region, top_layers, owned, drawn, parts, chosen, dbu, origin):
    """Give each top-level channel to the one group whose cells contain all of it."""
    if _overlap(parts) or not owned["A"].overlapping(owned["B"]).is_empty():
        raise _Refusal("Selected cells share channel area (nested or overlapping instances)",
                       "Select disjoint cells so that each channel belongs to exactly one group")
    touched = {name: top_region.overlapping(drawn[name]) for name in "AB"}
    if not touched["A"].overlapping(touched["B"]).is_empty():
        raise _Refusal("A channel is touched by active or gate shapes of both groups",
                       "Select disjoint cells so that each channel belongs to exactly one group")
    for name in "AB":
        whole = top_region.inside(owned[name])
        if touched[name].count() != whole.count():
            raise _Refusal(f"Group {name} cells hold only part of a continuous channel",
                           "Select cells that contain whole channels, not pieces of a shared channel")
        chosen[name] = [c for c in (_channel(p, dbu, top_layers, origin) for p in whole.each()) if c is not None]


def _centroid(channels):
    area = sum(c.area for c in channels)
    return area, sum(c.area * c.x for c in channels) / area, sum(c.area * c.y for c in channels) / area


def _evaluate(groups, gradient, threshold):
    """Return (reasons, metrics, dvt). Group B is the reference, so dx = A - B."""
    a, b = groups["A"], groups["B"]
    (area_a, xa, ya), (area_b, xb, yb) = _centroid(a), _centroid(b)
    dx, dy = xa - xb, ya - yb
    dvt = _exact(gradient[0]) * dx + _exact(gradient[1]) * dy
    oriented = len({c.turn for c in a + b}) == 1 and all(c.turn for c in a + b)
    reasons = []
    if len(a) != len(b):
        reasons.append(f"finger count {len(a)} != {len(b)}")
    if area_a != area_b:
        reasons.append("total channel area differs between groups")
    if not oriented:
        reasons.append("channel orientation differs between fingers or cannot be determined")
    if abs(dvt) > _exact(threshold):
        reasons.append(f"|dVt| {_real(abs(dvt)):.6g} uV exceeds {threshold:.6g} uV")
    metrics = {"n_fingers_a": len(a), "n_fingers_b": len(b), "area_a_um2": _real(area_a),
               "area_b_um2": _real(area_b), "cx_a_um": _real(xa), "cy_a_um": _real(ya),
               "cx_b_um": _real(xb), "cy_b_um": _real(yb), "dx_um": _real(dx), "dy_um": _real(dy),
               "dvt_uv": _real(dvt), "abs_dvt_uv": _real(abs(dvt)), "orientation_ok": int(oriented)}
    return reasons, metrics, dvt


def _pitch(groups, gradient):
    """Return (step, axis, pitch_um), or None when the layout has no spacing along the gradient.

    Everything is exact. A position is the unnormalized projection c . g, so no square root is needed:
    one step along g adds exactly `step` to the offset, and the shift vector is step * g / |g|^2.
    The step is the smallest gap between distinct channel positions. When every channel projects onto
    one position (zero gradient, or a gradient perpendicular to the gate row) no spacing is measured
    and the control is blind; a channel's own size is never used as a pitch. pitch_um is for reporting.
    """
    axis = (_exact(gradient[0]), _exact(gradient[1]))
    along = sorted({c.x * axis[0] + c.y * axis[1] for c in groups["A"] + groups["B"]})
    if len(along) < 2 or not (axis[0] or axis[1]):
        return None
    step = min(b - a for a, b in zip(along, along[1:]))
    scale = max(abs(axis[0]), abs(axis[1]))
    return step, axis, _real(step / scale) / math.hypot(_real(axis[0] / scale), _real(axis[1] / scale))


def _side(a, b, c):
    """Sign of the cross product (b - a) x (c - a): 1 left, -1 right, 0 collinear (exact)."""
    cross = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    return (cross > 0) - (cross < 0)


def _segments_meet(a, b, c, d):
    """True when the closed segments ab and cd share a point (crossing, touching, shared end or collinear overlap)."""
    if _side(a, b, c) * _side(a, b, d) > 0 or _side(c, d, a) * _side(c, d, b) > 0:
        return False
    if _side(a, b, c) == _side(a, b, d) == 0:  # collinear: the closed projections on the longer axis must overlap
        axis = 0 if a[0] != b[0] or c[0] != d[0] else 1
        return max(min(a[axis], b[axis]), min(c[axis], d[axis])) <= min(max(a[axis], b[axis]), max(c[axis], d[axis]))
    return True


def _inside(point, ring):
    """Crossing-number test of a point against a ring; exact, valid for points off the ring boundary."""
    inside = False
    for a, b in zip(ring, ring[1:] + ring[:1]):
        if (a[1] > point[1]) != (b[1] > point[1]) and _side(a, b, point) == (1 if b[1] > a[1] else -1):
            inside = not inside
    return inside


def _polygons_meet(rings_a, rings_b):
    """True when two closed polygons (hull first, then holes) overlap or touch anywhere; exact rational geometry.

    Any pair of edges that meet decides it. Otherwise the boundaries are disjoint and the polygons overlap only
    if one lies in the solid part of the other (inside the hull, outside every hole), which one vertex shows.
    """
    edges = [[(a, b) for ring in rings for a, b in zip(ring, ring[1:] + ring[:1])] for rings in (rings_a, rings_b)]
    if any(_segments_meet(*p, *q) for p in edges[0] for q in edges[1]):
        return True
    return any(_inside(rings[0][0], other[0]) and not any(_inside(rings[0][0], h) for h in other[1:])
               for rings, other in ((rings_a, rings_b), (rings_b, rings_a)))


def _moved(groups, shift, dbu, found=None):
    """groups with one group-A channel translated one pitch along the gradient, or None when none can move.

    shift is the pitch vector in um, pointing along the gradient. Group-A channels are tried from the largest
    projection on it downwards, and only the +1 pitch move is tried: never a group-B channel, never the reverse
    direction. The translated polygon is measured afresh and must neither overlap nor touch any other channel in
    found (all extracted channels, selected or not, dummies included; by default the group channels). Closed boxes
    only shortlist the obstacles; an exact test of the translated polygon against each one decides, so an edge
    contact blocks the move and disjoint slanted or stepped shapes with overlapping boxes do not. The translated
    channel keeps the measured gate direction.
    """
    everyone = found if found is not None else [c for name in "AB" for c in groups[name]]
    for chosen in sorted(groups["A"], key=lambda c: c.x * shift[0] + c.y * shift[1], reverse=True):
        polygon, layers, origin = chosen.shape
        move = (shift[0] / dbu, shift[1] / dbu)
        box, rings = polygon.bbox(), _rings(polygon, move)
        clear = not any(
            c.shape[0] != polygon and box.left + move[0] <= b.right and b.left <= box.right + move[0]
            and box.bottom + move[1] <= b.top and b.bottom <= box.top + move[1]
            and _polygons_meet(rings, _rings(c.shape[0]))
            for c, b in ((c, c.shape[0].bbox()) for c in everyone))
        if clear:
            moved = _channel(polygon, dbu, layers, origin, move, chosen.turn)
            return {name: [moved if c is chosen else c for c in groups[name]] for name in "AB"}
    return None


def _control(name, expected, observed):
    return {"control_id": name, "expected": expected, "observed": observed, "passed": expected == observed}


def _unused_layer(used, span=65536):
    """An unused (layer, datatype) pair, or None. At most len(used) + 1 candidates are tried."""
    return next(((n, d) for d in range(span) for n in range(span - 1, -1, -1) if (n, d) not in used), None)


def _empty_layer_control(layout, roles, empty):
    try:
        _extract(layout, roles, gate=empty)
        observed = "PASS"
    except _EmptyChannels:
        observed = "UNSUPPORTED"
    except _Refusal:  # aborted by another refusal before the empty gate layer was evaluated
        observed = "NOT_RUN"
    return _control("empty_layer_refusal", "UNSUPPORTED", observed)


def _controls(layout, roles, empty, groups, gradient, threshold, found=()):
    import klayout.db as db

    controls, metrics = [_empty_layer_control(layout, roles, empty)], {}
    if groups is None:
        return controls, metrics
    before = _evaluate(groups, gradient, threshold)[2]
    spacing = _pitch(groups, gradient)
    if spacing is None:  # no measured spacing along the gradient: the shift is not run, so it is blind
        pitch, added, after, observed = 0.0, Fraction(0), before, "NOT_RUN"
    else:
        step, (ax, ay), pitch = spacing
        norm2 = ax * ax + ay * ay
        shifted = _moved(groups, (step * ax / norm2, step * ay / norm2), roles["dbu"], found)
        if shifted is None:  # no group-A channel has a free +1 pitch destination among all extracted channels
            added, after, observed = Fraction(0), before, "NOT_RUN"
        else:
            flags, _, after = _evaluate(shifted, gradient, threshold)
            # Credit the control only if the offset the shift adds exceeds the limit and the production evaluator
            # itself flags the offset of the shifted layout (a pre-existing offset of opposite sign can cancel the
            # injected one).
            added = abs(after - before)
            observed = "FAIL" if added > _exact(threshold) and any("dVt" in r for r in flags) else "PASS"
    controls.append(_control("shifted_unit_offset", "FAIL", observed))
    # Rotate one unit's channel and its local active and gate by 90 degrees, classify the rotated geometry with
    # the production _turn and credit the control only when the classifier turns the channel and the evaluator
    # then reports an orientation defect that the unrotated groups did not already have.
    before = any("orientation" in r for r in _evaluate(groups, gradient, threshold)[0])
    turnable = next((i for i, c in enumerate(groups["A"]) if c.turn), None)
    flagged = False
    if turnable is not None:
        first, quarter = groups["A"][turnable], db.Trans(1, False, 0, 0)
        polygon, layers, _ = first.shape
        turn = _turn(polygon.transformed(quarter), tuple(r.transformed(quarter) for r in _window(polygon, layers)))
        turned = [*groups["A"][:turnable], replace(first, turn=turn), *groups["A"][turnable + 1:]]
        flagged = turn == -first.turn and any(
            "orientation" in r for r in _evaluate({"A": turned, "B": groups["B"]}, gradient, threshold)[0])
    controls.append(_control("rotated_orientation_defect", "FAIL", "FAIL" if flagged and not before else "PASS"))
    metrics.update(gate_pitch_um=pitch, shifted_unit_dvt_uv=_real(added), shifted_abs_dvt_uv=_real(abs(after)))
    return controls, metrics


def _spans(indices):
    """Write sorted channel indices compactly, for example [0, 1, 2, 5] as 0-2,5."""
    runs, start = [], 0
    for i in range(1, len(indices) + 1):
        if i == len(indices) or indices[i] != indices[i - 1] + 1:
            first, last = indices[start], indices[i - 1]
            runs.append(str(first) if first == last else f"{first}-{last}")
            start = i
    return ",".join(runs)


def _partitions(count):
    """Name up to MAX_CANDIDATES distinct A/B assignments of channels indexed in x-then-y order.

    An even count splits into equal groups; an odd count leaves one channel out as a dummy.
    Generation is lazy, so the work stays bounded for any channel count.
    """
    everyone = list(range(count))
    if count % 2:
        options = ((everyone[:e] + everyone[e + 1:], e) for e in range(count))
        half = (count - 1) // 2
        return [f"A=[{_spans(rest[:half])}] B=[{_spans(rest[half:])}] dummy=[{e}]"
                for rest, e in islice(options, MAX_CANDIDATES)]
    rest, names = everyone[1:], []
    for chosen in islice(combinations(rest, count // 2 - 1), MAX_CANDIDATES):
        taken = set(chosen)
        names.append(f"A=[{_spans([0, *chosen])}] B=[{_spans([i for i in rest if i not in taken])}]")
    return names


def _receipt(case_id, verdict, summary, metrics, levers=(), controls=(), candidates=(), probe=None):
    return validate_receipt({
        "schema_version": 1, "case_id": case_id, "domain": PROBE_SPEC["domain"], "verdict": verdict,
        "summary": summary, "metrics": metrics, "limit_ids": list(LIMIT_IDS), "levers": list(levers),
        "indistinguishable_candidates": list(candidates), "next_best_probe": probe,
        "consumer_gate": CONSUMER_GATE, "negative_controls": list(controls)})


def _unsupported(summary, lever, metrics=None, controls=()):
    return _receipt("match-audit", "UNSUPPORTED", summary, metrics or {}, [lever], controls)


def _inconclusive(found, base, controls):
    metrics = base | {"n_channels": len(found), "controls_passed": sum(c["passed"] for c in controls),
                      "controls_needing_pairing_not_run": 2}
    blind = [c["control_id"] for c in controls if not c["passed"]]
    if blind:
        return _receipt("match-audit", "FAIL", "negative control did not trigger: " + ", ".join(blind), metrics,
                        ["Map the gate role to a layer that is empty in the layout"], controls)
    return _receipt("match-audit", "INCONCLUSIVE",
                    f"{len(found)} channels without device_groups: pairing is ambiguous; "
                    "the shift and rotation controls need a pairing and were not run",
                    metrics, ["Add roles.device_groups naming the A and B cells or boxes"], controls,
                    _partitions(len(found)), {"probe_id": "device_groups_labels",
                                              "measurement": "Supply roles.device_groups for groups A and B",
                                              "discriminates": ["A/B group assignment"]})


def _why_not_run(pitch):
    """Why the shift control could not run: no measured spacing, or a measured pitch with no free destination."""
    if pitch > 0:
        return "all +1 pitch group-A shift destinations are occupied by existing channels"
    return "no gate spacing along the gradient to shift by"


def _fail_receipt(reasons, metrics, controls, blind):
    levers = []
    if any("dVt" in r for r in reasons):
        levers.append(f"Interleave units (for example ABBA) to move the group B centroid by "
                      f"({metrics['dx_um']:+.6g}, {metrics['dy_um']:+.6g}) um onto group A")
    if any("finger" in r or "area" in r for r in reasons):
        levers.append("Give both groups the same number of equal-area channels")
    if any("orientation" in r for r in reasons):
        levers.append("Draw every channel with the same gate orientation")
    shifted = next((c for c in controls if c["control_id"] == "shifted_unit_offset"), None)
    blocked = shifted is not None and shifted["observed"] == "NOT_RUN" and metrics.get("gate_pitch_um", 0) > 0
    if blocked:
        levers.append("Leave one gate pitch free beyond a group A channel on the positive-gradient side "
                      "(move the neighbouring channel or dummy away, or end the row with a group A unit)")
    if blind and (not blocked or len(blind) > 1):
        levers.append("Declare a gradient with a component along the gate spacing and a threshold below the one-pitch shift offset")
    return _receipt("match-audit", "FAIL", "; ".join(reasons), metrics, levers, controls)


def _read_quietly(layout, data):
    """Read validated GDSII bytes with KLayout's import warnings sent to stderr: stdout carries only the receipt."""
    with _READ_LOCK:
        sys.stdout.flush()
        kept = os.dup(1)
        try:
            os.dup2(2, 1)
            layout.read_bytes(data)
        finally:
            os.dup2(kept, 1)
            os.close(kept)


def audit_layout(path, roles, gradient, max_offset_uv=10.0):
    """Audit one vetted GDS file and return a validated receipt."""
    if not all(map(_finite, (*gradient, max_offset_uv))) or max_offset_uv < 0:
        return _unsupported("Gradient or threshold is not a finite non-negative number",
                            "Pass finite --gradient values and --max-offset-uv >= 0")
    gradient = (float(gradient[0]), float(gradient[1]))
    base = {"gx_mv_per_mm": gradient[0], "gy_mv_per_mm": gradient[1], "max_offset_uv": float(max_offset_uv)}
    layout = empty = None
    try:
        import klayout.db as db

        data = Path(path).read_bytes()
        if data[:2] == b"\x1f\x8b":  # KLayout would inflate the stream; the raw scan cannot read it
            raise _Refusal("Compressed (gzip) GDS streams are not supported: the array pitch cannot be checked",
                           "Decompress the file and pass the plain GDSII stream")
        bad = _unsafe_references(data, {roles["active"], roles["gate"]})
        if bad:
            raise _Refusal(f"{bad[0][1]} (cell {bad[0][0]})", "Place the channels as plain references without "
                           "absolute transforms or magnification, with array pitch on the database grid")
        layout = db.Layout()
        _read_quietly(layout, data)  # the scanned snapshot itself, never the pathname again
        if not math.isclose(layout.dbu, float(roles["dbu"]), rel_tol=DBU_REL_TOL):
            raise _Refusal(f"roles.dbu_um {float(roles['dbu'])} differs from the GDS database unit {layout.dbu}",
                           "Set dbu_um to the GDS database unit in um")
        empty = _unused_layer({(i.layer, i.datatype) for i in layout.layer_infos()})
        if empty is None:
            return _unsupported("Every layer/datatype pair is occupied: the empty-layer control cannot run",
                                "Free one layer/datatype pair in the layout", base)
        # The declaration is only validated; every measurement uses the unit stored in the file.
        roles = {**roles, "dbu": Fraction(repr(layout.dbu))}
        groups, found = _extract(layout, roles)
        if groups is None:
            return _inconclusive(found, base, [_empty_layer_control(layout, roles, empty)])
        reasons, metrics, _ = _evaluate(groups, gradient, max_offset_uv)
        controls, extra = _controls(layout, roles, empty, groups, gradient, max_offset_uv, found)
    except _Refusal as refusal:
        controls = _controls(layout, roles, empty, None, gradient, max_offset_uv)[0] if empty else []
        return _unsupported(str(refusal), refusal.lever, base, controls)
    except (RuntimeError, OSError) as error:
        return _unsupported(f"Unreadable GDS: {error}", "Provide a valid GDSII file", base)
    blind = [c["control_id"] for c in controls if not c["passed"]]
    metrics |= base | extra | {"controls_passed": len(controls) - len(blind), "n_defects": len(reasons)}
    if blind:
        reasons.append("negative control did not trigger: " + ", ".join(blind))
        unrun = [c["control_id"] for c in controls if c["observed"] == "NOT_RUN"]
        if unrun:
            reasons[-1] += f" (not run, {_why_not_run(metrics['gate_pitch_um'])}: {', '.join(unrun)})"
    if not reasons:
        return _receipt("match-audit", "PASS", "Matched groups within the declared offset", metrics, controls=controls)
    return _fail_receipt(reasons, metrics, controls, blind)


def audit(gds, roles_path, gradient, max_offset_uv=10.0):
    """Audit named files. Symlinked, missing or unreadable inputs are UNSUPPORTED."""
    try:
        roles = load_roles(roles_path)
        path = _regular_file(gds)
    except _Refusal as refusal:
        return _unsupported(str(refusal), refusal.lever)
    except (OSError, ValueError) as error:
        return _unsupported(f"Input refused ({type(error).__name__}): missing, unreadable, non-regular or symlinked",
                            "Pass regular, non-symlinked GDS and roles files")
    return audit_layout(path, roles, gradient, max_offset_uv)


@dataclass(frozen=True)
class Case:
    name: str
    path: Path
    roles: dict
    gradient: tuple
    expected: str
    max_offset_uv: float = 10.0


_SHIFTED = "XABBXA"


def _write_shifted_pair(path):
    """Write ABBA with unit A1 one pitch to the right, its routing moved with it.

    The generator places a source-tied dummy (X) in the slot that A1 vacates, so the file stays a
    connected pair that the independent matching_card reader accepts: XABBXA. The generator validates
    patterns against a module tuple, so this runs a private, unregistered copy of the generator module
    with the pattern added. The shared module, and every other caller of it, is never touched.
    """
    from importlib.util import module_from_spec, spec_from_file_location

    from generators.analog import diff_pair_cc

    spec = spec_from_file_location("_match_audit_diff_pair_cc", diff_pair_cc.__file__)
    private = module_from_spec(spec)
    spec.loader.exec_module(private)
    private.PATTERNS = (*private.PATTERNS, _SHIFTED)
    private.write_gds(path, W=800, L=50, device="nfet_core", pattern=_SHIFTED, dummies=False)


def zpdk45_cases(directory, gradient=CALIBRATION_GRADIENT, max_offset_uv=10.0):
    """Write ZPDK45 pairs: ABBA PASS, AABB, ABAB and a shifted unit cell FAIL."""
    from generators.analog.diff_pair_cc import TOP, _layer as layer_of, write_gds
    from generators.pcells.tapvia import Inputs

    inputs = Inputs()
    roles = parse_roles({"active": list(layer_of(inputs, "active")), "gate": list(layer_of(inputs, "poly")),
                         "dbu_um": float(inputs.dbu_nm / 1000),
                         "device_groups": {s: [f"{TOP}_{s}0", f"{TOP}_{s}1"] for s in "AB"}})
    cases = []
    for name, device, pattern, expected in (("ABBA_nfet", "nfet_core", "ABBA", "PASS"),
                                            ("ABBA_pfet", "pfet_core", "ABBA", "PASS"),
                                            ("AABB_nfet", "nfet_core", "AABB", "FAIL"),
                                            ("ABAB_nfet", "nfet_core", "ABAB", "FAIL")):
        path = Path(directory) / f"{name}.gds"
        write_gds(path, W=800, L=50, device=device, pattern=pattern, dummies=False)
        cases.append(Case(name, path, roles, gradient, expected, max_offset_uv))
    path = Path(directory) / "shifted_unit.gds"
    _write_shifted_pair(path)
    return cases + [Case("shifted_unit_cell", path, roles, gradient, "FAIL", max_offset_uv)]


def _relative(value, label):
    if type(value) is not str or not value or Path(value).is_absolute() or ".." in Path(value).parts:
        raise ValueError(f"calibration manifest: {label} must be a nonempty relative path without '..'")
    return value


def manifest_cases(path):
    """Read {"cases": [{name, gds, roles, gradient, expected, max_offset_uv?}]} next to its files."""
    path = _regular_file(path)
    doc = parse_strict_json(path.read_bytes(), "calibration manifest")
    if type(doc) is not dict or doc.keys() != {"cases"} or type(doc["cases"]) is not list:
        raise ValueError("calibration manifest: expected an object with a cases list")
    cases = []
    for item in doc["cases"]:
        keys = {"name", "gds", "roles", "gradient", "expected"}
        if type(item) is not dict or not keys <= item.keys() or item.keys() - keys - {"max_offset_uv"}:
            raise ValueError("calibration manifest: bad case fields")
        limit = item.get("max_offset_uv", 10.0)
        gradient = item["gradient"]
        if (type(item["name"]) is not str or not item["name"] or item["expected"] not in ("PASS", "FAIL")
                or type(gradient) is not list or len(gradient) != 2 or not all(map(_finite, (*gradient, limit)))):
            raise ValueError("calibration manifest: bad case values")
        gds, roles = _relative(item["gds"], "gds"), _relative(item["roles"], "roles")
        cases.append(Case(item["name"], path.parent / gds, load_roles(path.parent / roles),
                          tuple(gradient), item["expected"], limit))
    return cases


def calibrate(cases, checked=True):
    """Run the portable probe on labelled cases and report detection and false-alarm rates.

    A case is measured only when the audit reached PASS or FAIL with all its own controls
    triggered, or FAIL because of a defect found in the layout itself. Refused and abstained cases
    are counted as incomplete, never as false alarms, and they report no offset.
    """
    names = [c.name for c in cases]
    positives = [c for c in cases if c.expected == "PASS"]
    negatives = [c for c in cases if c.expected == "FAIL"]
    if not positives or not negatives or len(set(names)) != len(names):
        return _receipt("match-audit-calibration", "UNSUPPORTED", "Calibration needs unique PASS and FAIL cases", {},
                        ["Provide at least one expected PASS case and one expected FAIL case"])
    controls, metrics = [], {}
    detected = missed = false_alarms = incomplete = refused = 0
    for case in cases:
        try:
            run = audit_layout(_regular_file(case.path) if checked else case.path, case.roles,
                               case.gradient, case.max_offset_uv)
        except (OSError, ValueError) as error:
            run = _unsupported(f"Input refused ({type(error).__name__})", "Pass regular, non-symlinked files")
        verdict, found = run["verdict"], run["metrics"]
        # A verdict reached while one of the audit's own controls was blind proves nothing,
        # unless the layout itself shows a defect that the audit measured independently.
        trusted = all(c["passed"] for c in run["negative_controls"]) or (
            verdict == "FAIL" and found.get("n_defects", 0) > 0)
        measured = trusted and verdict in ("PASS", "FAIL")
        controls.append(_control(case.name, case.expected, verdict if trusted else "INCONCLUSIVE"))
        if measured and "abs_dvt_uv" in found:
            metrics[f"abs_dvt_uv_{case.name}"] = found["abs_dvt_uv"]
        refused += verdict == "UNSUPPORTED"
        if not measured:
            incomplete += 1
        elif case.expected == "FAIL":
            detected += verdict == "FAIL"
            missed += verdict == "PASS"
        elif case.expected == "PASS" and verdict == "FAIL":
            false_alarms += 1
    metrics |= {"n_pass_cases": len(positives), "n_fail_cases": len(negatives), "n_incomplete_cases": incomplete,
                "n_refused_cases": refused, "detection_rate": detected / len(negatives),
                "false_alarm_rate": false_alarms / len(positives)}
    if missed or false_alarms or incomplete:
        return _receipt("match-audit-calibration", "FAIL",
                        f"{missed} missed faults, {false_alarms} false alarms and {incomplete} cases "
                        f"without a complete measurement ({refused} refused)", metrics,
                        ["Inspect the cases whose observed verdict differs from the expected one"], controls)
    return _receipt("match-audit-calibration", "PASS",
                    f"Detected {len(negatives)}/{len(negatives)} faults with 0/{len(positives)} false alarms",
                    metrics, controls=controls)


def _parser():
    parser = _Parser(prog="match-audit", description=__doc__.split("\n\n")[0])
    parser.add_argument("--gds")
    parser.add_argument("--roles")
    parser.add_argument("--gradient", nargs=2, type=float, metavar=("GX_MV_PER_MM", "GY_MV_PER_MM"))
    parser.add_argument("--max-offset-uv", type=float)
    parser.add_argument("--out")
    parser.add_argument("--calibration-manifest")
    parser.add_argument("--calibrate-zpdk45", action="store_true")
    return parser


def _run(args):
    limit = args.max_offset_uv
    if args.calibrate_zpdk45 and args.calibration_manifest:
        raise _CliError("--calibrate-zpdk45 and --calibration-manifest are exclusive")
    if args.calibrate_zpdk45 or args.calibration_manifest:
        if args.gds or args.roles or (args.calibration_manifest and (args.gradient or limit is not None)):
            raise _CliError("calibration modes take no --gds, --roles or (manifest) --gradient or --max-offset-uv")
        if args.calibrate_zpdk45:
            gradient, limit = tuple(args.gradient or CALIBRATION_GRADIENT), 10.0 if limit is None else limit
            if not all(map(_finite, (*gradient, limit))) or limit < 0:
                return _unsupported("Gradient or threshold is not finite", "Pass finite values")
            with TemporaryDirectory() as directory:
                return calibrate(zpdk45_cases(directory, gradient, limit), checked=False)
        try:
            return calibrate(manifest_cases(args.calibration_manifest))
        except (OSError, ValueError, _Refusal) as error:
            return _receipt("match-audit-calibration", "UNSUPPORTED", f"Manifest refused ({type(error).__name__})", {},
                            ["Provide a strict-JSON manifest of regular files without symlinks"])
    if not (args.gds and args.roles and args.gradient):
        raise _CliError("--gds, --roles and --gradient are required")
    return audit(args.gds, args.roles, args.gradient, 10.0 if limit is None else limit)


def main(argv=None):
    """Run the probe. Return 0 for PASS or INCONCLUSIVE, 1 for FAIL and 2 for UNSUPPORTED or bad usage."""
    try:
        args = _parser().parse_args(argv)
        receipt = _run(args)
        if args.out:
            atomic_write_file(args.out, canonical_json(receipt))
    except (_CliError, _Refusal, OSError, ValueError, ArithmeticError) as error:
        print(f"match-audit: {error}", file=sys.stderr)
        return 2
    summary = f"match-audit {receipt['case_id']}: {receipt['verdict']}: {receipt['summary']}"
    print(summary if args.out else canonical_json(receipt).decode().rstrip())
    return EXIT_CODES[receipt["verdict"]]
