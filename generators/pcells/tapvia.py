"""Rectangle generators; coordinates are integer database units (dbu).

No layout tool is imported. Geometry is local to the origin; external spacing,
well-tap distance, density, antenna and circuit connectivity need later checks.
"""

import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Rectangle:
    """One drawing-purpose GDS rectangle in integer dbu."""

    layer: int
    datatype: int
    x1: int
    y1: int
    x2: int
    y2: int


class Inputs:
    """Read current contracts on each generation; no second cache of rule values."""

    def __init__(self, root=ROOT):
        root = Path(root)
        layers = json.loads((root / "tech/layers.json").read_text())
        self.layers = {item["name"]: item for item in layers["layers"]}
        self.derived = layers["derived"]
        self.dbu_nm = Fraction(str(layers["database_unit_nm"]["value"]))
        self.rules = json.loads((root / "tech/rules.json").read_text())["rules"]
        self.stack = json.loads((root / "tech/stack.json").read_text())["rows"]
        self.root = root
        self.grid = self.rule("GRID.1")

    def rule(self, rule_id):
        rule = next(r for r in self.rules if r["id"] == rule_id)
        return self.rule_dbu(rule)

    def rule_dbu(self, rule):
        scale = 1000 if rule["unit"] == "pm" else 1
        return Fraction(str(rule["value"])) / (scale * self.dbu_nm)

    def value(self, kind, layer, relative_to=None):
        matches = [r for r in self.rules if r["kind"] == kind and layer in r["layers"]
                   and ((relative_to is None and not r.get("relative_to")) or relative_to in r.get("relative_to", []))]
        if len(matches) != 1:
            raise ValueError(f"Expected one {kind} rule for {layer}/{relative_to}")
        return self.rule(matches[0]["id"])

    def operands(self, name, operator):
        """Read a simple physical-layer expression, rejecting ambiguous inputs."""
        matches = [item for item in self.derived if item["name"] == name]
        if len(matches) != 1:
            raise ValueError(f"Expected one derived layer: {name}")
        tokens = matches[0]["expression"].split()
        operands = tokens[::2]
        if (not tokens or len(tokens) % 2 != 1
                or any(token != operator for token in tokens[1::2])
                or len(operands) != len(set(operands))
                or not set(operands) <= self.layers.keys()):
            raise ValueError(f"Unsupported derived expression: {name}")
        return set(operands)

    def tap_layers(self, kind):
        """Tap polarity and body layers belong to tech, not the device contract."""
        operands = self.operands(kind, "AND")
        wells = operands & self.operands("well", "OR")
        implants = operands & self.operands("implant", "OR")
        if (len(operands) != 3 or len(wells) != 1 or len(implants) != 1
                or operands != {"active"} | wells | implants):
            raise ValueError(f"Expected active, one well and one implant for {kind}")
        return {"well": next(iter(wells)), "implant": next(iter(implants))}

    def tap_border(self):
        return max(self.value("enclosure", "active", "contact"), self.rule("IMPLANT.2"))

    def resolve(self, bound):
        if not isinstance(bound, dict):
            return Fraction(str(bound))
        if set(bound) == {"rule"}:
            return self.rule(bound["rule"]) * self.dbu_nm
        if bound == {"tap_minimum": True}:
            return max(self.value("width", "active"),
                       self.value("cut_size", "contact") + 2 * self.tap_border()) * self.dbu_nm
        raise ValueError(f"Unknown bound expression: {bound}")

    def parameters(self, name, supplied):
        device = json.loads((self.root / f"devices/{name}.json").read_text())
        return device, self.validate_parameters(device, supplied)

    def validate_parameters(self, device, supplied):
        """Validate a device contract and return numeric dimensions in dbu."""
        if set(supplied) != set(device["parameters"]):
            raise ValueError("Supply exactly the declared parameters")
        out = {}
        for key, spec in device["parameters"].items():
            value = supplied[key]
            if spec["type"] == "enum":
                if type(value) is not str or value not in spec["values"]:
                    raise ValueError(f"Invalid {key}: {value!r}")
                out[key] = value
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float, Fraction)):
                raise ValueError(f"Invalid numeric {key}")
            try:
                number = Fraction(str(value))
            except (ValueError, ZeroDivisionError) as exc:
                raise ValueError(f"Invalid numeric {key}") from exc
            if spec["type"] == "integer" and number.denominator != 1:
                raise ValueError(f"{key} must be an integer")
            low, high, grid = (self.resolve(spec[k]) for k in ("min", "max", "grid"))
            if not low <= number <= high or number % grid:
                raise ValueError(f"{key} is outside its range or grid")
            out[key] = number / self.dbu_nm if spec["unit"] == "nm" else int(number)
        if device["name"] == "via_stack" and out["top"] not in device["connections"][out["bottom"]]:
            raise ValueError("Unsupported bottom/top connection")
        return out

    def rectangle(self, layer, box):
        coords = tuple(Fraction(v) for v in box)
        if any(v.denominator != 1 or v % self.grid for v in coords):
            raise ValueError("Geometry is outside database or manufacturing grid")
        x1, y1, x2, y2 = map(int, coords)
        if x1 >= x2 or y1 >= y2:
            raise ValueError("Empty rectangle")
        entry = self.layers[layer]
        return Rectangle(entry["gds_layer"], entry["purposes"]["drawing"], x1, y1, x2, y2)

    def landing(self, layer, cuts):
        """Union bounding box, with all-sided enclosure (also meets two-side rules)."""
        enclosures = [self.rule(r["id"]) for r in self.rules
                      if r["kind"] in ("enclosure", "enclosure_two_opposite_sides")
                      and layer in r["layers"] and any(c in r.get("relative_to", []) for c, _ in cuts)]
        margin = max(enclosures, default=0)
        x1 = min(b[0] for _, b in cuts) - margin
        y1 = min(b[1] for _, b in cuts) - margin
        x2 = max(b[2] for _, b in cuts) + margin
        y2 = max(b[3] for _, b in cuts) + margin
        width = self.value("width", layer)
        # Extend right/top only to retain the manufacturing grid at odd grid widths.
        return x1, y1, max(x2, x1 + width), max(y2, y1 + width)


def _array(inputs, cut, rows, columns, x=0, y=0):
    size = inputs.value("cut_size", cut)
    pitch = size + inputs.value("space", cut)
    return [(cut, (x + c * pitch, y + r * pitch,
                   x + c * pitch + size, y + r * pitch + size))
            for r in range(rows) for c in range(columns)]


def tap(*, kind, W, L, root=ROOT):
    """W/L are active dimensions in nm; pack as many contacts as fit."""
    inputs = Inputs(root)
    _, p = inputs.parameters("tap", {"kind": kind, "W": W, "L": L})
    w, length = p["W"], p["L"]
    border = inputs.tap_border()
    size, space = (inputs.value(k, "contact") for k in ("cut_size", "space"))
    columns = int((w - 2 * border + space) // (size + space))
    rows = int((length - 2 * border + space) // (size + space))
    cuts = _array(inputs, "contact", rows, columns, border, border)
    active = (0, 0, w, length)
    variant = inputs.tap_layers(p["kind"])
    well_margin = inputs.value("enclosure", "well", "active")
    well_width = inputs.value("width", variant["well"])
    well = (-well_margin, -well_margin, max(w + well_margin, well_width - well_margin),
            max(length + well_margin, well_width - well_margin))
    shapes = [("active", active), (variant["implant"], active), (variant["well"], well),
              ("metal1", inputs.landing("metal1", cuts)), *cuts]
    return [inputs.rectangle(layer, box) for layer, box in shapes]


def via_stack(*, bottom, top, rows, columns, root=ROOT):
    """Array counts apply at every cut level; each level uses its own size/pitch."""
    inputs = Inputs(root)
    _, p = inputs.parameters("via_stack", dict(bottom=bottom, top=top, rows=rows, columns=columns))
    if bottom in ("active", "poly"):
        paths = [(bottom, "contact", "metal1")]
    else:
        stack = inputs.stack
        end = next(i for i, row in enumerate(stack) if row.get("layer") == f"metal{p['top']}")
        start = next(i for i, row in enumerate(stack) if row.get("layer") == bottom)
        paths = [(stack[i - 1]["layer"], stack[i]["via_layer"], stack[i + 1]["layer"])
                 for i in range(start + 1, end, 2)]
    landings = {}
    all_cuts = []
    for lower, cut, upper in paths:
        cuts = _array(inputs, cut, p["rows"], p["columns"])
        all_cuts.extend(cuts)
        for layer in (lower, upper):
            landings.setdefault(layer, []).extend(cuts)
    shapes = [(layer, inputs.landing(layer, cuts)) for layer, cuts in landings.items()] + all_cuts
    return [inputs.rectangle(layer, box) for layer, box in shapes]


def guard_ring(*, kind, inner_W, inner_L, ring_width, root=ROOT):
    """Closed contacted ptap/pwell or ntap/nwell ring around [0,W] x [0,L].

    All dimensions are nm and their inclusive ranges/grid are declared in
    devices/guard_ring.json. The inner rectangle is empty of ring active,
    implant and metal; one solid well encloses the ring. A narrow metal1
    annulus joins four contacts, one per side, using the permitted opposite
    tangential enclosure. This layout-only device has one body connection
    and no compact model, symbol or netlist. Interior device placement,
    opposite-implant clearance and circuit-wide tap reach remain caller checks.
    """
    inputs = Inputs(root)
    _, p = inputs.parameters("guard_ring", dict(kind=kind, inner_W=inner_W,
                                               inner_L=inner_L, ring_width=ring_width))
    w, length, thickness = p["inner_W"], p["inner_L"], p["ring_width"]
    variant = inputs.tap_layers(p["kind"])

    def annulus(outer, inner):
        x1, y1, x2, y2 = outer
        ix1, iy1, ix2, iy2 = inner
        return ((x1, y1, x2, iy1), (x1, iy2, x2, y2),
                (x1, y1, ix1, y2), (ix2, y1, x2, y2))

    outer = (-thickness, -thickness, w+thickness, length+thickness)
    rings = annulus(outer, (0, 0, w, length))
    size = inputs.rule("CONTACT.1")
    width = max(inputs.rule("METAL1.1"), size)
    offset = (thickness-width) // (2*inputs.grid) * inputs.grid
    metal_outer = (outer[0]+offset, outer[1]+offset, outer[2]-offset, outer[3]-offset)
    metal_inner = (metal_outer[0]+width, metal_outer[1]+width,
                   metal_outer[2]-width, metal_outer[3]-width)
    metals = annulus(metal_outer, metal_inner)
    x = (w-size) // (2*inputs.grid) * inputs.grid
    y = (length-size) // (2*inputs.grid) * inputs.grid
    cuts = ((x, metal_outer[1], x+size, metal_outer[1]+size),
            (x, metal_inner[3], x+size, metal_inner[3]+size),
            (metal_outer[0], y, metal_outer[0]+size, y+size),
            (metal_inner[2], y, metal_inner[2]+size, y+size))
    margin = inputs.rule("ACTIVE.3")
    well_width = inputs.rule("WELL.4")
    well = (outer[0]-margin, outer[1]-margin,
            max(outer[2]+margin, outer[0]-margin+well_width),
            max(outer[3]+margin, outer[1]-margin+well_width))
    shapes = [(layer, box) for box in rings for layer in ("active", variant["implant"])]
    shapes += [(variant["well"], well)] + [("metal1", box) for box in metals]
    shapes += [("contact", box) for box in cuts]
    return [inputs.rectangle(layer, box) for layer, box in shapes]


def generate(device, **parameters):
    """Select a generator and reject unknown devices or parameters."""
    if device == "tap":
        return tap(**parameters)
    if device == "via_stack":
        return via_stack(**parameters)
    if device == "guard_ring":
        return guard_ring(**parameters)
    raise ValueError(f"Unknown device: {device}")
