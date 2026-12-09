# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent isolated geometry oracle and device range regressions.

The checker imports only the public rectangle generators; all expected rule
values, layer identifiers and paths are read independently from repository JSON.
"""

import itertools
import json
import sys
import unittest
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # generators is a namespace package
from generators.pcells import generate
from test_devices import resolve, tap_layers


def nearby_pairs(rectangles, clearance=0):
    """Sweep in x, avoiding a quadratic array-wide rectangle comparison."""
    pending = []
    for index in sorted(range(len(rectangles)), key=lambda i: rectangles[i].x1):
        r = rectangles[index]
        pending = [j for j in pending if rectangles[j].x2 + clearance >= r.x1]
        for j in pending:
            yield j, index
        pending.append(index)


def connected_indices(rectangles):
    """Union edge/area contacts, excluding corner-only connections."""
    parents = list(range(len(rectangles)))
    def find(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i
    for i, j in nearby_pairs(rectangles):
        a, b = rectangles[i], rectangles[j]
        dx, dy = min(a.x2,b.x2)-max(a.x1,b.x1), min(a.y2,b.y2)-max(a.y1,b.y1)
        if dx >= 0 and dy >= 0 and (dx > 0 or dy > 0):
            parents[find(j)] = find(i)
    return [find(i) for i in range(len(rectangles))]


def covering_indices(parents, children, margin=0, opposite=False):
    """Return every actual parent of each child, including enclosure rules."""
    ordered = sorted(range(len(parents)), key=lambda i: parents[i].x1)
    pending, start, result = [], 0, {}
    for child in sorted(range(len(children)), key=lambda i: children[i].x1):
        r = children[child]
        while start < len(ordered) and parents[ordered[start]].x1 <= r.x1:
            pending.append(ordered[start]); start += 1
        pending = [i for i in pending if parents[i].x2 >= r.x1]
        result[child] = [i for i in pending if GeometryOracle.covers(parents[i],r,margin,opposite)]
    return result


def covered_box(target, rectangles):
    """Exact union coverage using x slabs and merged y intervals."""
    x1,y1,x2,y2 = target
    xs = sorted({x1,x2} | {x for r in rectangles for x in (r.x1,r.x2) if x1 < x < x2})
    for left,right in zip(xs,xs[1:]):
        top = y1
        intervals = sorted((max(y1,r.y1),min(y2,r.y2)) for r in rectangles
                           if r.x1 <= left and r.x2 >= right and r.y2 > y1 and r.y1 < y2)
        for low,high in intervals:
            if low > top: break
            top = max(top,high)
        if top < y2: return False
    return True


class GeometryOracle:
    def __init__(self, root=ROOT):
        self.root = Path(root)
        data = json.loads((self.root / "tech/layers.json").read_text())
        self.dbu = Fraction(str(data["database_unit_nm"]["value"]))
        self.layers = {v["name"]: (v["gds_layer"], v["purposes"]["drawing"]) for v in data["layers"]}
        self.names = {pair: name for name, pair in self.layers.items()}
        self.derived = {entry["name"]: entry["expression"] for entry in data["derived"]}
        self.rules = json.loads((self.root / "tech/rules.json").read_text())["rules"]
        self.by_id = {r["id"]: r for r in self.rules}
        self.stack = json.loads((self.root / "tech/stack.json").read_text())["rows"]
        self.contracts = {name: json.loads((self.root / f"devices/{name}.json").read_text())
                          for name in ("tap", "via_stack")}
        self.grid = self.units(self.by_id["GRID.1"])

    def units(self, rule):
        result = Fraction(rule["value"], 1000 if rule["unit"] == "pm" else 1) / self.dbu
        assert result.denominator == 1
        return int(result)

    def lookup(self, kind, layer, relative=None):
        matches = [r for r in self.rules if r["kind"] == kind and layer in r["layers"]
                   and ((relative is None and not r.get("relative_to")) or relative in r.get("relative_to", []))]
        assert len(matches) == 1
        return self.units(matches[0])

    @staticmethod
    def covers(parent, child, margin=0, opposite=False):
        edges = (child.x1 - parent.x1, child.y1 - parent.y1,
                 parent.x2 - child.x2, parent.y2 - child.y2)
        if min(edges) < 0:
            return False
        if opposite:
            return (edges[0] >= margin and edges[2] >= margin) or (edges[1] >= margin and edges[3] >= margin)
        return min(edges) >= margin

    def expected(self, device, parameters):
        """Expected topology/count independently of generated rectangles."""
        if device == "tap":
            variant = tap_layers(parameters["kind"], self.layers, self.derived)
            border = max(self.lookup("enclosure", "active", "contact"), self.units(self.by_id["IMPLANT.2"]))
            size = self.lookup("cut_size", "contact")
            gap = self.lookup("space", "contact")
            rows = int((Fraction(str(parameters["L"])) / self.dbu - 2 * border + gap) // (size + gap))
            cols = int((Fraction(str(parameters["W"])) / self.dbu - 2 * border + gap) // (size + gap))
            return {"active", "metal1", variant["well"], variant["implant"], "contact"}, {"contact": (rows, cols)}, [("active", "contact", "metal1")]
        bottom, top = parameters["bottom"], f"metal{int(parameters['top'])}"
        if bottom in ("active", "poly"):
            path = [(bottom, "contact", top)]
        else:
            # Find each dielectric by its two neighbouring conductors.
            conductors = [row["layer"] for row in self.stack if row["type"] == "conductor"]
            selected = conductors[conductors.index(bottom):conductors.index(top) + 1]
            path = []
            for lower, upper in zip(selected, selected[1:]):
                i = next(i for i, row in enumerate(self.stack) if row.get("layer") == lower)
                assert self.stack[i + 2]["layer"] == upper
                path.append((lower, self.stack[i + 1]["via_layer"], upper))
        return ({v for step in path for v in step},
                {cut: (parameters["rows"], parameters["columns"]) for _, cut, _ in path}, path)

    def violations(self, rectangles, device, parameters):
        errors, grouped = [], {}
        def error(rule, detail):
            errors.append(f"{rule}: {detail}")
        for rectangle in rectangles:
            name = self.names.get((rectangle.layer, rectangle.datatype))
            if name is None:
                error("LAYER", "unknown layer/datatype")
                continue
            grouped.setdefault(name, []).append(rectangle)
            coordinates = (rectangle.x1, rectangle.y1, rectangle.x2, rectangle.y2)
            if any(type(c) is not int or c % self.grid for c in coordinates):
                error("GRID.1", name)
            if rectangle.x1 >= rectangle.x2 or rectangle.y1 >= rectangle.y2:
                error("AREA", name)
        expected_layers, expected_counts, paths = self.expected(device, parameters)
        if set(grouped) != expected_layers:
            error("TOPOLOGY", "missing or extra layer")
        for layer in expected_layers - expected_counts.keys():
            if len(grouped.get(layer, [])) != 1:
                error("TOPOLOGY", f"expected one connected landing: {layer}")
        for cut, (rows, cols) in expected_counts.items():
            items = grouped.get(cut, [])
            xs, ys = {r.x1 for r in items}, {r.y1 for r in items}
            if len(items) != rows * cols or len(xs) != cols or len(ys) != rows:
                error("ARRAY", cut)
            if {(r.x1, r.y1) for r in items} != set(itertools.product(xs, ys)):
                error("ARRAY", f"missing/duplicate array location: {cut}")
        for lower, cut, upper in paths:
            for item in grouped.get(cut, []):
                for landing in (lower, upper):
                    if not any(self.covers(parent, item) for parent in grouped.get(landing, [])):
                        error("LANDING", f"{cut} missing {landing}")
        aliases = {"well": ("pwell", "nwell"), "implant": ("pimplant", "nimplant"),
                   "sd_active": ("active",) if device == "tap" else ()}
        def shapes(names):
            return [s for name in names for alias in aliases.get(name, (name,)) for s in grouped.get(alias, [])]
        for rule in self.rules:
            kind = rule["kind"]
            items = shapes(rule["layers"])
            if kind == "width":
                for item in items:
                    if min(item.x2 - item.x1, item.y2 - item.y1) < self.units(rule):
                        error(rule["id"], "minimum width")
            elif kind == "cut_size":
                for item in items:
                    if (item.x2 - item.x1, item.y2 - item.y1) != (self.units(rule),) * 2:
                        error(rule["id"], "exact cut size")
            elif kind == "space" and rule["layers"][0] in expected_counts and not rule.get("relative_to"):
                limit = self.units(rule)
                for a, b in itertools.combinations(items, 2):
                    dx = max(a.x1 - b.x2, b.x1 - a.x2, 0)
                    dy = max(a.y1 - b.y2, b.y1 - a.y2, 0)
                    if dx * dx + dy * dy < limit * limit:
                        error(rule["id"], "cut spacing")
            elif kind in ("enclosure", "enclosure_two_opposite_sides"):
                if not items:
                    continue
                # Active landing primitive has no well/implant context of its own.
                if rule["layers"] == ["well"] and device != "tap":
                    continue
                for child in shapes(rule.get("relative_to", [])):
                    if not any(self.covers(parent, child, self.units(rule), kind == "enclosure_two_opposite_sides") for parent in items):
                        error(rule["id"], "enclosure")
            elif kind in ("inside", "inside_any"):
                if rule["id"] == "ACTIVE.4" and device != "tap":
                    continue
                for item in items:
                    if not any(self.covers(parent, item) for parent in shapes(rule["relative_to"])):
                        error(rule["id"], "required containment")
        if device == "tap":
            variant = tap_layers(parameters["kind"], self.layers, self.derived)
            implants = grouped.get(variant["implant"], [])
            for cut in grouped.get("contact", []):
                if not any(self.covers(parent, cut, self.units(self.by_id["IMPLANT.2"])) for parent in implants):
                    error("IMPLANT.2", "implant edge to contact")
            for active in grouped.get("active", []):
                if (active.x1, active.y1, active.x2, active.y2) != (0, 0, Fraction(str(parameters["W"])) / self.dbu, Fraction(str(parameters["L"])) / self.dbu):
                    error("PARAMETER", "active dimensions")
        return errors


class TapViaGeometryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.oracle = GeometryOracle()

    def check_case(self, device, parameters):
        rectangles = generate(device, **parameters)
        errors = self.oracle.violations(rectangles, device, parameters)
        self.assertEqual(errors, [], f"{device} {parameters}: {errors[:5]}")
        return rectangles

    def bounds(self, device, parameter):
        spec = self.oracle.contracts[device]["parameters"][parameter]
        return [resolve(spec[key], self.oracle.by_id) for key in ("min", "max", "grid")]

    def options(self, device):
        if device == "tap":
            return [{"kind": kind} for kind in self.oracle.contracts[device]["parameters"]["kind"]["values"]]
        return [{"bottom": bottom, "top": top} for bottom, tops in self.oracle.contracts[device]["connections"].items() for top in tops]

    def numeric_names(self, device):
        return [key for key, spec in self.oracle.contracts[device]["parameters"].items()
                if spec["type"] != "enum" and key != "top"]

    def test_every_range_corner(self):
        for device in ("tap", "via_stack"):
            names = self.numeric_names(device)
            for choice in self.options(device):
                for values in itertools.product(*(self.bounds(device, name)[:2] for name in names)):
                    with self.subTest(device=device, choice=choice, values=values):
                        self.check_case(device, choice | dict(zip(names, values)))

    def test_required_geometry_negative_controls(self):
        p = {"bottom": "poly", "top": 1, "rows": 1, "columns": 1}
        good = self.check_case("via_stack", p)
        poly_pair = self.oracle.layers["poly"]
        cut_pair = self.oracle.layers["contact"]
        # Poly CONTACT.5 is all-sided: shortening one edge by one grid step
        # violates enclosure while keeping every coordinate on-grid.
        enclosure_bad = [replace(r, x1=r.x1 + self.oracle.grid) if (r.layer, r.datatype) == poly_pair else r for r in good]
        size_bad = [replace(r, x2=r.x2 - self.oracle.grid) if (r.layer, r.datatype) == cut_pair else r for r in good]
        self.assertTrue(any(e.startswith("CONTACT.5:") for e in self.oracle.violations(enclosure_bad, "via_stack", p)))
        self.assertTrue(any(e.startswith("CONTACT.1:") for e in self.oracle.violations(size_bad, "via_stack", p)))
