# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Light, independent analytic checks; these tests do not run an extractor."""

from copy import deepcopy
import json
import math
from pathlib import Path
import random
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # generators/ is deliberately a namespace package.
from generators.pex.rules import (  # noqa: E402
    MissingValueError, build_coupons, build_rule_table, check_consistency,
    compare_coupon, load_stack, plate_capacitance, via_chain_resistance,
    wire_resistance,
)


class PexRulesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = load_stack(ROOT / "tech/stack.json")
        cls.table = json.loads((ROOT / "generators/pex/rules.json").read_text())
        cls.frozen = json.loads((ROOT / "generators/pex/coupons.json").read_text())

    def test_rule_table_matches_current_stack(self):
        check_consistency(self.table, self.stack)
        self.assertEqual(self.table, build_rule_table(self.stack))

    def test_every_cut_tracks_only_its_nominal_source(self):
        rng = random.Random(87)
        baseline = {r['layer']: r for r in self.table['rows'] if r['type'] == 'via'}
        for source in self.stack['rows']:
            if source['type'] != 'dielectric':
                continue
            layer = source['via_layer']
            for scale in (0.5, 2.0, rng.uniform(0.5, 2.0)):
                stack = deepcopy(self.stack)
                target = next(r for r in stack['rows'] if r['name'] == source['name'])
                target['via_res_ohm']['value'] *= scale
                if layer == 'via9':
                    stack['via_resistance_exceptions'][0]['stated_ohm'] = target['via_res_ohm']['value']
                with self.subTest(layer=layer, scale=scale):
                    with self.assertRaises(ValueError):
                        check_consistency(self.table, stack)
                    table = build_rule_table(stack)
                    updated = {r['layer']: r for r in table['rows'] if r['type'] == 'via'}
                    self.assertEqual({name for name in baseline if updated[name] != baseline[name]}, {layer})
                    self.assertEqual(via_chain_resistance(table, layer, 20), target['via_res_ohm']['value']*20)
                    self.assertEqual(updated[layer]['formula_res_ohm'], baseline[layer]['formula_res_ohm'])

    def test_generated_artifacts_byte_equal(self):
        for name, generate in [('rules', build_rule_table), ('coupons', build_coupons)]:
            with self.subTest(artifact=name):
                expected = (json.dumps(generate(self.stack), indent=2, allow_nan=False) + '\n').encode()
                self.assertEqual((ROOT / f'generators/pex/{name}.json').read_bytes(), expected)





    def test_missing_nominal_does_not_fall_back_to_formula(self):
        stack = deepcopy(self.stack)
        stack['rows'][3]['via_res_ohm'] = {'value': None, 'provenance': {
            'class': 'MISSING', 'reason': 'Missing nominal negative control'}}
        table = build_rule_table(stack)
        with self.assertRaises(MissingValueError):
            via_chain_resistance(table, 'via1', 1)
        coupon = next(c for c in build_coupons(stack)['coupons'] if c['id'] == 'chain_via1')
        self.assertEqual(coupon['status'], 'NOT_EVALUABLE')

    def test_cut_views_reject_invalid_nominal_and_stale_via9_exception(self):
        for layer in ['contact'] + [f'via{n}' for n in range(1, 10)]:
            for invalid in (0, -1, True, float('nan'), float('inf')):
                stack = deepcopy(self.stack)
                next(r for r in stack['rows'] if r.get('via_layer') == layer)['via_res_ohm']['value'] = invalid
                with self.subTest(layer=layer, invalid=invalid), tempfile.TemporaryDirectory() as folder:
                    for name in ('layers', 'rules'):
                        shutil.copyfile(ROOT / f'tech/{name}.json', Path(folder) / f'{name}.json')
                    Path(folder, 'stack.json').write_text(json.dumps(stack))
                    for generate, arg in ((build_rule_table, stack),):
                        with self.assertRaises(ValueError):
                            generate(arg)
        stack = deepcopy(self.stack)
        stack['rows'][-2]['via_res_ohm']['value'] = 0.6
        with self.assertRaisesRegex(ValueError, 'exception disagrees'):
            build_rule_table(stack)

    def test_every_layer_exactly_once_and_values_with_provenance(self):
        expected_layers = [r.get("layer", r.get("via_layer")) for r in self.stack["rows"]]
        actual_layers = [r["layer"] for r in self.table["rows"]]
        self.assertEqual(actual_layers, expected_layers)
        self.assertEqual(len(set(actual_layers)), len(actual_layers))
        by_layer = {r["layer"]: r for r in self.table["rows"]}
        for index, source in enumerate(self.stack["rows"]):
            layer = expected_layers[index]
            row = by_layer[layer]
            with self.subTest(layer=layer):
                if source["type"] == "conductor":
                    for key in ["thickness_nm", "sheet_res_ohm_sq", "bottom_nm", "top_nm"]:
                        self.assertEqual(row[key], source[key])
                    self.assertEqual(row["intra_level_eps_r"], source["eps_r"])
                    for side, neighbor in [("below", index-1), ("above", index+1)]:
                        dielectric = row[f"dielectric_{side}"]
                        if 0 <= neighbor < len(self.stack["rows"]):
                            src = self.stack["rows"][neighbor]
                            self.assertEqual(dielectric["name"], src["name"])
                            for key in ["thickness_nm", "eps_r", "bottom_nm", "top_nm"]:
                                self.assertEqual(dielectric[key], src[key])
                        else:
                            self.assertEqual(dielectric["provenance"]["class"], "MISSING")
                            self.assertIsNone(dielectric["value"])
                else:
                    for key in ["bottom_nm", "top_nm"]:
                        self.assertEqual(row[f"dielectric_{key}"], source[key])
                    for key in ["via_size_nm", "via_length_nm"]:
                        self.assertEqual(row[key], source[key])
                    self.assertEqual(row["stated_res_ohm"], source["via_res_ohm"])
                    # This equation does not call the implementation's R helper.
                    formula = (self.stack["via_resistivity_ohm_nm"]["value"] *
                               source["via_length_nm"]["value"] /
                               source["via_size_nm"]["value"] ** 2)
                    self.assertEqual(row["formula_res_ohm"]["value"], formula)
                    nominal = source["via_res_ohm"]["value"]
                    self.assertEqual(row["res_per_cut_ohm"]["value"], nominal)
                    self.assertEqual(row["res_per_cut_ohm"], source["via_res_ohm"])
        self.assertEqual(self.table["missing"], self.stack["missing"])

    def test_via9_exception_and_contact_span(self):
        via9 = next(r for r in self.table["rows"] if r["layer"] == "via9")
        self.assertEqual(via9["res_per_cut_ohm"]["value"], 0.5)
        self.assertEqual(via9["sensitivity_bound_ohm"]["value"], 0.625)
        self.assertEqual(via9["exception"]["decision"], "docs/decisions.md")
        contact = next(r for r in self.table["rows"] if r["layer"] == "contact")
        self.assertEqual(contact["via_length_nm"]["value"],
                         sum(r["thickness_nm"]["value"] for r in self.stack["rows"][:2]))
        self.assertEqual(contact["res_per_cut_ohm"], contact["stated_res_ohm"])
        self.assertNotEqual(contact["res_per_cut_ohm"], contact["formula_res_ohm"])

    def test_frozen_coupon_inventory_and_independent_recomputation(self):
        self.assertTrue(self.frozen["frozen_before_extraction"])
        self.assertEqual(self.frozen, build_coupons(self.stack))
        conductors = {r["layer"]: r for r in self.stack["rows"] if r["type"] == "conductor"}
        vias = {r["via_layer"]: r for r in self.stack["rows"] if r["type"] == "dielectric"}
        seen_wire, seen_via, seen_plates, ids = set(), set(), set(), set()
        for coupon in self.frozen["coupons"]:
            with self.subTest(coupon=coupon["id"]):
                self.assertNotIn(coupon["id"], ids)
                ids.add(coupon["id"])
                self.assertEqual(coupon["tolerance"]["relative"], 0.01)
                self.assertEqual(coupon["tolerance"]["absolute"], 0.0)
                self.assertTrue(coupon["tolerance"]["reason"])
                g = coupon["geometry"]
                if coupon["status"] == "NOT_EVALUABLE":
                    self.assertIsNone(coupon["expected"])
                    self.assertTrue(coupon["missing"])
                    missing_names = {r["name"] for r in self.stack["missing"]}
                    for item in coupon["missing"]:
                        self.assertIn(item.split(".")[0], missing_names)
                    continue
                if coupon["kind"] == "wire_resistance":
                    seen_wire.add(g["layer"])
                    expected = conductors[g["layer"]]["sheet_res_ohm_sq"]["value"] * g["length_nm"] / g["width_nm"]
                elif coupon["kind"] == "via_chain_resistance":
                    seen_via.add(g["layer"])
                    row = vias[g["layer"]]
                    self.assertEqual(g["cut_size_nm"], row["via_size_nm"]["value"])
                    expected = row["via_res_ohm"]["value"]
                    expected *= g["cuts_in_series"]
                else:
                    self.assertEqual(coupon["kind"], "plate_capacitance")
                    seen_plates.add((g["lower"], g["upper"]))
                    self.assertEqual(g["intermediate_metals"], "absent throughout overlap")
                    # Independent series-dielectric computation in nm, converting C/nm to F.
                    start = self.stack["rows"].index(conductors[g["lower"]])
                    end = self.stack["rows"].index(conductors[g["upper"]])
                    electrical_nm = math.fsum(
                        row["thickness_nm"]["value"] / row["eps_r"]["value"]
                        for row in self.stack["rows"][start+1:end])
                    expected = 8.8541878128e-12 * 1e-9 * g["length_nm"] * g["width_nm"] / electrical_nm
                self.assertTrue(math.isclose(coupon["expected"], expected, rel_tol=1e-9, abs_tol=0))
        self.assertEqual(seen_wire, set(conductors))
        self.assertEqual(seen_via, set(vias))
        metals = [n for n in conductors if n.startswith("metal")]
        self.assertEqual(seen_plates, {(lo, hi) for i, lo in enumerate(metals) for hi in metals[i+1:]})
        self.assertEqual(len(ids), 68)

    def _mutated_stack_file(self, row_name, field):
        mutated = deepcopy(self.stack)
        row = next(r for r in mutated["rows"] if r["name"] == row_name)
        row[field]["value"] *= 1.1
        # Acceptance negative controls use individually mutated stack.json copies.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stack.json"
            path.write_text(json.dumps(mutated))
            with self.assertRaises(ValueError):
                check_consistency(self.table, load_stack(path))

    def test_negative_sheet_resistance_mutation(self):
        self._mutated_stack_file("metal1", "sheet_res_ohm_sq")

    def test_negative_thickness_mutation(self):
        self._mutated_stack_file("metal2", "thickness_nm")

    def test_negative_permittivity_mutation(self):
        self._mutated_stack_file("ild1", "eps_r")

    def test_negative_coherent_thickness_and_intra_level_permittivity(self):
        mutated = deepcopy(self.stack)
        mutated["rows"][4]["thickness_nm"]["value"] += 1
        z = 0
        for row in mutated["rows"]:
            row["bottom_nm"]["value"] = z
            z += row["thickness_nm"]["value"]
            row["top_nm"]["value"] = z
        with self.assertRaisesRegex(ValueError, "differs"):
            check_consistency(self.table, mutated)
        self._mutated_stack_file("metal2", "eps_r")

    def test_comparison_detects_outside_tolerance_for_every_evaluable_coupon(self):
        for coupon in self.frozen["coupons"]:
            with self.subTest(coupon=coupon["id"]):
                if coupon["status"] == "NOT_EVALUABLE":
                    self.assertEqual(compare_coupon(coupon, 0, coupon["unit"])["verdict"], "NOT_TESTED")
                    continue
                ref, unit = coupon["expected"], coupon["unit"]
                self.assertEqual(compare_coupon(coupon, ref, unit)["verdict"], "PASS")
                for scale in [0.995, 1.005]:
                    self.assertEqual(compare_coupon(coupon, ref*scale, unit)["verdict"], "PASS")
                for scale in [0.989, 1.011]:
                    self.assertEqual(compare_coupon(coupon, ref*scale, unit)["verdict"], "FAIL")

    def test_comparison_rejects_invalid_observations_and_tolerances(self):
        coupon = self.frozen["coupons"][0]
        for observation in [None, True, "1", -1, float("nan"), float("inf")]:
            with self.subTest(observation=observation):
                self.assertEqual(compare_coupon(coupon, observation, "ohm")["verdict"], "FAIL")
        self.assertEqual(compare_coupon(coupon, coupon["expected"], "F")["verdict"], "FAIL")
        for invalid in [True, -0.1, float("inf"), float("nan")]:
            mutated = deepcopy(coupon)
            mutated["tolerance"]["relative"] = invalid
            with self.assertRaises(ValueError):
                compare_coupon(mutated, coupon["expected"], "ohm")

    def test_missing_values_remain_explicit_and_cannot_be_evaluated(self):
        for name, key in [("metal1", "sheet_res_ohm_sq"), ("ild1", "eps_r")]:
            mutated = deepcopy(self.stack)
            source = next(r for r in mutated["rows"] if r["name"] == name)
            source[key] = {"value": None, "provenance": {"class": "MISSING", "reason": "deliberate negative control"}}
            table = build_rule_table(mutated)
            coupons = build_coupons(mutated)["coupons"]
            if key == "sheet_res_ohm_sq":
                row = next(r for r in table["rows"] if r["layer"] == name)
                self.assertEqual(row[key], source[key])
                with self.assertRaises(MissingValueError):
                    wire_resistance(table, name, 1000, 100)
                selected = next(c for c in coupons if c["id"] == "wire_metal1")
            else:
                with self.assertRaises(MissingValueError):
                    plate_capacitance(mutated, "metal1", "metal2", 1000, 1000)
                selected = next(c for c in coupons if c["id"] == "area_metal1_metal2")
            self.assertEqual(selected["status"], "NOT_EVALUABLE")
            self.assertIn(f"{name}.{key}", selected["missing"])
        for malformed in [{"value": 1, "provenance": {"class": "MISSING", "reason": "bad"}},
                          {"value": None, "provenance": {"class": "SOURCE", "source": "x", "locator": "x"}}]:
            mutated = deepcopy(self.stack)
            mutated["rows"][0]["sheet_res_ohm_sq"] = malformed
            with self.assertRaises(ValueError):
                build_rule_table(mutated)

    def test_series_dielectrics_use_individual_eps_and_skipped_metal_thickness(self):
        stack = deepcopy(self.stack)
        # metal1 -> ILD1 -> absent metal2/intra-level dielectric -> ILD2 -> metal3.
        for index, eps in [(3, 2), (4, 4), (5, 8)]:
            stack["rows"][index]["eps_r"]["value"] = eps
        expected = 8.8541878128e-12 * 1e-9 * 10000 * 20000 / (120/2 + 140/4 + 120/8)
        self.assertTrue(math.isclose(plate_capacitance(stack, "metal1", "metal3", 10000, 20000), expected, rel_tol=1e-12))
        with self.assertRaises(ValueError):
            plate_capacitance(stack, "metal3", "metal1", 10000, 20000)

    def test_geometry_range_and_seeded_resistance_scaling(self):
        rng = random.Random(4)
        for source in self.stack["rows"]:
            for _ in range(20):
                if source["type"] == "conductor":
                    length, width = rng.uniform(1, 1e6), rng.uniform(1, 1e5)
                    expected = source["sheet_res_ohm_sq"]["value"] * length / width
                    self.assertEqual(wire_resistance(self.table, source["layer"], length, width), expected)
                else:
                    cuts = rng.randint(1, 1000)
                    ref = source["via_res_ohm"]["value"]
                    self.assertEqual(via_chain_resistance(self.table, source["via_layer"], cuts), ref * cuts)
        for invalid in [0, -1, True, None, float("nan"), float("inf")]:
            with self.assertRaises(ValueError):
                wire_resistance(self.table, "metal1", invalid, 100)
            with self.assertRaises(ValueError):
                plate_capacitance(self.stack, "metal1", "metal2", 100, invalid)
        for invalid in [0, -1, 1.5, True, None]:
            with self.assertRaises(ValueError):
                via_chain_resistance(self.table, "via1", invalid)

    def test_negative_duplicate_layer_and_exception_mutations(self):
        for mutation in ["duplicate", "exception"]:
            stack = deepcopy(self.stack)
            if mutation == "duplicate":
                stack["rows"][2]["layer"] = "poly"
            else:
                stack["via_resistance_exceptions"][0]["note2_ohm"] = 0.5
            with self.assertRaises(ValueError):
                build_rule_table(stack)
