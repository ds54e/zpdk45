# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure acceptance criteria for the frozen unloaded, nominal DC experiment."""

import math
from decimal import Decimal


class Indeterminate(ValueError):
    """The comparison lacks an identified, legible reference."""


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"expected a number, got {value!r}")
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("finite observation required")
    return result


def fit_rows(table):
    """Validate the complete row inventory before selecting fixed and scored inputs."""
    prefix = {"nmos": "N-TO-", "pmos": "P-TO-"}[table["polarity"]]
    rows = {row["id"]: row for row in table["rows"]}
    ids = [prefix + f"{i:02}" for i in range(1, 14)]
    if len(table["rows"]) != len(ids) or rows.keys() != set(ids):
        raise ValueError("missing, duplicate or unknown thick-oxide row")
    if table["holdout"]["W_nm"] != 1250 or table["holdout"]["repeat_rows"] != ids[4:11]:
        raise ValueError("width holdout changed")
    for key, use in zip(ids, ["check"] * 3 + ["fit_fixed"] + ["fit"] * 4 + ["check"] * 5):
        row = rows[key]
        if row["use"] != use or (use == "fit" and row["condition"]["W_nm"] != 1000):
            raise ValueError(f"{key}: fit membership changed")
    return [rows[key] for key in ids[3:8]]


def validate_classes(contracts):
    names = set()
    for contract in contracts:
        name = contract["name"]
        if name in names:
            raise ValueError(f"duplicate class {name}")
        names.add(name)
        if any(contract[field] != name for field in ("cdl_class", "layout_class", "spice_model")):
            raise ValueError(f"{name}: inconsistent class across views")
        if contract["spice_wrapper"] != name + "_x":
            raise ValueError(f"{name}: expected guarded wrapper")
        if [pin["name"] for pin in contract["terminals"]] != ["D", "G", "S", "B"]:
            raise ValueError(f"{name}: unexpected pin order")


def validate_geometry(contract, values, rules):
    parameters = contract["parameters"]
    if values.keys() != parameters.keys():
        raise ValueError("expected exactly the drawn parameters")
    grids = {r["id"]: r for r in rules["rules"] if r["kind"] == "grid"}
    for key, spec in parameters.items():
        value = number(values[key])
        if spec["type"] == "integer" and value != value.to_integral_value():
            raise ValueError(f"{key}: integer count required")
        if "values" in spec:
            valid = value in spec["values"]
        else:
            valid = spec["min"] <= value <= spec["max"]
        grid = spec["grid"]
        if isinstance(grid, dict):
            rule = grids[grid["rule"]]
            if rule["unit"] != "pm" or spec["unit"] != "nm":
                raise ValueError("unexpected grid units")
            grid = number(rule["value"]) / 1000
        if not valid or value % grid:
            raise ValueError(f"{key}: outside supported range or grid")


def validate_bias(contract, nets, volts, *, supply, temperature, mode):
    """Check net identity as well as all node differences on a settled DC solution."""
    bench = contract["bench"]
    rail = contract["layout"]["source_and_body_net"]
    if mode != bench["mode"] or number(supply) != number(bench["supply_V"]):
        raise ValueError("requires the settled nominal DC supply")
    if number(temperature) != number(bench["temperature_C"]):
        raise ValueError("requires nominal temperature")
    if nets.keys() != set("DGSB") or volts.keys() != set("DGSB"):
        raise ValueError("four terminal nets and DC voltages required")
    if not all(isinstance(net, str) and net.strip() for net in nets.values()):
        raise ValueError("floating terminal")
    if nets["S"] != rail or nets["B"] != rail:
        raise ValueError("requires local source-tied body on its assigned rail")
    driven = {nets["D"], nets["G"]}
    if len(driven) != 2 or driven.intersection({"ground", "VDDIO"}):
        raise ValueError("requires independent driven drain and gate nets")
    d, g, s, b = (number(volts[pin]) for pin in "DGSB")
    if s != number(bench["source_and_body_V"]) or b - s != number(bench["VBS_V"]):
        raise ValueError("incorrect source/body voltage")
    gs, ds = g - s, d - s
    for value, key in [(gs, "VGS_V"), (g - b, "VGS_V"), (ds, "VDS_V"),
                       (d - b, "VDS_V"), (g - d, "VGD_V")]:
        low, high = map(number, bench[key])
        if not low <= value <= high:
            raise ValueError(f"{key}: rail or junction limit")
    slices = bench["slices"]
    if ds == number(slices["transfer_VDS_V"]) or gs == number(slices["output_VGS_V"]):
        return
    if ds == number(slices["probe_VDS_V"]) and gs in map(number, slices["probe_VGS_V"]):
        return
    raise ValueError("DC point outside frozen slices")


def threshold(currents, condition, width, length):
    """Read signed ID in amperes keyed by (signed VGS, signed VDS) in volts."""
    sign = 1 if condition["VDS_V"] > 0 else -1
    step = number(condition["gate_step_magnitude_V"])
    end = abs(number(condition["VGS_sweep_V"][1]))
    target = number(condition["criterion_A_per_W_L"]) * width / length
    gates = [sign * i * step for i in range(int(end / step) + 1)]
    trace = [number(currents[float(gate), condition["VDS_V"]]) * sign for gate in gates]
    # A unique rising crossing partitions the sweep into below, equal and above.
    # Multiple equal samples (a plateau), a recrossing or an all-on sweep is ambiguous.
    sides = [(abs(i) > target) - (abs(i) < target) for i in trace]
    if sides != sorted(sides) or sides.count(0) > 1 or sides[0] == 1 or sides[-1] == -1:
        raise ValueError("missing or ambiguous constant-current crossing")
    if any(i < 0 for i, side in zip(trace, sides) if side >= 0):
        raise ValueError("wrong drive polarity on transfer sweep")
    if 0 in sides:
        return gates[sides.index(0)]
    hi = sides.index(1)
    low_i, high_i = abs(trace[hi - 1]), trace[hi]
    if low_i == 0:
        raise ValueError("log interpolation requires adjacent positive on-current magnitudes")
    weight = math.log(target / low_i) / math.log(high_i / low_i)
    return gates[hi - 1] + number(weight) * (gates[hi] - gates[hi - 1])


def _bracket(axis, x, label):
    if not axis or axis != sorted(set(axis)):
        raise Indeterminate(f"missing or ambiguous {label} coordinates")
    if x in axis:
        return axis.index(x), axis.index(x), Decimal(0)
    for i, (left, right) in enumerate(zip(axis, axis[1:])):
        if left < x < right:
            return i, i + 1, (x - left) / (right - left)
    raise Indeterminate(f"no {label} bracket for {x}, extrapolation refused")


def _mix(a, b, fraction):
    return a + fraction * (b - a)


def _read_current(trace, drain):
    readings = trace["readings"]
    axis = [number(point["VDS_V"]) for point in readings]
    left, right, weight = _bracket(axis, drain, "drain")
    endpoints = []
    for i in (left, right):
        point = readings[i]
        lo, hi = map(number, point["interval_mA"])
        centre = number(point["ID_mA"])
        if not 0 < lo <= centre <= hi:
            raise Indeterminate("invalid on-current reading interval")
        endpoints.append((lo, centre, hi))
    return tuple(_mix(a, b, weight) for a, b in zip(*endpoints))


def mapped_reference(traces, gate, drain, anchor):
    """Return normalized (lower, centre, upper) and the two identified nMOS gates."""
    identified = sorted((t for t in traces if t["VBS_V"] == 0 and t.get("VGS_V") is not None),
                        key=lambda t: t["VGS_V"])
    axis = [number(t["VGS_V"]) for t in identified]
    left, right, weight = _bracket(axis, number(gate), "gate")
    normalized = []
    for idx in (left, right):
        low, centre, high = _read_current(identified[idx], number(drain))
        anchor_low, anchor_centre, anchor_high = _read_current(identified[idx], number(anchor))
        normalized.append((low / anchor_high, centre / anchor_centre, high / anchor_low))
    interval = tuple(_mix(a, b, weight) for a, b in zip(*normalized))
    return interval, (axis[left], axis[right])


def residuals(project, references, allowances, *, fraction_only=False):
    """Score one interior drain point. Missing required evidence is indeterminate."""
    required = {"rail_fraction"} if fraction_only else {"absolute_overdrive", "rail_fraction"}
    if references.keys() != required:
        raise Indeterminate("missing required mapped reference")
    reading = number(allowances["reading"])
    limit = number(allowances["max_abs_residual"])
    if reading + number(allowances["process_transfer"]) != limit:
        raise ValueError("inconsistent reading and process allowances")
    centres, errors = {}, {}
    for name, values in references.items():
        lo, centre, hi = map(number, values)
        if not lo <= centre <= hi or max(centre - lo, hi - centre) > reading:
            raise Indeterminate(f"{name}: reading uncertainty exceeds allowance")
        centres[name] = centre
        errors[name] = number(project) - centre
    difference = None
    passed = all(abs(error) <= limit for error in errors.values())
    if not fraction_only:
        difference = abs(centres["absolute_overdrive"] - centres["rail_fraction"])
        passed &= difference <= number(allowances["max_reference_difference"])
    return dict(status="pass" if passed else "fail", project=project,
                references=centres, residuals=errors, reference_difference=difference)


def _compare_output(row, evidence, comparison, currents, fitted_vth):
    if evidence["mappings"] != {"rail_fraction": "observed", "absolute_overdrive": "indeterminate"}:
        raise Indeterminate("requires the frozen rail-fraction disposition")
    cond = row["condition"]
    gate, anchor = cond["VGS_V"], cond["anchor_VDS_V"]
    ref_rail = number(comparison["context"]["reference_supply_V"])
    ref_t = number(comparison["registration"]["approximate_Vth_V"]["nmos"])
    rail = number(anchor)
    if not 0 < fitted_vth < rail:
        raise Indeterminate("Vth outside the gate registration domain")
    # Full project gate maps exactly to full reference gate for every supported Vth.
    ref_gate = ref_t + (number(gate) - fitted_vth) / (rail - fitted_vth) * (ref_rail - ref_t)
    full = number(currents[gate, anchor])
    if full <= 0:
        raise ValueError("positive nMOS full-drain current required")
    points = []
    for drain in cond["VDS_V"]:
        current = number(currents[gate, drain])
        if current <= 0:
            raise ValueError("positive nMOS drive required")
        ref_drain = number(drain) * ref_rail / rail
        try:
            interval, bracket = mapped_reference(evidence["traces"], ref_gate, ref_drain, ref_rail)
        except (KeyError, TypeError, ValueError) as exc:
            raise Indeterminate(f"unavailable reference at {ref_drain} V: {exc}") from exc
        result = residuals(current / full, {"rail_fraction": interval},
                           comparison["mapping_rules"]["allowances"], fraction_only=True)
        points.append(dict(result, VGS_V=gate, VDS_V=drain, ID_A=current, reference_VDS_V=ref_drain,
                           reference_VGS_V=ref_gate, gate_bracket_V=bracket))
    return dict(status="pass" if all(p["status"] == "pass" for p in points) else "fail",
                fitted_Vth_V=fitted_vth, anchor_VDS_V=anchor, anchor_ID_A=full,
                points=points, absolute_overdrive="indeterminate")


def _band(row, value):
    value = number(value)
    lo, hi = (number(row["tolerance"][key]) for key in ("min", "max"))
    return dict(status="pass" if lo <= value <= hi else "fail", value=value)


def _score_dc(row, width, length, currents, comparison, vth_row):
    key = row["id"]
    index = int(key[-2:])
    sign = 1 if key.startswith("N") else -1
    cond = row["condition"]
    if index in (5, 6):
        return _band(row, threshold(currents, cond, width, length))
    gates, drains = cond["VGS_V"], cond["VDS_V"]
    if index in (7, 8):
        return _band(row, number(currents[gates, drains]) * 10**9 / width)
    if index >= 12:
        evidence = comparison["rows"].get(key, {})
        if evidence.get("status") != "observed":
            raise Indeterminate(f"{key}: unresolved measured trend")
        if key == "N-TO-12":
            vt = threshold(currents, vth_row["condition"], width, length)
            return _compare_output(row, evidence, comparison, currents, vt)
        orders = ["strictly increasing abs(ID)"]
        if index == 12:
            orders.append("second mean slope smaller than first")
        if evidence.get("orders") != orders:
            raise Indeterminate(f"{key}: missing measured order")

    if isinstance(gates, list):
        values = [sign * number(currents[g, drains]) for g in gates]
    else:
        values = [sign * number(currents[gates, d]) for d in drains]
    if index == 10:
        off, core = values
        if core <= 0:
            raise ValueError("nonzero core current with correct polarity required")
        return _band(row, abs(off) / core)
    # On the transfer slice the first point is below threshold. Its magnitude
    # can be zero. The two driven points must have the correct current sign.
    driven = values[1:] if index == 13 else values
    if min(driven) <= 0:
        raise ValueError("wrong on-current sign or zero current")
    if index == 11:
        return _band(row, values[0] / values[1])
    passed = all(abs(a) < abs(b) for a, b in zip(values, values[1:]))
    if index == 12:  # pMOS output uses unequal drain intervals
        x, y, z = [abs(number(d)) for d in drains]
        a, b, c = values
        passed &= (c - b) * (y - x) < (b - a) * (z - y)
    return dict(status="pass" if passed else "fail", signed_ID_A=[sign * i for i in values])


def check_nominal(table, comparison, settings, coupons):
    """Evaluate every row and required width/length, including the held-out repeat.

    settings gives observed supply_V, reported_Tox_nm, nominal_gate_nm, drawn_nominal_L_nm,
    TOXE_nm and EPSROX. coupons[(drawn W, drawn L)] maps (VGS, VDS) to signed ID in A.
    Return results keyed by (row ID, width, length), with None dimensions for settings.
    """
    fit_rows(table)
    rows = {r["id"]: r for r in table["rows"]}
    results = {}
    for key, row in rows.items():
        index = int(key[-2:])
        if index <= 4:
            fields = [("supply_V",), ("reported_Tox_nm",), ("nominal_gate_nm", "drawn_nominal_L_nm"),
                      ("TOXE_nm",)][index - 1]
            try:
                values = {field: number(settings[field]) for field in fields}
                passed = all(_band(row, v)["status"] == "pass" for v in values.values())
                if index == 4:
                    values["EPSROX"] = number(settings["EPSROX"])
                    passed &= values["EPSROX"] == number(row["condition"]["EPSROX"])
                result = dict(status="pass" if passed else "fail", values=values)
            except (KeyError, ValueError) as exc:
                result = dict(status="fail", reason=str(exc))
            results[key, None, None] = result
            continue
        widths = [row["condition"]["W_nm"]]
        if key in table["holdout"]["repeat_rows"]:
            widths.append(table["holdout"]["W_nm"])
        for width in widths:
            for length in row["condition"]["L_nm"]:
                try:
                    result = _score_dc(row, width, length, coupons[width, length],
                                       comparison, rows[key[:-2] + "06"])
                except Indeterminate as exc:
                    result = dict(status="indeterminate", reason=str(exc))
                except (KeyError, ValueError) as exc:
                    result = dict(status="fail", reason=str(exc))
                results[key, width, length] = result
    return results
