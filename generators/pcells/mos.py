"""Thin-oxide MOS rectangles without a layout-tool dependency."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType

from .contracts import load_contracts
from .hvt_rules import threshold_rules
from .tapvia import Inputs, Rectangle, ROOT

SVT_DEVICES = ("nfet_core", "pfet_core")
MOS_DEVICES = (*SVT_DEVICES, "nfet_hvt", "pfet_hvt")

# Layout-only choices: never electrical contract or netlist parameters.
LAYOUT_OPTIONS = MappingProxyType({"drawn_m": ("off", "on"), "dummies": ("off", "on")})


@dataclass(frozen=True)
class MOSGeometry:
    """Drawing rectangles and terminal access rectangles (B needs an external tap)."""

    rectangles: tuple[Rectangle, ...]
    terminals: Mapping[str, tuple[Rectangle, ...]]


def mos(device, *, W, L, NF, M, drawn_m="off", dummies="off", root=ROOT):
    """W is per-finger nm; layout choices accept only the strings off/on.

    drawn_m=on draws M parallel NF-finger groups in a shared well/implant.
    dummies=on adds a source-tied field-poly finger at each group's ends;
    these do not cross active or add electrical channels. Parallel routing
    uses metal1 for S/G and metal2/via1 for D; B still needs an external tap.
    With both options off M remains netlist-only and every rectangle/access
    retains the original order and coordinates. M=1 with drawn_m=on alone
    also retains that geometry. Allowed M/W/L/NF come only from devices/.
    """
    for key, value in (("drawn_m", drawn_m), ("dummies", dummies)):
        if type(value) is not str or value not in LAYOUT_OPTIONS[key]:
            raise ValueError(f"Invalid layout option {key}: {value!r}")
    if device not in MOS_DEVICES:
        raise ValueError(f"Unknown MOS device: {device}")
    inputs = Inputs(root)
    supplied = dict(W=W, L=L, NF=NF, M=M)
    hvt = device not in SVT_DEVICES
    if hvt:
        contract = load_contracts(root)[device]
        p = inputs.validate_parameters(contract, supplied)
        body, implant, marker = contract["class_key"]
        rules = threshold_rules(inputs).rules
        marker_min = inputs.rule_dbu(rules["PRJ.VTH.1"])
        marker_space = inputs.rule_dbu(rules["PRJ.VTH.2"])
        marker_enclosure = inputs.rule_dbu(rules["PRJ.VTH.3"])
    else:
        contract, p = inputs.parameters(device, supplied)
        # The opposite tap supplies the source/drain implant.
        body = inputs.tap_layers("ptap" if device == "nfet_core" else "ntap")["well"]
        implant = inputs.tap_layers("ntap" if device == "nfet_core" else "ptap")["implant"]
        marker = "vtg"
        marker_space = 0
    w, length, nf = p["W"], p["L"], p["NF"]
    cut = inputs.rule("CONTACT.1")
    border = max(inputs.rule("CONTACT.4"), inputs.rule("IMPLANT.2"))
    lobe_width = max(inputs.rule("ACTIVE.1"), cut + 2 * border)
    clearance = max(inputs.rule("POLY.5"), inputs.rule("CONTACT.6"))
    end = max(inputs.rule("POLY.4"), clearance + lobe_width)
    gap = max(inputs.rule("POLY.2"), inputs.rule("POLY.6"), 2 * clearance + lobe_width)
    if hvt:
        marker_width = max(length + 2 * marker_enclosure, marker_min)
        marker_height = max(w + 2 * marker_enclosure, marker_min)
        gap = max(gap, marker_width - length + marker_space)
    # A narrow contact lobe extends below the channel, never under a gate.
    bottom = min(0, w - lobe_width)
    total = 2 * end + nf * length + (nf - 1) * gap
    active = [(0, 0, total, w)]
    cuts, sd_metal = [], []
    gate_x = [end + i * (length + gap) for i in range(nf)]
    for i in range(nf + 1):
        left = 0 if i == 0 else gate_x[i - 1] + length + clearance
        if i == nf:
            left = total - lobe_width
        active.append((left, bottom, left + lobe_width, w))
        box = (left + border, bottom + border, left + border + cut, bottom + border + cut)
        cuts.append(box)
        sd_metal.append(inputs.landing("metal1", [("contact", box)]))
    poly_enclosure = inputs.rule("CONTACT.5")
    head_height = max(inputs.rule("POLY.1"), cut + 2 * poly_enclosure)
    metal_margin = inputs.rule("METAL1.3")
    head_y = w + max(inputs.rule("CONTACT.7"),
                     cut + 2 * metal_margin + inputs.rule("METAL1.2"))
    head_cut = (gate_x[0] + poly_enclosure, head_y,
                gate_x[0] + poly_enclosure + cut, head_y + cut)
    strap = (gate_x[0], head_y - poly_enclosure,
             max(gate_x[-1] + length, head_cut[2] + poly_enclosure),
             head_y - poly_enclosure + head_height)
    poly = [(x, -inputs.rule("POLY.3"), x + length, strap[3]) for x in gate_x] + [strap]
    gate_metal = inputs.landing("metal1", [("contact", head_cut)])
    margin = max(inputs.rule("IMPLANT.1"), inputs.rule("IMPLANT.2"))
    implant_box = (-margin, bottom - margin, total + margin, w + margin)
    well_margin = inputs.rule("ACTIVE.3")
    well_width = inputs.rule("WELL.4")
    well_box = (-well_margin, bottom - well_margin,
                max(total + well_margin, well_width - well_margin),
                max(w + well_margin, bottom + well_width - well_margin))
    if hvt:
        # Mark the channel of each finger, including the all-sided enclosure.
        marker_boxes = [(x - marker_enclosure, -marker_enclosure,
                         x - marker_enclosure + marker_width, marker_height - marker_enclosure)
                        for x in gate_x]
        x1, y1, x2, y2 = well_box
        well_box = (min(x1, marker_boxes[0][0]), min(y1, marker_boxes[0][1]),
                    max(x2, marker_boxes[-1][2]), max(y2, marker_boxes[0][3]))
    else:
        marker_boxes = [(0, bottom, total, w)]
    shapes = ([("active", b) for b in active] + [("poly", b) for b in poly]
              + [(implant, implant_box), (body, well_box)] + [(marker, b) for b in marker_boxes]
              + [("contact", b) for b in cuts + [head_cut]]
              + [("metal1", b) for b in sd_metal + [gate_metal]])
    rectangles = tuple(inputs.rectangle(layer, box) for layer, box in shapes)
    terminals = {"S": tuple(inputs.rectangle("metal1", b) for b in sd_metal[::2]),
                 "D": tuple(inputs.rectangle("metal1", b) for b in sd_metal[1::2]),
                 "G": (inputs.rectangle("metal1", gate_metal),),
                 "B": (inputs.rectangle(body, well_box),)}
    if set(terminals) != {t["name"] for t in contract["terminals"]}:
        raise ValueError("MOS terminal contract mismatch")
    result = MOSGeometry(rectangles, MappingProxyType(terminals))
    copies = p["M"] if drawn_m == "on" else 1
    if copies > 1 or dummies == "on":
        return _parallel(inputs, result, copies, dummies == "on", marker, marker_space)
    return result


def _copy_pitch(inputs, grouped):
    """Smallest grid pitch respecting copied-shape spacing before shared buses.

    Equal-height copies have coincident left/right extremal edges. Their
    separation is set by active, poly, cuts and access pads, including the
    field-poly to neighbouring active clearance. Wells/implants are shared.
    """
    constraints = []
    for layer, rule in (("active", "ACTIVE.2"), ("poly", "POLY.6"),
                        ("contact", "CONTACT.2"), ("metal1", "METAL1.2")):
        boxes = grouped[layer]
        constraints.append(max(r.x2 for r in boxes) - min(r.x1 for r in boxes) + inputs.rule(rule))
    for left, right in (("active", "poly"), ("poly", "active")):
        constraints.append(max(r.x2 for r in grouped[left]) - min(r.x1 for r in grouped[right])
                           + inputs.rule("POLY.5"))
    pitch = max(constraints)
    return -(-pitch // inputs.grid) * inputs.grid


def _parallel(inputs, original, copies, dummies, marker, marker_space):
    """Route alternating diffusions without a source/drain crossing on M1."""
    names = {(v["gds_layer"], v["purposes"]["drawing"]): k for k, v in inputs.layers.items()}
    grouped = {}
    for r in original.rectangles:
        grouped.setdefault(names[r.layer, r.datatype], []).append(r)
    active = grouped["active"][0]
    source = list(original.terminals["S"])
    drain = list(original.terminals["D"])
    gate = original.terminals["G"][0]
    if dummies:
        field = inputs.rule("POLY.5")
        length = grouped["poly"][0].x2 - grouped["poly"][0].x1
        cut, enc = inputs.rule("CONTACT.1"), inputs.rule("CONTACT.5")
        head = max(length, cut + 2 * enc)
        pad_margin = inputs.rule("METAL1.3")
        cut_top = min(r.y1 for r in source + drain) - inputs.rule("METAL1.2") - pad_margin
        y = cut_top - cut
        poly_bottom = y - enc
        poly_top = max(r.y2 for r in grouped["poly"])
        for x1, x2, hx1, hx2 in (
                (-field-length, -field, -field-head, -field),
                (active.x2+field, active.x2+field+length, active.x2+field, active.x2+field+head)):
            for box in ((x1, poly_bottom, x2, poly_top), (hx1, poly_bottom, hx2, y+cut+enc)):
                grouped["poly"].append(inputs.rectangle("poly", box))
            cx = hx2-enc-cut if x2 < 0 else hx1+enc
            box = (cx, y, cx+cut, y+cut)
            grouped["contact"].append(inputs.rectangle("contact", box))
            pad = inputs.rectangle("metal1", inputs.landing("metal1", [("contact", box)]))
            grouped["metal1"].append(pad)
            source.append(pad)
    pitch = _copy_pitch(inputs, grouped)
    if marker_space:
        marks = grouped[marker]
        pitch = max(pitch, marks[-1].x2 - marks[0].x1 + marker_space)
    body = names[original.terminals["B"][0].layer, original.terminals["B"][0].datatype]
    implant = next(k for k in grouped if k in inputs.operands("implant", "OR"))
    shapes = [replace(r, x1=int(r.x1+j*pitch), x2=int(r.x2+j*pitch))
              for j in range(copies) for layer, boxes in grouped.items()
              if layer not in (body, implant) for r in boxes]
    for layer in (implant, body):
        r = grouped[layer][0]
        shapes.append(replace(r, x2=int(r.x2+(copies-1)*pitch)))
    accesses = {key: [replace(r, x1=int(r.x1+j*pitch), x2=int(r.x2+j*pitch))
                      for j in range(copies) for r in pads]
                for key, pads in (("S", source), ("D", drain), ("G", [gate]))}
    width = inputs.rule("METAL1.1")
    # Use a grid-aligned edge rather than a half-width centre on odd grids.
    clearance = max(width + inputs.rule("METAL1.2"),
                    inputs.rule("METAL2.1") + inputs.rule("METAL2.2"))
    low = min(r.y1 for r in accesses["S"] + accesses["D"]) - clearance
    buses = {}
    for terminal in ("S", "G"):
        pads = accesses[terminal]
        y = low if terminal == "S" else pads[0].y1
        bus = inputs.rectangle("metal1", (min(r.x1 for r in pads), y, max(r.x2 for r in pads), y+width))
        shapes.append(bus)
        buses[terminal] = bus
        if terminal == "S":
            for index, r in enumerate(pads):
                # At the left diffusion and right dummy, use the pad's right
                # edge. The stems then clear the neighbouring dummy pads,
                # including their lower contact heads, by METAL1.2.
                right_edge = dummies and index % len(source) in (0, len(source)-1)
                x = r.x2-width if right_edge else r.x1
                shapes.append(inputs.rectangle("metal1", (x, low, x+width, r.y2)))
    m2width = inputs.rule("METAL2.1")
    cut = inputs.rule("VIA1.1")
    drain_pads = []
    for r in accesses["D"]:
        margin = inputs.rule("METAL1.4")
        box = (r.x1+margin, r.y1+margin, r.x1+margin+cut, r.y1+margin+cut)
        shapes.append(inputs.rectangle("via1", box))
        landing = inputs.rectangle("metal2", inputs.landing("metal2", [("via1", box)]))
        shapes.append(landing)
        drain_pads.append(landing)
        shapes.append(inputs.rectangle("metal2", (landing.x1, low, landing.x1+m2width, landing.y2)))
    shapes.append(inputs.rectangle("metal2", (min(r.x1 for r in drain_pads), low,
                                              max(r.x2 for r in drain_pads), low+m2width)))
    well = next(r for r in shapes if names[r.layer, r.datatype] == body)
    terminals = {"S": (buses["S"],), "D": (accesses["D"][0],), "G": (buses["G"],), "B": (well,)}
    return MOSGeometry(tuple(shapes), MappingProxyType(terminals))


def nfet_core(**parameters):
    return mos("nfet_core", **parameters)


def pfet_core(**parameters):
    return mos("pfet_core", **parameters)


def nfet_hvt(**parameters):
    return mos("nfet_hvt", **parameters)


def pfet_hvt(**parameters):
    return mos("pfet_hvt", **parameters)
