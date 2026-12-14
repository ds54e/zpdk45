# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Evaluate harvested HVT LVF measurements for one cell and arc 0."""
from decimal import Decimal
from hashlib import sha256

from checks.evidence_schema import _number as _finite, validate_receipt
from checks.probes.harvest_provenance import (
    CANDIDATE_FORMULA, FORMULAS, REFERENCE_FORMULA, RELEASE_POLICY, REPRESENTATIVE_CORNER,
    check_candidate_ledger, is_digest, publish_ledger,
)
from env.lock import load_lock
from tools.strict_io import canonical_json, parse_strict_json

REPRESENTATIVE_CELLS = ("BUF_X8_HVT", "INV_X1_HVT")
REPRESENTATIVE_POINTS = ((5.0, 2.0), (20.0, 16.0), (80.0, 128.0))
REPRO_SEEDS, REPRO_N_MC, REPRO_MAX_REL_DIFF = (4101, 4102), 128, 0.20
V21_NOMINAL_MAX_REL_DIFF, ZERO_SIGMA_MAX_PS, POCV_MIN_DELTA_PS = 0.02, 1e-6, 1e-4
POINTS = {(slew, load, edge) for slew, load in REPRESENTATIVE_POINTS for edge in ("rise", "fall")}
BINDING = ("cell", "pvt_corner", "expanded_model_sha256", "hvt_cdl_sha256", "variation_json_sha256",
           "sensitivity_json_sha256")
DIGESTS = (*BINDING[2:], "producer_sha256", "result_sha256")
SHARED = (*BINDING, "producer_sha256", "eda_versions")  # equal in every F1 and F2 run
PINS = {item["name"]: item for item in load_lock()}
EDA_VERSIONS = (("ngspice", PINS["ngspice"]["version"]), ("opensta", PINS["openroad"]["components"]["opensta"]["version"]))
ORDER = ("PASS", "INCONCLUSIVE", "UNSUPPORTED", "FAIL")

def _integer(value, expected):
    return type(value) is int and value == expected

def _exact(value):
    return Decimal(str(value))  # the written decimal, so a stated limit is exact

def evaluate_b1_identity(evidence: dict) -> tuple[bool, list[str]]:
    get = evidence.get
    valid = dict(cell=get("cell") in REPRESENTATIVE_CELLS, pvt_corner=get("pvt_corner") == REPRESENTATIVE_CORNER,
                 mc_formula_id=get("mc_formula_id") in FORMULAS, eda_versions=get("eda_versions") == dict(EDA_VERSIONS),
                 rng_seed=any(_integer(get("rng_seed"), seed) for seed in REPRO_SEEDS), n_mc=_integer(get("n_mc"), REPRO_N_MC))
    invalid = [name for name in DIGESTS if not is_digest(get(name))] + [name for name in valid if not valid[name]]
    return not invalid, invalid

def _formula(runs, formula, shared, nominal, pelgrom):
    if runs.keys() != set(REPRO_SEEDS) or any(type(seed) is not int for seed in runs) or nominal.keys() - POINTS:
        return "FAIL", {}
    sigmas, ok, incomplete = {}, pelgrom is True, nominal.keys() != POINTS
    for seed, run in runs.items():
        get = run.get
        points = get("points", {})
        counts = dict(rng_seed=seed, n_mc=REPRO_N_MC, arc_index=0, dropped_samples=0)
        if (set(evaluate_b1_identity(run)[1]) - {"cell", "pvt_corner"}  # scope is UNSUPPORTED, not FAIL
                or tuple(map(get, SHARED)) != shared or get("mc_formula_id") != formula or points.keys() - POINTS
                or not all(_integer(get(key), value) for key, value in counts.items())):
            return "FAIL", {}
        incomplete |= points.keys() != POINTS
        for point, row in points.items():
            sigma, zero, vth, u0, delay = map(row.get, ("sigma_ps", "sigma_zero_ps", "delta_vth_ps", "delta_u0_ps", "nominal_ps"))
            ref = nominal.get(point, delay)
            if _finite(sigma) and sigma > 0:
                sigmas[seed, point] = sigma
            ok &= ((seed, point) in sigmas and _finite(zero) and 0 <= zero <= ZERO_SIGMA_MAX_PS
                   and all(_finite(value) and value > 0 for value in (vth, u0, delay, ref))
                   and abs(_exact(delay) - _exact(ref)) <= _exact(V21_NOMINAL_MAX_REL_DIFF) * _exact(ref))
    first, second = REPRO_SEEDS
    ok &= runs[first]["result_sha256"].lower() != runs[second]["result_sha256"].lower()  # not a copied run
    pairs = [(_exact(sigmas[first, p]), _exact(sigmas[second, p]))
             for p in POINTS if (first, p) in sigmas and (second, p) in sigmas]
    ok &= all(abs(a - b) <= _exact(REPRO_MAX_REL_DIFF) * max(a, b) for a, b in pairs)
    return ("FAIL" if not ok else "UNSUPPORTED" if incomplete else "PASS"), sigmas

def evaluate_b2_dual_formula(f1_runs: dict, f2_runs: dict, *, v21_nominal_ps: dict, bare_pelgrom_ok: bool) -> dict:
    """Runs are indexed by seed, with points and v21 delays keyed by (slew, load, edge)."""
    try:
        shared = tuple(map(f1_runs[REPRO_SEEDS[0]].get, SHARED))
        f1, s1 = _formula(f1_runs, CANDIDATE_FORMULA, shared, v21_nominal_ps, bare_pelgrom_ok)
        f2, s2 = _formula(f2_runs, REFERENCE_FORMULA, shared, v21_nominal_ps, bare_pelgrom_ok)
        scope = "PASS" if shared[0] in REPRESENTATIVE_CELLS and shared[1] == REPRESENTATIVE_CORNER else "UNSUPPORTED"
        verdict = max(f1, f2, scope, key=ORDER.index)
        delta = max((abs(s1[key] - s2[key]) / max(s1[key], s2[key]) for key in s1.keys() & s2.keys()), default=None)
        return dict(verdict=verdict, formula_verdicts=dict(zip(FORMULAS, (f1, f2))), max_f1_f2_rel_diff=delta)
    except (AttributeError, LookupError, TypeError, ArithmeticError, ValueError):
        return dict(verdict="FAIL", max_f1_f2_rel_diff=None)

def evaluate_b3_opensta(pocv_report: dict) -> dict:
    get = pocv_report.get if isinstance(pocv_report, dict) else {}.get
    zero, varied = get("arrival_zero_ps"), get("arrival_with_sigma_ps")
    exact = _exact(varied) - _exact(zero) if all(map(_finite, (zero, varied))) else None
    delta = None if exact is None else float(exact)
    control_id = "all_zero_sigma_table"
    control = get(control_id)
    passed = (isinstance(control, dict) and control.get("expected") == control.get("observed") == "FAIL"
              and control.get("passed") is True)
    digest, readback, nonzero = map(get, ("liberty_sha256", "readback_sha256", "ocv_sigma_nonzero_values"))
    ok = (is_digest(digest) and is_digest(readback) and digest.lower() == readback.lower()
          and get("cell") in REPRESENTATIVE_CELLS and _integer(get("arc_index"), 0) and _integer(get("sigma_multiplier"), 3)
          and _integer(get("unannotated_nets"), 0) and type(nonzero) is int and nonzero > 0
          and _finite(delta) and exact > _exact(POCV_MIN_DELTA_PS) and passed)
    return dict(verdict="PASS" if ok else "FAIL", arrival_delta_ps=delta if _finite(delta) else None,
                negative_controls=[dict(control_id=control_id, expected="FAIL", passed=passed,
                                        observed="FAIL" if passed else "not demonstrated")])

def _result_digests(runs):
    pairs = runs.items() if isinstance(runs, dict) else ()
    return {str(seed): run.get("result_sha256") for seed, run in pairs if isinstance(run, dict)}

def hvt_lvf_gate_receipt(evidence, f1_runs, f2_runs, *, v21_nominal_ps, bare_pelgrom_ok, pocv_report, provenance_records):
    """Use one F1 run as the identity anchor and require both F1 runs in the ledger."""
    evidence = evidence if isinstance(evidence, dict) else {}  # anything else states no field
    cell = evidence.get("cell")
    b1, invalid = evaluate_b1_identity(evidence)
    b2 = evaluate_b2_dual_formula(f1_runs, f2_runs, v21_nominal_ps=v21_nominal_ps, bare_pelgrom_ok=bare_pelgrom_ok)
    b3 = evaluate_b3_opensta(pocv_report) if pocv_report is not None else {"verdict": "INCONCLUSIVE"}
    try:
        primary = f1_runs.get(evidence.get("rng_seed"), {}) if b1 and isinstance(f1_runs, dict) else {}
        b1 = b1 and isinstance(primary, dict) and all(primary.get(key) == evidence.get(key)
                                                      for key in (*DIGESTS, *BINDING[:2], "mc_formula_id", "eda_versions"))
        provenance = check_candidate_ledger(provenance_records, f1_runs)
    except (AttributeError, KeyError, TypeError, ValueError):
        provenance = "FAIL"
    if isinstance(pocv_report, dict) and any(pocv_report.get(k) != evidence.get(k) for k in ("cell", "result_sha256")):
        b3["verdict"] = "FAIL"
    stages = dict(b1="PASS" if b1 else "FAIL", b2=b2["verdict"], b3=b3["verdict"], provenance=provenance)
    covered = cell in REPRESENTATIVE_CELLS and evidence.get("pvt_corner") == REPRESENTATIVE_CORNER
    verdict = max(stages.values(), key=ORDER.index) if covered else "UNSUPPORTED"
    identity = {k: evidence.get(k) for k in (*DIGESTS, "eda_versions")}
    identity.update(f1_result_sha256=_result_digests(f1_runs), f2_result_sha256=_result_digests(f2_runs))
    if isinstance(pocv_report, dict):
        identity["liberty_sha256"] = pocv_report.get("liberty_sha256")
    stated = {key: value for key in ("pvt_corner", "mc_formula_id")  # harvest replay judges these at top level
              if isinstance(value := evidence.get(key), str)}
    body = parse_strict_json(canonical_json(validate_receipt(dict(  # sign what replay reads: object keys become text
        schema_version=1, case_id=f"hvt-lvf:{cell}", domain="digital", verdict=verdict, summary=f"HVT LVF gate {verdict}",
        metrics=dict({k: v for source in (b2, b3) for k, v in source.items() if _finite(v)}, waveform_bytes_retained=0),
        stages=stages, **stated,
        limit_ids=["limit.high-threshold-transistors", "limit.liberty-characterization"],
        levers=[] if verdict == "PASS" else ["Supply qualifying HVT LVF evidence"], b1_invalid_fields=invalid,
        indistinguishable_candidates=["Absent or undetected POCV response"] if verdict == "INCONCLUSIVE" else [],
        next_best_probe=dict(probe_id="hvt-lvf-pocv", discriminates=["POCV response"],
                             measurement="Compare paired OpenSTA arrivals at 3 sigma") if verdict == "INCONCLUSIVE" else None,
        consumer_gate="B1-B3 HVT LVF dual-formula gate", release_policy=RELEASE_POLICY,
        negative_controls=b3.get("negative_controls", []), b2=b2, identity=identity))), "HVT receipt")
    body["sha256"] = sha256(canonical_json(body)[:-1]).hexdigest()  # as harvest_replay.body_digest
    return validate_receipt(body)

def publish_receipt(out, receipt):
    publish_ledger(out, validate_receipt(receipt))
