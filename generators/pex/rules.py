# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate rules and analytic coupons exclusively from the admitted tech stack.

Run ``python3 -m generators.pex.rules`` to print the current rule table.
Frozen coupons are deliberately never overwritten by this command.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()


from copy import deepcopy
import json
import math


NETLIST_BYTE_LIMIT = 1_000_000  # Exclusive byte limit for both wire models.
ROOT = Path(__file__).resolve().parents[2]
EPSILON_0_F_PER_M = 8.8541878128e-12


class MissingValueError(ValueError):
    """A required stack quantity is explicitly MISSING."""


def load_stack(path=None):
    return json.loads(Path(path or ROOT / "tech/stack.json").read_text())


def field_range_nm(thickness_nm):
    """Use twice the stack conductor thickness for the short end-face cutoff."""
    return 2 * thickness_nm


def positive(value, name):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise ValueError(f"{name}: expected a finite positive number")
    return value


def quantity(value, name, allow_zero=False):
    """Validate provenance without substituting an absent or MISSING value."""
    provenance = value["provenance"]
    kind = provenance["class"]
    number = value["value"]
    if kind == "MISSING":
        if number is not None or not provenance.get("reason"):
            raise ValueError(f"{name}: invalid MISSING quantity")
    else:
        if kind == "SOURCE":
            if not provenance.get("source") or not provenance.get("locator"):
                raise ValueError(f"{name}: incomplete SOURCE provenance")
        elif kind == "DERIVED":
            if not provenance.get("method") or not provenance.get("decision"):
                raise ValueError(f"{name}: incomplete DERIVED provenance")
        else:
            raise ValueError(f"{name}: unsupported provenance {kind}")
        if allow_zero and number == 0 and not isinstance(number, bool):
            return deepcopy(value)
        positive(number, name)
    return deepcopy(value)


def number(value, name):
    quantity(value, name)
    if value["value"] is None:
        raise MissingValueError(name)
    return value["value"]


def derived(value, method, inputs, decision="docs/decisions.md"):
    return {"value": value, "provenance": {
        "class": "DERIVED", "method": method, "decision": decision,
        "inputs": inputs,
    }}


def validate_stack(stack):
    if stack["schema_version"] != 1 or not stack["rows"]:
        raise ValueError("unsupported or empty stack")
    names, layers = set(), set()
    previous_top = 0
    for index, row in enumerate(stack["rows"]):
        if row["name"] in names:
            raise ValueError("duplicate stack name")
        names.add(row["name"])
        expected = "conductor" if index % 2 == 0 else "dielectric"
        if row["type"] != expected:
            raise ValueError("stack must alternate conductor/dielectric")
        layer = row["layer"] if expected == "conductor" else row["via_layer"]
        if layer in layers:
            raise ValueError("duplicate conductor/via layer")
        layers.add(layer)
        for key in ["thickness_nm", "bottom_nm", "top_nm", "eps_r"]:
            quantity(row[key], f"{row['name']}.{key}", allow_zero=key == "bottom_nm")
        bottom, top, thickness = (row[k]["value"] for k in
                                  ["bottom_nm", "top_nm", "thickness_nm"])
        if bottom is not None and previous_top is not None and bottom != previous_top:
            raise ValueError("non-contiguous stack heights")
        if None not in (bottom, top, thickness) and top - bottom != thickness:
            raise ValueError("stack thickness disagrees with heights")
        previous_top = top
        keys = (["sheet_res_ohm_sq"] if expected == "conductor" else
                ["via_size_nm", "via_length_nm", "via_res_ohm"])
        for key in keys:
            quantity(row[key], f"{row['name']}.{key}")
    if stack["rows"][-1]["type"] != "conductor":
        raise ValueError("stack must end with a conductor")
    quantity(stack["via_resistivity_ohm_nm"], "via_resistivity_ohm_nm")
    missing_names = set()
    for item in stack["missing"]:
        if item["name"] in missing_names or item["provenance"]["class"] != "MISSING":
            raise ValueError("invalid missing inventory")
        missing_names.add(item["name"])
        quantity(item, item["name"])


def _dielectric(row):
    return {"name": row["name"], **{k: deepcopy(row[k]) for k in
            ["thickness_nm", "bottom_nm", "top_nm", "eps_r"]}}


def build_rule_table(stack):
    validate_stack(stack)
    missing = {r["name"]: r for r in stack["missing"]}
    rows = stack["rows"]
    exceptions = {e["via_layer"]: e for e in stack["via_resistance_exceptions"]}
    if len(exceptions) != len(stack["via_resistance_exceptions"]):
        raise ValueError("duplicate via exception")
    via_names = {r["via_layer"] for r in rows if r["type"] == "dielectric"}
    if set(exceptions) - via_names:
        raise ValueError("unknown via exception")
    output = []
    for i, row in enumerate(rows):
        if row["type"] == "conductor":
            output.append({"layer": row["layer"], "type": "conductor",
                **{k: deepcopy(row[k]) for k in ["sheet_res_ohm_sq", "thickness_nm",
                                                "bottom_nm", "top_nm"]},
                "intra_level_eps_r": deepcopy(row["eps_r"]),
                "dielectric_below": (_dielectric(rows[i-1]) if i else
                                     deepcopy(missing["sti_field_oxide"])),
                "dielectric_above": (_dielectric(rows[i+1]) if i+1 < len(rows) else
                                     deepcopy(missing["passivation_above_metal10"]))})
        else:
            inputs = ["via_resistivity_ohm_nm", f"rows/{i}/via_length_nm",
                      f"rows/{i}/via_size_nm"]
            try:
                resistance = (number(stack["via_resistivity_ohm_nm"], inputs[0]) *
                              number(row["via_length_nm"], inputs[1]) /
                              number(row["via_size_nm"], inputs[2]) ** 2)
                formula = derived(resistance, stack["via_resistance_formula"], inputs)
            except MissingValueError as exc:
                formula = {"value": None, "provenance": {
                    "class": "MISSING", "reason": f"Formula requires {exc}"}}
            # The admitted table states R per cut directly. The note (2)
            # reconstruction is a diagnostic, not a second nominal source.
            nominal = deepcopy(row["via_res_ohm"])
            result = {"layer": row["via_layer"], "type": "via",
                      "dielectric": row["name"],
                      **{k: deepcopy(row[k]) for k in ["via_size_nm", "via_length_nm"]},
                      "dielectric_bottom_nm": deepcopy(row["bottom_nm"]),
                      "dielectric_top_nm": deepcopy(row["top_nm"]),
                      "stated_res_ohm": deepcopy(row["via_res_ohm"]),
                      "formula_res_ohm": formula,
                      "via_resistivity_ohm_nm": deepcopy(stack["via_resistivity_ohm_nm"])}
            if row["via_layer"] in exceptions:
                exc = exceptions[row["via_layer"]]
                if (exc["stated_ohm"] != row["via_res_ohm"]["value"] or
                        exc["note2_ohm"] != formula["value"]):
                    raise ValueError("via exception disagrees with stack/formula")
                result["sensitivity_bound_ohm"] = deepcopy(formula)
                result["exception"] = deepcopy(exc)
            result["res_per_cut_ohm"] = nominal
            output.append(result)
    return {"schema_version": 1, "source": "tech/stack.json",
            "z_reference": stack["z_reference"], "rows": output,
            "missing": deepcopy(stack["missing"])}


def check_consistency(table, stack):
    """Reject a stale table, including changed numeric values or provenance."""
    if table != build_rule_table(stack):
        raise ValueError("PEX rule table differs from tech/stack.json")


def wire_resistance(table, layer, length_nm, width_nm):
    length = positive(length_nm, "length_nm")
    width = positive(width_nm, "width_nm")
    row = next(r for r in table["rows"] if r["layer"] == layer and r["type"] == "conductor")
    return number(row["sheet_res_ohm_sq"], f"{layer}.sheet_res_ohm_sq") * length / width


def via_chain_resistance(table, layer, cuts):
    if isinstance(cuts, bool) or not isinstance(cuts, int) or cuts < 1:
        raise ValueError("cuts must be a positive integer in series")
    row = next(r for r in table["rows"] if r["layer"] == layer and r["type"] == "via")
    return number(row["res_per_cut_ohm"], f"{layer}.res_per_cut_ohm") * cuts


def plate_capacitance(stack, lower, upper, length_nm, width_nm):
    """Area C only; all intermediate patterned conductors absent in overlap.

    Their thickness intervals contain the intra-level dielectric of the stack.
    This is the homogeneous-stack approximation of the stack, with no fringe C.
    """
    validate_stack(stack)
    area = positive(length_nm, "length_nm") * positive(width_nm, "width_nm") * 1e-18
    names = [r.get("layer") for r in stack["rows"]]
    lo, hi = names.index(lower), names.index(upper)
    if hi <= lo:
        raise ValueError("plates must be distinct conductors in bottom-to-top order")
    segments = stack["rows"][lo+1:hi]
    denominator = sum(number(r["thickness_nm"], f"{r['name']}.thickness_nm") * 1e-9 /
                      number(r["eps_r"], f"{r['name']}.eps_r") for r in segments)
    return EPSILON_0_F_PER_M * area / positive(denominator, "series dielectric thickness")


def build_coupons(stack):
    """Construct analytic references. Tolerances are policy frozen in coupons.json."""
    table = build_rule_table(stack)
    coupons = []

    def add(name, kind, geometry, unit, calculate):
        coupon = {"id": name, "kind": kind, "geometry": geometry, "unit": unit,
                  "tolerance": {"relative": 0.01, "absolute": 0.0,
                    "reason": "Fixed 1% budget for later numeric/discretization error in this analytic term; excludes fringe/lateral terms and process variation."}}
        try:
            coupon.update(status="EVALUABLE", expected=calculate())
        except MissingValueError as exc:
            coupon.update(status="NOT_EVALUABLE", expected=None, missing=[str(exc)])
        coupons.append(coupon)

    for row in table["rows"]:
        layer = row["layer"]
        if row["type"] == "conductor":
            add(f"wire_{layer}", "wire_resistance",
                {"layer": layer, "length_nm": 100000, "width_nm": 2000,
                 "term": "uniform body only; exclude contacts, bends and end effects"},
                "ohm", lambda: wire_resistance(table, layer, 100000, 2000))
        else:
            add(f"chain_{layer}", "via_chain_resistance",
                {"layer": layer, "cuts_in_series": 20,
                 "cut_size_nm": row["via_size_nm"]["value"],
                 "term": "cut resistance only; exclude landing wires and contact interfaces"},
                "ohm", lambda: via_chain_resistance(table, layer, 20))
    metals = [r["layer"] for r in table["rows"] if r["type"] == "conductor" and r["layer"].startswith("metal")]
    for i, lower in enumerate(metals):
        for upper in metals[i+1:]:
            add(f"area_{lower}_{upper}", "plate_capacitance",
                {"lower": lower, "upper": upper, "length_nm": 100000,
                 "width_nm": 100000, "intermediate_metals": "absent throughout overlap",
                 "term": "parallel-plate area only; no fringe or lateral coupling"},
                "F", lambda: plate_capacitance(stack, lower, upper, 100000, 100000))
    inventory = {r["name"]: r for r in stack["missing"]}
    for layer in ["poly", "metal1"]:
        item = inventory["sti_field_oxide"]
        if item["value"] is not None or item["provenance"]["class"] != "MISSING":
            raise ValueError("substrate coupon policy requires review when STI data changes")
        coupons.append({"id": f"area_{layer}_substrate", "kind": "plate_capacitance",
            "geometry": {"lower": "substrate", "upper": layer,
                         "length_nm": 100000, "width_nm": 100000},
            "unit": "F", "status": "NOT_EVALUABLE", "expected": None,
            "missing": ["sti_field_oxide.depth", "sti_field_oxide.eps_r"],
            "missing_provenance": deepcopy(item["provenance"]),
            "tolerance": {"relative": 0.01, "absolute": 0.0,
                "reason": "Reserved 1% numeric budget; cannot evaluate without missing STI/field-oxide inputs."}})
    return {"schema_version": 1, "frozen_before_extraction": True,
            "epsilon_0_f_per_m": EPSILON_0_F_PER_M,
            "constant_note": "SI electrostatic normalization for analytic equations, not process data.",
            "source": "tech/stack.json", "coupons": coupons}


def compare_coupon(coupon, measured, unit):
    """Compare a later extracted analytic term with its frozen reference.

    FAIL includes malformed/nonfinite observations and unit mismatches.
    A MISSING reference is never compared or labeled PASS.
    """
    if coupon["status"] == "NOT_EVALUABLE":
        return {"verdict": "NOT_TESTED", "missing": coupon["missing"]}
    if coupon["status"] != "EVALUABLE":
        raise ValueError("unknown coupon status")
    expected = positive(coupon["expected"], "expected")
    tolerance = coupon["tolerance"]
    for key in ["relative", "absolute"]:
        v = tolerance[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ValueError("invalid tolerance")
    if (unit != coupon["unit"] or isinstance(measured, bool) or
            not isinstance(measured, (int, float)) or not math.isfinite(measured) or measured < 0):
        return {"verdict": "FAIL", "reason": "invalid measurement or unit"}
    error = abs(measured - expected)
    limit = tolerance["absolute"] + tolerance["relative"] * abs(expected)
    return {"verdict": "PASS" if error <= limit else "FAIL",
            "absolute_error": error, "allowed_error": limit}


if __name__ == "__main__":
    print(json.dumps(build_rule_table(load_stack()), indent=2, allow_nan=False))
