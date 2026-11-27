# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Frozen nominal HVT targets. The derivation audit takes SVT rows from its caller."""

import hashlib
import json
import math
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TARGETS = Path("models/targets")
SHA256 = {
    "nmos": "b0bab189c331bd0b122e38340bc29af79179f1aaad03394ac6c98448528f7e59",
    "pmos": "8dedc0ae9e4ddc16ff46caa671d02836de605b19c961cfcf6f20e74828b58a71",
}
SHIFT_V = 0.095
EPS0 = 8.8541878128e-12  # F/m, as in the kit's oxide arithmetic
DEFERRED = {
    "temperature": ("S-07", "L-08", "L-09"),
    "peak fT": ("S-08", "L-12"),
    "noise": ("L-10", "L-11"),
    "mismatch": ("M-03", "M-04", "M-05", "M-06", "M-07", "M-08"),
}


def load_fit_target(polarity, path, *, root=ROOT):
    """Read a single declared, repository-relative electrical input for a fit."""
    if polarity not in SHA256:
        raise ValueError(f"unknown polarity {polarity}")
    expected = TARGETS / "hvt" / f"{polarity}.json"
    if Path(path) != expected or (root / expected).resolve() != root.resolve() / expected:
        raise ValueError(f"unlisted electrical fit input {path}")
    data = (root / expected).read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA256[polarity]:
        raise ValueError(f"stale frozen target {path}")
    return json.loads(data)


def _band(centre, lower, upper):
    return dict(kind="band", centre=centre, min=lower, max=upper)


def _transfer(parent, centre):
    tolerance = parent["tolerance"]
    kind = tolerance["kind"]
    if kind == "input" and tolerance["exact"]:
        return dict(kind="exact", value=centre)
    if kind == "abs":
        delta = tolerance["amount"] * (0.001 if tolerance["unit"] == "mV" else 1)
        return _band(centre, centre - delta, centre + delta)
    if kind in ("asym", "rel"):
        minus = tolerance.get("minus", tolerance.get("amount"))
        plus = tolerance.get("plus", tolerance.get("amount"))
        return _band(centre, centre * (1 - minus / 100), centre * (1 + plus / 100))
    if kind == "factor":
        factor = tolerance["factor"]
        return _band(centre, centre / factor, centre * factor)
    if kind == "decade" and tolerance["ceiling_mandatory"]:
        factor = 10 ** tolerance["amount"]
        return dict(**_band(centre, centre / factor, centre * factor),
                    ceiling=parent["value"]["ceiling"])
    raise ValueError(f"unexpected SVT tolerance for {parent['id']}")


def _expected(identifier, parents):
    """Return the SVT operands, unit and HVT interval independently of the HVT file."""
    base, _, comparison = identifier.rpartition("-")
    if comparison not in ("shift", "difference", "ratio"):
        base, comparison = identifier, ""
    parent = parents[base]
    group, number = base.split("-")[-2:]
    ref = base.rsplit("-", 1)[0] + "-"
    operands = [base]
    value = parent["value"]
    unit = parent["unit"]

    if comparison == "shift":
        # The long saturation parent has no centre or two-sided tolerance.
        allowance = (60 if (group, number) == ("L", "02")
                     else 2 * parent["tolerance"]["amount"])
        centre = SHIFT_V * 1000
        return operands, "mV", _band(centre, centre - allowance, centre + allowance)
    if comparison == "difference":
        return operands, unit, dict(kind="strict_max", max=0)
    if comparison == "ratio":
        swing_id = ref + "06"
        operands.append(swing_id)
        if group == "L":
            return operands, "1", dict(kind="report_only", requires="resolved HVT < resolved SVT")
        centre = 10 ** (-SHIFT_V * 1000 / parents[swing_id]["value"]["centre"])
        factor = parent["tolerance"]["factor"] ** 2
        return operands, "1", _band(centre, centre / factor, centre * factor)

    if base in ("G-03", "G-04"):
        thickness = "G-01" if base == "G-03" else "G-02"
        operands.append(thickness)
        centre = 3.9 * EPS0 * 1e12 / parents[thickness]["value"]["centre"]
    elif group in ("S", "L") and number in ("01", "02"):
        if value.get("operator") == "≥":
            operands.append(ref + "01")
            return operands, unit, dict(kind="relative_min", reference=ref + "01",
                                        offset=value["offset"] / 1000)
        centre = value["centre"] + SHIFT_V
    elif group in ("S", "L") and number == "03":
        threshold = ref + ("02" if group == "S" else "01")
        operands.append(threshold)
        overdrive = 1 - parents[threshold]["value"]["centre"]
        exponent = 1.3 if group == "S" else 2
        centre = value["centre"] * ((overdrive - SHIFT_V) / overdrive) ** exponent
    elif group in ("S", "L") and number == "04":
        swing = ref + "06"
        operands.append(swing)
        scale = 10 ** (-SHIFT_V * 1000 / parents[swing]["value"]["centre"])
        if value.get("operator") == "≤":
            return operands, unit, dict(kind="max", max=value["max"] * scale)
        centre = value["centre"] * scale
    elif value.get("operator") == "≤":
        return operands, unit, dict(kind="max", max=value["max"])
    else:
        centre = value["centre"]
    return operands, unit, _transfer(parent, centre)


def _same_interval(actual, expected):
    if actual.keys() != expected.keys():
        return False
    for key, value in expected.items():
        if isinstance(value, str):
            if actual[key] != value:
                return False
        elif type(actual[key]) not in (float, int) or not math.isclose(
                actual[key], value, rel_tol=1e-13, abs_tol=0):
            return False
    return True


def _check_condition(row, base, paired):
    group, number = base.split("-")[-2:]
    c = row["condition"]
    required = {}
    if group in ("S", "L"):
        required.update(W_um=1, L_um=0.05 if group == "S" else 1)
        if number in ("01", "02", "06", "07"):
            required.update(abs_Vds_V=.05 if number in ("01", "07") else 1,
                            terminal="source")
        elif number in ("03", "04"):
            required.update(abs_Vds_V=1, abs_Vgs_V=int(number == "03"),
                            terminal="drain" if number == "03" else "source")
            if number == "04":
                required["retain"] = ["Is_A", "Id_A", "Ig_A", "floor_A"]
        elif number == "05":
            required["abs_Vds_V"] = [.05, 1]
        elif number == "09":
            required.update(L_um=[.05, .1, .2], abs_Vds_V=.05, abs_Vgs_V=[1, .8],
                            terminal="drain")
    elif base in ("G-02", "G-04"):
        required.update(W_um=10, L_um=[1, 10], abs_Vgs_V=1, Vds_V=0, frequency_Hz=1e6)
    elif group == "P":
        if number == "01":
            required.update(W_um=1, L_um=1, abs_Vgs_V=1, Vds_V=0, terminal="gate")
        else:
            required.update(dc_bias_V=0, frequency_Hz=1e6, L_um=.05)
    if paired:
        required["comparison"] = "matched HVT and SVT"
    if not c or any(c.get(key) != value for key, value in required.items()):
        raise ValueError(f"{row['id']}: measurement condition")


def verify_derivations(target, polarity, svt_rows):
    """Audit the full specification against the published same-polarity SVT rows."""
    prefix = polarity[0].upper() + "-"
    deferred = {prefix + suffix: reason for reason, suffixes in DEFERRED.items()
                for suffix in suffixes}
    parents = {r["id"]: r for r in svt_rows}
    nominal = parents.keys() - deferred.keys()
    paired = {f"{prefix}{length}-{number}-{metric}" for length in ("S", "L")
              for number, metric in (("01", "shift"), ("02", "shift"),
                                     ("03", "difference"), ("04", "ratio"))}
    if (target["polarity"] != polarity or target["family"] != "HVT"
            or target["svt_parent_file"] != str(TARGETS / f"{polarity}.json")
            or len(nominal) != 23 or not deferred.keys() <= parents.keys()):
        raise ValueError("HVT polarity or SVT parent inventory")
    common = dict(corner="tt", temperature_C=27, supply_V=1, NF=1, M=1,
                  body="tied to source", bias_sign=1 if polarity == "nmos" else -1)
    if any(target["common_conditions"].get(k) != v for k, v in common.items()):
        raise ValueError("invalid nominal bias or geometry")
    if target["deferred"].keys() != deferred.keys() or any(
            reason not in target["deferred"][key] for key, reason in deferred.items()):
        raise ValueError("missing or incorrect deferred disposition")
    for section, required in (("nominal", nominal), ("paired", paired)):
        rows = target[section]
        if len(rows) != len(required) or {r["id"] for r in rows} != required:
            raise ValueError(f"{section} row inventory")
        for r in rows:
            key = r["id"]
            for field in ("reason", "derivation", "quantity"):
                if not isinstance(r.get(field), str) or not r[field].strip():
                    raise ValueError(f"{key}: missing {field}")
            operands, unit, expected = _expected(key, parents)
            if (r["class"] != "PROJECT_VALUE" or r["svt_parents"] != operands
                    or r["unit"] != unit or not r["condition"]):
                raise ValueError(f"{key}: class, parents, unit or measurement condition")
            _check_condition(r, operands[0], section == "paired")
            if not _same_interval(r["acceptance"], expected):
                raise ValueError(f"{key}: acceptance differs from SVT derivation")


def _number(value, label):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{label}: missing or nonfinite measurement")
    return value


def _inside(interval, value, measurements):
    kind = interval["kind"]
    if kind == "band":
        return interval["min"] <= value <= min(interval["max"], interval.get("ceiling", math.inf))
    if kind == "exact":
        return value == interval["value"]
    if kind == "relative_min":
        return Decimal(str(value)) >= (Decimal(str(measurements[interval["reference"]]))
                                       + Decimal(str(interval["offset"])))
    if kind == "max":
        return value <= interval["max"]
    if kind == "strict_max":
        return value < interval["max"]
    raise ValueError(f"unknown numerical criterion {kind}")


def _off_point(point, label):
    """Off points retain the three terminal currents and absolute resolution, in A."""
    if not isinstance(point, dict):
        raise ValueError(f"{label}: missing off point")
    for name in ("Is_A", "Id_A", "Ig_A", "floor_A"):
        _number(point.get(name), f"{label} {name}")
    if point["floor_A"] <= 0:
        raise ValueError(f"{label}: positive measurement floor required")
    return abs(point["Is_A"]), point["floor_A"]


def check_nominal(target, measurements):
    """Check extracted values in row units. Both junction edges must be supplied."""
    failures = []
    for row in target["nominal"]:
        key = row["id"]
        value = measurements.get(key)
        if key.endswith(("-P-02", "-P-03", "-P-04", "-P-05")):
            if not isinstance(value, dict) or value.keys() != {"source", "drain"}:
                raise ValueError(f"{key}: both edge measurements required")
            values = value.values()
        elif key.endswith(("-S-04", "-L-04")):
            current, floor = _off_point(value, key)
            # W = 1 µm. For an unresolved long point only its floor can
            # demonstrate the upper bound. The short band requires a reading.
            if current <= floor and row["acceptance"]["kind"] != "max":
                failures.append(key)
                continue
            values = [max(current, floor) * 1e9 / row["condition"]["W_um"]]
        elif key.endswith(("-S-05", "-L-05")):
            # Test the threshold difference itself as well as the reported DIBL.
            # At long L a 15 mV drop passes L-02 but exceeds 15 mV/V.
            base = key[:-2]
            linear = Decimal(str(_number(measurements.get(base + "01"), base + "01")))
            saturated = Decimal(str(_number(measurements.get(base + "02"), base + "02")))
            from_thresholds = (linear - saturated) * 1000 / Decimal("0.95")
            values = [value, float(from_thresholds)]
        else:
            values = [value]
        for scalar in values:
            if not _inside(row["acceptance"], _number(scalar, key), measurements):
                failures.append(key)
                break
    return failures


def compare_pair(target, hvt, svt):
    """Compare matched post-fit measurements. Return all paired results in row units."""
    results = {}
    for row in target["paired"]:
        key = row["id"]
        base, _, comparison = key.rpartition("-")
        interval = row["acceptance"]
        if comparison == "ratio":
            hi, hf = _off_point(hvt.get(base), f"HVT {base}")
            si, sf = _off_point(svt.get(base), f"SVT {base}")
            resolved = hi > hf and si > sf
            result = dict(hvt=hvt[base], svt=svt[base])
            if interval["kind"] == "report_only":
                if not resolved:
                    result.update(status="resolution_limited", value=None)
                elif hi >= si:
                    result.update(status="HVT is not lower", value=None)
                else:
                    result.update(status="reported", value=hi / si)
                results[key] = result
                continue
            if not resolved:
                results[key] = dict(**result, status="fail", value=None)
                continue
            value = hi / si
        else:
            h = _number(hvt.get(base), f"HVT {base}")
            s = _number(svt.get(base), f"SVT {base}")
            if min(h, s) < 0:
                raise ValueError(f"{base}: threshold and drive require magnitudes")
            # Subtract in the published decimal units to preserve inclusive
            # boundaries such as (0.355 V - 0.320 V) * 1000 = 35 mV.
            scale = 1000 if comparison == "shift" else 1
            value = float((Decimal(str(h)) - Decimal(str(s))) * scale)
            result = {}
        results[key] = dict(**result, value=value,
                            status="pass" if _inside(interval, value, {}) else "fail")
    return results
