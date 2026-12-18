# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Routed common-centroid MOS pair and measurements of its GDS geometry."""

from dataclasses import dataclass, replace
from fractions import Fraction
from math import isqrt
from types import MappingProxyType

from generators.pcells.hvt_rules import threshold_rules
from generators.pcells.mos import MOSGeometry, SVT_DEVICES, _copy_pitch, mos
from generators.pcells.tapvia import Inputs, ROOT, tap
from generators.sram.lef import extract_wiring

PATTERNS = ("ABBA", "AABB", "ABAB")
TOP = "diff_pair_cc"
UNITS = ("A0", "A1", "B0", "B1")
SIGNALS = ("GA", "GB", "DA", "DB")
PORTS = ("S", "B", *SIGNALS)
METALS = ("metal1", "metal2", "metal3")
NM = Fraction(1, 10**9)


class GdsStructureError(ValueError):
    """The GDS is not one connected, body-tied pair (a ValueError; matching_card rates every reader ValueError FAIL)."""


def _layer(inputs, name, purpose="drawing"):
    layer = inputs.layers[name]
    return layer["gds_layer"], layer["purposes"][purpose]


def _box(rectangle):
    return rectangle.x1, rectangle.y1, rectangle.x2, rectangle.y2


def _source(inputs, shapes, pads):
    width = inputs.rule("METAL1.1")
    low = min(r.y1 for r in pads) - width - inputs.rule("METAL1.2")
    for pad in pads:
        shapes.append(inputs.rectangle("metal1", (pad.x1, low, pad.x1 + width, pad.y2)))
    bus = inputs.rectangle("metal1", (min(r.x1 for r in pads), low, max(r.x2 for r in pads),
                                     low + width))
    shapes.append(bus)
    return bus


def _signal(inputs, shapes, pads, y):
    """Use M2 stems and an M3 bus so stems can pass the other bus."""
    size1, size2 = (inputs.rule(f"VIA{k}.1") for k in (1, 2))
    margin = inputs.rule("METAL1.4")
    bus_cuts = []
    for pad in pads:
        x, start = pad.x1 + margin, pad.y1 + margin
        cut1, cut2 = (x, start, x + size1, start + size1), (x, y, x + size2, y + size2)
        shapes.extend((inputs.rectangle("via1", cut1), inputs.rectangle("via2", cut2)))
        shapes.append(inputs.rectangle("metal2", inputs.landing(
            "metal2", [("via1", cut1), ("via2", cut2)])))
        bus_cuts.append(("via2", cut2))
    bus = inputs.rectangle("metal3", inputs.landing("metal3", bus_cuts))
    shapes.append(bus)
    return bus


def _tie_dummy(inputs, shapes, gate, source):
    """Cross the active region on M2, clear of the M1 diffusion stems."""
    via, margin = inputs.rule("VIA1.1"), inputs.rule("METAL1.4")
    gx, gy = gate.x1 + margin, gate.y1 + margin
    sx, sy = source.x1 + margin, source.y1 + margin
    gate_cut = (gx, gy, gx + via, gy + via)
    source_cut = (sx, sy, sx + via, sy + via)
    corner = (gx, sy, gx + via, sy + via)
    for cut in (gate_cut, source_cut):
        shapes.append(inputs.rectangle("via1", cut))
    for cut in (gate_cut, source_cut):
        shapes.append(inputs.rectangle("metal2", inputs.landing(
            "metal2", [("via1", cut), ("via1", corner)])))


def _body_taps(inputs, device, body, routes, active_top):
    """Tie the shared well to one metal1 net B with taps inside PRJ.WELL.TAP.1 of all diffusion.

    Taps sit in a row below the pair, plus a row above it when the devices are too tall for one row.
    One metal1 strip per row and a column left of the pair join them, clear of all other metal1.
    """
    kind = "ptap" if device == "nfet_core" else "ntap"
    size, well_name = inputs.resolve({"tap_minimum": True}), inputs.tap_layers(kind)["well"]
    stack = tap(kind=kind, W=size, L=size, root=inputs.root)
    metal = _layer(inputs, "metal1")
    pad, = (r for r in stack if (r.layer, r.datatype) == metal)
    well, = (r for r in stack if (r.layer, r.datatype) == _layer(inputs, well_name))
    active, = (r for r in stack if (r.layer, r.datatype) == _layer(inputs, "active"))
    grid, width = int(inputs.grid), int(inputs.rule("METAL1.1"))
    space, radius = int(inputs.rule("METAL1.5")), int(inputs.rule("PRJ.WELL.TAP.1"))
    m1 = [r for rs in routes.values() for r in rs if (r.layer, r.datatype) == metal]
    shifts = {"bottom": min(r.y1 for r in routes["S"] if (r.layer, r.datatype) == metal) - space - pad.y2,
              "top": max(r.y2 for r in m1) + space - pad.y1}
    drop, rows = active_top - (shifts["bottom"] + active.y2), ("bottom",)
    if drop > radius // 2:
        # Each row then covers the half of the device height nearest to it.
        drop = (shifts["top"] + active.y1 - shifts["bottom"] - active.y2) // 2 + 1
        rows = ("bottom", "top")
    # Space taps by 3/4 of the horizontal reach left at that height, leaving margin for tap size and grid.
    step = isqrt(radius * radius - drop * drop) * 3 // 2 // grid * grid
    low, high = body.x1, body.x2
    count = max(1, -(-(high - low) // step))
    left = min(r.x1 for r in m1) - space - width
    shared, wells, pads, strips = [], [well], [], []
    for row in rows:
        shift, row_pads = shifts[row], []
        for i in range(count):
            dx = (low + (2 * i + 1) * (high - low) // (2 * count) - active.x2 // 2) // grid * grid
            moved = lambda r: replace(r, x1=r.x1 + dx, x2=r.x2 + dx, y1=r.y1 + shift, y2=r.y2 + shift)
            shared.extend(moved(r) for r in stack if r not in (pad, well))
            wells.append(moved(well))
            row_pads.append(moved(pad))
        pads.extend(row_pads)
        y = row_pads[0].y2 - width if row == "bottom" else row_pads[0].y1
        strips.append(inputs.rectangle("metal1", (left, y, row_pads[-1].x2, y + width)))
    column = inputs.rectangle("metal1", (left, min(r.y1 for r in pads), left + width, max(r.y2 for r in pads)))
    tied = inputs.rectangle(well_name, (min(body.x1, *(r.x1 for r in wells)), min(body.y1, *(r.y1 for r in wells)),
                                        max(body.x2, *(r.x2 for r in wells)), max(body.y2, *(r.y2 for r in wells))))
    return shared, tied, [*pads, *strips, column], column


def _design(inputs, device, W, L, NF, pattern, dummies):
    if device not in SVT_DEVICES or pattern not in PATTERNS or type(dummies) is not bool:
        raise ValueError("Expected a core MOS device, ABBA/AABB/ABAB pattern and boolean dummies")
    unit = mos(device, W=W, L=L, NF=NF, M=1, root=inputs.root)
    by_layer = {name: [r for r in unit.rectangles if (r.layer, r.datatype) == _layer(inputs, name)]
                for name in inputs.layers}
    pitch = _copy_pitch(inputs, by_layer)
    body = unit.terminals["B"][0]
    shared = [body, *(r for name in inputs.operands("implant", "OR") for r in by_layer[name])]
    local = tuple(r for r in unit.rectangles if r not in shared and r not in by_layer["metal1"])
    order = [f"{side}{pattern[:i].count(side)}" for i, side in enumerate(pattern)]
    if dummies:
        order = ["XL", *order, "XR"]
    placements = {name: i * int(pitch) for i, name in enumerate(order)}
    shared = [replace(r, x2=r.x2 + max(placements.values())) for r in shared]

    routes = {key: [] for key in ("S", "B", *SIGNALS)}
    dummy_ties = []
    for index, dx in placements.items():
        pads = {pin: [replace(r, x1=r.x1 + dx, x2=r.x2 + dx) for r in unit.terminals[pin]]
                for pin in ("S", "D", "G")}
        routes["S"].extend(pads["S"])
        if index.startswith("X"):
            routes["S"].extend(pads["D"])
            # Use the outer side of the gate to clear the adjacent signal stems.
            diffusion = "S" if index == "XL" else "D"
            _tie_dummy(inputs, dummy_ties, pads["G"][0], pads[diffusion][0])
            dummy_ties.extend(pads["G"])
        else:
            for pin in ("D", "G"):
                routes[pin + index[0]].extend(pads[pin])
    tail = _source(inputs, routes["S"], tuple(routes["S"]))
    routes["S"].extend(dummy_ties)
    terminals = {"S": (tail,)}
    # Offset track centers by a complete via landing and its spacing.
    enc = inputs.rule("METAL3.3")
    step = inputs.rule("VIA2.1") + 2 * enc + inputs.rule("METAL3.5")
    high = unit.terminals["G"][0].y2
    for i, side in enumerate(("A", "B"), 1):
        for pin, y in (("G", high + i * step), ("D", tail.y1 - i * step)):
            net = pin + side
            terminals[net] = (_signal(inputs, routes[net], tuple(routes[net]), y),)
    taps, shared[0], routes["B"], column = _body_taps(
        inputs, device, shared[0], routes, max(r.y2 for r in by_layer["active"]))
    shared.extend(taps)
    terminals["B"] = (column,)
    return local, placements, shared, routes, terminals


def _pin_metal(pin):
    return "metal1" if pin in ("S", "B") else "metal3"


def _refuse_shorts(nets):
    import klayout.db as db

    # Check touching edges as well as positive-area overlap.
    for layer in (*METALS, "via1", "via2"):
        occupied = db.Region()
        for net in nets:
            region = net[layer]
            if not occupied.interacting(region).is_empty():
                raise ValueError(f"Distinct terminals overlap on {layer}")
            occupied += region
    for net in nets:
        for via, lower, upper in zip(("via1", "via2"), METALS, METALS[1:]):
            if not (net[via] - (net[lower] & net[upper])).is_empty():
                raise ValueError(f"{via} lies outside the owning terminal's metal")


def _pair(inputs, device, W, L, NF, pattern, dummies):
    local, placements, shared, routes, terminals = _design(inputs, device, W, L, NF, pattern, dummies)
    import klayout.db as db

    _refuse_shorts([
        {layer: db.Region([db.Box(*_box(r)) for r in rs
                           if (r.layer, r.datatype) == _layer(inputs, layer)])
         for layer in (*METALS, "via1", "via2")} for rs in routes.values()])
    return local, placements, shared, routes, terminals


def diff_pair_cc(*, W, L, NF=1, device="nfet_core", pattern="ABBA", dummies=True, root=ROOT):
    """Return MOSGeometry with shared S and B and independent GA/GB/DA/DB."""
    local, placements, shared, routes, terminals = _pair(Inputs(root), device, W, L, NF, pattern, dummies)
    cores = [replace(r, x1=r.x1 + dx, x2=r.x2 + dx) for dx in placements.values() for r in local]
    return MOSGeometry(tuple(cores + shared + sum(routes.values(), [])), MappingProxyType(terminals))


def write_gds(path, *, W, L, NF=1, device="nfet_core", pattern="ABBA", dummies=True, root=ROOT):
    """Write stable GDS with named routing cells and port labels S, B, GA, GB, DA and DB."""
    import klayout.db as db

    inputs = Inputs(root)
    local, placements, shared, routes, terminals = _pair(inputs, device, W, L, NF, pattern, dummies)
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm / 1000)
    top = layout.create_cell(TOP)

    def put(cell, rectangles):
        for r in rectangles:
            cell.shapes(layout.layer(r.layer, r.datatype)).insert(db.Box(*_box(r)))

    put(top, shared)
    for name, dx in placements.items():
        cell = layout.create_cell(f"{TOP}_{name}")
        put(cell, local)
        top.insert(db.CellInstArray(cell.cell_index(), db.Trans(dx, 0)))
    for net, rectangles in routes.items():
        cell = layout.create_cell(f"{TOP}_net_{net}")
        put(cell, rectangles)
        top.insert(db.CellInstArray(cell.cell_index(), db.Trans()))
    grid = int(inputs.grid)
    for pin, (r,) in terminals.items():
        labels = top.shapes(layout.layer(*_layer(inputs, _pin_metal(pin), "label")))
        labels.insert(db.Text(pin, db.Trans((r.x1 + r.x2) // (2 * grid) * grid, (r.y1 + r.y2) // (2 * grid) * grid)))
    options = db.SaveLayoutOptions()
    options.set_format_from_filename("pair.gds")
    options.gds2_write_timestamps = False
    layout.write(str(path), options)


@dataclass(frozen=True)
class Channel:
    area_m2: Fraction
    x_m: Fraction
    y_m: Fraction


def _channel(polygon, meters):
    # Signed shoelace moments preserve holes and fractional-DBU centroids.
    area2 = mx = my = 0
    rings = [polygon.each_point_hull(), *(polygon.each_point_hole(i) for i in range(polygon.holes()))]
    for ring in rings:
        points = list(ring)
        for a, b in zip(points, points[1:] + points[:1]):
            cross = a.x * b.y - b.x * a.y
            area2 += cross
            mx += (a.x + b.x) * cross
            my += (a.y + b.y) * cross
    return Channel(Fraction(abs(area2), 2) * meters**2,
                   Fraction(mx, 3 * area2) * meters, Fraction(my, 3 * area2) * meters)


def centroid(channels):
    """Return the area-weighted (x, y) centroid in SI meters."""
    area = sum(c.area_m2 for c in channels)
    return (sum(c.area_m2 * c.x_m for c in channels) / area,
            sum(c.area_m2 * c.y_m for c in channels) / area)


def read_gds(path, *, W=None, L=None, NF=1, device=None, root=ROOT):
    """Extract a matched pair and M3 imbalance. Supply W and L to verify the declared dimensions."""
    import klayout.db as db

    inputs = Inputs(root)
    layout = db.Layout()
    layout.read(str(path))
    tops = layout.top_cells()
    if len(tops) != 1:
        raise GdsStructureError(f"Expected 1 top cell, found {len(tops)}")
    top, = tops
    if top.name != TOP or layout.dbu != float(inputs.dbu_nm / 1000):
        raise ValueError("Unexpected differential-pair GDS cell or database unit")

    def region(cell, layer):
        # Minimum coherence keeps shapes that meet only at a vertex apart; the extractor below still joins them.
        return db.Region(cell.begin_shapes_rec(layout.layer(*_layer(inputs, layer)))).merged(True, 0)

    layers = {name: region(top, name) for name in ("poly", "via1", "via2", *METALS)}
    active = region(top, "active")
    gate_area = active & layers["poly"]
    threshold = threshold_rules(inputs)
    other_markers = (threshold.markers["hvt"], *threshold.rules["PRJ.VT.1"]["excluded_layers"])
    if (not (gate_area - region(top, threshold.markers["svt"])).is_empty()
            or any(not gate_area.interacting(region(top, marker)).is_empty() for marker in other_markers)):
        raise ValueError("GDS gates are missing standard-threshold coverage or touch a different device marker")

    gated_active = active.interacting(gate_area)
    masks = {kind: inputs.tap_layers(kind) for kind in ("ptap", "ntap")}
    polarities = []
    for polarity, body, implant in zip(SVT_DEVICES, ("ptap", "ntap"), ("ntap", "ptap")):
        # Polarity comes from the implant alone so that a split or missing well is judged as a well defect below.
        if ((gated_active - region(top, masks[implant]["implant"])).is_empty()
                and (gated_active & region(top, masks[body]["implant"])).is_empty()):
            polarities.append(polarity)
    if len(polarities) != 1 or device not in (None, polarities[0]):
        raise ValueError("GDS implant disagrees with device polarity")
    dims = None if W is None and L is None else inputs.parameters(
        polarities[0], dict(W=W, L=L, NF=NF, M=1))[1]

    # One connected shared well must hold every diffusion, and body taps must sit in that same well.
    own, other = ("ptap", "ntap") if polarities[0] == "nfet_core" else ("ntap", "ptap")
    body, opposite = masks[own], masks[other]
    wells = db.Region(top.begin_shapes_rec(layout.layer(*_layer(inputs, body["well"])))).merged(True, 0)
    if not (gated_active & region(top, opposite["well"])).is_empty():
        raise GdsStructureError("GDS well disagrees with device polarity")
    reached = [w for w in wells.each() if not (db.Region(w) & active).is_empty()]
    if len(reached) != 1 or wells.count() != 1 or not (active - wells).is_empty():
        raise GdsStructureError("The shared body well is split into disconnected islands or does not hold all active")
    tap_active = active - gated_active
    unit_active = gated_active
    if tap_active.is_empty():
        raise GdsStructureError("The shared body well has no tap")
    # Every tap diffusion lies wholly in the body implant and the shared well, with no opposite implant or well.
    tap_region = tap_active & region(top, body["implant"]) & wells
    if (not (tap_active - tap_region).is_empty()
            or not (tap_active & region(top, opposite["implant"])).is_empty()
            or not (tap_active & region(top, opposite["well"])).is_empty()):
        raise GdsStructureError("A body tap diffusion is not wholly inside the body implant and the shared well")

    layers["diffusion"] = (active - layers["poly"]).merged(True, 0)
    # The extractor joins conductors that touch at a single point, but a zero-width joint carries no current.
    if any(db.Region(list(layers[name].each())).merged().count() != layers[name].count()
           for name in ("poly", "diffusion", *METALS)):
        raise GdsStructureError("Conductor shapes are joined only at a corner")
    cuts_all = region(top, "contact")
    for island in tap_active.each():
        if not (layers["poly"] & db.Region(island)).is_empty():
            raise ValueError("A body tap carries a gate")
        if (cuts_all & db.Region(island)).is_empty():
            raise GdsStructureError("A body tap diffusion has no contact")
    cuts = region(top, "contact")
    connections = [("metal1", "via1", "metal2"), ("metal2", "via2", "metal3")]
    for lower in ("poly", "diffusion"):
        cut = f"{lower}_contact"
        layers[cut] = cuts.inside(layers[lower])
        connections.append((lower, cut, "metal1"))
    if not (cuts - (layers["poly_contact"] + layers["diffusion_contact"])).is_empty():
        raise ValueError("Contact lies outside its gate or diffusion")
    for lower, cut, upper in connections:
        if not (layers[cut] - (layers[lower] & layers[upper])).is_empty():
            raise ValueError(f"Open {cut} landing")
    graph = extract_wiring(TOP, layout.dbu, layers, connections)

    def net_at(layer, point):
        net = graph.probe_net(layers[layer], point)
        return net.cluster_id if net is not None else None

    ports, bus_ohms = {}, {}
    sheet = next(r["sheet_res_ohm_sq"]["value"] for r in inputs.stack if r.get("layer") == "metal3")
    for pin in PORTS:
        layer = _pin_metal(pin)
        matches = [i for i in top.each_inst() if i.cell.name == f"{TOP}_net_{pin}"]
        if len(matches) != 1 or matches[0].is_regular_array():
            raise ValueError(f"Missing or ambiguous GDS terminal {pin}")
        inst = matches[0]
        bus = region(inst.cell, layer).transformed(inst.cplx_trans)
        box = bus.bbox()
        if bus.is_empty() or (pin not in ("S", "B") and not bus.is_box()):
            raise ValueError(f"Invalid bus for {pin}")
        # S is probed on its bus and B on the lowest-left corner of its column; the signals at their centers.
        point = (db.Point(box.center().x, box.bottom) if pin == "S" else
                 db.Point(box.left + 1, box.bottom + 1) if pin == "B" else box.center())
        ports[pin] = net_at(layer, point)
        if pin in SIGNALS:
            bus_ohms[pin] = sheet * box.width() / box.height()
    nets = {net.cluster_id for net in graph.netlist().top_circuit().each_net()}
    if None in ports.values() or len(set(ports.values())) != len(ports) or nets != set(ports.values()):
        raise ValueError("GDS terminals are shorted or have open conductors")
    if any(net_at("diffusion", cut.bbox().center()) != ports["B"]
           for island in tap_active.each() for cut in (layers["diffusion_contact"] & db.Region(island)).each()):
        raise GdsStructureError("A body tap does not reach the B terminal")
    meters = inputs.dbu_nm * NM
    groups = {"A": [], "B": [], "S": []}
    active_dims = set()
    for island in sorted(unit_active.each(), key=lambda p: p.bbox().left):
        channels = (db.Region(island) & layers["poly"]).merged()
        if channels.is_empty() or (dims and channels.count() != dims["NF"]):
            raise ValueError("GDS finger count differs from the declared device")
        side, gates, sizes = set(), [], set()
        for channel in sorted(channels.each(), key=lambda p: p.bbox().left):
            box = channel.bbox()
            size = box.height(), box.width()
            if not channel.is_box() or (dims and size != (dims["W"], dims["L"])):
                raise ValueError("GDS channel width or length differs from the declared device")
            if layers["diffusion"].interacting(db.Region(channel)).count() != 2:
                raise ValueError("Channel does not separate two diffusion regions")
            y = box.center().y
            gate = net_at("poly", box.center())
            diffusion = {net_at("diffusion", db.Point(x, y)) for x in (box.left - 1, box.right + 1)}
            for key, g, d in (("A", "GA", "DA"), ("B", "GB", "DB"), ("S", "S", "S")):
                if gate == ports[g] and diffusion == {ports["S"], ports[d]}:
                    side.add(key)
                    break
            else:
                raise ValueError("Channel gate, drain and source do not reach the expected terminals")
            gates.append(_channel(channel, meters))
            sizes.add(size)
        if len(side) != 1:
            raise ValueError("Fingers on an active island reach different terminal pairs")
        owner = side.pop()
        groups[owner].append(tuple(gates))
        if owner != "S":
            active_dims.update((len(gates), *size) for size in sizes)
    if len(groups["A"]) != 2 or len(groups["B"]) != 2 or len(groups["S"]) not in (0, 2):
        raise ValueError("Expected two active units per side and zero or two source-tied dummies")
    if len(active_dims) != 1:
        raise ValueError("GDS active units differ in finger count or channel width or length")
    texts = {}
    for name in ("metal1", "metal3"):
        iterator = top.begin_shapes_rec(layout.layer(*_layer(inputs, name, "label")))
        while not iterator.at_end():
            shape = iterator.shape()
            if shape.is_text():
                point = iterator.trans() * db.Point(shape.text.x, shape.text.y)
                texts.setdefault(shape.text_string, []).append((name, point))
            iterator.next()
    if sorted(texts) != sorted(PORTS) or any(
            len(texts[pin]) != 1 or texts[pin][0][0] != _pin_metal(pin)
            or net_at(*texts[pin][0]) != ports[pin] for pin in PORTS if pin in texts):
        raise GdsStructureError("GDS port labels do not sit on the S, B, GA, GB, DA and DB terminals")

    gates = {f"{side}{i}": group for side in "AB" for i, group in enumerate(groups[side])}
    routing = {f"{pin.lower()}_bus_a_minus_b_ohm": bus_ohms[f"{pin}A"] - bus_ohms[f"{pin}B"]
               for pin in ("G", "D")}
    return gates, routing
