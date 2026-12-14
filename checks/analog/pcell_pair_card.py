# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Receipts for the current mirror and cascode pair from GDS readback and DC runs.

The simulated devices and their connections come from the inspected GDS. The
bias points are project test conditions at 27 C in the tt section.
"""

from hashlib import sha256
from math import isfinite
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from checks.analog.matching_card import GRADIENT_LIMIT_ID, LIMIT_ID, publish
from checks.common import single_thread_env
from checks.evidence_schema import validate_receipt
from generators.analog.mirror_cascode import (read_cascode_gds, read_mirror_gds, supported, unit_order,
                                              write_mirror_gds)
from generators.klayout.manifest import executable
from generators.pcells.tapvia import ROOT
from tools.strict_io import SIM_ERROR

MODEL_PATH = "models/lib/v40/zpdk45_v40_corner.lib"
STEP_V, HEADROOM_V, MIN_BOOST = .005, .25, 5.0
# Drain current of one 800 nm wide, 120 nm long finger; scaled by W/L.
MIRROR_FINGER_A, CASCODE_FINGER_A = 40e-6, 4e-6


def _run(lines, ngspice):
    run = subprocess.run([ngspice, "-n", "-Dno_spinit", "-b"], input="\n".join(lines) + "\n", text=True,
                         capture_output=True, timeout=120, env=single_thread_env(), check=False)
    if run.returncode != 0 or SIM_ERROR.search(run.stdout + "\n" + run.stderr):
        raise RuntimeError(f"ngspice DC run failed with return code {run.returncode}")
    values = {k: float(v) for k, v in re.findall(r"(?m)^(\S+)\s*=\s*([-+.\deE]+)\s*$", run.stdout)}
    if not all(map(isfinite, values.values())):
        raise RuntimeError("Non-finite ngspice result")
    return values


def _finite(value):
    """Refuse a derived value that overflowed, which no receipt can carry."""
    if not isfinite(value):
        raise ArithmeticError("Non-finite derived metric")
    return value


def _deck(layout, model, device):
    """Return source rail, current sign and the circuit read from the layout."""
    rail, sign = (1.0, -1) if device == "pfet_core" else (0.0, 1)
    lines = ["Layout DC proof", f'.lib "{model}" tt', ".temp 27",
             ".options reltol=1e-10 abstol=1e-15 vntol=1e-12", f"vs s 0 {rail}", f"vb b 0 {rail}"]
    lines += [f"m{i} {d} {g} {s} b {device} w={w:.12g} l={length:.12g}"
              for i, (_, d, g, s, w, length) in enumerate(layout["devices"])]
    return rail, sign, lines


def _control(commands):
    return [".control", "set numdgt=17", *commands, "quit", ".endc", ".end"]


def _sweep(source, volts):
    """Three DC points around volts, with the current into the driven drain."""
    return [f"dc {source} {volts - STEP_V:.12g} {volts + STEP_V + 1e-9:.12g} {STEP_V}",
            f"print i({source})[0] i({source})[1] i({source})[2]"]


def _into(values, source):
    return [-values[f"i({source})[{i}]"] for i in range(3)]


def _finger_scale(W, L, NF):
    return (float(W) / 800) * (120 / L) * NF


def _mirror_dc(layout, model, *, W, L, NF, ratio, device, ngspice):
    rail, sign, lines = _deck(layout, model, device)
    i_ref = MIRROR_FINGER_A * _finger_scale(W, L, NF) * layout["ref_units"]
    lines.append(f"iref {'0 d_ref' if sign > 0 else 'd_ref 0'} {i_ref:.17g}")
    matched = _run(lines + ["eout x off d_ref 0 1", "voff off 0 0", "vsense x d_out 0",
                            *_control(["op", "print v(d_ref) i(vsense)"])], ngspice)
    volts = rail + sign * .6
    sweep = _run(lines + [f"vout d_out 0 {volts:.12g}", *_control(_sweep("vout", volts))], ngspice)
    low, nominal, high = _into(sweep, "vout")
    metrics = dict(i_ref_a=i_ref, v_dref_v=matched["v(d_ref)"], v_dout_v=volts,
                   i_out_a=sign * nominal, i_out_matched_a=sign * matched["i(vsense)"],
                   r_out_ohm=2 * STEP_V / (high - low))
    for key, current in (("nominal", metrics["i_out_a"]), ("matched", metrics["i_out_matched_a"])):
        metrics[f"ratio_error_{key}"] = current / (ratio * i_ref) - 1
    checks = dict(matched_ratio=abs(metrics["ratio_error_matched"]) <= 1e-3,
                  nominal_ratio=abs(metrics["ratio_error_nominal"]) <= .10,
                  output_resistance=metrics["r_out_ohm"] > 0)
    return metrics, checks


def _cascode_dc(layout, model, *, W, L, NF, device, ngspice, bypass=False):
    """Compare the stack with one device at the same output voltage and current."""
    rail, sign, lines = _deck(layout, model, device)
    volts = rail + sign * .8
    size = f"w={float(W):.12g}n l={float(L):.12g}n"
    lines += [f"ibias {'0 bias' if sign > 0 else 'bias 0'} {CASCODE_FINGER_A * _finger_scale(W, L, NF):.17g}",
              *(f"mr{i} bias bias s b {device} {size}" for i in range(int(NF))),
              *(f"mx{i} ds gs s b {device} {size}" for i in range(int(NF))),
              "egin g_in s bias s 1", f"vgoff goff s {sign * HEADROOM_V}", "egc g_cas goff g_in s 1",
              f"vout d_out 0 {volts:.12g}", *(["vbypass mid d_out 0"] if bypass else [])]
    lower, upper = ([i for i, d in enumerate(layout["devices"]) if d[0] == role] for role in "IC")
    probes = [f"print @m{i}[id]" for i in lower + upper] + [f"print @m{i}[vdsat]" for i in (lower[0], upper[0])]
    # A servo finds the single-device gate voltage that copies the stack current.
    servo = _run(lines + ["fcopy ds 0 vout 1", f"vtarget t 0 {volts:.12g}", "eservo gs s ds t 1e4",
                          *_control(["op", "print v(gs) v(mid)", *probes])], ngspice)
    sweep = _run(lines + [f"vsingle ds 0 {volts:.12g}", f"vsg gs 0 {servo['v(gs)']:.17g}",
                          *_control(_sweep("vout", volts) + _sweep("vsingle", volts))], ngspice)
    stack, single = _into(sweep, "vout"), _into(sweep, "vsingle")
    i_in, i_cas = (sum(abs(servo[f"@m{i}[id]"]) for i in side) for side in (lower, upper))
    r_stack, r_single = (_finite(2 * STEP_V / (high - low)) for low, _, high in (stack, single))
    metrics = dict(i_d_a=sign * stack[1], i_in_a=i_in, i_cas_a=i_cas, i_single_a=sign * single[1],
                   v_mid_v=servo["v(mid)"], r_out_cascode_ohm=r_stack, r_out_single_ohm=r_single,
                   rout_boost=r_stack / r_single)
    i_d = metrics["i_d_a"]
    checks = dict(
        # Two negative slopes would also divide to a positive boost.
        rout_boost=min(r_stack, r_single) > 0 and metrics["rout_boost"] >= MIN_BOOST,
        matched_current=i_d > 0 and all(abs(i / i_d - 1) <= 1e-3 for i in (i_in, i_cas)),
        single_current=i_d > 0 and abs(metrics["i_single_a"] / i_d - 1) <= .01,
        saturation=(abs(servo["v(mid)"] - rail) >= abs(servo[f"@m{lower[0]}[vdsat]"])
                    and abs(volts - servo["v(mid)"]) >= abs(servo[f"@m{upper[0]}[vdsat]"])))
    return metrics, checks


def _negative(control_id, expected, observed):
    return dict(control_id=control_id, expected=expected, observed=observed, passed=expected == observed)


def _receipt(case_id):
    return dict(schema_version=1, case_id=case_id, domain="analog", metrics={},
                limit_ids=[LIMIT_ID, GRADIENT_LIMIT_ID], levers=[], indistinguishable_candidates=[],
                next_best_probe=None, consumer_gate="analog PCell layout and DC proof",
                negative_controls=[])


def _verdict(receipt, verdict, summary, **fields):
    return validate_receipt(receipt | dict(verdict=verdict, summary=summary) | fields)


def _unsupported(receipt, error):
    lever = "Use a core MOS, L of 50, 120 or 400 nm, on-grid W, NF in range and a mirror ratio of 1, 2 or 4"
    return _verdict(receipt, "UNSUPPORTED", str(error), levers=[lever])


def _assess(receipt, gds, root, ngspice, *, controls, read, structure, simulate):
    """Layout violations give FAIL; missing tools and failed runs give INCONCLUSIVE."""
    try:
        with TemporaryDirectory() as temp:
            # Inspect and simulate private copies, so the digests name the bytes used.
            copies = {"gds": Path(temp) / "dut.gds", "model": Path(temp) / "model.lib"}
            receipt["provenance"] = {}
            for (key, copy), source in zip(copies.items(), (gds, Path(root) / MODEL_PATH)):
                data = Path(source).read_bytes()
                copy.write_bytes(data)
                receipt["provenance"][f"{key}_sha256"] = sha256(data).hexdigest()
            receipt["negative_controls"] += controls(Path(temp))
            try:
                layout = read(copies["gds"])
            except ValueError as exc:
                return _verdict(receipt, "FAIL", str(exc),
                                levers=["Regenerate the GDS with the declared device and dimensions"])
            metrics, checks = structure(layout)
            receipt["metrics"].update(metrics)
            if all(checks.values()):
                ngspice = ngspice or executable("ngspice")
                version = subprocess.run([ngspice, "--version"], capture_output=True, text=True,
                                         timeout=10, check=True, env=single_thread_env())
                if SIM_ERROR.search(version.stdout + "\n" + version.stderr):
                    raise RuntimeError("ngspice --version reported an error")
                if not re.search(r"\bngspice-44\.2\s*:", version.stdout):
                    raise RuntimeError("Expected ngspice-44.2")
                metrics, electrical, extra = simulate(layout, copies["model"], ngspice)
                receipt["metrics"].update({name: _finite(value) for name, value in metrics.items()})
                receipt["negative_controls"] += extra
                checks |= electrical
    except (OSError, RuntimeError, ImportError, subprocess.SubprocessError,
            ValueError, KeyError, ArithmeticError) as exc:
        states = ["verified", "unverified"]
        probe = dict(probe_id="layout_dc", measurement="GDS readback and DC operating point", discriminates=states)
        return _verdict(receipt, "INCONCLUSIVE", str(exc) or type(exc).__name__, next_best_probe=probe,
                        levers=["Restore the layout tool, model and simulator, then repeat"],
                        indistinguishable_candidates=states)
    failed = [name for name, ok in checks.items() if not ok]
    failed += [c["control_id"] for c in receipt["negative_controls"] if not c["passed"]]
    if failed:
        return _verdict(receipt, "FAIL", "Failed: " + ", ".join(failed),
                        levers=[f"Inspect and correct: {name}" for name in failed])
    return _verdict(receipt, "PASS", "GDS structure, DC criteria and negative controls verified")


def mirror_pair_card(gds, *, W, L, NF=1, ratio=2, device="nfet_core", ngspice=None, root=ROOT):
    """Judge a mirror GDS against the declared device, size and current ratio."""
    receipt, params = _receipt("current_mirror_cc"), dict(W=W, L=L, NF=NF, ratio=ratio, device=device, root=root)
    try:
        supported(device, W=W, L=L, NF=NF, root=root)
        unit_order(ratio)
    except ValueError as exc:
        return _unsupported(receipt, exc)

    def structure(layout):
        counts = ("ref_units", "out_units", "dummy_units", "has_dummies", "diode_connected", "body_connected")
        metrics = {k: int(layout[k]) for k in counts} | {f"centroid_{k}": float(layout[k]) for k in ("dx_m", "dy_m")}
        return metrics, dict(common_centroid=layout["dx_m"] == layout["dy_m"] == 0, unit_ratio=layout["ratio_ok"],
                             has_dummies=layout["has_dummies"], diode_connected=layout["diode_connected"],
                             body_connected=layout["body_connected"])

    def controls(temp):
        write_mirror_gds(temp / "control.gds", **params, pattern="lumped", dummies=False)
        checks = structure(read_mirror_gds(temp / "control.gds", **params))[1]
        caught = not checks["common_centroid"] and not checks["has_dummies"]
        return [_negative("lumped_or_missing_dummy", "FAIL", "FAIL" if caught else "PASS")]

    def simulate(layout, model, exe):
        return (*_mirror_dc(layout, model, W=W, L=L, NF=NF, ratio=ratio, device=device, ngspice=exe), [])

    return _assess(receipt, gds, root, ngspice, controls=controls, structure=structure, simulate=simulate,
                   read=lambda path: read_mirror_gds(path, **params))


def cascode_pair_card(gds, *, W, L, NF=1, device="nfet_core", ngspice=None, root=ROOT):
    """Judge a cascode GDS and its output resistance against one single device."""
    receipt, params = _receipt("cascode_pair"), dict(W=W, L=L, NF=NF, device=device, root=root)
    try:
        supported(device, W=W, L=L, NF=NF, root=root)
    except ValueError as exc:
        return _unsupported(receipt, exc)

    def controls(temp):
        try:
            supported(device, W=W, L=77, NF=NF, root=root)
            observed = "PASS"
        except ValueError:
            observed = "UNSUPPORTED"
        return [_negative("uncalibrated_dimension", "UNSUPPORTED", observed)]

    def structure(layout):
        names = ("mid_connected", "gates_isolated", "has_dummies", "equal_channels", "body_connected")
        checks = {k: layout[k] for k in names}
        return {k: int(v) for k, v in checks.items()}, checks

    def simulate(layout, model, exe):
        run = dict(W=W, L=L, NF=NF, device=device, ngspice=exe)
        metrics, checks = _cascode_dc(layout, model, **run)
        bypass, judged = _cascode_dc(layout, model, **run, bypass=True)
        metrics |= dict(bypass_rout_boost=bypass["rout_boost"], r_out_bypass_ohm=bypass["r_out_cascode_ohm"])
        # The control proves nothing, and no boost is accepted, on a non-positive bypass slope.
        valid = min(bypass["r_out_cascode_ohm"], bypass["r_out_single_ohm"]) > 0
        checks["rout_boost"] &= valid
        observed = ("PASS" if judged["rout_boost"] else "FAIL") if valid else "INVALID"
        return metrics, checks, [_negative("cascode_bypass_short", "FAIL", observed)]

    return _assess(receipt, gds, root, ngspice, controls=controls, structure=structure, simulate=simulate,
                   read=lambda path: read_cascode_gds(path, **params))


def write_receipt(out, receipt):
    """Publish a receipt into an existing private directory without replacing it."""
    publish(out, receipt)
    return receipt
