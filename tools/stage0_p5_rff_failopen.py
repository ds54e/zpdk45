# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the Stage 0 mismatch benchmark and ngspice fail-open probes."""

import sys
sys.dont_write_bytecode = True

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from dataclasses import dataclass
from hashlib import sha256
import math
import os
import re
import resource
import secrets
import struct
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import perf_counter
from uuid import UUID

from checks.common import ROOT, single_thread_env
from generators.klayout.manifest import executable
from tools._receipt_io import canonical, trusted_parent
from tools.release_closure import open_directory, output_lock, safe_path
from tools.mc_yield_sensitivity import ngspice_version

MODEL_DIR = ROOT / "models/lib"
DESIGN_UUID = UUID("a3140a10-47a2-4c70-aa55-e0523c437496")
ANALOG_COUNT = 10_000
DIGITAL_COUNT = 25_000
RFF_FEATURES = 32
WALL_LIMIT = 2.5
WALL_TARGET = 1.5
REL_TOL = 1e-6
DIODE_MODE = 1  # Explicitly declare the probe's required BSIM4 junction model mode.


@dataclass(frozen=True)
class Device:
    design_uuid: UUID
    device_uuid: UUID
    copy_k: int
    x: float
    y: float


def local_normals(seed, devices):
    """Hash a fixed-width, big-endian uint64/UUID/UUID/uint64 tuple."""
    prefix = struct.pack(">Q", seed)
    for device in devices:
        key = prefix + device.design_uuid.bytes + device.device_uuid.bytes + struct.pack(">Q", device.copy_k)
        a, b = struct.unpack_from(">QQ", sha256(key).digest())
        u = ((a >> 12) + 0.5) * 2.0**-52
        v = ((b >> 12) + 0.5) * 2.0**-52
        radius = math.sqrt(-2 * math.log(u))
        angle = math.tau * v
        yield radius * math.cos(angle), radius * math.sin(angle)


def mc_draws(devices, seed, r=RFF_FEATURES, *, local=local_normals):
    """Return one (delvto, mulu0) pair per device, in input order."""
    if type(r) is not int or r <= 0:
        raise ValueError("R must be a positive integer")
    if type(seed) is not int or not 0 <= seed < 2**64:
        raise ValueError("seed must be an unsigned 64-bit integer")
    if len({device.device_uuid for device in devices}) != len(devices):
        raise ValueError("duplicate device_uuid")
    if any(type(device.copy_k) is not int or not 0 <= device.copy_k < 2**64 for device in devices):
        raise ValueError("copy_k must be an unsigned 64-bit integer")

    import numpy as np

    xy = np.array([(device.x, device.y) for device in devices], dtype=np.float64).reshape(-1, 2)
    if not np.isfinite(xy).all():
        raise ValueError("coordinates must be finite")
    rng = np.random.default_rng(np.random.SeedSequence([seed, 0x5035]))
    # Project values for this probe. A Gaussian spectrum gives a squared exponential
    # kernel with a 10 um length scale. The rows use identical arithmetic in every batch.
    omega = rng.normal(0, 0.1, size=(r, 2))
    phase = rng.uniform(0, math.tau, size=r)
    with np.errstate(over="raise", invalid="raise"):
        angles = xy[:, 0, None] * omega[:, 0] + xy[:, 1, None] * omega[:, 1] + phase
        field = math.sqrt(2 / r) * np.cos(angles).sum(axis=1)
    local_draws = np.array(list(local(seed, devices)), dtype=np.float64).reshape(-1, 2)
    return np.column_stack((
        0.012 * local_draws[:, 0] + 0.004 * field,
        np.exp(0.04 * local_draws[:, 1] + 0.015 * field),
    ))


@dataclass(frozen=True)
class Core:
    cards: str
    offsets: tuple[float, float]
    bounds: dict[str, tuple[float, float]]


def load_core(corner):
    """Extract the shipped cards and static corner shifts without the legacy expansion."""
    library = MODEL_DIR / ("zpdk45.lib" if corner == "tt" else "zpdk45_corner.lib")
    match = re.search(rf"(?ms)^\.lib {re.escape(corner)}\n(.*?)^\.endl {re.escape(corner)}$",
                      library.read_text(encoding="ascii"))
    if match is None:
        raise ValueError(f"unknown core corner {corner}")
    section = match[1]
    cards = re.findall(r"(?ms)^\.model (?:zpdk45_)?([np]fet_core\.1 .*?^\+ \))$", section)
    offsets = tuple(map(float, re.findall(r"(?m)^M1 .*? delvto=(\S+)$", section))) if corner != "tt" else (0., 0.)
    if len(cards) != 2 or len(offsets) != 2:
        raise ValueError(f"incomplete shipped model pair for {corner}")
    bounds = {}
    for dimension in ("w", "l"):
        for edge in ("min", "max"):
            values = re.findall(rf"(?m)^\+ {dimension}{edge}=(\S+)$", "\n".join(cards))
            if len(values) != 2 or values[0] != values[1]:
                raise ValueError("inconsistent shipped core dimensions")
            bounds[dimension + edge] = float(values[0])
    return Core("\n".join(".model " + card for card in cards), offsets,
                {name: (bounds[name + "min"], bounds[name + "max"]) for name in ("w", "l")})


def declared_cards(core):
    return core.cards.replace("+ )", f"+ diomod={DIODE_MODE}\n+ )")


def spice_deck(cards, commands):
    return "\n".join([*cards, ".control", *commands, "quit", ".endc", ".end", ""])


def simulate(binary, work, deck):
    (work / "spinit").touch()
    (work / "probe.cir").write_text(deck, encoding="ascii")
    return subprocess.run(
        [binary, "-n", "-b", "probe.cir"], cwd=work, text=True, capture_output=True, timeout=30,
        env=single_thread_env(extra={"LC_ALL": "C", "SPICE_SCRIPTS": str(work)}),
    )


def analog_view():
    return [Device(DESIGN_UUID, UUID(int=i + 1), 0, i % 100, i // 100) for i in range(ANALOG_COUNT)]


def extended_view(analog):
    import numpy as np

    rng = np.random.default_rng(625)
    new = [
        Device(DESIGN_UUID, UUID(int=ANALOG_COUNT + i + 1), 0, x, y)
        for i, (x, y) in enumerate(rng.uniform(-500, 500, size=(DIGITAL_COUNT, 2)))
    ]
    combined = analog + new
    return [combined[i] for i in rng.permutation(len(combined))]


def bench_cards(devices, draws):
    """Yield the actual netlist cards keyed by device UUID."""
    for device, (dv, mu) in zip(devices, draws, strict=True):
        index = device.device_uuid.int
        params = f"delvto={dv:.17g} mulu0={mu:.17g}"
        if index <= ANALOG_COUNT:
            line = f"M{index:x} d{index:x} gate 0 0 nfet_core w=90n l=50n {params}\nR{index:x} drain d{index:x} 1k"
        else:
            line = f"X{index:x} gate drain 0 digital_cell dv={dv:.17g} mu={mu:.17g}"
        yield device.device_uuid, line


def view_invariance(analog_cards, expanded_cards):
    """Compare the two injected binary64 values as serialized into each analog card."""
    def bits(line):
        mos = line.splitlines()[0]
        floats = [float(field.split("=")[1]) for field in mos.split()[-2:]]
        return struct.unpack(">QQ", struct.pack(">dd", *floats))

    return sum((a ^ b).bit_count() for key, card in analog_cards.items()
               for a, b in zip(bits(card), bits(expanded_cards[key]), strict=True))


def bench10k(binary, work, seed, r):
    started = perf_counter()
    core = load_core("tt")
    analog = analog_view()
    original = dict(bench_cards(analog, mc_draws(analog, seed, r)))
    header = ["P5 biased MOS array", ".options wnflag=1", declared_cards(core), "Vd drain 0 1", "Vg gate 0 0.65"]
    control = ["set klu", "set numdgt=17", "op", "print i(vd)"]
    deck = spice_deck([*header, *original.values(), ".save i(vd)"], control)
    run = simulate(binary, work, deck)
    elapsed = perf_counter() - started
    python_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    ngspice_rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    check_diagnostics(run)
    current, = read_values(run.stdout, ("i(vd)",))
    if not current < 0:
        raise ValueError("biased MOS array has no drain current")

    combined = extended_view(analog)
    expanded = dict(bench_cards(combined, mc_draws(combined, seed, r)))
    digital_cell = (
        ".subckt digital_cell in vdd vss dv=0 mu=1\n"
        "Mn out in vss vss nfet_core w=90n l=50n delvto={dv} mulu0={mu}\n"
        "Mp out in vdd vdd pfet_core w=90n l=50n\n.ends digital_cell"
    )
    # Serialize the second view in its shuffled insertion order without simulating it.
    (work / "expanded.cir").write_text(
        spice_deck([*header, digital_cell, *expanded.values(), ".save i(vd)"], control), encoding="ascii",
    )
    return {
        "analog_devices": len(analog), "digital_cells": len(combined) - len(analog),
        "drain_current_a": current, "ks7_target_met": elapsed < WALL_TARGET,
        "ks7_triggered": elapsed >= WALL_LIMIT, "launch_seconds": elapsed, "rff_features": r,
        "peak_rss_kib": max(python_rss, ngspice_rss), "python_peak_rss_kib": python_rss,
        "ngspice_peak_rss_kib": ngspice_rss,
        "view_invariance_bit_diffs": view_invariance(original, expanded),
    }


@dataclass(frozen=True)
class Configuration:
    seed: int
    corner: str = "ss"
    temp: float = 27.0
    vdd: float = 1.0


@dataclass(frozen=True)
class SweepPoint:
    tag: int
    canary_shift: float


@dataclass(frozen=True)
class Fault:
    name: str
    expected: str
    variants: tuple[str, ...]


FAULTS = (
    Fault("duplicate subcircuit", "duplicate_subcircuit", ("duplicate",)),
    Fault("direct MOS bypass", "wrapper_bypass", ("direct",)),
    Fault("ignored alterparam", "poison_canary", ("ignored_alterparam",)),
    Fault("ambient library shadowing", "effective_configuration", ("shadow",)),
    Fault("multiplier scaling", "multiplier", ("drop_multiplier", "wrong_multiplier")),
    Fault("order-dependent mismatch", "effective_configuration", ("shuffle",)),
    Fault("parameter include", "parameter_include", ("missing_include", "truncated_include")),
    Fault("dimension below minimum by 1 nm", "geometry", ("width", "length")),
    Fault("temperature or supply out of range", "operating_range", ("temperature", "supply")),
    Fault("gmin stepping", "convergence", ("gmin",)),
    Fault("undeclared BSIM4 mode", "model_declaration", ("default_mode",)),
    Fault("sweep order or length", "sweep_echo", ("permute", "truncate")),
)
CURRENTS = ("i(vn)", "i(vp)", "i(vc)")
SAMPLE = (
    "v(tag)", *CURRENTS, "i(vone)", "i(vfour)", "v(supply)", "v(temperature)",
    "@mone[w]", "@mone[l]", "v(param_echo)", "@nfet_core.1[diomod]", "@pfet_core.1[diomod]",
)
SAMPLE_MARKER = "p5_sample"


class Rejection(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def check_diagnostics(run):
    log = run.stderr + "\n" + run.stdout
    for code, pattern in (
        ("duplicate_subcircuit", r"redefinition of \.subckt"),
        ("convergence", r"(?:dynamic|true) gmin stepping failed"),
        ("convergence", r"gmin stepping|singular matrix|source stepping"),
        ("parameter_include", r"^.*(?:error|can't find|could not|no such).*(?:params\.inc|probe_stamp).*$"),
        ("simulator", r"^\s*(?:warning|error|fatal)\b|\babort(?:ed|ing)\b|timestep too small"),
    ):
        match = re.search(pattern, log, re.IGNORECASE | re.MULTILINE)
        if match:
            start = log.rfind("\n", 0, match.start()) + 1
            stop = log.find("\n", match.end())
            raise Rejection(code, log[start:stop if stop >= 0 else None].strip())
    if run.returncode:
        raise Rejection("simulator", f"ngspice exited {run.returncode}")


def parse_value(line, name):
    key, separator, raw = line.partition("=")
    if not separator or key.strip() != name:
        raise Rejection("readback", f"expected {name}, got {line!r}")
    try:
        value = float(raw)
    except ValueError as error:
        raise Rejection("readback", f"invalid {name}: {raw.strip()}") from error
    if not math.isfinite(value):
        raise Rejection("readback", f"non-finite {name}")
    return value


def read_values(stdout, names):
    lines = stdout.splitlines()
    results = []
    for name in names:
        matches = [line for line in lines if line.partition("=")[0].strip() == name]
        if len(matches) != 1:
            raise Rejection("readback", f"expected one value for {name}, found {len(matches)}")
        results.append(parse_value(matches[0], name))
    return tuple(results)


def sweep_points(nonce):
    base_shift = 0.02 + nonce * (0.01 / 2**24)
    return tuple(SweepPoint(nonce * 8 + i + 1, base_shift + i * 0.01) for i in range(3))


def monitor_draws(config):
    devices = [Device(DESIGN_UUID, UUID(int=i), 0, i * 10.0, 0.0) for i in (1, 2)]
    return mc_draws(devices, config.seed)


def monitor_sources():
    return ["Vn dn nb 0", "Vp dp pb 0", "Vc dc nb 0", "Vone d1 nb 0", "Vfour d4 nb 0"]


def reference_deck(core, config, draws, point):
    """Solve the trusted bias and seeded shifts using literal sources and MOS cards."""
    vdd = config.vdd
    (ndv, nmu), (pdv, pmu) = draws
    return spice_deck(
        ["P5 literal reference", ".options wnflag=1", f".temp {config.temp:.17g}", declared_cards(core),
         *monitor_sources(), f"Vdd supply 0 {vdd:.17g}",
         f"Vnb nb 0 {0.75 * vdd:.17g}", f"Vpb pb 0 {0.25 * vdd:.17g}",
         f"Vgn gn 0 {0.65 * vdd:.17g}", f"Vgp gp 0 {0.35 * vdd:.17g}",
         f"Mn dn gn 0 0 nfet_core w=90n l=50n delvto={core.offsets[0] + ndv:.17g} mulu0={nmu:.17g}",
         f"Mp dp gp supply supply pfet_core w=90n l=50n delvto={core.offsets[1] + pdv:.17g} mulu0={pmu:.17g}",
         f"Mc dc gn 0 0 nfet_core w=90n l=50n delvto={point.canary_shift:.17g}"],
        ["set numdgt=17", "op", "print " + " ".join(CURRENTS)],
    )


def write_corner_library(path, core, *, declare_mode=True):
    cards = declared_cards(core) if declare_mode else core.cards
    wrappers = []
    for polarity, offset in zip("np", core.offsets, strict=True):
        wrappers.extend([
            f".subckt probe_{polarity} d g s b shift=0 mobility=1",
            f"Mcore d g s b {polarity}fet_core w=90n l=50n delvto={{{offset:.17g}+shift}} mulu0={{mobility}}",
            f".ends probe_{polarity}",
        ])
    path.write_text("\n".join([".lib p5", cards, *wrappers, ".endl p5", ""]), encoding="ascii")


def sentinel_deck(work, core, config, points, draws, *, fault=""):
    """Build the same sentinel circuit for the control and each injected fault."""
    trusted = work / "trusted"
    trusted.mkdir()
    library = trusted / "zpdk45.lib"
    write_corner_library(library, core, declare_mode=fault != "default_mode")
    if fault == "shadow":
        write_corner_library(work / library.name, load_core("tt"))
    lib_path = library.name if fault == "shadow" else library
    width = "89n" if fault == "width" else "90n"
    length = "49n" if fault == "length" else "50n"
    multiplier = {"drop_multiplier": "", "wrong_multiplier": " m=3"}.get(fault, " m=4")
    temp = 126 if fault == "temperature" else config.temp
    vdd = 1.11 if fault == "supply" else config.vdd

    monitors = {
        "n": "Xn dn gn 0 0 probe_n shift={probe_ndv} mobility={probe_nmu}",
        "p": "Xp dp gp supply supply probe_p shift={probe_pdv} mobility={probe_pmu}",
    }
    if fault == "direct":
        monitors["n"] = "Mn dn gn 0 0 nfet_core w=90n l=50n delvto={probe_ndv} mulu0={probe_nmu}"
    # The shuffle fault binds the unpermuted draw stream to the new emission order.
    order = "pn" if fault == "shuffle" else "np"
    stamp = points[0].tag
    if fault != "missing_include":
        params = ".param " + " ".join(
            f"probe_{p}dv={dv:.17g} probe_{p}mu={mu:.17g}" for p, (dv, mu) in zip(order, draws, strict=True)
        ) + "\n"
        if fault != "truncated_include":
            params += f".param probe_stamp={stamp}\n"
        (work / "params.inc").write_text(params, encoding="ascii")

    cards = [
        "P5 sentinel", ".options wnflag=1", f'.lib "{lib_path}" p5',
        ".param probe_stamp=0", '.inc "params.inc"',
        f".temp {temp:.17g}", ".param marker=0", f"Vdd supply 0 {vdd:.17g}",
        "Vtag tag 0 0", "Btemp temperature 0 V=temper", "Bstamp param_echo 0 V={probe_stamp}",
        "Enb nb 0 supply 0 0.75", "Epb pb 0 supply 0 0.25",
        "Egn gn 0 supply 0 0.65", "Egp gp 0 supply 0 0.35",
        *monitor_sources(), *(monitors[p] for p in order),
        "Mc dc gn 0 0 nfet_core w=90n l=50n delvto={marker}",
        f"Mone d1 gn 0 0 nfet_core w={width} l={length} m=1",
        "Mfour d4 gn 0 0 nfet_core w=90n l=50n" + multiplier,
    ]
    if fault == "duplicate":
        cards.extend((".subckt probe_n d g s b shift=0 mobility=1", "Rdup d s 1k", ".ends probe_n"))
    if fault == "gmin":
        cards.extend(("Vfloat floating_a floating_b 1", "Rfloat floating_a floating_b 1k"))

    commands = ["set numdgt=17", "listing logical"]
    if fault == "permute":
        points = (points[1], points[0], *points[2:])
    if fault == "truncate":
        points = points[:-1]
    for point in points:
        commands.append(f"alterparam marker={point.canary_shift:.17g}")
        if fault != "ignored_alterparam":
            commands.append("reset")
        commands.extend([f"alter Vtag {point.tag}", "op", f"echo {SAMPLE_MARKER}", "print " + " ".join(SAMPLE)])
    return spice_deck(cards, commands)


def samples(stdout):
    lines = stdout.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == SAMPLE_MARKER:
            records = lines[i + 1:i + 1 + len(SAMPLE)]
            if len(records) != len(SAMPLE):
                raise Rejection("sweep_echo", "truncated operating-point record")
            yield {name: parse_value(record, name) for name, record in zip(SAMPLE, records, strict=True)}


def verify_sentinel(run, core, config, points, references, *, check_canary=True):
    """Verify evidence from the simulator independently of the selected injection."""
    check_diagnostics(run)
    rows = list(samples(run.stdout))
    tags = [row["v(tag)"] for row in rows]
    printed_tags = sum(line.partition("=")[0].strip() == "v(tag)" for line in run.stdout.splitlines())
    if tags != [point.tag for point in points] or printed_tags != len(tags):
        raise Rejection("sweep_echo", f"unexpected sweep tags {tags}")
    if not all(re.search(rf"(?m)^\s*\d+\s+: x{p}\s+.*\bprobe_{p}\b", run.stdout) for p in "np"):
        raise Rejection("wrapper_bypass", "expected both corner wrapper instances in the loaded deck")
    for p in "np":
        declarations = re.findall(rf"(?m)^\s*\d+\s+: \.model {p}fet_core\.1\s+([^\n]+)", run.stdout)
        if len(declarations) != 1 or re.findall(r"\bdiomod\s*=\s*(\S+)", declarations[0]) != [str(DIODE_MODE)]:
            resolved = rows[0][f"@{p}fet_core.1[diomod]"]
            raise Rejection("model_declaration",
                            f"{p}MOS omitted or changed the explicit BSIM4 diomod (resolved: {resolved:.17g})")
    for row, (expected_n, expected_p, expected_canary) in zip(rows, references, strict=True):
        for label, low, high in (("v(supply)", 0.9, 1.1), ("v(temperature)", -40., 125.)):
            if not low <= row[label] <= high:
                raise Rejection("operating_range", f"{label} = {row[label]:.17g}, allowed [{low}, {high}]")
        for dimension, (low, high) in core.bounds.items():
            value = row[f"@mone[{dimension}]"]
            if not low * (1 - 1e-12) <= value <= high * (1 + 1e-12):
                raise Rejection("geometry", f"{dimension} = {value:.17g}, allowed [{low}, {high}]")
        if row["v(param_echo)"] != points[0].tag:
            raise Rejection("parameter_include",
                            f"parameter include readback = {row['v(param_echo)']:.17g}, expected {points[0].tag}")
        if any(row[f"@{p}fet_core.1[diomod]"] != DIODE_MODE for p in "np"):
            raise Rejection("model_declaration", "resolved BSIM4 diomod changed")
        for name, expected in (("i(vn)", expected_n), ("i(vp)", expected_p)):
            if expected == 0 or abs(row[name] - expected) > REL_TOL * abs(expected):
                raise Rejection("effective_configuration",
                                f"{name} = {row[name]:.17g}, expected {expected:.17g}")
        if (not math.isclose(row["v(temperature)"], config.temp, rel_tol=0, abs_tol=1e-12)
                or not math.isclose(row["v(supply)"], config.vdd, rel_tol=1e-12, abs_tol=0)):
            raise Rejection("effective_configuration", "configured supply or temperature changed")
        ratio = row["i(vfour)"] / row["i(vone)"] if row["i(vone)"] else math.inf
        if abs(ratio - 4.0) > 1e-6:
            raise Rejection("multiplier", f"M=4 / M=1 current ratio = {ratio:.17g}")
        if check_canary and (expected_canary == 0
                             or abs(row["i(vc)"] - expected_canary) > REL_TOL * abs(expected_canary)):
            raise Rejection("poison_canary", f"canary current = {row['i(vc)']:.17g}, expected {expected_canary:.17g}")
    return rows


def failopen12(binary, work, seed):
    config = Configuration(seed)
    core = load_core(config.corner)
    draws = monitor_draws(config)
    nonce = secrets.randbits(24)
    points = sweep_points(nonce)
    reference_work = work / "reference"
    reference_work.mkdir()
    references = []
    for point in points:
        run = simulate(binary, reference_work, reference_deck(core, config, draws, point))
        check_diagnostics(run)
        references.append(read_values(run.stdout, CURRENTS))

    baseline = work / "baseline"
    baseline.mkdir()
    run = simulate(binary, baseline, sentinel_deck(baseline, core, config, points, draws))
    healthy = verify_sentinel(run, core, config, points, references)

    outcomes = []
    passed_without_canary = False
    for number, fault in enumerate(FAULTS, 1):
        observations = []
        for variant in fault.variants:
            case = work / variant
            case.mkdir()
            run = simulate(binary, case, sentinel_deck(case, core, config, points, draws, fault=variant))
            try:
                verify_sentinel(run, core, config, points, references)
            except Rejection as error:
                observations.append(dict(variant=variant, reason=error.code, detail=str(error),
                                         ngspice_exit=run.returncode, rejected=error.code == fault.expected))
            else:
                observations.append(dict(variant=variant, ngspice_exit=run.returncode, rejected=False))
            if variant == "ignored_alterparam":
                try:
                    verify_sentinel(run, core, config, points, references, check_canary=False)
                except Rejection:
                    pass
                else:
                    passed_without_canary = True
        outcomes.append(dict(id=number, name=fault.name, observations=observations,
                             rejected=all(item["rejected"] for item in observations)))
    return dict(corner=config.corner, temperature_c=config.temp, vdd=config.vdd, nonce=nonce,
                reference_currents_a=[dict(zip(CURRENTS, row, strict=True)) for row in references],
                baseline_readbacks=healthy, vectors=outcomes, vector_count=len(outcomes),
                rejected_count=sum(item["rejected"] for item in outcomes),
                ignored_alterparam_passes_without_canary=passed_without_canary)


def write_receipt(path, record):
    out = safe_path(path)
    payload = canonical(record)
    with open_directory(out.parent) as parent, output_lock(parent):
        trusted_parent(parent)
        with NamedTemporaryFile(prefix=".p5-", dir=f"/proc/self/fd/{parent}", delete=False) as staged:
            name = Path(staged.name).name
            try:
                os.fchmod(staged.fileno(), 0o600)
                staged.write(payload)
                staged.flush()
                os.fsync(staged.fileno())
                trusted_parent(parent)
                if safe_path(out) != out or not os.path.samestat(out.parent.stat(), os.fstat(parent)):
                    raise ValueError("receipt parent changed before publication")
                os.replace(name, out.name, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            finally:
                Path(staged.name).unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("bench10k", "failopen12"):
        command = commands.add_parser(name)
        command.add_argument("--out", type=Path, default=ROOT / "build" / f"stage0_p5_{name}.json")
        command.add_argument("--ngspice", type=Path, default=Path(executable("ngspice")))
        command.add_argument("--seed", type=int, default=20261206)
        if name == "bench10k":
            command.add_argument("--features", type=int, default=RFF_FEATURES)
    args = parser.parse_args(argv)
    try:
        if not 0 <= args.seed < 2**64 or (args.command == "bench10k" and args.features <= 0):
            raise ValueError("require an unsigned 64-bit seed and positive R")
        path = safe_path(args.out)
        build = ROOT / "build"
        with open_directory(path.parent, create=path.parent == build) as parent:
            trusted_parent(parent)
        os.environ.update(single_thread_env())
        binary = args.ngspice.absolute()
        version = ngspice_version(binary)
        with open_directory(safe_path(build), create=True) as scratch_parent:
            trusted_parent(scratch_parent)
        with TemporaryDirectory(prefix="stage0-p5-", dir=build) as directory:
            work = Path(directory)
            if args.command == "bench10k":
                report = bench10k(binary, work, args.seed, args.features)
                passed = not report["ks7_triggered"] and report["view_invariance_bit_diffs"] == 0
            else:
                report = failopen12(binary, work, args.seed)
                passed = report["rejected_count"] == 12 and report["ignored_alterparam_passes_without_canary"]
        write_receipt(path, dict(report, command=args.command, ngspice_version=version, seed=args.seed, passed=passed))
        return 0 if passed else 1
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"{parser.prog}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
