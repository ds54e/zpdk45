# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent isolated geometry oracle and device range regressions.

The checker imports only the public rectangle generators; all expected rule
values, layer identifiers and paths are read independently from repository JSON.
"""

import itertools
import json
import random
from sampling_support import fast
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # generators is a namespace package
from generators.pcells import generate, tap, via_stack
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

    def test_regular_interior_grid(self):
        for device in ("tap", "via_stack"):
            names = self.numeric_names(device)
            interior = []
            for name in names:
                low, high, grid = self.bounds(device, name)
                steps = int((high - low) / grid)
                interior.append([low + (steps * fraction // 4) * grid for fraction in (1, 2, 3)])
            for choice in self.options(device):
                for values in itertools.product(*interior):
                    with self.subTest(device=device, choice=choice, values=values):
                        self.check_case(device, choice | dict(zip(names, values)))

    def test_50_seeded_points_per_option(self):
        rng = random.Random(3)
        for device in ("tap", "via_stack"):
            for choice in self.options(device):
                for sample in range(3 if fast() else 50):
                    p = dict(choice)
                    for name in self.numeric_names(device):
                        low, high, grid = self.bounds(device, name)
                        p[name] = low + rng.randrange(int((high - low) / grid) + 1) * grid
                    with self.subTest(device=device, choice=choice, sample=sample):
                        self.check_case(device, p)

    def test_exhaustive_finite_via_domain(self):
        ranges = []
        for name in ("rows", "columns"):
            low, high, grid = self.bounds("via_stack", name)
            ranges.append(range(int(low), int(high) + 1, int(grid)))
        for choice in self.options("via_stack"):
            for rows, columns in itertools.product(*ranges):
                with self.subTest(choice=choice, rows=rows, columns=columns):
                    self.check_case("via_stack", choice | {"rows": rows, "columns": columns})

    def test_integer_valued_float_parameters(self):
        # Integer means an integral numeric value, regardless of int/float input.
        for choice in self.options("via_stack"):
            p = choice | {"rows": 2, "columns": 3}
            floating = {key: float(value) if type(value) is int else value for key, value in p.items()}
            self.assertEqual(via_stack(**p), via_stack(**floating))
            self.check_case("via_stack", floating)
        minimum = self.bounds("tap", "W")[0]
        for choice in self.options("tap"):
            self.assertEqual(tap(**choice, W=minimum, L=minimum),
                             tap(**choice, W=float(minimum), L=float(minimum)))

    def test_every_tap_dimension_on_each_axis(self):
        # The full two-dimensional lattice is sampled above. Sweep each axis
        # exhaustively to cover every contact-count transition and odd grid step.
        for choice in self.options("tap"):
            minimum = {name: self.bounds("tap", name)[0] for name in ("W", "L")}
            for name in ("W", "L"):
                low, high, grid = self.bounds("tap", name)
                for index in range(int((high - low) / grid) + 1):
                    value = low + index * grid
                    with self.subTest(choice=choice, axis=name, value=value):
                        self.check_case("tap", choice | minimum | {name: value})

    def test_fail_closed_all_parameters(self):
        for device in ("tap", "via_stack"):
            contract = self.oracle.contracts[device]
            for choice in self.options(device):
                valid = choice | {name: self.bounds(device, name)[0] for name in self.numeric_names(device)}
                for name, spec in contract["parameters"].items():
                    if spec["type"] == "enum":
                        invalids = ("undefined", "", None, True, [], {})
                    else:
                        low, high, grid = self.bounds(device, name)
                        invalids = (low - grid, high + grid, low + grid / 2, True, None, "1", float("nan"), float("inf"), float("-inf"))
                    for bad in invalids:
                        with self.subTest(device=device, choice=choice, name=name, bad=bad), self.assertRaises(ValueError):
                            generate(device, **(valid | {name: bad}))
                for name in valid:
                    missing = dict(valid)
                    del missing[name]
                    with self.assertRaises((TypeError, ValueError)):
                        generate(device, **missing)
                with self.assertRaises((TypeError, ValueError)):
                    generate(device, **(valid | {"undeclared": 1}))
        with self.assertRaises(ValueError):
            generate("undefined")
        for bottom in self.oracle.contracts["via_stack"]["parameters"]["bottom"]["values"]:
            low, high, step = self.bounds("via_stack", "top")
            for top in range(int(low), int(high) + 1, int(step)):
                if top not in self.oracle.contracts["via_stack"]["connections"][bottom]:
                    with self.assertRaises(ValueError):
                        via_stack(bottom=bottom, top=top, rows=1, columns=1)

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

    def test_other_geometry_negative_controls(self):
        p = {"bottom": "metal1", "top": 2, "rows": 1, "columns": 2}
        good = self.check_case("via_stack", p)
        cut_pair = self.oracle.layers["via1"]
        cuts = [r for r in good if (r.layer, r.datatype) == cut_pair]
        spacing_bad = [replace(r, x1=r.x1 - self.oracle.grid, x2=r.x2 - self.oracle.grid) if r == cuts[-1] else r for r in good]
        self.assertTrue(any(e.startswith("VIA1.2:") for e in self.oracle.violations(spacing_bad, "via_stack", p)))
        self.assertTrue(any(e.startswith("VIA1.3:") for e in self.oracle.violations(good[1:], "via_stack", p)))
        width = self.oracle.lookup("width", "metal1")
        mutations = [
            ("GRID.1:", [replace(good[0], x1=good[0].x1 + 1)] + good[1:]),
            ("TOPOLOGY:", good[1:]),
            ("LAYER:", [replace(good[0], datatype=-1)] + good[1:]),
            ("METAL1.1:", [replace(good[0], y2=good[0].y1 + width - self.oracle.grid)] + good[1:]),
            ("VIA1.1:", [replace(r, y2=r.y2 + self.oracle.grid) if r == cuts[0] else r for r in good]),
            ("ARRAY:", good[:-1]),
            ("LANDING:", [replace(good[0], x1=cuts[-1].x2)] + good[1:]),
        ]
        for prefix, bad in mutations:
            with self.subTest(prefix=prefix):
                self.assertTrue(any(e.startswith(prefix) for e in self.oracle.violations(bad, "via_stack", p)))
        # Two-opposite-sides enclosure is tested on BOTH axes independently.
        one = {"bottom": "metal1", "top": 2, "rows": 1, "columns": 1}
        good = self.check_case("via_stack", one)
        metal_pair = self.oracle.layers["metal1"]
        bad = [replace(r, x1=r.x1 + self.oracle.grid, y1=r.y1 + self.oracle.grid) if (r.layer, r.datatype) == metal_pair else r for r in good]
        self.assertTrue(any(e.startswith("METAL1.4:") for e in self.oracle.violations(bad, "via_stack", one)))
        # Tap well, implant border, and active dimensions each have a negative.
        wp, lp = self.bounds("tap", "W")[0], self.bounds("tap", "L")[0]
        p = {"kind": "ptap", "W": wp, "L": lp}
        good = self.check_case("tap", p)
        for layer, prefix, fields in [
            ("pwell", "ACTIVE.3:", {"x1": -self.oracle.lookup("enclosure", "well", "active") + self.oracle.grid}),
            ("pimplant", "IMPLANT.2:", {"x1": self.oracle.grid}),
            ("active", "PARAMETER:", {"x2": int(wp / self.oracle.dbu) + self.oracle.grid}),
        ]:
            bad = [replace(r, **fields) if (r.layer, r.datatype) == self.oracle.layers[layer] else r for r in good]
            with self.subTest(layer=layer):
                self.assertTrue(any(e.startswith(prefix) for e in self.oracle.violations(bad, "tap", p)))

    def test_tap_derived_operands_and_wrong_implant(self):
        for choice in self.options("tap"):
            p = choice | {name: self.bounds("tap", name)[0] for name in ("W", "L")}
            rectangles = self.check_case("tap", p)
            expected = set(self.oracle.derived[p["kind"]].split(" AND "))
            body_layers = {self.oracle.names[(r.layer, r.datatype)] for r in rectangles} - {"contact", "metal1"}
            parts = tap_layers(p["kind"], self.oracle.layers, self.oracle.derived)
            self.assertEqual(expected, {"active", parts["well"], parts["implant"]})
            self.assertEqual(body_layers, expected)
            if p["kind"] == "ntap":
                # Preserve size/position while changing the body tie to p+.
                # Expected polarity comes from tech, independent of the output.
                old_pair = self.oracle.layers[parts["implant"]]
                wrong_pair = self.oracle.layers["pimplant"]
                self.assertNotEqual(old_pair, wrong_pair)
                bad = [replace(r, layer=wrong_pair[0], datatype=wrong_pair[1])
                       if (r.layer, r.datatype) == old_pair else r for r in rectangles]
                violations = self.oracle.violations(bad, "tap", p)
                self.assertTrue(any(v.startswith("TOPOLOGY:") for v in violations), violations)

    def test_tap_expression_validation(self):
        # Malformed tech expressions cannot silently select a different body.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in ("tech", "devices"):
                shutil.copytree(ROOT / folder, root / folder)
            path = root / "tech/layers.json"
            original = json.loads(path.read_text())
            entry = next(item for item in original["derived"] if item["name"] == "ntap")
            expression = entry["expression"]
            parts = expression.split(" AND ")
            minimum = self.bounds("tap", "W")[0]
            p = {"kind": "ntap", "W": minimum, "L": minimum}
            for bad in (expression.replace(" AND ", " OR ", 1),
                        " AND ".join(parts[:-1]),
                        expression + " AND active",
                        expression.replace("active", "undefined_layer")):
                entry["expression"] = bad
                path.write_text(json.dumps(original))
                with self.subTest(expression=bad), self.assertRaises(ValueError):
                    tap(**p, root=root)
                with self.assertRaises(AssertionError):
                    tap_layers("ntap", self.oracle.layers, {**self.oracle.derived, "ntap": bad})
            # Equivalent operand order is accepted by both independent readers.
            entry["expression"] = " AND ".join(reversed(parts))
            path.write_text(json.dumps(original))
            changed = GeometryOracle(root)
            self.assertEqual(tap(**p, root=root), tap(**p))
            self.assertEqual(changed.violations(tap(**p, root=root), "tap", p), [])

    def test_physical_data_and_contract_are_live_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in ("tech", "devices"):
                shutil.copytree(ROOT / folder, root / folder)
            rules_path = root / "tech/rules.json"
            data = json.loads(rules_path.read_text())
            # Change cut size and dependent rule-derived tap minimum, not code.
            for rule in data["rules"]:
                if rule["id"] == "CONTACT.1":
                    rule["value"] += int(2 * self.oracle.grid * self.oracle.dbu)
            rules_path.write_text(json.dumps(data))
            changed = GeometryOracle(root)
            minimum = resolve(changed.contracts["tap"]["parameters"]["W"]["min"], changed.by_id)
            p = {"kind": "ntap", "W": minimum, "L": minimum}
            self.assertEqual(changed.violations(tap(**p, root=root), "tap", p), [])
            with self.assertRaises(ValueError):
                tap(kind="ntap", W=self.bounds("tap", "W")[0], L=minimum, root=root)
            contract_path = root / "devices/via_stack.json"
            contract = json.loads(contract_path.read_text())
            contract["parameters"]["rows"]["max"] -= 1
            contract_path.write_text(json.dumps(contract))
            with self.assertRaises(ValueError):
                via_stack(bottom="metal1", top=2, rows=self.bounds("via_stack", "rows")[1], columns=1, root=root)
            # Layer numbers/datatype likewise come from the selected input tree.
            layers_path = root / "tech/layers.json"
            layers = json.loads(layers_path.read_text())
            for layer in layers["layers"]:
                if layer["name"] == "contact":
                    layer["gds_layer"] = max(v["gds_layer"] for v in layers["layers"]) + 1
            layers_path.write_text(json.dumps(layers))
            changed = GeometryOracle(root)
            self.assertEqual(changed.violations(tap(**p, root=root), "tap", p), [])
