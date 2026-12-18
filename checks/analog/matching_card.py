# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Paired DC offset from the linear threshold gradient across GDS channels."""

from dataclasses import replace
from fractions import Fraction
from math import isfinite
from numbers import Real
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory

from checks.common import single_thread_env
from generators.analog.diff_pair_cc import UNITS, centroid, read_gds, write_gds
from generators.klayout.manifest import executable
from generators.pcells.mos import SVT_DEVICES
from generators.pcells.tapvia import Inputs, ROOT
from tools.strict_io import _open_directory, atomic_write_file, canonical_json, private_parent, safe_path

try:
    from checks.evidence_schema import validate_receipt as _shared_validate
except ModuleNotFoundError as exc:
    if exc.name != "checks.evidence_schema":
        raise
    _shared_validate = None

LIMIT_ID = "limit.checked-transistor-instances"
GRADIENT_LIMIT_ID = "limit.analog-examples"
MODEL = ROOT / "models/lib/v40/zpdk45_v40_corner.lib"
ABS_V = 1e-9
SCALE = 1000
MAX_UNIT_DVT_V = 2e-6
CORNERS = ("tt", "ss", "ff", "sf", "fs")
TEMP_RANGE_C = (-40.0, 125.0)
TAIL_A_PER_FINGER = 8e-6  # at W = 800 nm and L <= L_REF_NM
L_REF_NM = 120.0  # longer channels scale the tail by L_REF_NM / L to hold the same overdrive
MAX_FORWARD_BIAS_V = 1e-3


class ForwardBiasError(ValueError):
    """The simulated bias point forward-biases the source-body junction."""


def _temperature(corner, temp_c):
    """Return the temperature as a float; refuse conditions that must not reach a SPICE deck."""
    if type(corner) is not str or corner not in CORNERS:
        raise ValueError(f"Expected corner to be one of {', '.join(CORNERS)}")
    low, high = TEMP_RANGE_C
    refusal = f"Expected temp_c to be a real number from {low:g} to {high:g} C"
    if isinstance(temp_c, bool) or not isinstance(temp_c, Real):
        raise ValueError(refusal)
    try:
        # Check the input before rounding, then the converted number that the deck will receive.
        inside = bool(low <= temp_c <= high)
        value = float(temp_c)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(refusal) from exc
    if not (inside and isfinite(value) and low <= value <= high):
        raise ValueError(refusal)
    return value


def _spice_offsets(shifts, W, L, NF, device, ngspice, *, corner="tt", temp_c=27.0):
    """Sweep differential input for equal drain currents with a shared tail."""
    temp_c = _temperature(corner, temp_c)
    pmos = device == "pfet_core"
    body, drain, bias, sense = (1, .2, .4, -1) if pmos else (0, .8, .6, 1)
    # Project test biases for all corners and temperatures. Per-finger injection resolves intra-unit gradients.
    # The tail follows W/L beyond L_REF_NM, so long channels stay in saturation with the source at or above the body.
    tail = sense * TAIL_A_PER_FINGER * NF * (float(W) / 800) * min(1.0, L_REF_NM / float(L))
    deck = ["Linear-gradient differential pair", f'.lib "{MODEL}" {corner}',
            f".temp {temp_c:.17g}", ".options reltol=1e-10 abstol=1e-15 vntol=1e-12",
            f"Vda da 0 {drain}", f"Vdb db 0 {drain}", f"Vbody b 0 {body}",
            "Vdiff diff 0 0", f"Bga ga 0 v={bias}+0.5*v(diff)",
            f"Bgb gb 0 v={bias}-0.5*v(diff)", f"Itail s b {tail:.17g}"]
    for name in shifts:
        side = name[1]
        # A series source translates the BSIM transfer curve by the declared
        # input-referred threshold shift. All other model physics is retained.
        deck.extend((f"v{name} g{side} g{name} 0",
                     f"{name} d{side} g{name} s b {device} w={float(W):.17g}n l={float(L):.17g}n"))
    deck.extend((".control", "setseed 421", "set numdgt=17"))
    for label, scale in (("zero", 0), ("one", 1), ("large", SCALE)):
        if scale:
            deck.extend(f"alter v{name} {delta * scale:.17g}" for name, delta in shifts.items())
        span = max(1e-7, 2 * scale * max(map(abs, shifts.values())))
        deck.extend((f"dc vdiff {-span:.17g} {span:.17g} {span / 64:.17g}",
                     "let balance = i(vda)-i(vdb)", f"meas dc {label} find v(diff) when balance=0",
                     # Source-body forward bias is v(b)-v(s) for nMOS and v(s)-v(b) for pMOS.
                     f"let forward_{label} = vecmax({'v(s)-v(b)' if pmos else 'v(b)-v(s)'})",
                     f"print forward_{label}"))
        if scale == 1:
            for name in shifts:
                deck.extend((f"let shift_{name} = v(g{name[1]}) - v(g{name})",
                             f"print shift_{name}[64]"))
    deck.extend(("quit", ".endc", ".end"))
    run = subprocess.run([ngspice, "-n", "-Dno_spinit", "-b"], input="\n".join(deck) + "\n",
                         text=True, capture_output=True, timeout=60, check=True, env=single_thread_env())
    values = dict(re.findall(r"(?m)^(\S+)\s*=\s*([-+.\deE]+)\s*$", run.stdout))
    if re.search(r"(?im)^\s*(?:error|fatal)\b", run.stdout + "\n" + run.stderr):
        raise ValueError("ngspice reported a DC sweep error")
    forward = max(float(values[f"forward_{label}"]) for label in ("zero", "one", "large"))
    if forward > MAX_FORWARD_BIAS_V:
        raise ForwardBiasError(f"Source-body junction is forward-biased by {forward:.6g} V")
    injected = {side: [float(values[f"shift_{name}[64]"]) for name in shifts if name[1] == side]
                for side in "ab"}
    measure = float(values["one"]) - float(values["zero"])
    large = float(values["large"]) - float(values["zero"])
    delta = (sum(injected["a"]) - sum(injected["b"])) / len(injected["a"])
    if not all(map(isfinite, (measure, large, delta))):
        raise ValueError("Non-finite ngspice measurement")
    return dict(dvt_injected_v=delta, vos_spice_1x_v=measure, vos_spice_1000x_v=large, forward_bias_v=forward)


def _gradient_geometry(gates, gradient):
    a, b = (centroid(gates[f"{side}0"] + gates[f"{side}1"]) for side in "AB")
    distance = tuple(x - y for x, y in zip(a, b))
    gx, gy = gradient
    # Use channel coordinates relative to the same origin as the spice injection.
    x0, y0 = centroid(tuple(gate for group in gates.values() for gate in group))
    shifts = {f"m{unit.lower()}_{i}": float(gx * (gate.x_m - x0) + gy * (gate.y_m - y0))
              for unit in UNITS for i, gate in enumerate(gates[unit])}
    return dict(x_a_m=float(a[0]), y_a_m=float(a[1]), x_b_m=float(b[0]), y_b_m=float(b[1]),
                dx_m=float(distance[0]), dy_m=float(distance[1]),
                dvt_closed_v=float(gx * distance[0] + gy * distance[1]),
                max_unit_dvt_v=max(map(abs, shifts.values()))), shifts


def _agrees(actual, expected, tolerance):
    return abs(actual - expected) <= (abs(expected) * tolerance if expected else ABS_V)


def _verdict(record, verdict, summary, **fields):
    record = dict(record)
    # The simulated conditions end every summary; this working entry is not a receipt field.
    summary += record.pop("conditions", "")
    return _validate_receipt(record | {"verdict": verdict, "summary": summary} | fields)


def _validate_receipt(record):
    if _shared_validate is not None:
        return _shared_validate(record)
    strings = ("case_id", "domain", "verdict", "summary", "consumer_gate")
    lists = ("limit_ids", "levers", "indistinguishable_candidates")
    types = dict.fromkeys(strings, str) | dict.fromkeys(lists, list) | {
        "schema_version": int, "metrics": dict, "negative_controls": list}
    if (type(record) is not dict or set(record) != types.keys() | {"next_best_probe"}
            or any(type(record[k]) is not t for k, t in types.items())
            or record["schema_version"] != 1
            or record["verdict"] not in ("PASS", "FAIL", "UNSUPPORTED", "INCONCLUSIVE")):
        raise ValueError("Invalid matching receipt fields")
    if (any(not record[k].strip() for k in strings)
            or any(type(v) is not str or not v.strip() for k in lists for v in record[k])
            or any(type(k) is not str or type(v) not in (int, float) or not isfinite(v)
                   for k, v in record["metrics"].items())):
        raise ValueError("Invalid matching receipt text or metrics")
    probe = record["next_best_probe"]
    if probe is not None and (type(probe) is not dict
            or probe.keys() != {"probe_id", "measurement", "discriminates"}
            or any(type(probe[k]) is not str for k in ("probe_id", "measurement"))
            or type(probe["discriminates"]) is not list
            or any(type(item) is not str for item in probe["discriminates"])):
        raise ValueError("Invalid matching receipt probe")
    for control in record["negative_controls"]:
        if (type(control) is not dict or control.keys() != {"control_id", "expected", "observed", "passed"}
                or type(control["control_id"]) is not str or type(control["passed"]) is not bool
                or any(type(control[k]) not in (int, float) or not isfinite(control[k])
                       for k in ("expected", "observed"))):
            raise ValueError("Invalid matching receipt negative control")
    return record


def _in_envelope(max_unit_dvt_v, reference_ok):
    return max_unit_dvt_v <= MAX_UNIT_DVT_V and reference_ok


def _unsupported_gradient(receipt, summary):
    return _verdict(receipt, "UNSUPPORTED", summary, limit_ids=[GRADIENT_LIMIT_ID],
                    levers=["Second-order curvature exceeds the linear-gradient envelope. Reduce NF, L "
                            "or the gradient until max_i |g*x_i| <= 2.0 uV and the reference passes."])


def _forward_biased(receipt, error):
    return _verdict(receipt, "UNSUPPORTED", f"{error}; the DC bias point is outside the rated range",
                    limit_ids=[GRADIENT_LIMIT_ID],
                    levers=["Choose W, L and NF whose DC bias keeps the source-body junction reverse-biased"])


def _check_controls(controls, receipt, metric_suffix, control_id):
    abba, aabb = controls["ABBA"], controls["AABB"]
    large_control = aabb["vos_spice_1000x_v"]
    expected_large = SCALE * aabb["dvt_closed_v"]
    aabb_ok = (control_id is None or expected_large != 0) and _agrees(large_control, expected_large, .02)
    # ABBA retains even-order curvature because the outer and inner units have different variance.
    abba_bound = .005 * abs(large_control) if expected_large else ABS_V
    reference_ok = (abba["dx_m"] == abba["dy_m"] == 0
                    and abs(abba["dvt_injected_v"]) <= ABS_V and abs(abba["vos_spice_1x_v"]) <= ABS_V
                    and abs(abba["vos_spice_1000x_v"]) <= abba_bound and aabb_ok)
    ref_ratio = abs(abba["vos_spice_1000x_v"] / large_control) if large_control else 0
    for pattern, values in controls.items():
        receipt["metrics"].update({f"{pattern.lower()}{metric_suffix}_{key}": value
                                   for key, value in values.items()})
    if control_id:
        receipt["negative_controls"].append({
            "control_id": control_id, "expected": expected_large,
            "observed": large_control, "passed": aabb_ok})
    return reference_ok, ref_ratio, abba_bound


def matching_card(gds, *, W, L, NF=1, device="nfet_core", gx=.75, gy=0, ngspice=None, corner="tt",
                  temp_c=27.0):
    """Rate shifts up to 2.0 uV per channel at 1x (2.0 mV at 1000x) with passing controls.

    The DC probes use the requested transistor corner and temperature with the declared gradient.
    Curvature grows as the temperature falls, so some sizes that pass at 27 C are UNSUPPORTED when cold.
    """
    receipt = {"schema_version": 1, "case_id": "diff_pair_cc", "domain": "analog",
               "consumer_gate": "ngspice DC offset", "metrics": {}, "limit_ids": [], "levers": [],
               "indistinguishable_candidates": [], "next_best_probe": None, "negative_controls": []}
    try:
        temp_c = _temperature(corner, temp_c)
    except ValueError as exc:
        return _verdict(receipt, "UNSUPPORTED", str(exc), limit_ids=[GRADIENT_LIMIT_ID],
                        levers=["Choose a listed transistor corner and a temperature in the range"])
    receipt["metrics"]["temp_c"] = temp_c
    receipt["conditions"] = f" (corner {corner}, {temp_c:.17g} C)"
    try:
        if device not in SVT_DEVICES:
            raise ValueError("Expected nfet_core or pfet_core")
        Inputs().parameters(device, dict(W=W, L=L, NF=NF, M=1))
    except ValueError as exc:
        return _verdict(receipt, "UNSUPPORTED", str(exc), limit_ids=[LIMIT_ID],
                        levers=["Choose core MOS dimensions on the declared range and grid"])
    try:
        if not all(not isinstance(g, bool) and isinstance(g, (int, float, Fraction))
                   and isfinite(float(g)) for g in (gx, gy)):
            raise ValueError("Invalid gradient")
        gradient = tuple(Fraction(str(g)) for g in (gx, gy))
    except (TypeError, ValueError, OverflowError):
        return _verdict(receipt, "UNSUPPORTED", "Expected finite numeric gx and gy",
                        limit_ids=[GRADIENT_LIMIT_ID], levers=["Choose finite gradient components in V/m"])

    params = dict(W=W, L=L, NF=NF, device=device)
    conditions = dict(corner=corner, temp_c=temp_c)
    components = {"x": gradient[0]}
    if gradient[1]:
        components["y"] = gradient[1]
    control_geometry = {axis: {} for axis in components}
    try:
        receipt["metrics"].update(w_nm=float(W), l_nm=float(L), nf=int(NF),
                                  gx_v_per_m=float(gradient[0]), gy_v_per_m=float(gradient[1]))
        try:
            gates, routing = read_gds(gds, **params)
        except ValueError as exc:
            # Every reader rejection (split well, missing or ineffective body tap, several top cells, opens,
            # shorts) is a defect of the layout, not of the probe. A missing file is an OSError or RuntimeError.
            return _verdict(receipt, "FAIL", f"GDS is not one connected, body-tied pair: {exc}",
                            levers=["Regenerate the pair with write_gds: one top cell, one shared body well, "
                                    "a body tap and the S, B, GA, GB, DA and DB labels"])
        measured, shifts = _gradient_geometry(gates, gradient)
        receipt["metrics"].update(measured, **routing)
        with TemporaryDirectory() as temp:
            path = Path(temp) / "pair.gds"
            for pattern in ("AABB", "ABBA"):
                write_gds(path, **params, pattern=pattern)
                gates, _ = read_gds(path, **params)
                for axis, pair in control_geometry.items():
                    # The generated row has no Y extent. Rotate its channel centers for the Y probe.
                    oriented = gates if axis == "x" else {
                        unit: tuple(replace(gate, x_m=-gate.y_m, y_m=gate.x_m) for gate in group)
                        for unit, group in gates.items()}
                    geometry, injected_shifts = _gradient_geometry(oriented, gradient)
                    pair[pattern] = geometry, injected_shifts
                    measured["max_unit_dvt_v"] = max(measured["max_unit_dvt_v"], geometry["max_unit_dvt_v"])
                    receipt["metrics"]["max_unit_dvt_v"] = measured["max_unit_dvt_v"]
        ngspice = ngspice or executable("ngspice")
        version = subprocess.run([ngspice, "--version"], capture_output=True, text=True,
                                 timeout=10, check=True, env=single_thread_env())
        if not re.search(r"\bngspice-44\.2\s*:", version.stdout):
            raise ValueError("Expected ngspice-44.2")
        controls = {}
        for axis, pair in control_geometry.items():
            try:
                controls[axis] = {pattern: geometry | _spice_offsets(
                    injected_shifts, **params, ngspice=ngspice, **conditions)
                    for pattern, (geometry, injected_shifts) in pair.items()}
            except KeyError as exc:
                return _unsupported_gradient(receipt, f"Missing ngspice reference measurement {exc}")
    except ForwardBiasError as exc:
        return _forward_biased(receipt, exc)
    except (OSError, RuntimeError, ImportError, subprocess.SubprocessError, ValueError, KeyError, ArithmeticError) as exc:
        if not _in_envelope(receipt["metrics"].get("max_unit_dvt_v", 0), True):
            return _unsupported_gradient(receipt, f"Gradient exceeds the envelope and the reference ratio is unavailable: {exc}")
        return _inconclusive(receipt, exc)

    closed = measured["dvt_closed_v"]
    primary = "x" if gradient[0] or not gradient[1] else "y"
    reference_ok, ref_ratio = True, 0
    for axis, pair in controls.items():
        suffix = "" if axis == primary else f"_{axis}"
        control_id = f"AABB{suffix.upper()}_1000x" if components[axis] else None
        axis_ok, ratio, bound = _check_controls(pair, receipt, suffix, control_id)
        reference_ok &= axis_ok
        ref_ratio = max(ref_ratio, ratio)
        if axis == primary:
            abba_bound = bound
    receipt["metrics"].update(ref_ratio_1000x=ref_ratio, controls_pass=int(reference_ok))
    if not _in_envelope(measured["max_unit_dvt_v"], reference_ok):
        return _unsupported_gradient(receipt, "Requested gradient or reference is outside the rated envelope")
    try:
        measured.update(_spice_offsets(shifts, **params, ngspice=ngspice, **conditions))
    except ForwardBiasError as exc:
        return _forward_biased(receipt, exc)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, OverflowError) as exc:
        return _inconclusive(receipt, exc)
    parity = (abs(closed - measured["dvt_injected_v"]) <= ABS_V
              and _agrees(measured["vos_spice_1x_v"], closed, .02))
    common = measured["dx_m"] == measured["dy_m"] == 0
    abba = controls["x"]["ABBA"]
    differential = measured["vos_spice_1000x_v"] - abba["vos_spice_1000x_v"]
    parity &= (abs(measured["vos_spice_1000x_v"]) <= abba_bound if common
               else _agrees(differential, SCALE * closed, .025))
    receipt["metrics"].update(measured, parity_pass=int(parity))
    if not common and parity:
        receipt["levers"].append(
            f"Regenerate with ABBA to reduce the closed-form offset from {closed:+.6g} V "
            f"to {abba['dvt_closed_v']:.6g} V (paired 1x offset {abba['vos_spice_1x_v']:+.6g} V)")
    if common and parity:
        return _verdict(receipt, "PASS", "Coincident GDS centroids and paired DC offset verified")
    receipt["levers"] = receipt["levers"] or ["Inspect the GDS channels and paired DC measurements"]
    return _verdict(receipt, "FAIL", "Common-centroid or paired DC criteria failed")


def _inconclusive(receipt, error):
    return _verdict(receipt, "INCONCLUSIVE", str(error), levers=["Repeat the GDS and DC probes"],
                    indistinguishable_candidates=["verified", "unverified"],
                    next_best_probe={"probe_id": "paired_dc", "measurement": "DC current balance",
                                     "discriminates": ["verified", "unverified"]})


def publish(path, receipt):
    """Publish a canonical receipt without replacing any entry."""
    path = safe_path(path, allow_missing=True)
    with _open_directory(path.parent) as parent:
        private_parent(parent)
        if stat.S_IMODE(os.fstat(parent).st_mode) != 0o700:
            raise ValueError("Receipt parent must be mode 0700")
        _validate_receipt(receipt)
        with TemporaryDirectory(dir=path.parent) as directory:
            staged = Path(directory) / "receipt.json"
            atomic_write_file(staged, canonical_json(receipt))
            os.link(staged.relative_to(path.parent), path.name, src_dir_fd=parent, dst_dir_fd=parent,
                    follow_symlinks=False)
            os.fsync(parent)


def write_receipt(out, gds, **parameters):
    """Assess a GDS and publish its receipt in an existing private directory."""
    record = matching_card(gds, **parameters)
    publish(out, record)
    return record
