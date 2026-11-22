# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent Sakurai formula, domain, grid and technology-mutation controls.

Stdlib only. No source document is opened and no extractor is invoked.
"""

from copy import deepcopy
from decimal import Decimal
import itertools
import json
import math
from pathlib import Path
import random
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from generators.pex import closed_form as cf


# Independent transcription of Sakurai pp. 44-45's numeric domain and equations.
BOUNDS = {
    "single": ((0.3, 30), (0.3, 30)),
    "pair_total": ((0.3, 10), (0.3, 10), (0.5, 10)),
    "pair_mutual": ((0.3, 3), (0.3, 3), (0.3, 3)),
}
FUNCTIONS = {"single": cf.single_wire, "pair_total": cf.two_wire_total,
             "pair_mutual": cf.two_wire_mutual}


def expected(expression, w, t, s=None):
    c1 = 1.15 * w + 2.8 * t ** 0.222
    if expression == "single":
        return c1
    if expression == "pair_total":
        return c1 + (0.03 * w + 0.83 * t - 0.07 * t ** 0.222) / s ** 1.34
    return (1.82 * t ** 1.08 + w ** 0.32) / (s + 0.43) ** 1.38


def invoke(expression, ratios, height=1.0, eps_r=2.5):
    w, t = (r * height for r in ratios[:2])
    if expression == "single":
        return cf.single_wire(w, t, height, eps_r)["total_F_per_m"]
    return FUNCTIONS[expression](w, t, height, ratios[2] * height, eps_r)


class ClosedFormTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = json.loads((ROOT / "tech/stack.json").read_text())
        cls.rules = json.loads((ROOT / "tech/rules.json").read_text())
        cls.source = json.loads(cf.SOURCE_PATH.read_text())
        cls.frozen = json.loads((ROOT / "generators/pex/cap_coupons.json").read_text())

    def test_source_domains_and_coefficients_match_numeric_oracle(self):
        for expression, bounds in BOUNDS.items():
            names = ("w_over_h", "t_over_h", "s_over_h")[:len(bounds)]
            source = self.source["expressions"][expression]
            self.assertEqual(source["open_bounds"], dict(zip(names, map(list, bounds))))
            self.assertIn(source["pdf_page"], [44, 45])
            # Domain corners, a per-axis grid and seeded joint interiors.
            corners = [(a + 1e-5, b - 1e-5) for a, b in bounds]
            points = set(itertools.product(*corners))
            for axis, (low, high) in enumerate(bounds):
                for n in range(1, 20):
                    point = [(a+b)/2 for a, b in bounds]
                    point[axis] = low + (high-low)*n/20
                    points.add(tuple(point))
            rng = random.Random(203)
            points.update(tuple(rng.uniform(a + 1e-5, b - 1e-5) for a, b in bounds)
                          for _ in range(50))
            for ratios in sorted(points):
                for h, eps_r in ((85.0, 2.5), (1000.0, 3.9)):
                    with self.subTest(expression=expression, ratios=ratios, h=h):
                        actual = invoke(expression, ratios, h, eps_r)
                        oracle = cf.EPSILON_0_F_PER_M * eps_r * expected(expression, *ratios)
                        self.assertAlmostEqual(actual / oracle, 1.0, places=13)

    def test_every_open_bound_at_adjacent_floats(self):
        for expression, bounds in BOUNDS.items():
            for axis, (low, high) in enumerate(bounds):
                for value in (math.nextafter(low, -math.inf), low,
                              high, math.nextafter(high, math.inf)):
                    ratios = [1.0] * len(bounds)
                    ratios[axis] = value
                    with self.subTest(expression=expression, axis=axis, value=value):
                        with self.assertRaises(ValueError):
                            invoke(expression, ratios)
                for value in (math.nextafter(low, math.inf), math.nextafter(high, -math.inf)):
                    ratios = [1.0] * len(bounds)
                    ratios[axis] = value
                    self.assertGreater(invoke(expression, ratios), 0)

    def test_pair_api_enforces_intersection_of_all_used_domains(self):
        for w, t, s in ((0.3, 1, 1), (3, 1, 1), (1, 0.3, 1),
                        (1, 3, 1), (1, 1, 0.5), (1, 1, 3)):
            with self.subTest(w=w, t=t, s=s), self.assertRaises(ValueError):
                cf.parallel_pair(w, t, 1, s, 2.5)
        for s in (math.nextafter(0.5, math.inf), math.nextafter(3, -math.inf)):
            self.assertGreater(cf.parallel_pair(1, 1, 1, s, 2.5)["total_F_per_m"], 0)
        # C2's wider domain must not be confused with C12's domain.
        self.assertGreater(cf.two_wire_total(4, 1, 1, 4, 2.5), 0)
        with self.assertRaises(ValueError):
            cf.two_wire_mutual(4, 1, 1, 4, 2.5)

    def test_invalid_nonfinite_and_nonpositive_inputs_refused(self):
        for expression in BOUNDS:
            baseline = [1, 1, 1, 2.5] if expression == "single" else [1, 1, 1, 1, 2.5]
            for axis in range(len(baseline)):
                for value in (True, False, None, "1", 0, -1, float("inf"), float("nan")):
                    args = baseline[:]
                    args[axis] = value
                    with self.subTest(expression=expression, axis=axis, value=value):
                        with self.assertRaises(ValueError):
                            FUNCTIONS[expression](*args)
        with self.assertRaises(ValueError):
            cf.single_wire(1e308, 1, 1e-300, 2.5)
        with self.assertRaises(ValueError):
            cf.single_wire(10**400, 1, 1, 2.5)

    def test_printed_in_bounds_values_and_out_of_bounds_example(self):
        self.assertEqual(len(self.source["printed_examples"]), 2)
        example = self.source["printed_examples"][0]
        self.assertEqual(example["geometry_nm"], {"width": 1000, "thickness": 1000, "height": 1000})
        self.assertEqual(example["normalized_total"], 3.95)
        self.assertEqual(example["total_fF_per_um"], 0.14)
        self.assertEqual(example["relative_accuracy"], 0.06)
        total = cf.single_wire(1000, 1000, 1000, 3.9)["total_F_per_m"]
        self.assertAlmostEqual(total / (cf.EPSILON_0_F_PER_M * 3.9), 3.95, places=14)
        for reference in (3.95*3.9*8.854e-12, 0.14e-9):
            self.assertLess(abs(total/reference - 1), 0.06)
        outside = self.source["printed_examples"][1]
        self.assertEqual(outside["geometry_nm"], {"width": 500, "thickness": 500, "height": 10})
        self.assertEqual(outside["policy"], "REFUSE_OUTSIDE_BOUNDS")
        with self.assertRaises(ValueError):
            cf.single_wire(500, 500, 10, 3.9)

    def test_components_units_and_unforced_pair_total(self):
        epsilon = cf.EPSILON_0_F_PER_M * 2.5
        isolated = cf.single_wire(1000, 1000, 1000, 2.5)
        pair = cf.parallel_pair(1000, 1000, 1000, 1000, 2.5)
        self.assertAlmostEqual(isolated["plate_F_per_m"] / epsilon, 1)
        self.assertAlmostEqual(isolated["fringe_F_per_m"] / epsilon, 2.95)
        self.assertAlmostEqual(pair["total_F_per_m"] / epsilon, 4.74)
        self.assertAlmostEqual(pair["lateral_F_per_m"] / epsilon, 2.82/(1.43**1.38))
        self.assertEqual(pair["plate_F_per_m"], isolated["plate_F_per_m"])
        self.assertEqual(pair["fringe_F_per_m"], isolated["fringe_F_per_m"])
        components = math.fsum(pair[k] for k in ("plate_F_per_m", "fringe_F_per_m", "lateral_F_per_m"))
        self.assertEqual(pair["component_sum_F_per_m"], components)
        self.assertEqual(pair["total_minus_components_F_per_m"], pair["total_F_per_m"] - components)
        # This deliberate inequality catches replacing C2 with the component sum.
        self.assertNotEqual(pair["total_F_per_m"], components)

    def test_coupon_byte_regeneration_and_cli(self):
        path = ROOT / "generators/pex/cap_coupons.json"
        before = path.read_bytes()
        self.assertEqual(before, cf.serialize(cf.build_coupons(self.stack, self.rules)))
        result = subprocess.run([sys.executable, "-m", "generators.pex.closed_form"],
                                cwd=ROOT, capture_output=True, check=True)
        self.assertEqual(result.stdout, before)
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(self.frozen["frozen_before_extraction"])
        self.assertEqual(self.frozen["comparison_relative_tolerance"], 0.15)

    def test_all_coupon_ratios_and_extremal_grid_spacings(self):
        self.assertEqual(len(self.frozen["coupons"]), 30)
        for n in range(1, 11):
            layer = f"metal{n}"
            coupons = [c for c in self.frozen["coupons"] if c["geometry"]["layer"] == layer]
            self.assertEqual([c["kind"] for c in coupons], ["isolated", "near_pair", "wide_pair"])
            for coupon in coupons:
                g = coupon["geometry"]
                h = Decimal(str(g["height_nm"]))
                grid = Decimal(str(g["grid_nm"]))
                minimum = Decimal(str(g["minimum_spacing_nm"]))
                self.assertEqual(g["plane"], "poly" if n == 1 else f"metal{n-1}")
                self.assertEqual(g["width_nm"], g["minimum_width_nm"])
                self.assertEqual(Decimal(str(g["width_nm"])) % grid, 0)
                ratios = {"w_over_h": g["width_nm"]/g["height_nm"],
                          "t_over_h": g["thickness_nm"]/g["height_nm"]}
                if coupon["kind"] != "isolated":
                    s = Decimal(str(g["spacing_nm"]))
                    self.assertEqual(s % grid, 0)
                    self.assertGreaterEqual(s, minimum)
                    ratios["s_over_h"] = g["spacing_nm"]/g["height_nm"]
                    if coupon["kind"] == "near_pair":
                        self.assertTrue(s-grid < minimum or (s-grid)/h <= Decimal("0.5"))
                    else:
                        self.assertLessEqual(s, 3*minimum)
                        self.assertTrue(s+grid > 3*minimum or (s+grid)/h >= 3)
                self.assertEqual(coupon["ratios"], ratios)
                for formula in coupon["formula_ids"]:
                    for name, bounds in zip(("w_over_h", "t_over_h", "s_over_h"), BOUNDS[formula]):
                        self.assertTrue(bounds[0] < ratios[name] < bounds[1], (coupon["id"], formula, name))
                values = coupon["expected"]
                expression = "single" if coupon["kind"] == "isolated" else "pair_total"
                oracle = g["eps_r"] * cf.EPSILON_0_F_PER_M * expected(expression, *ratios.values())
                self.assertAlmostEqual(values["total_F_per_m"] / oracle, 1.0, places=13)

    def test_corrected_dielectric_mutation_changes_exactly_its_region(self):
        baseline = cf.build_coupons(self.stack, self.rules)
        for row in self.stack["rows"]:
            if row["type"] != "dielectric":
                continue
            changed = deepcopy(self.stack)
            next(r for r in changed["rows"] if r["name"] == row["name"])["eps_r"]["value"] *= 2
            mutated = cf.build_coupons(changed, self.rules)
            affected = 0
            for old, new in zip(baseline["coupons"], mutated["coupons"]):
                if row["name"] in old["geometry"]["dielectric_region"]:
                    affected += 1
                    for quantity in old["expected"]:
                        self.assertEqual(new["expected"][quantity], 2*old["expected"][quantity])
                    self.assertEqual(new["ratios"], old["ratios"])
                else:
                    self.assertEqual(cf.serialize(old), cf.serialize(new))
            self.assertEqual(affected, 3, row["name"])

    def test_technology_changes_derive_geometry_and_missing_inputs_refuse(self):
        changed = deepcopy(self.rules)
        next(r for r in changed["rules"] if r["id"] == "METAL1.1")["value"] += 2.5
        updated = cf.build_coupons(self.stack, changed)
        for old, new in zip(self.frozen["coupons"], updated["coupons"]):
            if old["geometry"]["layer"] == "metal1":
                self.assertEqual(new["geometry"]["width_nm"], old["geometry"]["width_nm"]+2.5)
                self.assertNotEqual(new["expected"]["total_F_per_m"], old["expected"]["total_F_per_m"])
            else:
                self.assertEqual(old, new)
        missing = deepcopy(self.stack)
        gap = next(r for r in missing["rows"] if r["name"] == "ild1")
        gap["eps_r"] = {"value": None, "provenance": {"class": "MISSING", "reason": "negative control"}}
        with self.assertRaises(ValueError):
            cf.build_coupons(missing, self.rules)
        missing_rule = deepcopy(self.rules)
        missing_rule["rules"] = [r for r in missing_rule["rules"] if r["id"] != "METAL1.1"]
        with self.assertRaises(ValueError):
            cf.build_coupons(self.stack, missing_rule)
        out_of_range = deepcopy(self.rules)
        next(r for r in out_of_range["rules"] if r["id"] == "METAL1.1")["value"] = 25
        with self.assertRaises(ValueError):
            cf.build_coupons(self.stack, out_of_range)
        gap = self.frozen["gaps"][0]
        self.assertEqual(gap["id"], "metal1_to_substrate")
        self.assertEqual(gap["status"], "NOT_EVALUABLE")
        self.assertIsNone(gap["expected"])
        original = next(r for r in self.stack["missing"] if r["name"] == "sti_field_oxide")
        self.assertEqual(gap["missing"], original)
