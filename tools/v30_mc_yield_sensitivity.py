# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure predictive local mismatch and process-corner yield with ngspice 44.2.

The optional --process-spec is a JSON object with schema_version 1, provenance
"project value", nonempty description and basis, and sigma_vth_v and
sigma_beta_rel. Supply the SHA-256 of the exact file with --process-spec-sha256.
The same threshold-magnitude shift and mobility factor apply to all devices on
a die, on top of the shipped mismatch draws. The receipt compares the overlay
against the same trials with their process shifts disabled.
"""

import sys
sys.dont_write_bytecode = True

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from bisect import bisect_right
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import cache
from hashlib import sha256
import json
import math
import os
import random
import re
import statistics
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory

from checks.common import single_thread_env
from examples.sram.bit import bench as bit
from examples.sram.bit.measure import interpolate, load_samples, static_noise_margin
from generators.digital.liberty.config import corner_cdl
from generators.digital.stdcells.generate import build, cdl
from generators.klayout.manifest import executable
from models.mc.targets import load as load_mismatch_targets

sys.path.pop(0)

ROOT = Path(__file__).resolve().parents[1]
MC_LIBRARY = ROOT / "models/lib/zpdk45_mc.lib"
SPICE_VERSION = "44.2"
SEED_MAX = 2**31 - 1
MASTER_SEED = 20261203
DEFAULT_TRIALS = 24
DEFAULT_DIFF_PAIR_TRIALS = 400
WIDTHS_NM = (100, 400, 1600)
LENGTH_NM = 50
CORNERS = ("tt_mc", "ss_mc", "ff_mc", "fs_mc", "sf_mc")
INV_CORNERS = CORNERS[:3]
SRAM_CORNERS = (CORNERS[0], *CORNERS[3:])
DIFF_COMMON_MODE_V = 0.43  # Project value for the matched DC bias.
DIFF_DRAIN_V = 0.6  # Project value for the regulated drain bias.
INV_LIMITS_S = {"delay": 45e-12, "transition": 60e-12}  # Project yield limits.
READ_CURRENT_LIMIT_A = 40e-6  # Project value for the static read-current yield limit.
RECEIPT_NAME = "mc-yield-receipt.json"
SPICE_FAILURE = re.compile(
    r"Warning:\s*redefinition of \.subckt|could not find a valid modelname|unknown model"
    r"|converg|\babort(?:ed|ing)?\b|\bfatal\b|^\s*error\b|timestep too small|singular matrix|iteration limit",
    re.IGNORECASE | re.MULTILINE,
)


def derive_trial_seed(master_seed, stream_name, trial_index):
    """Hash a compact JSON array in UTF-8 and map it to ngspice's seed range."""
    key = json.dumps([master_seed, stream_name, trial_index], separators=(",", ":"), allow_nan=False)
    return int.from_bytes(sha256(key.encode("utf-8")).digest(), "big") % SEED_MAX + 1


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate process-spec key")
    return result


def load_process_spec(path, expected_sha256):
    """Authenticate the exact bytes before interpreting the process values."""
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha256):
        raise ValueError("process spec requires an explicit SHA-256 pin")
    raw = Path(path).read_bytes()
    digest = sha256(raw).hexdigest()
    if digest != expected_sha256.lower():
        raise ValueError("process-spec SHA-256 mismatch")
    spec = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(spec, dict) or type(spec.get("schema_version")) is not int or spec["schema_version"] != 1:
        raise ValueError("process-spec schema_version must be 1")
    if spec.get("provenance") != "project value":
        raise ValueError('process-spec provenance must be "project value"')
    for key in ("description", "basis"):
        if not isinstance(spec.get(key), str) or not spec[key].strip():
            raise ValueError(f"process-spec {key} must be a nonempty string")
    for key in ("sigma_vth_v", "sigma_beta_rel"):
        value = spec.get(key)
        try:
            valid = type(value) in (float, int) and math.isfinite(value) and value >= 0
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError(f"process-spec {key} must be finite and non-negative")
    # Reject nonstandard JSON even in extra metadata.
    json.dumps(spec, allow_nan=False)
    return {"sha256": digest, "spec": spec}


@dataclass(frozen=True)
class ProcessDraw:
    vth_v: float
    mobility_factor: float


def process_draw(master_seed, index, spec):
    """Draw independent global Vth and mean-one lognormal mobility variation."""
    vth = random.Random(derive_trial_seed(master_seed, "process:vth", index)).gauss(0, spec["sigma_vth_v"])
    sigma = spec["sigma_beta_rel"]
    # log(1 + sigma**2) is the lognormal variance parameter for relative std sigma.
    log_variance = math.log1p(sigma**2) if sigma <= 1 else 2 * math.log(math.hypot(1, sigma))
    beta = random.Random(derive_trial_seed(master_seed, "process:beta", index))
    try:
        mobility = math.exp(beta.gauss(0, math.sqrt(log_variance)) - log_variance / 2)
    except OverflowError as exc:
        raise ValueError("process draw is out of range") from exc
    if not math.isfinite(vth) or not math.isfinite(mobility) or mobility <= 0:
        raise ValueError("process draw is out of range")
    return ProcessDraw(vth, mobility)


def validate_seed_order(commands):
    """Refuse a driver that could parse its payload before establishing its seed."""
    tokens = [line.lower().split() for line in commands if line.strip()]
    seed = [index for index, words in enumerate(tokens) if words[0] == "setseed"]
    source = [index for index, words in enumerate(tokens) if words[0] == "source"]
    if len(seed) != 1 or len(source) != 1 or seed[0] >= source[0]:
        raise ValueError("setseed_must_precede_source")


def driver_deck(seed, analysis, vectors, overlay=()):
    if type(seed) is not int or not 1 <= seed <= SEED_MAX:
        raise ValueError("ngspice seed out of range")
    commands = [
        f"setseed {seed}", "source payload.cir", "set numdgt=17", *overlay,
        "set wr_vecnames", "set wr_singlescale", analysis, "wrdata result.dat " + " ".join(vectors), "quit",
    ]
    validate_seed_order(commands)
    return "\n".join(["Seeded Monte Carlo driver", ".control", *commands, ".endc", ".end", ""])


def ngspice_version(spice):
    process = subprocess.run([spice, "--version"], env=single_thread_env(), check=True,
                             text=True, capture_output=True, timeout=30)
    match = re.search(r"\bngspice-([\d.]+)\b", process.stdout)
    if match is None or match[1] != SPICE_VERSION:
        raise ValueError(f"ngspice {SPICE_VERSION} required")
    return match[1]


def check_spice_result(process):
    log = process.stdout + "\n" + process.stderr
    if process.returncode or SPICE_FAILURE.search(log):
        raise RuntimeError(f"ngspice failed (exit {process.returncode})\n{log.strip()}")


def simulate(spice, section, seed, circuit, analysis, vectors, axis, start, stop, overlay=()):
    if section not in ("tt", *CORNERS):
        raise ValueError(f"unsupported MC library section {section!r}")
    with TemporaryDirectory(prefix="zpdk45-mc-") as directory:
        work = Path(directory)
        payload = ["Predictive Monte Carlo circuit", f'.lib "{MC_LIBRARY}" {section}',
                   ".temp 27", ".options tnom=27", *circuit, ".end", ""]
        (work / "payload.cir").write_text("\n".join(payload), encoding="utf-8")
        (work / "driver.cir").write_text(driver_deck(seed, analysis, vectors, overlay), encoding="utf-8")
        result = subprocess.run([spice, "-n", "-Dno_spinit", "-b", "driver.cir"], cwd=work,
                                env=single_thread_env(extra={"LC_ALL": "C", "TMPDIR": directory}),
                                capture_output=True, text=True, timeout=60)
        check_spice_result(result)
        output = work / "result.dat"
        if not output.is_file() or output.stat().st_size == 0:
            raise RuntimeError("ngspice did not produce measurement data")
        return load_samples(output, axis, vectors, start, stop)


def overlay_commands(devices, draw):
    if draw is None or draw == ProcessDraw(0, 1):
        return ()
    commands = []
    for path, is_pmos in devices:
        # delvto is a signed threshold shift; increase magnitude for both polarities.
        shift = -draw.vth_v if is_pmos else draw.vth_v
        instance = f"@m.{path}.m.xc1.mc1"
        vt, mobility = f"{instance}[delvto]", f"{instance}[mulu0]"
        commands.extend((f"let new_vt = {vt} + ({shift:.17g})",
                         f"let new_mobility = {mobility} * {draw.mobility_factor:.17g}",
                         f"alter {vt} = $&new_vt", f"alter {mobility} = $&new_mobility"))
    return commands


def zero_crossings(axis, values, rising):
    """Interpolate signed crossings in the selected direction."""
    direction = 1 if rising else -1
    return [x - y * (right - x) / (nxt - y)
            for x, right, y, nxt in zip(axis, axis[1:], values, values[1:])
            if direction * y < 0 <= direction * nxt]


def only_crossing(axis, values, rising):
    roots = zero_crossings(axis, values, rising)
    if len(roots) != 1:
        raise ValueError(f"expected one crossing, found {len(roots)}")
    return roots[0]


def diff_pair_circuit(width_nm):
    return [
        f"Vcm cm 0 {DIFF_COMMON_MODE_V}", "Vin in 0 0", "Eleft gl cm in 0 0.5", "Eright gr cm in 0 -0.5",
        f"Vleft dl 0 {DIFF_DRAIN_V}", f"Vright dr 0 {DIFF_DRAIN_V}",
        bit.mos("left", "dl", "gl", "0", "0", "nfet_core", (width_nm, LENGTH_NM)),
        bit.mos("right", "dr", "gr", "0", "0", "nfet_core", (width_nm, LENGTH_NM)),
    ]


def diff_pair(spice, section, seed, width_nm, draw=None):
    devices = [("xleft", False), ("xright", False)]
    vectors = ("i(vleft)", "i(vright)")
    axis, data = simulate(spice, section, seed, diff_pair_circuit(width_nm), "dc Vin -0.4 0.4 0.001", vectors,
                          "v-sweep", -0.4, 0.4, overlay_commands(devices, draw))
    offset = only_crossing(axis, [right - left for left, right in zip(*data.values())], rising=True)
    return {"offset_v": offset}


def nominal_diff_pair_id_over_gm(spice, seed, width_nm):
    """Measure Id/gm at the matched TT bias using the terminal drain current."""
    drain_current = "i(vleft)"
    # Vin moves the left gate by half its value, so the two endpoints
    # perturb Vgs by ±1 mV while Vds and Vbs stay fixed.
    _, data = simulate(spice, "tt", seed, diff_pair_circuit(width_nm), "dc Vin -0.002 0.002 0.002",
                       (drain_current,), "v-sweep", -0.002, 0.002)
    low, center, high = data[drain_current]
    current_a, gm_s = -center, (low - high) / 0.002
    if current_a <= 0 or gm_s <= 0:
        raise ValueError(f"invalid_nominal_diff_pair_bias_{width_nm}nm")
    return current_a / gm_s


@cache
def inverter_cell():
    return corner_cdl(cdl(build("INV_X1")), "tt").splitlines()


def inverter(spice, section, seed, draw=None):
    # The characterization convention specifies the input slew from 20% to 80%.
    stop = 1e-9
    ramp = 40e-12 / 0.6
    circuit = [
        *inverter_cell(), "Vdd vdd 0 1",
        f"Vin in 0 PULSE(0 1 200p {ramp:.17g} {ramp:.17g} 300p 1n)",
        "Xdut in out vdd 0 INV_X1", "Cload out 0 4f",
    ]
    devices = [(f"xdut.{line.split()[0].lower()}", "pfet_core_x" in line)
               for line in inverter_cell() if line.startswith("X")]
    axis, data = simulate(spice, section, seed, circuit, "tran 1p 1n 0 1p", ("v(in)", "v(out)"),
                          "time", 0, stop, overlay_commands(devices, draw))

    def crossing(vector, level, rising):
        return only_crossing(axis, [value - level for value in data[vector]], rising)

    measured = {}
    for edge, rising in (("rise", True), ("fall", False)):
        start, end = (0.2, 0.8) if rising else (0.8, 0.2)
        measured[f"delay_{edge}_s"] = crossing("v(out)", 0.5, rising) - crossing("v(in)", 0.5, not rising)
        measured[f"transition_{edge}_s"] = crossing("v(out)", end, rising) - crossing("v(out)", start, rising)
        if measured[f"transition_{edge}_s"] <= 0:
            raise ValueError("INV_X1 output transition out of order")
    return measured


def read_currents(axis, q, qb, left_current, right_current):
    # For the closed cell, Q = q(QB) and QB = qb(Q). Include both VTCs'
    # knots in their composition so even a narrow equilibrium is bracketed.
    knots = set(axis)
    for x, right, y, nxt in zip(axis, axis[1:], qb, qb[1:]):
        lo, hi = sorted((y, nxt))
        for point in axis[bisect_right(axis, lo):bisect_right(axis, hi)]:
            knots.add(x + (point - y) * (right - x) / (nxt - y))
    knots = sorted(knots)
    residual = [interpolate(axis, q, interpolate(axis, qb, point)) - point for point in knots]
    stable = zero_crossings(knots, residual, rising=False)
    if len(stable) != 2:
        raise ValueError("read butterfly did not resolve two stable current measurements")
    low_q, high_q = stable
    currents = (-interpolate(axis, left_current, interpolate(axis, qb, low_q)),
                -interpolate(axis, right_current, high_q))
    if min(currents) <= 0:
        raise ValueError("stable read state did not draw positive bitline current")
    return currents


def sram(spice, section, seed, draw=None):
    vectors = (*bit.STORAGE, "i(vbl)", "i(vblb)")
    circuit = ["Vdd vdd 0 1", *bit.butterfly(1, True)]
    devices = [(line.split()[0].lower(), "pfet_core_x" in line)
               for line in circuit if line.startswith("X")]
    axis, data = simulate(spice, section, seed, circuit, f"dc Vin 0 1 {bit.DC_STEP_V:g}", vectors,
                          "v-sweep", 0, 1, overlay_commands(devices, draw))
    q, qb, left_current, right_current = (data[key] for key in vectors)
    snm = static_noise_margin(axis, q, qb)
    # A cell with a vanished lobe cannot read both bit values.
    currents = read_currents(axis, q, qb, left_current, right_current) if min(snm) > 0 else (0.0, 0.0)
    return dict(snm_left_v=snm[0], snm_right_v=snm[1], snm_min_v=min(snm),
                i_read_q_low_a=currents[0], i_read_qb_low_a=currents[1], i_read_a=min(currents))


def summarize(values):
    if len(values) < 2 or not all(map(math.isfinite, values)):
        raise ValueError("statistics require at least two finite measurements")
    quantiles = statistics.quantiles(values, n=20, method="inclusive")
    return dict(n=len(values), mean=statistics.mean(values), std=statistics.stdev(values),
                p05=quantiles[0], p50=quantiles[9], p95=quantiles[18])


def wilson_95(successes, count):
    """Two-sided 95% Wilson score interval for a binomial proportion."""
    if type(successes) is not int or type(count) is not int or count < 1 or not 0 <= successes <= count:
        raise ValueError("invalid binomial counts")
    z = statistics.NormalDist().inv_cdf(0.975)
    p = successes / count
    denominator = 1 + z**2 / count
    center = (p + z**2 / (2 * count)) / denominator
    half_width = z * math.sqrt(p * (1 - p) / count + z**2 / (4 * count**2)) / denominator
    low = 0.0 if successes == 0 else center - half_width
    high = 1.0 if successes == count else center + half_width
    return low, high


def yield_result(passes):
    count = len(passes)
    successes = sum(passes)
    return dict(passed=successes, n=count, fraction=successes / count, wilson_95=wilson_95(successes, count))


def metric_statistics(rows):
    return {metric: summarize([row[metric] for row in rows]) for metric in rows[0]}


def verify_mismatch_spread(spreads):
    if any(not math.isfinite(spread) or spread < 0 for spread in spreads):
        raise ValueError("invalid_mismatch_spread")
    if any(spread == 0 for spread in spreads):
        raise ValueError("zero_mismatch_spread")


def verify_seed_diversity(rows):
    if all(row == rows[0] for row in rows):
        raise ValueError("identical_trial_draws")


def verify_pelgrom(groups, nominal_id_over_gm):
    """Check all areas against the admitted 50 nm target and sampling bounds."""
    expected_ratio_bounds = (2.4, 6.5)
    coefficients = load_mismatch_targets()["n"][LENGTH_NM]
    spreads = [groups[width]["std"] for width in WIDTHS_NM]
    verify_mismatch_spread(spreads)
    if not spreads[0] > spreads[1] > spreads[2]:
        raise ValueError("non_monotonic_pelgrom_spread")
    ratio = spreads[0] / spreads[2]
    if not expected_ratio_bounds[0] <= ratio <= expected_ratio_bounds[1]:
        raise ValueError("pelgrom_spread_ratio")
    by_width = {}
    for width in WIDTHS_NM:
        row = groups[width]
        if row["n"] < 24:
            raise ValueError("insufficient_pelgrom_trials")
        # The target coefficients already describe the difference of a pair.
        root_area_um = math.sqrt(width * LENGTH_NM) / 1000
        id_over_gm_v = nominal_id_over_gm[width]
        sigma_dvt_mv = coefficients["vt"] / root_area_um
        sigma_beta_rel = (coefficients["beta"] / 100) / root_area_um
        sigma_vos_mv = math.hypot(sigma_dvt_mv, 1000 * id_over_gm_v * sigma_beta_rel)
        measured_to_expected = (row["std"] * 1000) / sigma_vos_mv
        if not 0.6 <= measured_to_expected <= 1.4:
            raise ValueError(f"pelgrom_analytical_spread_{width}nm")
        if abs(row["mean"]) > 4 * row["std"] / math.sqrt(row["n"]):
            raise ValueError(f"biased_offset_{width}nm")
        by_width[width] = dict(row, id_over_gm_v=id_over_gm_v, v_ov_nom_v=2 * id_over_gm_v,
                               sigma_dvt_expected_mv=sigma_dvt_mv,
                               sigma_vos_expected_mv=sigma_vos_mv, analytical_std_v=sigma_vos_mv / 1000,
                               measured_to_expected_sigma_ratio=measured_to_expected)
    return dict(a_vt_mv_um=coefficients["vt"], a_beta_pct_um=coefficients["beta"],
                theoretical_ratio=4.0, measured_ratio=ratio, ratio_bounds=expected_ratio_bounds,
                by_width_nm=by_width)


def inverter_summary(rows):
    limits = {metric: INV_LIMITS_S[metric.split("_")[0]] for metric in rows[0]}
    passes = [all(row[metric] <= limit for metric, limit in limits.items()) for row in rows]
    return dict(metrics=metric_statistics(rows), limits_s=limits,
                yield_by_metric={metric: yield_result([row[metric] <= limit for row in rows])
                                 for metric, limit in limits.items()},
                joint_yield=yield_result(passes))


def inverter_report(groups):
    summaries = {corner: inverter_summary(rows) for corner, rows in groups.items()}
    local = summaries["tt_mc"]["metrics"]
    verify_mismatch_spread([row["std"] for row in local.values()])
    spans = {metric: summaries["ss_mc"]["metrics"][metric]["mean"] - summaries["ff_mc"]["metrics"][metric]["mean"]
             for metric in local}
    for metric, span in spans.items():
        if span <= 0:
            raise ValueError(f"inverter_slow_mean_not_above_fast_{metric}")
    return dict(supply_v=1.0, temperature_c=27, slew_20_to_80_ps=40, load_ff=4,
                corners=summaries, global_corner_span_s=spans,
                local_mismatch_3sigma_s={metric: 3 * row["std"] for metric, row in local.items()},
                limits_provenance="project value")


def sram_summary(rows):
    snm = [row["snm_min_v"] >= bit.LIMITS_V["read_snm"] for row in rows]
    current = [row["i_read_a"] >= READ_CURRENT_LIMIT_A for row in rows]
    return dict(metrics=metric_statistics(rows), snm_yield=yield_result(snm), i_read_yield=yield_result(current),
                joint_yield=yield_result([a and b for a, b in zip(snm, current, strict=True)]),
                lost_read_state=sum(row["snm_min_v"] == 0 for row in rows))


def sram_report(groups, nominal):
    summaries = {corner: sram_summary(rows) for corner, rows in groups.items()}
    local = summaries["tt_mc"]["metrics"]
    for summary in summaries.values():
        verify_mismatch_spread([summary["metrics"][metric]["std"] for metric in ("snm_min_v", "i_read_a")])
    delta = local["snm_min_v"]["mean"] - nominal["snm_min_v"]
    if delta >= 0:
        raise ValueError("sram_mean_worst_side_snm_not_below_nominal")
    worst = min(SRAM_CORNERS[1:], key=lambda corner: summaries[corner]["metrics"]["snm_min_v"]["mean"])
    return dict(supply_v=1.0, temperature_c=27, nominal_tt=nominal, corners=summaries, worst_snm_skew_corner=worst,
                delta_mean_snm_from_nominal_v=delta, snm_limit_v=bit.LIMITS_V["read_snm"],
                i_read_limit_a=READ_CURRENT_LIMIT_A, i_read_limit_provenance="project value")


def expect_refusal(action, *args, reason):
    try:
        action(*args)
    except ValueError as exc:
        if reason in str(exc):
            return str(exc)
        raise
    raise RuntimeError(f"negative control was accepted ({reason})")


def invalid_process_control():
    spec = dict(schema_version=1, provenance="project value", description="Control", basis="Control",
                sigma_vth_v=0.0, sigma_beta_rel=0.0)
    missing = {key: value for key, value in spec.items() if key != "provenance"}
    cases = {
        "missing_provenance": (missing, "provenance"),
        "wrong_provenance": (dict(spec, provenance="unspecified"), "provenance"),
    }
    for field in ("sigma_vth_v", "sigma_beta_rel"):
        for name, value in (("negative", -1.0), ("nan", math.nan), ("infinity", math.inf), ("bool", True)):
            cases[f"{field}_{name}"] = (dict(spec, **{field: value}), field)
    with TemporaryDirectory(prefix="zpdk45-process-control-") as directory:
        path = Path(directory) / "process.json"
        observed = {}
        for case, (invalid, reason) in cases.items():
            raw = json.dumps(invalid).encode("utf-8")
            path.write_bytes(raw)
            observed[case] = expect_refusal(load_process_spec, path, sha256(raw).hexdigest(), reason=reason)
    return observed


def negative_controls(spice, master_seed, offsets):
    width = WIDTHS_NM[0]
    seeds = [derive_trial_seed(master_seed, f"diff_pair:{width}", index) for index in range(2)]
    deterministic = [diff_pair(spice, "tt", seed, width)["offset_v"] for seed in seeds]
    spread = statistics.stdev(deterministic)
    replay = diff_pair(spice, "tt_mc", seeds[0], width)["offset_v"]
    trial0, trial1 = (row["offset_v"] for row in offsets[:2])
    if replay.hex() != trial0.hex() or trial1 == trial0:
        raise ValueError("seed replay or changing-seed control failed")
    return {
        "deterministic_tt_zero_spread": {
            "status": "refused", "std_v": spread,
            "reason": expect_refusal(verify_mismatch_spread, [spread], reason="zero_mismatch_spread"),
        },
        "repeated_seed_collapse": {
            "status": "refused", "replay_delta_v": replay - trial0, "changed_seed_delta_v": trial1 - trial0,
            "reason": expect_refusal(verify_seed_diversity, [trial0, replay], reason="identical_trial_draws"),
        },
        "setseed_after_source_guard": {
            "status": "refused",
            "reason": expect_refusal(validate_seed_order, ["source payload.cir", f"setseed {seeds[0]}"],
                                     reason="setseed_must_precede_source"),
        },
        "invalid_process_spec": {"status": "refused", "cases": invalid_process_control()},
    }


def trial_plan(master_seed, trials=None):
    diff_pair_trials = DEFAULT_DIFF_PAIR_TRIALS if trials is None else trials
    trials = DEFAULT_TRIALS if trials is None else trials
    groups = {
        **{("diff_pair", width): (diff_pair, "tt_mc", diff_pair_trials, (width,)) for width in WIDTHS_NM},
        **{("inverter", corner): (inverter, corner, trials, ()) for corner in INV_CORNERS},
        **{("sram", corner): (sram, corner, trials if corner == "tt_mc" else 10, ()) for corner in SRAM_CORNERS},
    }
    plan = {}
    streams = {}
    seen = set()
    for (name, group), (measure, corner, count, args) in groups.items():
        # Pair inverter draws across corners so the span measures the corner shift.
        stream = name if name == "inverter" else f"{name}:{group}"
        if stream not in streams:
            seeds = [derive_trial_seed(master_seed, stream, index) for index in range(count)]
            if len(set(seeds)) != count or seen.intersection(seeds):
                raise ValueError("trial seed collision")
            seen.update(seeds)
            streams[stream] = seeds
        plan[name, group] = (measure, corner, args, streams[stream])
    return plan


def run_trial_group(pool, spice, measure, corner, args, seeds, draws=None):
    draws = [None] * len(seeds) if draws is None else draws
    futures = [pool.submit(measure, spice, corner, seed, *args, draw=draw)
               for seed, draw in zip(seeds, draws, strict=True)]
    return [future.result() for future in futures]


def overlay_report(process_pin, baseline, overlaid):
    paired = {}
    for (name, group), rows in overlaid.items():
        reference = baseline[name, group]
        deltas = [{metric: row[metric] - local[metric] for metric in row}
                  for row, local in zip(rows, reference, strict=True)]
        summary = {"inverter": inverter_summary, "sram": sram_summary}.get(name, metric_statistics)
        paired.setdefault(name, {})[group] = dict(combined=summary(rows), paired_delta=metric_statistics(deltas))
    return dict(process_pin, typical_corner=paired)


def run_experiment(*, master_seed=MASTER_SEED, trials=None, jobs=4, process_spec=None, process_spec_sha256=None):
    if trials is not None and (type(trials) is not int or trials < 24):
        raise ValueError("--trials must be an integer of at least 24")
    if type(jobs) is not int or jobs < 1:
        raise ValueError("--jobs must be a positive integer")
    if (process_spec is None) != (process_spec_sha256 is None):
        raise ValueError("--process-spec and --process-spec-sha256 must be supplied together")
    pin = load_process_spec(process_spec, process_spec_sha256) if process_spec is not None else None
    spice = executable("ngspice")
    version = ngspice_version(spice)
    digest = sha256(MC_LIBRARY.read_bytes()).hexdigest()
    plan = trial_plan(master_seed, trials)
    worker_limit = int(os.environ.get("ZPDK45_JOBS", "6"))
    with ProcessPoolExecutor(max_workers=min(jobs, worker_limit)) as pool:
        baseline = {group: run_trial_group(pool, spice, *spec) for group, spec in plan.items()}
        overlaid = {}
        if pin is not None:
            typical = {group: spec for group, spec in plan.items() if spec[1] == "tt_mc"}
            # The same index represents the same die even across different group sizes.
            draws = [process_draw(master_seed, index, pin["spec"])
                     for index in range(max(len(spec[3]) for spec in typical.values()))]
            overlaid = {group: run_trial_group(pool, spice, *spec, draws=draws[:len(spec[3])])
                        for group, spec in typical.items()}
    offsets = {width: baseline["diff_pair", width] for width in WIDTHS_NM}
    diff_stats = {width: metric_statistics(rows)["offset_v"] for width, rows in offsets.items()}
    nominal_id_over_gm = {
        width: nominal_diff_pair_id_over_gm(spice, derive_trial_seed(master_seed, "diff_pair:nominal", width), width)
        for width in WIDTHS_NM
    }
    diff_report = verify_pelgrom(diff_stats, nominal_id_over_gm)
    for rows in baseline.values():
        verify_seed_diversity(rows)
    inv = inverter_report({corner: baseline["inverter", corner] for corner in INV_CORNERS})
    nominal = sram(spice, "tt", derive_trial_seed(master_seed, "sram:nominal", 0))
    ram = sram_report({corner: baseline["sram", corner] for corner in SRAM_CORNERS}, nominal)
    controls = negative_controls(spice, master_seed, offsets[WIDTHS_NM[0]])
    if digest != sha256(MC_LIBRARY.read_bytes()).hexdigest():
        raise RuntimeError("MC library changed during the experiment")
    return dict(schema_version=1, mc_library_sha256=digest, ngspice_version=version, master_seed=master_seed,
                trials=DEFAULT_TRIALS if trials is None else trials,
                diff_pair=dict(diff_report, length_nm=LENGTH_NM, common_mode_v=DIFF_COMMON_MODE_V,
                                             drain_v=DIFF_DRAIN_V, bias_provenance="project value"),
                inverter=inv, sram=ram, negative_controls=controls,
                process_overlay=None if pin is None else overlay_report(pin, baseline, overlaid))


def write_receipt(out, receipt):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    target = out / RECEIPT_NAME
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".mc-yield-", dir=out, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(receipt, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fchmod(handle.fileno(), 0o644)
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--out", required=True, type=Path, help="directory for the JSON receipt")
    parser.add_argument("--master-seed", default=MASTER_SEED, type=int)
    parser.add_argument("--trials", type=int,
                        help="set trials per differential-pair width, inverter corner and typical SRAM (minimum 24). "
                             f"Defaults are {DEFAULT_DIFF_PAIR_TRIALS} per width and {DEFAULT_TRIALS} otherwise")
    parser.add_argument("--jobs", default=4, type=int, help="simulator processes, capped by ZPDK45_JOBS")
    parser.add_argument("--process-spec", type=Path, help="optional JSON file of project process values")
    parser.add_argument("--process-spec-sha256", help="required SHA-256 of the exact --process-spec bytes")
    args = parser.parse_args(argv)
    try:
        receipt = run_experiment(master_seed=args.master_seed, trials=args.trials, jobs=args.jobs,
                                 process_spec=args.process_spec, process_spec_sha256=args.process_spec_sha256)
        target = write_receipt(args.out, receipt)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"v30_mc_yield_sensitivity: {exc}", file=sys.stderr)
        return 2
    print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
