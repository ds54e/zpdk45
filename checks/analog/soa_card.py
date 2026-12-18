# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Rate measured on-resistance flatness and transient terminal stress."""

from hashlib import sha256
import math
import subprocess

from checks.analog.matching_card import publish
from checks.evidence_schema import validate_receipt
from generators.analog.boot_mos import CASES, CORE, THKOX, measure_switch, switches
from tools.strict_io import canonical_json

LIMIT_IDS = {CORE: "limit.checked-transistor-instances", THKOX: "limit.thick-oxide-transistors"}
SOA = {CORE: 1.15, THKOX: 2.05}  # Project terminal-pair envelope values in volts.


def _finish(record, verdict, summary, levers=(), **evidence):
    sealed = dict(record, verdict=verdict, summary=summary, levers=list(levers), **evidence)
    sealed["sha256"] = sha256(canonical_json(sealed)).hexdigest()
    return validate_receipt(sealed)


def soa_card(*, W=1000, L=None, device=CORE, case="nominal", ngspice=None):
    """Run the nominal, bypassed and repaired tests and rate the selected case."""
    limit_ids = [LIMIT_IDS[CORE]] + ([LIMIT_IDS[THKOX]] if device == THKOX else [])
    record = dict(schema_version=1, case_id="boot_mos_soa", domain="analog", consumer_gate="predictive_coupon_only",
                  metrics={}, limit_ids=limit_ids, indistinguishable_candidates=[],
                  next_best_probe=None, negative_controls=[])
    try:
        if case not in CASES:
            raise ValueError("Choose nominal, bypass or repaired")
        devices = switches(W=W, L=L, device=device, cascode=True)
    except ValueError as exc:
        return _finish(record, "UNSUPPORTED", str(exc), ["Use a declared device, geometry and test case"])
    record["case_id"] += "_" + case
    try:
        metrics, stresses = measure_switch(devices, ngspice)
        limits = {part.name: SOA[part.device] for part in devices}
        if (not all(map(math.isfinite, metrics.values()))
                or not all(math.isfinite(value) for peaks in stresses.values()
                           for sample in peaks.values() for value in sample)):
            raise ValueError("Nonfinite transient measurement")
        metrics.update({f"{part}_limit_v": limit for part, limit in limits.items()})
        margins = {trace: min(limits[part] - peak for (part, _), (peak, _) in stresses[trace].items())
                   for trace in (*CASES, "linearity", "bootstrap_disabled")}
        bound = .35 * metrics["flat_unboot"]
        flatness_ok = metrics["flat_unboot"] > 0 and metrics["flat_boot"] < bound
        rejected = {"bootstrap_disabled": flatness_ok and metrics["flat_boot_disabled"] > bound,
                    "overvoltage_cascode_bypass": margins["bypass"] <= 0}
    except (OSError, ValueError, LookupError, ArithmeticError, subprocess.SubprocessError) as exc:
        return _finish(record, "FAIL", f"Transient verification failed: {exc}",
                       ["Repeat the transient tests with pinned ngspice-44.2"])
    margins.update({key: min(margins[key], margins["linearity"]) for key in CASES})
    metrics.update({f"{key}_soa_margin_v": margin for key, margin in margins.items()})
    record["metrics"] = dict(metrics, soa_margin_v=margins[case], flatness_limit=bound)
    record["negative_controls"] = [
        dict(control_id=name, expected="FAIL", observed="FAIL" if failed else "PASS", passed=failed)
        for name, failed in rejected.items()]
    if min(margins[case], margins["bootstrap_disabled"]) <= 0:
        violations = [dict(transistor=part, terminal_pair=pair, peak_v=peak, peak_time_s=time,
                           waveform=trace, limit_v=limits[part], excess_v=peak - limits[part])
                      for trace in (case, "linearity", "bootstrap_disabled")
                      for (part, pair), (peak, time) in stresses[trace].items()
                      if peak >= limits[part]]
        violations.sort(key=lambda row: -row["excess_v"])
        summary = ("{transistor} |{terminal_pair}| peaked at {peak_v:.6g} V "
                   "with {excess_v:.6g} V excess over the {limit_v:g} V envelope").format(**violations[0])
        levers = [f"Enable the cascode under the same 1.25 V pulse for a measured "
                  f"{margins['repaired']:+.6g} V SOA margin"] if case == "bypass" and margins["repaired"] > 0 else []
        return _finish(record, "FAIL", summary, levers or ["Review the terminal biases"], violations=violations)
    if not all(rejected.values()) or min(margins["nominal"], margins["repaired"]) <= 0:
        return _finish(record, "FAIL", "The linearity, stress or negative-control criterion failed",
                       ["Inspect the on-resistance sweeps and terminal stress margins"])
    return _finish(record, "PASS", "Bootstrapped linearity and transient terminal stress verified")


def write_receipt(path, **parameters):
    """Publish a sealed receipt to a new file under an existing 0700 parent."""
    record = soa_card(**parameters)
    publish(path, record)
    return record
