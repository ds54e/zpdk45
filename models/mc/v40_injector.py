# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""External mismatch injection and native effective-configuration verification.

Positions and the spatial length scale are in micrometres. A physical
multiplicity is represented by distinct copy_k values with independent
local draws and the same coordinates. A nonzero wafer gradient requires
wafer_origin_mm, the die origin (x, y) in mm relative to the wafer center.
Missing wafer coordinates raise ValueError. Polarity-free Device instances
with a flat config use the positive sign for spatial threshold shifts.
"""

from env.python_requirement import require_python
require_python()

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import math
from pathlib import Path
import re
import secrets
import struct
import subprocess
from tempfile import TemporaryDirectory
from uuid import UUID

from checks.common import ROOT, single_thread_env
from env.lock import load_lock
from generators.klayout.manifest import executable
from models.fit.junction_geometry import dimensions
from models.mc import local_variation
from models.mc.generate import contracts
from tech.schemas_v40 import _validate_variation, load_schema

MODEL_DIR = ROOT / "models/lib"
DESIGN_UUID = UUID("a3140a10-47a2-4c70-aa55-e0523c437496")
RFF_FEATURES = 32
REL_TOL = 1e-6
DIODE_MODE = 1

# Predictive project values from the Stage 0 probe. Mobility sigmas are
# log-space deviations and threshold sigmas are in volts.
VARIATION_DEFAULTS = {
    "length_um": 10.0,
    "local_delvto_v": 0.012,
    "spatial_delvto_v": 0.004,
    "local_log_mulu0": 0.04,
    "spatial_log_mulu0": 0.015,
}


@dataclass(frozen=True)
class Device:
    design_uuid: UUID
    device_uuid: UUID
    copy_k: int
    x: float
    y: float


def variation_config(config=None):
    """Resolve flat overrides or preserve the kit's discrete device tables and spatial law."""
    explicit = config is not None
    if config is None:
        config = load_schema("variation", ROOT / "tech")
    if not isinstance(config, dict):
        raise ValueError("unexpected variation configuration")
    if config.keys() - VARIATION_DEFAULTS.keys():
        if type(config.get("schema_version")) is not int or config["schema_version"] != 1:
            raise ValueError("unexpected variation configuration")
        derived = ("length_um", "spatial_delvto_v", "wafer_gradient")
        record = {k: v for k, v in config.items() if k not in derived}
        if explicit and record.get("global") != load_schema("variation", ROOT / "tech")["global"]:
            raise ValueError('Global corner shifts are fixed by the shipped static corner library cards '
                             'and cannot be overridden via custom parameters["global"]')
        _validate_variation(record)
        spatial = record["spatial"]
        resolved = dict(length_um=spatial["correlation_length_um"],
                        spatial_delvto_v=spatial["vt_magnitude_sigma_mv"] * 1e-3,
                        wafer_gradient=spatial["wafer_gradient"])
        if any(config[key] != resolved[key] for key in resolved.keys() & config.keys()):
            raise ValueError("variation configuration disagrees with spatial record")
        return record | resolved
    values = VARIATION_DEFAULTS | config
    for key, value in values.items():
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"{key} must be finite and nonnegative")
    if values["length_um"] == 0:
        raise ValueError("length_um must be positive")
    return values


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


def _device_sigmas(mosfets, values, corner):
    gains = local_variation.sensitivity(corner, ROOT)
    tables = {p: local_variation.coefficients(values["local"]["mos"][p+"fet_core"], gains[p])
              for p in ("n", "p")}
    for mos in mosfets:
        _check_dimensions(mos.polarity, mos.width_m, mos.length_m, mos.nf)
        nm = mos.length_m * 1e9
        length = round(nm)
        if length not in tables[mos.polarity] or not math.isclose(nm, length, rel_tol=0, abs_tol=1e-8):
            raise ValueError(f"No MC coefficients for drawn length {nm:g} nm")
        avt, amu, c = tables[mos.polarity][length]
        denominator = math.sqrt(2 * (mos.width_m * 1e6) * (mos.length_m * 1e6))
        yield avt / denominator, amu / denominator, c


def mc_draws(devices, seed, *, corner="tt", config=None, wafer_origin_mm=None):
    """Return one (delvto, mulu0) pair per physical copy, in input order."""
    if type(seed) is not int or not 0 <= seed < 2**64:
        raise ValueError("seed must be an unsigned 64-bit integer")
    placed = tuple(devices)
    values = variation_config(config)
    schema = "schema_version" in values
    if schema and any(not isinstance(mos, Mosfet) for mos in placed):
        raise ValueError("Pass Mosfet instances or an explicit flat config for bare Device instances")
    devices = tuple(mos.device if isinstance(mos, Mosfet) else mos for mos in placed)
    if any(not isinstance(device.design_uuid, UUID) or not isinstance(device.device_uuid, UUID)
           or type(device.copy_k) is not int or not 0 <= device.copy_k < 2**64 for device in devices):
        raise ValueError("expected UUIDs and an unsigned 64-bit copy_k")
    if len({(d.design_uuid, d.device_uuid, d.copy_k) for d in devices}) != len(devices):
        raise ValueError("duplicate design, device and copy tuple")
    by_design = {}
    for index, device in enumerate(devices):
        by_design.setdefault(device.design_uuid, []).append(index)
    r = RFF_FEATURES

    import numpy as np

    xy = np.array([(device.x, device.y) for device in devices], dtype=np.float64).reshape(-1, 2)
    if not np.isfinite(xy).all():
        raise ValueError("coordinates must be finite")
    signs = np.array([-1. if isinstance(mos, Mosfet) and mos.polarity == "p" else 1. for mos in placed])
    if schema:
        local_v, local_mu, c = np.array(list(_device_sigmas(placed, values, corner))).reshape(-1, 3).T
        drift = local_variation.wafer_shift(values["wafer_gradient"], wafer_origin_mm, xy * 1e-3)
    else:
        local_v, local_mu = values["local_delvto_v"], values["local_log_mulu0"]
        c = 0.
        drift = 0.
    # A Gaussian spectrum gives a squared-exponential kernel. Reducing
    # each row independently preserves its binary64 values in larger views.
    local = np.array(list(local_normals(seed, devices)), dtype=np.float64).reshape(-1, 2)
    spatial = np.empty_like(local)
    try:
        with np.errstate(over="raise", invalid="raise"):
            for design, indices in by_design.items():
                words = struct.unpack(">4I", design.bytes)
                rng = np.random.default_rng(np.random.SeedSequence([seed, 0x5035, *words]))
                positions = xy[indices]
                for column in range(2):
                    omega = rng.normal(0, 1. / values["length_um"], size=(r, 2))
                    phase = rng.uniform(0, math.tau, size=r)
                    angles = positions[:, 0, None] * omega[:, 0] + positions[:, 1, None] * omega[:, 1] + phase
                    spatial[indices, column] = math.sqrt(2 / r) * np.cos(angles).sum(axis=1)
            log_mu = local_mu * local[:, 1]
            result = np.column_stack((
                local_v * local[:, 0] - c * log_mu + signs * (values["spatial_delvto_v"] * spatial[:, 0] + drift),
                np.exp(log_mu + values.get("spatial_log_mulu0", 0.) * spatial[:, 1]),
            ))
    except FloatingPointError as error:
        raise ValueError("variation inputs exceed the numerical range") from error
    if not np.isfinite(result).all() or (result[:, 1] <= 0).any():
        raise ValueError("variation inputs exceed the numerical range")
    return result


@dataclass(frozen=True)
class Core:
    cards: str
    offsets: tuple[float, float]
    bounds: dict[str, tuple[float, float]]


@lru_cache(maxsize=5)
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


@dataclass(frozen=True)
class Mosfet:
    """A placed physical copy with D/G/S/B nodes and total SPICE width in metres."""

    device: Device
    polarity: str
    nodes: tuple[str, str, str, str]
    width_m: float
    length_m: float
    nf: int = 1


@lru_cache(maxsize=2)
def geometry_contract(polarity):
    pair, grid = contracts(ROOT)
    return next(contract["parameters"] for contract in pair
                if contract["spice_model"] == f"{polarity}fet_core"), float(grid) * 1e9


def _check_dimensions(polarity, width_m, length_m, nf):
    if polarity not in ("n", "p"):
        raise ValueError("expected n/p polarity")
    params, grid_nm = geometry_contract(polarity)
    if type(nf) is not int or not params["NF"]["min"] <= nf <= params["NF"]["max"]:
        raise ValueError("NF outside the core contract")
    width = width_m / nf
    for key, size in (("W", width), ("L", length_m)):
        nm = size * 1e9
        if (not math.isfinite(nm) or not params[key]["min"] - 1e-8 <= nm <= params[key]["max"] + 1e-8
                or not math.isclose(nm / grid_nm, round(nm / grid_nm), rel_tol=0, abs_tol=1e-6)):
            raise ValueError(f"{key} outside the core dimensions or off grid")


def mos_card(name, polarity, nodes, width_m, length_m, *, nf=1, delvto=0., mulu0=1.):
    """Emit a flat core MOS using the same drawn junctions as the corner wrappers."""
    if polarity not in ("n", "p") or len(nodes) != 4:
        raise ValueError("expected n/p polarity and four MOS terminals")
    if not all(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:\[\]-]*", item)
               for item in (name, *nodes)):
        raise ValueError("invalid SPICE name or MOS node")
    _check_dimensions(polarity, width_m, length_m, nf)
    width = width_m / nf
    if not math.isfinite(delvto) or not math.isfinite(mulu0) or mulu0 <= 0:
        raise ValueError("invalid injected MOS parameters")
    end, shared, lobe = junction_dimensions()
    extra = max(lobe - width, 0)
    odd = nf % 2
    junctions = []
    for terminal, outer, inner in (("s", 2 - odd, nf // 2 - 1 + odd), ("d", odd, nf // 2)):
        depth = outer * end + inner * shared
        fingers = outer + inner
        junctions.extend((f"a{terminal}={depth * width + fingers * lobe * extra:.17g}",
                          f"p{terminal}={2 * (depth + fingers * (width + extra)):.17g}"))
    return (f"M{name} {' '.join(nodes)} {polarity}fet_core w={width_m:.17g} "
            f"l={length_m:.17g} nf={nf} {' '.join(junctions)} "
            f"delvto={delvto:.17g} mulu0={mulu0:.17g}")


@lru_cache(maxsize=1)
def junction_dimensions():
    drawn = dimensions()
    return tuple(float(drawn[key]) for key in ("end", "shared", "lobe"))


def injected_cards(mosfets, seed, *, corner="tt", config=None, wafer_origin_mm=None):
    """Return flat instances keyed by their view-independent physical-copy keys."""
    mosfets = tuple(mosfets)
    core = load_core(corner)
    draws = mc_draws(mosfets, seed, corner=corner, config=config, wafer_origin_mm=wafer_origin_mm)
    result = {}
    for mos, (shift, mobility) in zip(mosfets, draws, strict=True):
        device = mos.device
        key = device.design_uuid, device.device_uuid, device.copy_k
        name = f"mc_{key[0].hex}_{key[1].hex}_{key[2]:x}"
        offset = core.offsets[mos.polarity == "p"]
        result[key] = mos_card(name, mos.polarity, mos.nodes, mos.width_m, mos.length_m,
                               nf=mos.nf, delvto=offset + shift, mulu0=mobility)
    return result


def spice_deck(cards, commands):
    return "\n".join([*cards, ".control", *commands, "quit", ".endc", ".end", ""])


def simulate(binary, work, deck):
    (work / "probe.cir").write_text(deck, encoding="ascii")
    return subprocess.run(
        [binary, "-n", "-Dno_spinit", "-b", "probe.cir"], cwd=work,
        text=True, capture_output=True, timeout=30,
        env=single_thread_env(extra={"LC_ALL": "C", "SPICE_SCRIPTS": str(work),
                                     "SPICE_LIB_DIR": str(work)}),
    )


def pinned_version(binary):
    lock = load_lock(ROOT / "env/tools.lock.json")
    version = next(item["version"] for item in lock if item["name"] == "ngspice")
    result = subprocess.run([binary, "--version"], env=single_thread_env(),
                            capture_output=True, text=True, timeout=30, check=True)
    if not re.search(rf"(?m)^\*\* ngspice-{re.escape(version)}\s*:", result.stdout):
        raise ValueError(f"ngspice {version} required")
    return version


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
    "@mc[delvto]",
)
SAMPLE_MARKER = "zpdk45_mc_sample"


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


def monitor_draws(config, variation=None, *, wafer_origin_mm=None):
    devices = [Device(DESIGN_UUID, UUID(int=i), 0, i * 10.0, 0.0) for i in (1, 2)]
    monitors = [Mosfet(d, p, ("d", "g", "s", "b"), 90e-9, 50e-9)
                for d, p in zip(devices, "np", strict=True)]
    return mc_draws(monitors, config.seed, corner=config.corner, config=variation, wafer_origin_mm=wafer_origin_mm)


def monitor_sources():
    return ["Vn dn nb 0", "Vp dp pb 0", "Vc dc nb 0", "Vone d1 nb 0", "Vfour d4 nb 0"]


def reference_deck(core, config, draws, point):
    """Solve the trusted bias and seeded shifts using literal sources and MOS cards."""
    vdd = config.vdd
    (ndv, nmu), (pdv, pmu) = draws
    return spice_deck(
        ["MC literal reference", ".options wnflag=1", f".temp {config.temp:.17g}", declared_cards(core),
         *monitor_sources(), f"Vdd supply 0 {vdd:.17g}",
         f"Vnb nb 0 {0.75 * vdd:.17g}", f"Vpb pb 0 {0.25 * vdd:.17g}",
         f"Vgn gn 0 {0.65 * vdd:.17g}", f"Vgp gp 0 {0.35 * vdd:.17g}",
         f"Mn dn gn 0 0 nfet_core w=90n l=50n delvto={core.offsets[0] + ndv:.17g} mulu0={nmu:.17g}",
         f"Mp dp gp supply supply pfet_core w=90n l=50n delvto={core.offsets[1] + pdv:.17g} mulu0={pmu:.17g}",
         f"Mc dc gn 0 0 nfet_core w=90n l=50n delvto={point.canary_shift:.17g}"],
        ["set numdgt=17", "op", "print " + " ".join(CURRENTS)],
    )


def monitor_models(core, *, declare_mode=True):
    cards = declared_cards(core) if declare_mode else core.cards
    wrappers = []
    for polarity, offset in zip("np", core.offsets, strict=True):
        wrappers.extend([
            f".subckt probe_{polarity} d g s b shift=0 mobility=1",
            f"Mcore d g s b {polarity}fet_core w=90n l=50n delvto={{{offset:.17g}+shift}} mulu0={{mobility}}",
            f".ends probe_{polarity}",
        ])
    return "\n".join([cards, *wrappers])


def sentinel_deck(work, core, config, points, draws, *, instances=(), circuit=(), fault=""):
    """Build the same sentinel circuit for the control and each injected fault."""
    models = monitor_models(core, declare_mode=fault != "default_mode")
    if fault == "shadow":
        (work / "zpdk45.lib").write_text(
            "\n".join([".lib mc", monitor_models(load_core("tt")), ".endl mc", ""]),
            encoding="ascii")
        models = '.lib "zpdk45.lib" mc'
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
        "MC sentinel", ".options wnflag=1", models,
        ".param probe_stamp=0", '.inc "params.inc"',
        f".temp {temp:.17g}", ".param marker=0", f"Vdd supply 0 {vdd:.17g}",
        "Vtag tag 0 0", "Btemp temperature 0 V=temper", "Bstamp param_echo 0 V={probe_stamp}",
        "Enb nb 0 supply 0 0.75", "Epb pb 0 supply 0 0.25",
        "Egn gn 0 supply 0 0.65", "Egp gp 0 supply 0 0.35",
        *monitor_sources(), *(monitors[p] for p in order),
        "Mc dc gn 0 0 nfet_core w=90n l=50n delvto={marker}",
        f"Mone d1 gn 0 0 nfet_core w={width} l={length} m=1",
        "Mfour d4 gn 0 0 nfet_core w=90n l=50n" + multiplier,
        *instances, *circuit,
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
    if not tags or tags != [point.tag for point in points] or printed_tags != len(tags):
        raise Rejection("sweep_echo", f"unexpected sweep tags {tags}")
    if not all(re.search(rf"(?m)^\s*\d+\s+: x{p}\s+.*\bprobe_{p}\b", run.stdout) for p in "np"):
        raise Rejection("wrapper_bypass", "expected both corner wrapper instances in the loaded deck")
    for p in "np":
        declarations = re.findall(rf"(?m)^\s*\d+\s+: \.model {p}fet_core\.1\s+([^\n]+)", run.stdout)
        if len(declarations) != 1 or re.findall(r"\bdiomod\s*=\s*(\S+)", declarations[0]) != [str(DIODE_MODE)]:
            resolved = rows[0][f"@{p}fet_core.1[diomod]"]
            raise Rejection("model_declaration",
                            f"{p}MOS omitted or changed the explicit BSIM4 diomod (resolved: {resolved:.17g})")
    for row, point, (expected_n, expected_p, expected_canary) in zip(rows, points, references, strict=True):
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
        if check_canary and (not math.isclose(row["@mc[delvto]"], point.canary_shift, rel_tol=1e-14)
                             or expected_canary == 0
                             or abs(row["i(vc)"] - expected_canary) > REL_TOL * abs(expected_canary)):
            raise Rejection("poison_canary", "canary shift or current differs from the per-run reference")
    return rows


def reference_currents(binary, work, core, config, points, draws):
    references = []
    for point in points:
        run = simulate(binary, work, reference_deck(core, config, draws, point))
        check_diagnostics(run)
        references.append(read_values(run.stdout, CURRENTS))
    return references


SENTINEL_ELEMENTS = {
    "vdd", "vtag", "btemp", "bstamp", "enb", "epb", "egn", "egp",
    "vn", "vp", "vc", "vone", "vfour", "mc", "mone", "mfour", "xn", "xp",
}
_CIRCUIT_NODE_COUNTS = dict.fromkeys("rclvibd", 2) | dict.fromkeys("meg", 4)
_CARD_TOKEN = re.compile(r"[^\s,()=]+")
_ELECTRICAL_REFERENCE = re.compile(r"\b([vi])\s*\(\s*([^\s,()]+)\s*(?:,\s*([^\s,()]+)\s*)?\)")
_SENTINEL_PARAMETER = re.compile(
    r"(?<![\w.:])(?:marker|probe_stamp|probe_ndv|probe_nmu|probe_pdv|probe_pmu)(?![\w.:\[])"
)
_EXPRESSION_DELIMITERS = str.maketrans("'{}", "   ")


def _without_card_comment(line):
    """Scan inline comments without treating text inside quotes as a comment."""
    quote = ""
    for index, char in enumerate(line):
        if quote:
            if char == quote and line[index - 1] != "\\":
                quote = ""
        elif char in "'\"":
            quote = char
        elif line.startswith("//", index) or (char == "$" and index > 0 and line[index - 1] in " \t,"):
            return line[:index]
    return line


def _check_circuit_card(line, reserved):
    if ";" in line or re.search(r"[^\x20-\x7e\t]", line):
        raise ValueError("bias and loads must be flat SPICE element cards")
    line = line.strip().lower()
    if not line or line.startswith(("*", "$", "//")):
        return
    line = _without_card_comment(line).replace('"', ' ')
    tokens = list(_CARD_TOKEN.finditer(line))
    if not tokens or tokens[0].start() != 0:
        raise ValueError("bias and loads must be flat SPICE element cards")
    name = tokens[0][0]
    kind = name[0]
    if kind not in _CIRCUIT_NODE_COUNTS and kind != "x":
        raise ValueError("bias and loads must be flat SPICE element cards")
    if name in SENTINEL_ELEMENTS:
        raise ValueError(f"circuit uses a reserved sentinel element: {name}")
    if kind == "x":
        # ngspice blanks "params:" on an X card even when it is glued to the next field.
        line = line.replace("params:", " " * 7)
    if _SENTINEL_PARAMETER.search(line):
        raise ValueError("circuit uses a reserved sentinel parameter")
    if re.search(r"\b(?:agauss|gauss|aunif|unif|sgauss|sunif)\s*\(", line):
        raise ValueError("SPICE random functions are incompatible with deterministic injection")

    fields = [token[0] for token in tokens[1:]]
    if kind == "x":
        # The last positional token is the subcircuit name.
        params = re.search(r"[\s,()]+[^\s,()=]+\s*=", line)
        positional_end = params.start() if params else len(line)
        nodes = _CARD_TOKEN.findall(line[:positional_end])[1:-1]
    else:
        nodes = fields[:_CIRCUIT_NODE_COUNTS[kind]]
        if kind in "eg" and len(fields) > 2:
            keyword = "vcvs" if kind == "e" else "vccs"
            control = line[tokens[3].start():]
            poly = re.match(r"poly(?:\s*\(\s*(\d+)\s*\)|[\s,]+(\d+)(?=[\s,()]|$))", control)
            if poly:
                nodes = fields[:2] + fields[4:4 + 2 * int(poly[1] or poly[2])]
            elif fields[2] == keyword:
                nodes = fields[:2] + fields[3:5]
            nodes += [f[4:] for f in fields if f.startswith(keyword)]
        nodes += re.findall(r"[^\s,()=][^\s,)=]*", line)[1:1 + _CIRCUIT_NODE_COUNTS[kind]]
    if reserved.intersection(nodes):
        raise ValueError("circuit uses a reserved sentinel node")

    # ngspice also evaluates expressions enclosed in quotes or braces.
    expression = line[tokens[0].end():].translate(_EXPRESSION_DELIMITERS)
    # Colons in conditional expressions separate values. Colons in v()/i() names do not.
    conditional = _ELECTRICAL_REFERENCE.sub(" ", expression).partition("?")[2]
    if _SENTINEL_PARAMETER.search(conditional.replace(":", " ")):
        raise ValueError("circuit uses a reserved sentinel parameter")
    for ref, first, second in _ELECTRICAL_REFERENCE.findall(expression):
        if ref == "v" and (first in reserved or second in reserved):
            raise ValueError("circuit uses a reserved sentinel node")
        if ref == "i" and first in SENTINEL_ELEMENTS:
            raise ValueError(f"circuit uses a reserved sentinel element: {first}")


def run_injected(mosfets, config, *, variation=None, circuit=(), binary=None, work_root=None, wafer_origin_mm=None):
    """Emit and verify a seeded deck, returning the deck and measured sentinel rows.

    The circuit supplies bias and loads as flat element cards. Use distinct
    node names from the sentinel (tag, supply, temperature, param_echo, nb,
    pb, gn, gp, dn, dp, dc, d1, d4). Keep expression references to
    nodes and elements in the user circuit and avoid sentinel parameters.
    The returned deck is self-contained.
    """
    if not (-40 <= config.temp <= 125 and .9 <= config.vdd <= 1.1):
        raise ValueError("configuration temperature or VDD outside the core range")
    circuit = tuple(circuit)
    reserved = {"tag", "supply", "temperature", "param_echo", "nb", "pb", "gn", "gp",
                "dn", "dp", "dc", "d1", "d4"}
    for line in circuit:
        _check_circuit_card(line, reserved)
    mosfets = tuple(mosfets)
    if any(node.lower() in reserved for mos in mosfets for node in mos.nodes):
        raise ValueError("circuit uses a reserved sentinel node")
    core = load_core(config.corner)
    instances = injected_cards(mosfets, config.seed, corner=config.corner, config=variation, wafer_origin_mm=wafer_origin_mm)
    draws = monitor_draws(config, variation, wafer_origin_mm=wafer_origin_mm)
    points = sweep_points(secrets.randbits(24))
    binary = Path(binary or executable("ngspice")).absolute()
    pinned_version(binary)
    root = Path(work_root or ROOT / "build").resolve()
    root.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(prefix="mc-", dir=root) as scratch:
        work = Path(scratch)
        references = reference_currents(binary, work, core, config, points, draws)
        deck = sentinel_deck(work, core, config, points, draws, instances=instances.values(),
                             circuit=circuit)
        # Inline the stamped parameters so this deck can be run on its own.
        deck = deck.replace('.inc "params.inc"', (work / "params.inc").read_text().rstrip())
        rows = verify_sentinel(simulate(binary, work, deck), core, config, points, references)
    return deck, rows


def failopen12(binary, work, seed):
    """Run the canonical verifier against the twelve live fail-open vectors."""
    pinned_version(binary)
    config = Configuration(seed)
    core = load_core(config.corner)
    # Place the diagnostic die origin at the wafer center.
    draws = monitor_draws(config, wafer_origin_mm=(0., 0.))
    nonce = secrets.randbits(24)
    points = sweep_points(nonce)
    reference_work = work / "reference"
    reference_work.mkdir()
    references = reference_currents(binary, reference_work, core, config, points, draws)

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


