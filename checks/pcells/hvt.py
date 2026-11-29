# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Inspect the installed HVT variants after GDS serialization."""
import itertools
from pathlib import Path
import random

DEVICES = {"nfet_hvt": "nfet_core", "pfet_hvt": "pfet_core"}


def samples(root, core):
    from checks.pcells.sampling import axes, number, SEED

    bounds = axes(core, {}, root)
    rng = random.Random(SEED)
    points = list(itertools.product(*[(lo, hi) for lo, hi, _ in bounds.values()]))
    points.append(tuple((lo + hi) // (2 * grid) * grid for lo, hi, grid in bounds.values()))
    for _ in range(5):
        points.append(tuple(rng.randint(int(lo / grid), int(hi / grid)) * grid
                            for lo, hi, grid in bounds.values()))
    for point, (drawn_m, dummies) in itertools.product(points, itertools.product(("off", "on"), repeat=2)):
        yield dict(zip(bounds, map(number, point)), drawn_m=drawn_m, dummies=dummies)


def write_gds(db, layout, path, *, write_context_info=False):
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    options.write_context_info = write_context_info
    layout.write(str(path), options)


def read_gds(db, path):
    layout = db.Layout()
    layout.read(str(path))
    for cell in layout.each_cell():
        assert not (cell.is_pcell_variant() or cell.is_library_cell()), (
            f"{path}: GDS restored live cell {cell.name!r}"
        )
    return layout


def region(db, layout, cell, pair):
    index = layout.find_layer(*pair)
    return db.Region() if index is None else db.Region(cell.begin_shapes_rec(index))


def boxes(material):
    return sorted((p.bbox() for p in material.each_merged()), key=lambda b: b.left)


def check_markers(gates, marker, well, inputs, tech):
    rules = tech.rules
    width, space, enclosure = (int(inputs.rule_dbu(rules[rid]))
                               for rid in ("PRJ.VTH.1", "PRJ.VTH.2", "PRJ.VTH.3"))
    assert (gates.sized(enclosure) - marker).is_empty(), "Incomplete HVT gate enclosure"
    assert (marker - well).is_empty(), "HVT marker outside body well"
    gate_boxes, marks = boxes(gates), boxes(marker)
    assert len(marks) == len(gate_boxes), "Expected one HVT marker per finger"
    assert all(p.is_box() for p in marker.each_merged()), "Nonrectangular HVT marker"
    assert all(g.enlarged(enclosure).inside(m) for g, m in zip(gate_boxes, marks)), "HVT marker pairing"
    assert all(min(b.width(), b.height()) >= width for b in marks), "HVT marker width"
    assert all(b.left - a.right >= space for a, b in zip(marks, marks[1:])), "HVT marker spacing"


def inspect(db, layout, inputs, tech, contract, p):
    top = layout.top_cell()
    assert top is not None, "GDS has no top cell"
    layers = {name: region(db, layout, top, pair) for name, pair in tech.drawings.items()}
    active, poly = layers["active"], layers["poly"]
    well, implant, marker = (layers[name] for name in contract["class_key"])
    gates = active & poly
    active_boxes, gate_boxes = boxes(active), boxes(gates)
    assert all(g.is_box() for g in gates.each_merged()), "Nonrectangular channel"
    copies = p["M"] if p["drawn_m"] == "on" else 1
    nf = p["NF"]
    assert len(active_boxes) == copies and len(gate_boxes) == copies * nf, "MOS copy or finger count"
    for j, diffusion in enumerate(active_boxes):
        for gate in gate_boxes[j * nf:(j + 1) * nf]:
            assert diffusion.left < gate.left < gate.right < diffusion.right, "Gate outside its active group"
            assert gate.width() * inputs.dbu_nm == p["L"], "Drawn gate length"
            assert gate.height() * inputs.dbu_nm == p["W"], "Per-finger channel width"
    field_poly = poly.not_interacting(active)
    field_boxes = boxes(field_poly)
    assert len(field_boxes) == (2 * copies if p["dummies"] == "on" else 0), "Field dummy count"
    if field_boxes:
        assert all(left.right < a.left < a.right < right.left
                   for a, left, right in zip(active_boxes, field_boxes[::2], field_boxes[1::2])), "Dummy placement"
    assert (marker & field_poly).is_empty(), "HVT marker on field dummy"
    for role in ("well", "implant"):
        other_layers = inputs.operands(role, "OR") - {contract[role]}
        assert all(layers[name].is_empty() for name in other_layers), f"Unexpected {role} layer"
    assert (active - implant).is_empty(), "Implant coverage of active"
    assert len(boxes(implant)) == 1, "Shared implant"
    assert (active.sized(int(inputs.rule("ACTIVE.3"))) - well).is_empty(), "Well enclosure of active"
    assert len(boxes(well)) == 1, "Shared body well"
    assert layers[tech.markers["svt"]].is_empty(), "SVT marker in HVT variant"
    for excluded in tech.rules["PRJ.VT.1"]["excluded_layers"]:
        assert layers[excluded].is_empty(), "Thick oxide in thin-oxide variant"
    check_markers(gates, marker, well, inputs, tech)
    return gates, marker, well


def new_layout(db, inputs):
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm / 1000)
    return layout


def place_variant(db, layout, device, parameters):
    # Call the native library directly, and place the proxy so GDS saves it.
    variant = layout.create_cell(device, "ZPDK45", parameters)
    assert variant is not None, f"Could not create {device}"
    top = layout.create_cell("VARIANT")
    top.insert(db.CellInstArray(variant.cell_index(), db.Trans()))
    return variant


def load_gds(db, layout, path):
    write_gds(db, layout, path)
    loaded = read_gds(db, path)
    assert loaded.dbu == layout.dbu
    return loaded


def compare_shared_geometry(db, hvt, svt, tech):
    """Compare the HVT and SVT GDS outside the two threshold marker layers."""
    markers = {tech.drawings[name] for name in tech.markers.values()}

    def shared_shapes(layout):
        result = {}
        for index in layout.layer_indexes():
            info = layout.get_info(index)
            pair = (info.layer, info.datatype)
            if pair not in markers:
                # Include shape decomposition, even where rectangles overlap.
                material = region(db, layout, layout.top_cell(), pair)
                result[pair] = sorted(str(p) for p in material.each())
        return result

    assert shared_shapes(hvt) == shared_shapes(svt), "HVT changed non-marker geometry"


def expect_failure(diagnostic, check, *args):
    try:
        check(*args)
    except AssertionError as exc:
        assert str(exc) == diagnostic, f"Expected {diagnostic!r}, got {str(exc)!r}"
        return 1
    raise AssertionError(f"Control passed without reporting {diagnostic!r}")


def check_stored_oxide(db, layout, inputs, tech, contract, p, oxide, path, altered_path):
    clean = load_gds(db, layout, path)
    _, marker, _ = inspect(db, clean, inputs, tech, contract, p)
    clean_area = marker.area()
    marker_pair = tech.drawings[contract["marker"]]
    oxide_pair = tech.drawings[oxide]

    instance, = clean.top_cell().each_inst()
    child = instance.cell
    marker_index = clean.find_layer(*marker_pair)
    shape, = child.shapes(marker_index).each()
    assert shape.is_box() or shape.is_polygon(), "Expected one stored HVT marker polygon"
    polygon = shape.polygon
    child.move(child, marker_index, clean.layer(*oxide_pair))

    altered = load_gds(db, clean, altered_path)
    expect_failure("Thick oxide in thin-oxide variant", inspect, db, altered, inputs, tech, contract, p)
    hvt = region(db, altered, altered.top_cell(), marker_pair)
    thick = region(db, altered, altered.top_cell(), oxide_pair)
    assert hvt.is_empty(), "HVT marker remains after the stored substitution"
    assert (thick ^ db.Region(polygon)).is_empty(), "Stored oxide marker changed coordinates"

    restored = read_gds(db, path)
    _, marker, _ = inspect(db, restored, inputs, tech, contract, p)
    assert restored.dbu == layout.dbu and marker.area() == clean_area, "Original GDS changed"
    return dict(clean_hvt_area_dbu2=clean_area, substituted_hvt_area_dbu2=hvt.area(),
                substituted_oxide_area_dbu2=thick.area(), restored_hvt_area_dbu2=marker.area())


def with_layers(layout, tech, changes):
    altered = layout.dup()
    top = altered.top_cell()
    top.flatten(True)
    for name, material in changes.items():
        shapes = top.shapes(altered.layer(*tech.drawings[name]))
        shapes.clear()
        shapes.insert(material)
    return altered


def check_marker_controls(db, gates, marker, well, inputs, tech):
    step = int(inputs.grid)
    first, second, third, *_ = boxes(marker)
    gate = boxes(gates)[0]
    rest = marker - db.Region(first)
    width, space = (int(inputs.rule_dbu(tech.rules[rid])) for rid in ("PRJ.VTH.1", "PRJ.VTH.2"))
    merged = rest | db.Region(first + second)
    orphan = first.moved(second.right + space - first.left, 0)
    assert orphan.right + space <= third.left, "No room for the unpaired-marker control"
    # Trim each marker with its gate so the undersized marker still encloses it.
    trim_x, trim_y = first.width() - width + step, first.height() - width + step
    narrow_gate = db.Box(gate.left, gate.bottom, gate.right - trim_x, gate.top)
    short_gate = db.Box(gate.left, gate.bottom, gate.right, gate.top - trim_y)
    other_gates = gates - db.Region(gate)
    cases = (
        ("Incomplete HVT gate enclosure", gates, rest),
        ("Incomplete HVT gate enclosure", gates,
         rest | db.Region(db.Box(first.left, first.bottom, first.right, first.top - step))),
        ("HVT marker outside body well", gates,
         rest | db.Region(db.Box(first.left, first.bottom, first.right, well.bbox().top + step))),
        ("Expected one HVT marker per finger", gates, merged),
        ("Nonrectangular HVT marker", gates,
         marker | db.Region(db.Box(first.left, first.bottom, first.left + step, first.top + step))),
        ("HVT marker pairing", gates, merged | db.Region(orphan)),
        ("HVT marker width", other_gates | db.Region(narrow_gate),
         rest | db.Region(db.Box(first.left, first.bottom, first.right - trim_x, first.top))),
        ("HVT marker width", other_gates | db.Region(short_gate),
         rest | db.Region(db.Box(first.left, first.bottom, first.right, first.top - trim_y))),
        ("HVT marker spacing", gates,
         rest | db.Region(db.Box(first.left, first.bottom, second.left - space + step, first.top))),
    )
    return sum(expect_failure(diagnostic, check_markers, channels, marks, well, inputs, tech)
               for diagnostic, channels, marks in cases)


def check_geometry_controls(db, layout, inputs, tech, contract, p):
    def drawing(name):
        return region(db, layout, layout.top_cell(), tech.drawings[name])

    count = expect_failure("GDS has no top cell", inspect, db, new_layout(db, inputs), inputs, tech, contract, p)
    gates, marker, well = inspect(db, layout, inputs, tech, contract, p)
    count += check_marker_controls(db, gates, marker, well, inputs, tech)
    step = int(inputs.grid)
    active, poly = drawing("active"), drawing("poly")
    implant = drawing(contract["implant"])
    gate, diffusion = boxes(gates)[0], boxes(active)[0]
    right = db.Box(gate.right - step, gate.bottom, gate.right, gate.top)
    upper = db.Box(gate.left, gate.top - step, gate.right, gate.top)
    clipped = db.Box(diffusion.left, diffusion.bottom, gate.left, diffusion.top)
    field = poly.not_interacting(active)
    dummy_box = boxes(field)[0]
    dummy = field.interacting(db.Region(dummy_box))
    misplaced = dummy.moved(diffusion.left - dummy_box.left, diffusion.bottom - dummy_box.top - step)
    first_mark = boxes(marker)[0]
    dummy_overlap = db.Box(dummy_box.right - step, first_mark.bottom, first_mark.right, first_mark.top)
    body = well.bbox()
    required_top = active.bbox().top + int(inputs.rule("ACTIVE.3"))
    well_trim = db.Box(body.left, required_top - step, body.right, body.top)
    edge = layout.top_cell().bbox()
    island = db.Region(db.Box(edge.right + step, edge.bottom, edge.right + 2 * step, edge.bottom + step))
    cases = [
        ("Nonrectangular channel", {"poly": poly - db.Region(right & upper)}),
        ("MOS copy or finger count", {"poly": poly - db.Region(gate)}),
        ("MOS copy or finger count", {"active": active | island}),
        ("Gate outside its active group", {"active": active - db.Region(clipped)}),
        ("Drawn gate length", {"poly": poly - db.Region(right)}),
        ("Per-finger channel width", {"poly": poly - db.Region(upper)}),
        ("Field dummy count", {"poly": poly - dummy}),
        ("Dummy placement", {"poly": (poly - dummy) | misplaced}),
        ("HVT marker on field dummy", {contract["marker"]: marker | db.Region(dummy_overlap)}),
        ("Implant coverage of active", {contract["implant"]: implant - active}),
        ("Shared implant", {contract["implant"]: implant | island}),
        ("Well enclosure of active", {contract["well"]: well - db.Region(well_trim)}),
        ("Shared body well", {contract["well"]: well | island}),
        ("SVT marker in HVT variant", {tech.markers["svt"]: gates}),
    ]
    for excluded in tech.rules["PRJ.VT.1"]["excluded_layers"]:
        cases.append(("Thick oxide in thin-oxide variant", {excluded: gates}))
    for role in ("well", "implant"):
        for other in sorted(inputs.operands(role, "OR") - {contract[role]}):
            cases.append((f"Unexpected {role} layer", {other: active}))
    return count + sum(expect_failure(diagnostic, inspect, db, with_layers(layout, tech, changes),
                                      inputs, tech, contract, p) for diagnostic, changes in cases)


def body_nets(db, layout, tech, contract, tap_implant, tap_pad):
    def drawing(name):
        return region(db, layout, layout.top_cell(), tech.drawings[name])

    active, poly = drawing("active"), drawing("poly")
    well = drawing(contract["well"])
    tap_active = (active & drawing(tap_implant)) - poly
    cuts = drawing("contact")
    tap_cuts = cuts.interacting(tap_active)
    assert not tap_cuts.is_empty(), "External tap has no contact"
    device_cuts = cuts - tap_cuts
    nets = db.LayoutToNetlist("body_coupon", layout.dbu)
    layers = dict(well=well, tap=tap_active, sd=(active - tap_active) - poly, poly=poly,
                  cuts=cuts, metal1=drawing("metal1"),
                  via1=drawing("via1"), metal2=drawing("metal2"))
    for name, material in layers.items():
        nets.register(material, name)
        nets.connect(material)
    for a, b in (("well", "tap"), ("tap", "cuts"), ("sd", "cuts"), ("poly", "cuts"),
                 ("cuts", "metal1"), ("metal1", "via1"), ("via1", "metal2")):
        nets.connect(layers[a], layers[b])
    nets.extract_netlist()

    def probe(layer, point):
        net = nets.probe_net(layers[layer], point)
        # The extractor can return a linked net through another layer at the
        # probe point. Also require material on the layer being probed.
        assert net is not None and any(p.inside(point) for p in layers[layer].each_merged()), f"No {layer} net at {point}"
        return net.cluster_id

    body = probe("metal1", tap_pad)
    gates = boxes(active & poly)
    assert all(probe("well", b.center()) == body for b in gates), "Body is disconnected from external tap"
    assert all(probe("cuts", b.center()) != body for b in boxes(device_cuts)), "Body short to a device contact"
    field_poly = poly.not_interacting(active)
    dummy_cuts = boxes(device_cuts.interacting(field_poly))
    assert len(dummy_cuts) == len(boxes(field_poly)) > 0, "Missing dummy contact"
    first_diffusion = boxes(device_cuts.interacting(layers["sd"]))[0]
    source = probe("cuts", first_diffusion.center())
    assert all(probe("cuts", b.center()) == source for b in dummy_cuts), "Field dummy is disconnected from source"


def check_body_controls(db, layout, inputs, tech, contract, tap_implant, tap_pad, well_gap_y):
    def drawing(name):
        return region(db, layout, layout.top_cell(), tech.drawings[name])

    cuts, active, poly, metal1 = (drawing(name) for name in ("contact", "active", "poly", "metal1"))
    tap = (active & drawing(tap_implant)) - poly
    tap_cuts = cuts.interacting(tap)
    source_cut = boxes((cuts - tap_cuts).interacting(active - poly))[0]
    dummy_cut = boxes(cuts.interacting(poly.not_interacting(active)))[0]
    well_name = contract["well"]
    well = drawing(well_name)
    step = int(inputs.grid)
    gap = db.Box(well.bbox().left, well_gap_y, well.bbox().right, well_gap_y + step)
    short = db.Box(source_cut.center(), tap_pad).enlarged(step)
    cases = (
        ("External tap has no contact", {"contact": cuts - tap_cuts}),
        (f"No metal1 net at {tap_pad}", {"metal1": metal1.not_interacting(tap_cuts)}),
        ("Body is disconnected from external tap", {well_name: well - db.Region(gap)}),
        ("Body short to a device contact", {"metal1": metal1 | db.Region(short)}),
        ("Missing dummy contact", {"contact": cuts - db.Region(dummy_cut)}),
        ("Field dummy is disconnected from source", {"metal1": metal1 - db.Region(dummy_cut.enlarged(step))}),
    )
    return sum(expect_failure(diagnostic, body_nets, db, with_layers(layout, tech, changes),
                              tech, contract, tap_implant, tap_pad) for diagnostic, changes in cases)


def check_body(db, api, inputs, tech, contract, p, path):
    layout = new_layout(db, inputs)
    mos = api.create(layout, contract["name"], p)
    tap = api.create(layout, "tap", {"kind": contract["body_tap"]})
    top = layout.create_cell("BODY_COUPON")
    top.insert(db.CellInstArray(mos.cell_index(), db.Trans()))
    gap = int(max(inputs.rule(r) for r in ("ACTIVE.2", "IMPLANT.4", "POLY.5", "METAL1.2")))
    trans = db.Trans(0, mos.bbox().top + gap - tap.bbox().bottom)
    top.insert(db.CellInstArray(tap.cell_index(), trans))
    well = tech.drawings[contract["well"]]
    lower = region(db, layout, mos, well).bbox()
    upper = trans * region(db, layout, tap, well).bbox()
    # Join the two wells across the placement gap, leaving the tap active,
    # implant, contacts and metal as drawn by the installed tap PCell.
    bridge = db.Box(max(lower.left, upper.left), lower.bottom, min(lower.right, upper.right), upper.top)
    top.shapes(layout.layer(*well)).insert(bridge)
    tap_pad = trans * region(db, layout, tap, tech.drawings["metal1"]).bbox().center()
    tap_implant = inputs.tap_layers(contract["body_tap"])["implant"]
    loaded = load_gds(db, layout, path)
    body_nets(db, loaded, tech, contract, tap_implant, tap_pad)
    return check_body_controls(db, loaded, inputs, tech, contract, tap_implant, tap_pad,
                               (lower.top + upper.bottom) // 2)


def run(out, pdk):
    import klayout.db as db
    from generators.pcells import zpdk45_pcells as api
    from generators.pcells.contracts import load_contracts
    from generators.pcells.hvt_rules import effective_rules
    from generators.pcells.tapvia import Inputs

    assert Path(api.__file__).resolve().is_relative_to(pdk), "Expected the installed PCell module"
    inputs = Inputs(pdk)
    tech = effective_rules(inputs)
    contracts = load_contracts(pdk)
    lib = api.register(db, pdk)
    assert DEVICES.keys() <= set(lib.layout().pcell_names())
    counts = dict(samples=0, copies=0, fingers=0, field_dummies=0,
                  body_coupons=0, refusals=0, geometry_controls=0,
                  live_child_refusals=0, stored_oxide_controls={})
    coverage = tech.rules["PRJ.VT.1"]
    oxide = coverage.get("io_policy", {}).get("marker")
    for device, core in DEVICES.items():
        contract = contracts[device]
        assert contract["core"] == core
        p = dict(W=1000, L=180, NF=1, M=1, drawn_m="off", dummies="off")
        layout = new_layout(db, inputs)
        variant = place_variant(db, layout, device, p)
        live_path = out / f"{device}_live.gds"
        write_gds(db, layout, live_path, write_context_info=True)
        counts["live_child_refusals"] += expect_failure(
            f"{live_path}: GDS restored live cell {variant.name!r}", read_gds, db, live_path)
        if oxide in coverage["excluded_layers"]:
            counts["stored_oxide_controls"][device] = check_stored_oxide(
                db, layout, inputs, tech, contract, p, oxide,
                out / f"{device}_stored.gds", out / f"{device}_stored_oxide.gds")
            counts["geometry_controls"] += 1
        minimum = api.defaults(pdk, device, api.contracts(pdk)[device])
        coupon = dict(minimum, NF=2, M=2, drawn_m="on", dummies="on")
        counts["geometry_controls"] += check_body(db, api, inputs, tech, contract, coupon,
                                                  out / f"{device}_body.gds")
        counts["body_coupons"] += 1
        layout = new_layout(db, inputs)
        place_variant(db, layout, device, coupon)
        fixture = load_gds(db, layout, out / f"{device}_controls.gds")
        counts["geometry_controls"] += check_geometry_controls(db, fixture, inputs, tech, contract, coupon)
        for n, p in enumerate(samples(pdk, core)):
            layout, legacy = (new_layout(db, inputs) for _ in range(2))
            place_variant(db, layout, device, p)
            place_variant(db, legacy, core, p)
            hvt = load_gds(db, layout, out / f"{device}_{n:03d}.gds")
            svt = load_gds(db, legacy, out / f"{core}_{n:03d}.gds")
            try:
                inspect(db, hvt, inputs, tech, contract, p)
                compare_shared_geometry(db, hvt, svt, tech)
            except AssertionError as exc:
                raise AssertionError(f"{device} {p}: {exc}") from exc
            counts["samples"] += 1
            copies = p["M"] if p["drawn_m"] == "on" else 1
            counts["copies"] += copies
            counts["fingers"] += copies * p["NF"]
            counts["field_dummies"] += 2 * copies if p["dummies"] == "on" else 0
            if n == 0:
                no_metal1 = with_layers(hvt, tech, {"metal1": db.Region()})
                counts["geometry_controls"] += expect_failure("HVT changed non-marker geometry",
                                                              compare_shared_geometry, db, no_metal1, svt, tech)
        grid_nm = float(tech.grid_nm)
        for key, value, diagnostic in (("W", minimum["W"] + grid_nm / 2, "W is outside its range or grid"),
                                       ("NF", minimum["NF"] + 0.5, "NF must be an integer")):
            layout = new_layout(db, inputs)
            try:
                api.create(layout, device, {key: value})
            except ValueError as exc:
                assert str(exc) == diagnostic
            else:
                raise AssertionError(f"{device} accepted invalid {key} through the Python wrapper")
            assert not list(layout.each_cell()), "Preflight left a variant behind"
            raw = layout.create_cell(device, "ZPDK45", {key: value})
            # KLayout retains the proxy object even when production is refused.
            assert raw is not None and all(raw.begin_shapes_rec(i).at_end()
                                           for i in layout.layer_indexes()), (device, key)
            counts["refusals"] += 1
    return counts
