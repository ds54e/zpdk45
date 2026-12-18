# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run transistor victims, supply-dependent digital logic and PWL aggressors."""

from env.python_requirement import require_python
require_python()

from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from checks.common import ROOT
from generators.cosim.pwl import CHARGE_TOLERANCE, ChargePacket, current_source, integral
from generators.klayout.manifest import executable
from models.mc.v40_injector import check_diagnostics, pinned_version, simulate, spice_deck

CM_NAMES = ("analog.cm", "digital.cm", "spice2poly.cm", "xtradev.cm", "xtraevt.cm")
BACKENDS = ("bsource_ks1", "xspice")
CORNERS = ("tt", "ss", "ff")
NODE = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:\[\]-]*")
# Circuit fragments are data cards. Only the runner writes the control
# section, startup commands and the XSPICE loader.
DIRECTIVES = {".model", ".subckt", ".ends", ".ic", ".nodeset", ".param", ".options", ".temp"}


def _is_real_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True)
class Circuit:
    """Netlist fragments shared by both modes and tier-specific substitutions.

    The common fragment supplies models, stimuli and vdd_local. The victim
    is transistor-level in both modes. Probe nodes are the digital output,
    local rail, victim output, the victim's disturbed input and the input
    stimulus before coupling, a normalized 0–1 V input for measuring slew,
    and the upstream supply before the grid. Stop and step are in seconds.
    """

    identity: str
    corner: str
    common: tuple[str, ...]
    victim: tuple[str, ...]
    flat_logic: tuple[str, ...]
    flat_aggressor: tuple[str, ...]
    bsource_logic: tuple[str, ...]
    xspice_logic: tuple[str, ...]
    packets: tuple[ChargePacket, ...]
    probes: tuple[str, str, str, str, str, str, str]
    stop_s: float
    step_s: float
    input_slew_s: float
    kickback_limit_v: float


@dataclass(frozen=True)
class Trace:
    time_s: tuple[float, ...]
    output_v: tuple[float, ...]
    rail_v: tuple[float, ...]
    victim_v: tuple[float, ...]
    disturbed_v: tuple[float, ...]
    stimulus_v: tuple[float, ...]
    slew_v: tuple[float, ...]
    upstream_v: tuple[float, ...]


@dataclass(frozen=True)
class Simulation:
    trace: Trace
    wall_ns: int
    charge_residual: float
    ngspice: str


def codemodels(directory):
    """Validate the permitted ngspice-44.2 codemodel installation directory."""
    if directory is None:
        raise ValueError("xspice requires a directory with the five public-domain codemodels")
    directory = Path(directory)
    if directory.name.lower() == "table.cm":
        raise ValueError("GPL table.cm forbidden")
    if not directory.is_dir():
        raise ValueError("xspice codemodel directory is missing")
    if any(entry.name.lower() == "table.cm" for entry in directory.iterdir()):
        raise ValueError("GPL table.cm forbidden")
    for path in (directory / "spinit", directory / "scripts/spinit"):
        if path.is_file() and re.search(r"(?im)^[^*#;\n]*\btable\.cm\b", path.read_text()):
            raise ValueError("GPL table.cm forbidden")
    files = tuple(directory / name for name in CM_NAMES)
    if any(path.resolve().name.lower() == "table.cm" for path in files):
        raise ValueError("GPL table.cm forbidden")
    if any(path.is_symlink() or not path.is_file() for path in files):
        raise ValueError("xspice requires all five regular public-domain codemodel files")
    return files


def bsource_latch(name, data, enable, output, *, tau_s, drive_ohms, load_f):
    """A transparent latch with normalized held state and local-rail output drive."""
    if not all(NODE.fullmatch(node) for node in (name, data, enable, output)):
        raise ValueError("invalid latch name or node")
    if any(not math.isfinite(value) or value <= 0 for value in (tau_s, drive_ohms, load_f)):
        raise ValueError("latch timing, resistance and capacitance must be positive")
    state, drive = f"{name}_state", f"{name}_drive"
    return (
        f"B{name}state 0 {state} I={{V({enable})>0.5 ? "
        f"((V({data})>0.5*V(vdd_local))-V({state}))*pow(V(vdd_local)/0.95,2)*{1e-15/tau_s:.17g} : 0}}",
        f"C{name}state {state} 0 1f",
        f"B{name}drive {drive} 0 V={{V(vdd_local)*min(1,max(0,(V({state})-0.46)/0.08))}}",
        f"R{name}drive {drive} {output} {drive_ohms:.17g}",
        f"C{name}out {output} 0 {load_f:.17g}",
        f".ic v({state})=0",
    )


def parse_trace(path, columns, stop_s):
    import numpy as np

    try:
        table = np.loadtxt(path, ndmin=2)
    except (OSError, ValueError) as error:
        raise ValueError("missing or malformed ngspice waveform") from error
    if (table.shape[0] < 2 or table.shape[1] != columns or not np.isfinite(table).all()
            or table[0, 0] != 0 or not math.isclose(table[-1, 0], stop_s, rel_tol=1e-12)
            or not (np.diff(table[:, 0]) > 0).all()):
        raise ValueError("incomplete or invalid ngspice waveform")
    return tuple(map(tuple, table.T))


def transient(binary, work, fragments, vectors, step_s, stop_s, files=()):
    """Run one pinned batch job with private startup and output files."""
    control = [
        "set wr_singlescale", "set numdgt=17", "save " + " ".join(vectors),
        f"tran {step_s:.17g} {stop_s:.17g} 0 {step_s:.17g}",
        "wrdata trace.dat " + " ".join(vectors),
    ]
    deck = spice_deck(["ZPDK45 co-simulation", *fragments], control)
    if files:
        for path in files:
            shutil.copyfile(path, work / path.name)
        (work / "circuit.cir").write_text(deck, encoding="ascii")
        loader = [f"codemodel ./{name}" for name in CM_NAMES]
        # Sourcing a deck executes its control section after codemodel loading.
        deck = spice_deck(["ZPDK45 XSPICE loader", "Vunused unused 0 0"],
                          [*loader, "source circuit.cir"])
    started = perf_counter_ns()
    run = simulate(binary, work, deck)
    wall_ns = perf_counter_ns() - started
    check_diagnostics(run)
    return parse_trace(work / "trace.dat", len(vectors) + 1, stop_s), wall_ns


def circuit_fragments(circuit, backend, flat):
    if (not circuit.identity or circuit.corner not in CORNERS
            or len(circuit.probes) != 7 or any(not NODE.fullmatch(node) for node in circuit.probes)
            or circuit.probes[1].lower() != "vdd_local"
            or not all(_is_real_number(value) for value in
                       (circuit.step_s, circuit.stop_s, circuit.input_slew_s, circuit.kickback_limit_v))
            or not 0 < circuit.step_s < circuit.stop_s
            or not 0 < circuit.input_slew_s
            or not 0 <= circuit.kickback_limit_v):
        raise ValueError("invalid circuit identity, probes or transient domain")
    logic = circuit.bsource_logic if backend == "bsource_ks1" else circuit.xspice_logic
    if flat:
        logic = circuit.flat_logic
    if not (circuit.common and circuit.victim and logic):
        raise ValueError("missing circuit tier")
    aggressor, charge_error = circuit.flat_aggressor, 0.
    if not flat:
        source, points = current_source(circuit.packets, circuit.stop_s)
        expected = math.fsum(packet.charge_c for packet in circuit.packets)
        charge_error = abs(integral(points) - expected) / expected if expected else 0.
        aggressor = (source,)
    fragments = (*circuit.common, *circuit.victim, *logic, *aggressor)
    for line in "\n".join(fragments).splitlines():
        stripped = line.lstrip()
        if stripped and stripped.startswith(".") and stripped.split()[0].lower() not in DIRECTIVES:
            raise ValueError(f"unsupported SPICE directive {stripped.split()[0]}")
        if re.search(r"(?i)\btable\.cm\b", stripped):
            raise ValueError("GPL table.cm forbidden")
    return fragments, charge_error


def circuit_digest(circuit, backend):
    """Bind the calibration to the exact circuit, probes and substitution."""
    left, _ = circuit_fragments(circuit, backend, flat=True)
    right, _ = circuit_fragments(circuit, backend, flat=False)
    payload = repr((circuit.identity, circuit.corner, backend, circuit.probes,
                    circuit.step_s, circuit.stop_s, circuit.input_slew_s,
                    circuit.kickback_limit_v, left, right))
    return hashlib.sha256(payload.encode()).hexdigest()


def run(circuit, *, backend="bsource_ks1", cm_dir=None, ledger=None, binary=None, work_root=None):
    """Run a reduced deck after admission by its EquivalenceLedger v1."""
    if backend == "xspice":
        codemodels(cm_dir)
    if ledger is None:
        raise ValueError("an EquivalenceLedger v1 is required")
    ledger.require(circuit, backend)
    result = simulate_circuit(circuit, backend=backend, cm_dir=cm_dir,
                              binary=binary, work_root=work_root)
    if result.ngspice != ledger.ngspice:
        raise ValueError("ngspice version differs from equivalence calibration")
    ledger.verify_trace(circuit, result.trace)
    return result


def simulate_circuit(circuit, *, backend="bsource_ks1", flat=False, cm_dir=None,
                     binary=None, work_root=None):
    """Run a calibration sample. For admitted production runs use run()."""
    if backend not in BACKENDS:
        raise ValueError(f"unknown co-simulation backend {backend}")
    files = codemodels(cm_dir) if backend == "xspice" and not flat else ()
    fragments, residual = circuit_fragments(circuit, backend, flat)
    binary = Path(binary or executable("ngspice")).absolute()
    version = pinned_version(binary)
    root = Path(work_root or ROOT / "build").resolve()
    root.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(prefix="cosim-", dir=root) as scratch:
        vectors = tuple(f"v({node})" for node in circuit.probes)
        values, elapsed = transient(binary, Path(scratch), fragments, vectors,
                                    circuit.step_s, circuit.stop_s, files)
    return Simulation(Trace(*values), elapsed, residual, version)
