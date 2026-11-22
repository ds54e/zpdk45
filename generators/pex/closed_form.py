"""Sakurai single-wire and two-wire capacitance references, in F/m.

Only PDF pages 44-45 of the admitted source are used. No PDF is opened by
this module. Coefficients and open validity intervals come from its admission
record. The ideal-plane, homogeneous-medium approximation excludes end effects.

Run ``python3 -m generators.pex.closed_form`` to print regenerated coupons.
The command never overwrites the frozen coupon file.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()


from copy import deepcopy
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json
import math

from generators.pex.rules import EPSILON_0_F_PER_M, number, validate_stack


ROOT = Path(__file__).resolve().parents[2]
SOURCE_ID = "sakurai-spn-20000471-capacitance"
SOURCE_PATH = ROOT / "sources" / (SOURCE_ID + ".json")
_SOURCE = json.loads(SOURCE_PATH.read_text())
_EXPRESSIONS = _SOURCE["expressions"]


def _positive(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: expected a finite positive number")
    try:
        value = float(value)
    except OverflowError as error:
        raise ValueError(f"{name}: not representable") from error
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name}: expected a finite positive number")
    return value


def validate_geometry(expression, width_nm, thickness_nm, height_nm, spacing_nm=None):
    """Refuse boundaries as well as extrapolation; return dimensionless ratios."""
    if expression not in _EXPRESSIONS:
        raise ValueError("unknown capacitance expression")
    w = _positive(width_nm, "width_nm")
    t = _positive(thickness_nm, "thickness_nm")
    h = _positive(height_nm, "height_nm")
    ratios = {"w_over_h": w / h, "t_over_h": t / h}
    if expression != "single":
        ratios["s_over_h"] = _positive(spacing_nm, "spacing_nm") / h
    for name, (low, high) in _EXPRESSIONS[expression]["open_bounds"].items():
        if not low < ratios[name] < high:
            raise ValueError(f"{expression}.{name}: requires {low} < ratio < {high}")
    return ratios


def _epsilon(eps_r):
    return _positive(EPSILON_0_F_PER_M * _positive(eps_r, "eps_r"), "epsilon")


def single_wire(width_nm, thickness_nm, height_nm, eps_r):
    """C1: isolated wire, with the plate term separated algebraically."""
    ratios = validate_geometry("single", width_nm, thickness_nm, height_nm)
    w, t = ratios["w_over_h"], ratios["t_over_h"]
    c = _EXPRESSIONS["single"]["coefficients"]
    epsilon = _epsilon(eps_r)
    plate = _positive(epsilon * w, "plate capacitance")
    fringe = _positive(epsilon * ((c["width"] - 1) * w
                                 + c["thickness"] * t ** c["thickness_power"]),
                       "fringe capacitance")
    total = _positive(plate + fringe, "single-wire capacitance")
    return {"ratios": ratios, "plate_F_per_m": plate, "fringe_F_per_m": fringe,
            "lateral_F_per_m": 0.0, "total_F_per_m": total,
            "component_sum_F_per_m": total, "total_minus_components_F_per_m": 0.0}


def two_wire_total(width_nm, thickness_nm, height_nm, spacing_nm, eps_r):
    """C2 per wire, with the other wire and plane grounded; page 44 bounds."""
    ratios = validate_geometry("pair_total", width_nm, thickness_nm, height_nm, spacing_nm)
    w, t, s = (ratios[k] for k in ("w_over_h", "t_over_h", "s_over_h"))
    c = _EXPRESSIONS["pair_total"]["coefficients"]
    additional = (c["width"] * w + c["thickness"] * t
                  + c["thickness_power_term"] * t ** c["thickness_power"])
    total = (single_wire(width_nm, thickness_nm, height_nm, eps_r)["total_F_per_m"]
             + _epsilon(eps_r) * additional * s ** c["spacing_power"])
    return _positive(total, "two-wire total capacitance")


def two_wire_mutual(width_nm, thickness_nm, height_nm, spacing_nm, eps_r):
    """C12 between the two wires; page 45 bounds, distinct from C2-C1."""
    ratios = validate_geometry("pair_mutual", width_nm, thickness_nm, height_nm, spacing_nm)
    w, t, s = (ratios[k] for k in ("w_over_h", "t_over_h", "s_over_h"))
    c = _EXPRESSIONS["pair_mutual"]["coefficients"]
    mutual = (_epsilon(eps_r) * (c["thickness"] * t ** c["thickness_power"]
                               + w ** c["width_power"])
              * (s + c["spacing_offset"]) ** c["spacing_power"])
    return _positive(mutual, "two-wire mutual capacitance")


def parallel_pair(width_nm, thickness_nm, height_nm, spacing_nm, eps_r):
    """Report C2 alongside isolated plate/fringe and C12; do not force a sum."""
    result = single_wire(width_nm, thickness_nm, height_nm, eps_r)
    result["total_F_per_m"] = two_wire_total(width_nm, thickness_nm, height_nm,
                                           spacing_nm, eps_r)
    result["lateral_F_per_m"] = two_wire_mutual(width_nm, thickness_nm, height_nm,
                                              spacing_nm, eps_r)
    result["ratios"] = validate_geometry("pair_total", width_nm, thickness_nm,
                                         height_nm, spacing_nm)
    result["component_sum_F_per_m"] = math.fsum(result[k] for k in
        ("plate_F_per_m", "fringe_F_per_m", "lateral_F_per_m"))
    result["total_minus_components_F_per_m"] = (result["total_F_per_m"]
                                               - result["component_sum_F_per_m"])
    if not all(math.isfinite(v) for k, v in result.items() if k != "ratios"):
        raise ValueError("capacitance result is not representable")
    return result


def _rule(rules, identifier, kind, unit):
    matches = [r for r in rules["rules"] if r["id"] == identifier]
    if len(matches) != 1 or matches[0]["kind"] != kind or matches[0]["unit"] != unit:
        raise ValueError(f"missing, duplicate or incompatible rule: {identifier}")
    return Decimal(str(_positive(matches[0]["value"], identifier)))


def _floor(value):
    return value.to_integral_value(rounding=ROUND_FLOOR)


def _ceil(value):
    return value.to_integral_value(rounding=ROUND_CEILING)


def _pair_spacings(minimum, height, grid):
    """Select extremal legal grid points strictly inside both pair domains."""
    bounds = [_EXPRESSIONS[name]["open_bounds"]["s_over_h"]
              for name in ("pair_total", "pair_mutual")]
    low = Decimal(str(max(b[0] for b in bounds)))
    high = Decimal(str(min(b[1] for b in bounds)))
    near = max(_ceil(minimum / grid), _floor(height * low / grid) + 1) * grid
    wide = min(_floor(3 * minimum / grid), _ceil(height * high / grid) - 1) * grid
    if not minimum <= near < wide or not low < wide / height < high:
        raise ValueError("no distinct in-bounds near/wide pair spacings")
    return near, wide


def build_coupons(stack=None, rules=None):
    """Derive all thirty coupons from technology, without defaulting missing data.

    Each coupon's homogeneous medium takes epsilon_r from the named dielectric
    immediately below the wire. That dielectric alone is its modeled region;
    unrelated layers are excluded, rather than combined into an effective k.
    """
    stack = json.loads((ROOT / "tech/stack.json").read_text()) if stack is None else stack
    rules = json.loads((ROOT / "tech/rules.json").read_text()) if rules is None else rules
    validate_stack(stack)
    grid = _rule(rules, "GRID.1", "grid", "pm") / 1000
    output = []
    for n in range(1, 11):
        layer = f"metal{n}"
        indices = [i for i, row in enumerate(stack["rows"]) if row.get("layer") == layer]
        if len(indices) != 1 or indices[0] < 2:
            raise ValueError(f"missing or invalid conductor/plane: {layer}")
        i = indices[0]
        wire, dielectric, plane = stack["rows"][i], stack["rows"][i-1], stack["rows"][i-2]
        if dielectric["type"] != "dielectric" or plane["type"] != "conductor":
            raise ValueError(f"invalid coupon region: {layer}")
        h = Decimal(str(number(wire["bottom_nm"], layer))) - Decimal(
            str(number(plane["top_nm"], plane["layer"])))
        if h != Decimal(str(number(dielectric["thickness_nm"], dielectric["name"]))):
            raise ValueError("coupon dielectric thickness disagrees with plane gap")
        t = number(wire["thickness_nm"], layer + ".thickness_nm")
        eps_r = number(dielectric["eps_r"], dielectric["name"] + ".eps_r")
        w = _rule(rules, f"METAL{n}.1", "width", "nm")
        minimum = _rule(rules, f"METAL{n}.2", "space", "nm")
        if w % grid or minimum % grid:
            raise ValueError("minimum width/spacing is off the manufacturing grid")
        near, wide = _pair_spacings(minimum, h, grid)
        for kind, spacing in (("isolated", None), ("near_pair", near), ("wide_pair", wide)):
            geometry = {"layer": layer, "plane": plane["layer"],
                        "dielectric_region": [dielectric["name"]],
                        "width_nm": float(w), "thickness_nm": t, "height_nm": float(h),
                        "spacing_nm": None if spacing is None else float(spacing),
                        "eps_r": eps_r, "minimum_width_nm": float(w),
                        "minimum_spacing_nm": float(minimum), "grid_nm": float(grid)}
            args = (float(w), t, float(h))
            values = (single_wire(*args, eps_r) if spacing is None else
                      parallel_pair(*args, float(spacing), eps_r))
            ratios = values.pop("ratios")
            output.append({"id": layer + "_" + kind, "kind": kind,
                           "geometry": geometry, "ratios": ratios, "unit": "F/m",
                           "formula_ids": (["single"] if spacing is None else
                                           ["single", "pair_total", "pair_mutual"]),
                           "expected": values})
    missing = next(item for item in stack["missing"] if item["name"] == "sti_field_oxide")
    return {"schema_version": 1, "frozen_before_extraction": True,
            "source_record": "sources/" + SOURCE_ID + ".json",
            "source_capture_sha256": _SOURCE["sha256"],
            "technology_inputs": ["tech/stack.json", "tech/rules.json"],
            "comparison_relative_tolerance": 0.15,
            "formula_validity": {k: {name: deepcopy(value[name]) for name in
                ("symbol", "pdf_page", "open_bounds", "relative_accuracy")}
                for k, value in _EXPRESSIONS.items()},
            "assumptions": ["Infinite ideal ground plane and equal rectangular pair wires",
                            "Homogeneous medium defined by the named dielectric gap; no other layers or end effects modeled",
                            "Pair total is per wire with the other wire and plane grounded"],
            "spacing_selection": {
                "near_pair": "Smallest grid spacing at least METALn.2 and strictly above the pair lower bounds",
                "wide_pair": "Largest grid spacing at most 3*METALn.2 and strictly below the pair upper bounds",
                "boundary_policy": "An exact open-boundary grid point is excluded; move one grid step inward"},
            "component_convention": _SOURCE["component_convention"],
            "coupons": output,
            "gaps": [{"id": "metal1_to_substrate", "status": "NOT_EVALUABLE",
                      "expected": None, "missing": deepcopy(missing)}]}


def serialize(document):
    return (json.dumps(document, indent=2, allow_nan=False) + "\n").encode()


if __name__ == "__main__":
    sys.stdout.buffer.write(serialize(build_coupons()))
