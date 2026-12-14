# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Routed current mirror and cascode pair, their CDL and GDS measurements.

W is the per-finger width and L the drawn gate length, both in nm. As in other
project netlists, the CDL W is the total width of all NF fingers. Units sit in
one row. The body terminal B is the shared well and needs an external tap.
"""

from dataclasses import replace
from types import MappingProxyType

from generators.analog.diff_pair_cc import (METALS, NM, _box, _channel, _layer, _refuse_shorts,
                                            _signal, _source, _tie_dummy, centroid)
from generators.pcells.hvt_rules import threshold_rules
from generators.pcells.mos import MOSGeometry, SVT_DEVICES, _copy_pitch, mos
from generators.pcells.tapvia import Inputs, ROOT
from generators.sram.lef import extract_wiring

LENGTHS_NM = (50, 120, 400)
RATIOS = (1, 2, 4)
PATTERNS = ("interdigitated", "lumped")
MIRROR, CASCODE = "current_mirror_cc", "cascode_pair"
MIRROR_PINS = ("D_REF", "D_OUT", "S", "B")
CASCODE_PINS = ("G_IN", "G_CAS", "D_OUT", "S", "B")
# Terminal nets of each unit kind; a dummy ties all three terminals to S.
NETS = {"R": ("D_REF", "G", "S"), "O": ("D_OUT", "G", "S"), "I": ("MID", "G_IN", "S"),
        "C": ("D_OUT", "G_CAS", "MID"), "X": ("S", "S", "S")}

def supported(device, *, W, L, NF=1, root=ROOT):
    """Refuse devices, lengths and dimensions outside the supported set."""
    if device not in SVT_DEVICES or L not in LENGTHS_NM:
        raise ValueError(f"Expected nfet_core or pfet_core with L in {LENGTHS_NM} nm")
    Inputs(root).parameters(device, dict(W=W, L=L, NF=NF, M=1))

def unit_order(ratio, pattern="interdigitated", dummies=True):
    """Left-to-right unit names: two reference units and 2*ratio output units."""
    if type(ratio) is not int or ratio not in RATIOS or pattern not in PATTERNS or type(dummies) is not bool:
        raise ValueError("Expected ratio 1, 2 or 4, a known pattern and boolean dummies")
    outputs = [f"O{i}" for i in range(2 * ratio)]
    order = (["R0", "R1", *outputs] if pattern == "lumped" else [*outputs[:ratio], "R0", "R1", *outputs[ratio:]])
    return ("XL", *order, "XR") if dummies else tuple(order)

def _cascode_order(dummies):
    if type(dummies) is not bool: raise ValueError("Expected boolean dummies")
    return ("XL", "I0", "C0", "XR") if dummies else ("I0", "C0")

def _build(inputs, device, W, L, NF, order, gates, drains):
    """Place units; route S on M1, gate buses above and drain buses below on M3."""
    unit = mos(device, W=W, L=L, NF=NF, M=1, root=inputs.root)
    by_layer = {name: [r for r in unit.rectangles if (r.layer, r.datatype) == _layer(inputs, name)]
                for name in inputs.layers}
    pitch = int(_copy_pitch(inputs, by_layer))
    if "MID" in drains:
        # The input drain and the cascode source stems face each other on M2.
        x, margin = inputs.rule("VIA2.1"), inputs.rule("METAL1.4")
        left, right = (inputs.landing("metal2", [("via2", (r.x1 + margin, 0, r.x1 + margin + x, x))])
            for r in (min(unit.terminals["S"], key=lambda r: r.x1), max(unit.terminals["D"], key=lambda r: r.x1)))
        pitch = max(pitch, int(-(-(right[2] - left[0] + inputs.rule("METAL2.2")) // inputs.grid) * inputs.grid))
    body = unit.terminals["B"][0]
    shared = [body, *(r for name in inputs.operands("implant", "OR") for r in by_layer[name])]
    local = tuple(r for r in unit.rectangles if r not in shared and r not in by_layer["metal1"])
    placements = {name: i * pitch for i, name in enumerate(order)}
    shared = [replace(r, x2=r.x2 + max(placements.values())) for r in shared]
    routes = {net: [] for net in ("S", *gates, *drains)}
    ties = []
    for name, dx in placements.items():
        pads = {pin: [replace(r, x1=r.x1 + dx, x2=r.x2 + dx) for r in unit.terminals[pin]]
                for pin in ("D", "G", "S")}
        for pin, net in zip(("D", "G", "S"), NETS[name[0]]):
            if name[0] != "X" or pin != "G": routes[net].extend(pads[pin])
        if name[0] == "X":
            # The outer diffusion keeps the tie clear of the neighbouring stems.
            _tie_dummy(inputs, ties, pads["G"][0], pads["S" if name == "XL" else "D"][0])
            ties.extend(pads["G"])
    tail = _source(inputs, routes["S"], tuple(routes["S"]))
    routes["S"].extend(ties)
    step = inputs.rule("VIA2.1") + 2 * inputs.rule("METAL3.3") + inputs.rule("METAL3.5")
    high = unit.terminals["G"][0].y2
    buses = {"S": tail}
    for nets, origin, sign in ((gates, high, 1), (drains, tail.y1, -1)):
        for i, net in enumerate(nets, 1):
            buses[net] = _signal(inputs, routes[net], tuple(routes[net]), origin + sign * i * step)
    return local, placements, shared, routes, buses

def _check_shorts(inputs, nets):
    import klayout.db as db

    _refuse_shorts([{layer: db.Region([db.Box(*_box(r)) for r in rs if (r.layer, r.datatype) == _layer(inputs, layer)])
                     for layer in (*METALS, "via1", "via2")} for rs in nets])

def _mirror(W, L, NF, ratio, device, pattern, dummies, root):
    supported(device, W=W, L=L, NF=NF, root=root)
    inputs = Inputs(root)
    design = _build(inputs, device, W, L, NF, unit_order(ratio, pattern, dummies), ("G",), ("D_REF", "D_OUT"))
    routes, buses = design[3:]
    # Diode strap: an M3 riser that reaches only the gate and reference-drain buses.
    ref, gate = buses["D_REF"], buses["G"]
    routes["DIODE"] = [inputs.rectangle("metal3", (ref.x1, ref.y1, ref.x1 + ref.y2 - ref.y1, gate.y2))]
    _check_shorts(inputs, [routes["S"], routes["D_OUT"], routes["G"] + routes["D_REF"] + routes["DIODE"]])
    return inputs, *design

def _cascode(W, L, NF, device, dummies, short_bias_to_in, root):
    supported(device, W=W, L=L, NF=NF, root=root)
    inputs = Inputs(root)
    design = _build(inputs, device, W, L, NF, _cascode_order(dummies), ("G_IN", "G_CAS"), ("MID", "D_OUT"))
    routes, buses = design[3:]
    if short_bias_to_in:
        low, high = buses["G_IN"], buses["G_CAS"]
        routes["G_IN"].append(inputs.rectangle("metal3", (low.x1, low.y1, high.x2, high.y2)))
    _check_shorts(inputs, routes.values())
    return inputs, *design

def _geometry(design, pins):
    _, local, placements, shared, routes, buses = design
    cores = [replace(r, x1=r.x1 + dx, x2=r.x2 + dx) for dx in placements.values() for r in local]
    terminals = {pin: (shared[0] if pin == "B" else buses[pin],) for pin in pins}
    return MOSGeometry(tuple(cores + shared + sum(routes.values(), [])), MappingProxyType(terminals))

def current_mirror_cc(*, W, L, NF=1, ratio=2, device="nfet_core", pattern="interdigitated", dummies=True, root=ROOT):
    """Return a diode-connected mirror with pins D_REF, D_OUT, S and B."""
    return _geometry(_mirror(W, L, NF, ratio, device, pattern, dummies, root), MIRROR_PINS)

def cascode_pair(*, W, L, NF=1, device="nfet_core", dummies=True, short_bias_to_in=False, root=ROOT):
    """Return a series input/cascode pair; a requested gate short is refused."""
    return _geometry(_cascode(W, L, NF, device, dummies, short_bias_to_in, root), CASCODE_PINS)

def _write(path, top_name, design):
    """Write timestamp-free GDS with one named cell per unit and per net."""
    import klayout.db as db

    inputs, local, placements, shared, routes, _ = design
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm / 1000)
    top = layout.create_cell(top_name)

    def put(cell, rectangles):
        for r in rectangles:
            cell.shapes(layout.layer(r.layer, r.datatype)).insert(db.Box(*_box(r)))
    put(top, shared)
    cells = [(name, local, dx) for name, dx in placements.items()]
    for name, rectangles, dx in cells + [(f"net_{net}", rectangles, 0) for net, rectangles in routes.items()]:
        cell = layout.create_cell(f"{top_name}_{name}")
        put(cell, rectangles)
        top.insert(db.CellInstArray(cell.cell_index(), db.Trans(dx, 0)))
    options = db.SaveLayoutOptions()
    options.set_format_from_filename("layout.gds")
    options.gds2_write_timestamps = False
    layout.write(str(path), options)

def write_mirror_gds(path, *, W, L, NF=1, ratio=2, device="nfet_core", pattern="interdigitated", dummies=True,
                     root=ROOT):
    _write(path, MIRROR, _mirror(W, L, NF, ratio, device, pattern, dummies, root))

def write_cascode_gds(path, *, W, L, NF=1, device="nfet_core", dummies=True, short_bias_to_in=False, root=ROOT):
    _write(path, CASCODE, _cascode(W, L, NF, device, dummies, short_bias_to_in, root))

def _cdl(name, pins, order, device, W, L, NF, root):
    supported(device, W=W, L=L, NF=NF, root=root)
    size = f"{device} W={float(W) * int(NF):.12g}n L={float(L):.12g}n NF={int(NF)} M=1"
    # The mirror's gate net is the reference drain after diode connection.
    cards = [f"M{unit} {' '.join('D_REF' if net == 'G' else net for net in NETS[unit[0]])} B {size}" for unit in order]
    return "\n".join([f".SUBCKT {name} {' '.join(pins)}", *cards, f".ENDS {name}"]) + "\n"

def mirror_cdl(*, W, L, NF=1, ratio=2, device="nfet_core", pattern="interdigitated", dummies=True, root=ROOT):
    return _cdl(MIRROR, MIRROR_PINS, unit_order(ratio, pattern, dummies), device, W, L, NF, root)

def cascode_cdl(*, W, L, NF=1, device="nfet_core", dummies=True, root=ROOT):
    return _cdl(CASCODE, CASCODE_PINS, _cascode_order(dummies), device, W, L, NF, root)

def _extract(path, top_name, port_names, W, L, NF, device, root):
    """Return polarity, port nets, all nets, unit channels and well continuity."""
    if isinstance(NF, bool): raise ValueError("NF must be a number, not a boolean")
    import klayout.db as db

    inputs = Inputs(root)
    layout = db.Layout()
    layout.read(str(path))
    tops = layout.top_cells()
    if [cell.name for cell in tops] != [top_name] or layout.dbu != float(inputs.dbu_nm / 1000):
        raise ValueError(f"Expected {top_name} as the only top cell, in the technology database unit")
    top = tops[0]

    def region(cell, layer):
        return db.Region(cell.begin_shapes_rec(layout.layer(*_layer(inputs, layer)))).merged()

    threshold = threshold_rules(inputs)
    drawn = {"active", "poly", "contact", "via1", "via2", *METALS, threshold.markers["svt"],
             *inputs.operands("well", "OR"), *inputs.operands("implant", "OR")}
    used = {(layout.get_info(i).layer, layout.get_info(i).datatype)
            for i in layout.layer_indexes() if not db.Region(top.begin_shapes_rec(i)).is_empty()}
    if not used <= {_layer(inputs, name) for name in drawn}:
        # Wiring above metal3 or other masks would escape the connectivity check.
        raise ValueError("GDS uses layers that this generator never draws")
    layers = {name: region(top, name) for name in ("poly", "via1", "via2", *METALS)}
    active = region(top, "active")
    gate_area = active & layers["poly"]
    foreign = (threshold.markers["hvt"], *threshold.rules["PRJ.VT.1"]["excluded_layers"])
    if (not (gate_area - region(top, threshold.markers["svt"])).is_empty()
            or any(not gate_area.interacting(region(top, mark)).is_empty() for mark in foreign)):
        raise ValueError("GDS gates are not standard-threshold devices")
    gated = active.interacting(gate_area)
    taps = {kind: inputs.tap_layers(kind) for kind in ("ptap", "ntap")}
    found = [name for name, body, other in zip(SVT_DEVICES, ("ptap", "ntap"), ("ntap", "ptap"))
             if all((gated - region(top, m)).is_empty() for m in (taps[body]["well"], taps[other]["implant"]))
             and all((gated & region(top, m)).is_empty() for m in (taps[other]["well"], taps[body]["implant"]))]
    if len(found) != 1 or device not in (None, found[0]):
        raise ValueError("GDS implant or well disagrees with device polarity")
    dims = None if W is None and L is None else inputs.parameters(found[0], dict(W=W, L=L, NF=NF, M=1))[1]
    # B is one pin, so one well polygon must hold every device, dummies included.
    body = taps["ptap" if found[0] == SVT_DEVICES[0] else "ntap"]["well"]
    wells = db.Region(top.begin_shapes_rec(layout.layer(*_layer(inputs, body))))
    wells.min_coherence = True  # Shapes that meet only at a corner stay apart.
    body_connected = any((active - db.Region(well)).is_empty() for well in wells.merged().each())

    layers["diffusion"] = (active - layers["poly"]).merged()
    contacts = region(top, "contact")
    connections = [("metal1", "via1", "metal2"), ("metal2", "via2", "metal3")]
    for lower in ("poly", "diffusion"):
        layers[f"{lower}_contact"] = contacts.inside(layers[lower])
        connections.append((lower, f"{lower}_contact", "metal1"))
    if not (contacts - (layers["poly_contact"] + layers["diffusion_contact"])).is_empty():
        raise ValueError("Contact lies outside its gate or diffusion")
    for lower, cut, upper in connections:
        if not (layers[cut] - (layers[lower] & layers[upper])).is_empty(): raise ValueError(f"Open {cut} landing")
    graph = extract_wiring(top_name, layout.dbu, layers, connections)

    def net_at(layer, point):
        net = graph.probe_net(layers[layer], point)
        if net is None: raise ValueError(f"No {layer} net at a probed point")
        return net.cluster_id

    ports = {}
    for pin in port_names:
        matches = [i for i in top.each_inst() if i.cell.name == f"{top_name}_net_{pin}"]
        layer = "metal1" if pin == "S" else "metal3"
        bus = region(matches[0].cell, layer).transformed(matches[0].cplx_trans) if len(matches) == 1 else None
        if bus is None or bus.is_empty(): raise ValueError(f"Missing or ambiguous GDS terminal {pin}")
        box = bus.bbox()
        ports[pin] = net_at(layer, db.Point(box.center().x, box.bottom) if pin == "S" else box.center())

    meters = inputs.dbu_nm * NM
    units = []
    for island in sorted(active.each(), key=lambda p: p.bbox().left):
        channels = (db.Region(island) & layers["poly"]).merged()
        if channels.is_empty() or (dims and channels.count() != dims["NF"]):
            raise ValueError("GDS finger count differs from the declared device")
        fingers = []
        for channel in sorted(channels.each(), key=lambda p: p.bbox().left):
            box = channel.bbox()
            if not channel.is_box() or (dims and (box.height(), box.width()) != (dims["W"], dims["L"])):
                raise ValueError("GDS channel width or length differs from the declared device")
            if layers["diffusion"].interacting(db.Region(channel)).count() != 2:
                raise ValueError("Channel does not separate two diffusion regions")
            diffusion = frozenset(net_at("diffusion", db.Point(x, box.center().y))
                                  for x in (box.left - 1, box.right + 1))
            fingers.append((net_at("poly", box.center()), diffusion, _channel(channel, meters),
                            (box.height() * meters, box.width() * meters)))
        units.append(fingers)
    nets = {n.cluster_id for n in graph.netlist().top_circuit().each_net()}
    return found[0], ports, nets, units, body_connected

def _classify(units, role_of):
    """Give every unit one role and require the same role from all its fingers."""
    roles = []
    for fingers in units:
        found = {role_of(gate, diffusion) for gate, diffusion, *_ in fingers}
        if len(found) != 1 or None in found: raise ValueError("Channel terminals do not reach the expected nets")
        roles.append(found.pop())
    return roles

def _summary(found, roles, units, ports):
    """Common results, with one (role, drain, gate, source, W_m, L_m) entry per channel."""
    names = {net: pin.lower() for pin, net in reversed(ports.items())}
    devices = []
    for role, fingers in zip(roles, units):
        for gate, diffusion, _, (width, length) in fingers:
            ordered = sorted(diffusion, key=lambda net: net == ports[NETS[role][2]])
            nodes = (names.get(n, f"n{n}") for n in (ordered[0], gate, ordered[-1]))
            devices.append((role, *nodes, float(width), float(length)))
    return dict(device=found, devices=devices, dummy_units=roles.count("X"),
                has_dummies=roles.count("X") == 2 and roles[0] == roles[-1] == "X")

def read_mirror_gds(path, *, W=None, L=None, NF=1, ratio=2, device=None, root=ROOT):
    """Measure unit counts, centroid offset (m), dummies, well and the diode strap."""
    if isinstance(ratio, bool): raise ValueError("ratio must be a number, not a boolean")
    pins = ("S", "D_REF", "D_OUT", "G")
    found, ports, nets, units, body_connected = _extract(path, MIRROR, pins, W, L, NF, device, root)
    s, ref, out, gate = (ports[p] for p in pins)
    if len({s, ref, out}) != 3 or gate in (s, out): raise ValueError("Mirror terminals are shorted")

    def role_of(g, diffusion):
        if g == s and diffusion == {s}: return "X"
        return {frozenset((s, ref)): "R", frozenset((s, out)): "O"}.get(diffusion) if g == gate else None
    roles = _classify(units, role_of)
    if not {"R", "O"} <= set(roles): raise ValueError("GDS lacks reference or output units")
    if gate == ref and nets != set(ports.values()): raise ValueError("GDS has open conductors")
    a, b = (centroid([f[2] for r, fingers in zip(roles, units) if r == side for f in fingers]) for side in "RO")
    return _summary(found, roles, units, ports) | dict(ref_units=roles.count("R"), out_units=roles.count("O"),
        body_connected=body_connected, ratio_ok=(roles.count("R"), roles.count("O")) == (2, 2 * ratio),
        diode_connected=gate == ref, dx_m=a[0] - b[0], dy_m=a[1] - b[1])

def read_cascode_gds(path, *, W=None, L=None, NF=1, device=None, root=ROOT):
    """Check the series MID bridge, gate isolation, dummies, well and equal channels."""
    pins = ("S", "D_OUT", "MID", "G_IN", "G_CAS")
    found, ports, nets, units, body_connected = _extract(path, CASCODE, pins, W, L, NF, device, root)
    s, out, mid, g_in, g_cas = (ports[p] for p in pins)
    if s == out: raise ValueError("Cascode output is shorted to its source")

    def role_of(g, diffusion):
        if g == s and diffusion == {s}: return "X"
        return "I" if s in diffusion else "C" if out in diffusion else None
    roles = _classify(units, role_of)
    if roles.count("I") != 1 or roles.count("C") != 1:
        raise ValueError("Expected one input unit and one cascode unit")
    lower, upper = (units[roles.index(role)] for role in "IC")
    inner = [f[1] - {s} for f in lower] + [f[1] - {out} for f in upper]
    mid_connected = mid not in (s, out) and all(side == {mid} for side in inner)
    gates_isolated = ({f[0] for f in lower} == {g_in} and {f[0] for f in upper} == {g_cas}
                      and g_in != g_cas and not {g_in, g_cas} & {s, mid, out})
    if mid_connected and gates_isolated and nets != set(ports.values()):
        raise ValueError("GDS has open conductors")
    return _summary(found, roles, units, ports) | dict(mid_connected=mid_connected, gates_isolated=gates_isolated,
        body_connected=body_connected, equal_channels=[f[3] for f in lower] == [f[3] for f in upper])
