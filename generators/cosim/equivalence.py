# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Calibrate EquivalenceLedger v1 against flat ngspice transistor simulations."""

from env.python_requirement import require_python
require_python()

import argparse
from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from checks.common import ROOT
from generators.cosim import engine
from generators.cosim.engine import _is_real_number
from generators.cosim.pwl import ChargePacket, current_source, integral
from generators.digital.liberty.config import corner_conditions
from generators.klayout.manifest import executable
from models.mc.v40_injector import declared_cards, load_core, mos_card, pinned_version
from tools.strict_io import parse_strict_json

MIN_SPEEDUP = 10
CYCLES = 32
PERIOD_S = 1.5e-9
AGGRESSORS = 48
# Project bounds for this benchmark circuit.
BENCHMARK_SLEW_S = 20e-12
BENCHMARK_KICKBACK_V = .04


@dataclass(frozen=True)
class ErrorBounds:
    delay_s: float
    droop_v: float
    victim_v: float


BENCHMARK_BOUNDS = ErrorBounds(delay_s=20e-12, droop_v=.015, victim_v=.03)


@dataclass(frozen=True)
class CornerCalibration:
    corner: str
    circuit_sha256: str
    input_slew_limit_s: float
    kickback_limit_v: float
    measured_input_slew_s: float
    measured_kickback_v: float
    errors: ErrorBounds
    flat_peak_droop_v: float
    reduced_peak_droop_v: float
    delay_edges: int
    first_edge_rises: bool
    flat_wall_ns: int
    reduced_wall_ns: int
    speedup: float
    charge_residual: float


@dataclass(frozen=True)
class EquivalenceLedger:
    backend: str
    ngspice: str
    bounds: ErrorBounds
    corners: tuple[CornerCalibration, ...]
    version: int = 1

    def __post_init__(self):
        if (type(self.version) is not int or self.version != 1 or self.backend not in engine.BACKENDS
                or not re.fullmatch(r"[0-9]+\.[0-9]+", self.ngspice)
                or tuple(row.corner for row in self.corners) != engine.CORNERS
                or any(not _is_real_number(value) or value <= 0 for value in asdict(self.bounds).values())):
            raise ValueError("invalid EquivalenceLedger v1 header")
        for row in self.corners:
            if (not re.fullmatch(r"[a-f0-9]{64}", row.circuit_sha256)
                    or not all(_is_real_number(value) for value in (
                        row.measured_input_slew_s, row.input_slew_limit_s, row.measured_kickback_v,
                        row.kickback_limit_v, row.flat_peak_droop_v, row.reduced_peak_droop_v,
                        row.speedup, row.charge_residual))
                    or not 0 < row.measured_input_slew_s <= row.input_slew_limit_s
                    or not 0 <= row.measured_kickback_v <= row.kickback_limit_v
                    or any(not _is_real_number(value) or not 0 <= value <= limit for value, limit in
                           zip(asdict(row.errors).values(), asdict(self.bounds).values(), strict=True))
                    or not all(type(value) is int and value > 0 for value in
                               (row.flat_wall_ns, row.reduced_wall_ns, row.delay_edges))
                    or type(row.first_edge_rises) is not bool
                    or not MIN_SPEEDUP <= row.speedup == row.flat_wall_ns / row.reduced_wall_ns
                    or not 0 <= row.charge_residual <= engine.CHARGE_TOLERANCE):
                raise ValueError(f"invalid equivalence calibration for {row.corner}")

    def row(self, corner):
        for row in self.corners:
            if row.corner == corner:
                return row
        raise ValueError(f"{corner} has no equivalence calibration")

    def require(self, circuit, backend):
        if self.version != 1 or self.backend != backend:
            raise ValueError("no equivalence calibration for requested version or backend")
        row = self.row(circuit.corner)
        if not _is_real_number(circuit.input_slew_s) or not 0 < circuit.input_slew_s <= row.input_slew_limit_s:
            raise ValueError("input slew exceeds calibrated limit")
        if not _is_real_number(circuit.kickback_limit_v) or not 0 <= circuit.kickback_limit_v <= row.kickback_limit_v:
            raise ValueError("kickback exceeds calibrated limit")
        if engine.circuit_digest(circuit, backend) != row.circuit_sha256:
            raise ValueError("circuit differs from equivalence calibration")

    def verify_trace(self, circuit, trace):
        import numpy as np

        row = self.row(circuit.corner)
        check_domain(trace, row.input_slew_limit_s, row.kickback_limit_v)
        _, rising = output_edges(trace)
        expected = np.arange(row.delay_edges) % 2 == (0 if row.first_edge_rises else 1)
        if not np.array_equal(rising, expected):
            raise ValueError("digital trace differs from calibrated transition sequence")

    def json(self):
        return json.dumps(asdict(self), indent=2, sort_keys=True, allow_nan=False)

    @classmethod
    def from_json(cls, text):
        try:
            data = parse_strict_json(text, "EquivalenceLedger v1")
            data["bounds"] = ErrorBounds(**data["bounds"])
            data["corners"] = tuple(CornerCalibration(**(row | {"errors": ErrorBounds(**row["errors"])}))
                                    for row in data["corners"])
            return cls(**data)
        except (TypeError, KeyError) as error:
            raise ValueError("invalid EquivalenceLedger v1 JSON") from error


def crossings(time, values, threshold=0.):
    import numpy as np

    time, values = np.asarray(time), np.asarray(values) - threshold
    indices, = np.nonzero((values[:-1] >= 0) != (values[1:] >= 0))
    left, right = values[indices], values[indices + 1]
    times = time[indices] - left * (time[indices + 1] - time[indices]) / (right - left)
    return times, right >= 0


def max_slew(trace):
    import numpy as np

    low, low_up = crossings(trace.time_s, trace.slew_v, .1)
    high, high_up = crossings(trace.time_s, trace.slew_v, .9)
    if len(low) == 0 or len(low) != len(high) or not np.array_equal(low_up, high_up):
        raise ValueError("missing or unmatched input slew crossings")
    width = np.where(low_up, high - low, low - high)
    if np.any(width <= 0):
        raise ValueError("input slew crossings are out of sequence")
    return float(width.max())


def check_domain(trace, slew_limit, kickback_limit):
    slew = max_slew(trace)
    kickback = float(max(abs(a - b) for a, b in zip(trace.disturbed_v, trace.stimulus_v, strict=True)))
    if slew > slew_limit:
        raise ValueError("measured input slew exceeds calibrated limit")
    if kickback > kickback_limit:
        raise ValueError("measured kickback exceeds calibrated limit")
    return slew, kickback


def output_edges(trace):
    import numpy as np

    return crossings(trace.time_s, np.asarray(trace.output_v) - .5 * np.asarray(trace.rail_v))


def compare(flat, reduced, *, expected_edges):
    """Measure worst errors at every waveform knot and every digital edge."""
    import numpy as np

    flat_times, flat_rising = output_edges(flat)
    reduced_times, reduced_rising = output_edges(reduced)
    if len(flat_times) != expected_edges or not np.array_equal(flat_rising, reduced_rising):
        raise ValueError("flat and reduced digital transitions do not match")
    time = np.union1d(flat.time_s, reduced.time_s)

    def error(left, right):
        return float(np.max(np.abs(np.interp(time, flat.time_s, left)
                                   - np.interp(time, reduced.time_s, right))))

    return ErrorBounds(float(np.max(np.abs(flat_times - reduced_times))),
                       error(droop(flat), droop(reduced)),
                       error(flat.victim_v, reduced.victim_v))


def droop(trace):
    return tuple(supply - rail for supply, rail in zip(trace.upstream_v, trace.rail_v, strict=True))


def calibrate(cases, bounds, *, expected_edges, backend="bsource_ks1", cm_dir=None,
              binary=None, work_root=None):
    """Require one matched, passing flat/reduced case at each process corner."""
    cases = tuple(cases)
    if len(cases) != len(engine.CORNERS) or {c.corner for c in cases} != set(engine.CORNERS):
        raise ValueError("equivalence requires exactly tt, ss and ff")
    if (type(expected_edges) is not int or expected_edges <= 0
            or any(not _is_real_number(value) or value <= 0 for value in asdict(bounds).values())):
        raise ValueError("invalid calibration bounds or edge count")
    rows = []
    for case in sorted(cases, key=lambda case: engine.CORNERS.index(case.corner)):
        options = dict(backend=backend, cm_dir=cm_dir, binary=binary, work_root=work_root)
        flat = engine.simulate_circuit(case, flat=True, **options)
        reduced = engine.simulate_circuit(case, **options)
        error = compare(flat.trace, reduced.trace, expected_edges=expected_edges)
        _, rising = output_edges(flat.trace)
        speedup = flat.wall_ns / reduced.wall_ns
        slews, kickbacks = zip(*(check_domain(trace, case.input_slew_s, case.kickback_limit_v)
                                for trace in (flat.trace, reduced.trace)), strict=True)
        if any(value > limit for value, limit in zip(asdict(error).values(), asdict(bounds).values(), strict=True)):
            raise ValueError(f"{case.corner} errors {error} exceed {bounds}")
        if speedup < MIN_SPEEDUP:
            raise ValueError(f"{case.corner} speedup {speedup:.3f}x is below {MIN_SPEEDUP}x")
        rows.append(CornerCalibration(
            case.corner, engine.circuit_digest(case, backend), case.input_slew_s,
            case.kickback_limit_v, max(slews), max(kickbacks), error,
            float(max(droop(flat.trace))), float(max(droop(reduced.trace))),
            expected_edges, bool(rising[0]), flat.wall_ns, reduced.wall_ns, speedup, reduced.charge_residual,
        ))
    return EquivalenceLedger(backend, reduced.ngspice, bounds, tuple(rows))


def inverter(core, tag, inp, out, *, rail="vdd_local", load="2f"):
    return [
        mos_card(f"n{tag}", "n", (out, inp, "0", "0"), 120e-9, 52.5e-9, delvto=core.offsets[0]),
        mos_card(f"p{tag}", "p", (out, inp, rail, rail), 240e-9, 52.5e-9, delvto=core.offsets[1]),
        f"C{tag} {out} 0 {load}",
    ]


def flat_latches(core, vdd):
    # The Stage 0 closed-loop toggle uses an odd inverter feedback chain and
    # a two-phase pair of transmission-gate latches.
    rail = "vdd_feedback"
    lines, guesses = [f"Vfeedback_sense vdd_local {rail} 0"], []
    chain = ["q", *(f"feedback{i}" for i in range(16)), "d"]
    for i, (inp, out) in enumerate(zip(chain, chain[1:])):
        lines.extend(inverter(core, f"feedback{i}", inp, out, rail=rail))
        guesses.append(f"v({out})={vdd if i % 2 == 0 else 0}")

    for tag, inp, out in (("m", "d", "m"), ("s", "m", "q")):
        state, intermediate = f"pass_{tag}", f"inv_{tag}"
        guesses.extend((f"v({state})=0", f"v({intermediate})={vdd}"))
        for gate, data, clk, clkb in (("in", inp, f"c{tag}", f"nc{tag}"),
                                     ("hold", out, f"nc{tag}", f"c{tag}")):
            name = f"{tag}{gate}"
            lines.extend((
                mos_card(f"n{name}", "n", (state, clk, data, "0"), 120e-9, 52.5e-9, delvto=core.offsets[0]),
                mos_card(f"p{name}", "p", (state, clkb, data, rail), 240e-9, 52.5e-9,
                         delvto=core.offsets[1]),
            ))
        lines.extend(inverter(core, f"{tag}a", state, intermediate, rail=rail))
        lines.extend(inverter(core, f"{tag}b", intermediate, out, rail=rail))
    return (*lines, ".nodeset " + " ".join(guesses), ".ic v(q)=0 v(m)=0")


def behavioral_latches():
    return (
        "Bd d 0 V={V(vdd_local)*(V(q)<0.5*V(vdd_local))}",
        *engine.bsource_latch("master", "d", "cm", "m", tau_s=80.5e-12, drive_ohms=5e3, load_f=2e-15),
        *engine.bsource_latch("slave", "m", "cs", "q", tau_s=80.5e-12, drive_ohms=5e3, load_f=2e-15),
    )


def measure_charge(core, supply, temp, binary, root):
    """Integrate one unloaded-rail inverter's switching current in each direction."""
    fragments = [
        ".options wnflag=1", declared_cards(core), f".temp {temp}", f"Vrail rail 0 {supply}",
        "Vsense rail vdd_local 0", "Vswitch switch 0 PULSE(0 1 100p 10p 10p 340p 1n)",
        "Binput input 0 V={v(vdd_local)*v(switch)}",
        *inverter(core, "packet", "input", "packet_out"),
    ]
    with TemporaryDirectory(prefix="packet-", dir=root) as scratch:
        (time, current), _ = engine.transient(binary, Path(scratch), fragments, ("i(vsense)",), 1e-12, .8e-9)
    charges = []
    for start, stop in ((100e-12, 400e-12), (450e-12, 780e-12)):
        # Remove the quiescent current preceding each transition.
        idle = next(value for t, value in zip(reversed(time), reversed(current), strict=True) if t <= start)
        charge = integral([(t, value - idle) for t, value in zip(time, current, strict=True)
                           if start <= t <= stop])
        charges.append(max(charge, 0.))
    if not any(charges):
        raise ValueError("inverter switching drew no charge")
    return tuple(charges)


def benchmark_case(corner, charges):
    """Build the Stage 0 toggle and bank packets for feedback calibration."""
    core = load_core(corner)
    vdd, temp, _ = corner_conditions(corner)
    common = [
        ".options wnflag=1", f".temp {temp}", declared_cards(core),
        f"Vrail supply 0 SIN({vdd} 0.02 170MEG)", "Rgrid supply vdd_local 3", "Cgrid vdd_local 0 250f",
        "Vswitch switch 0 PULSE(0 1 650p 10p 10p 690p 1.5n)",
        "Binput bank_input 0 V={v(vdd_local)*v(switch)}",
        f"Vbias victim_bias 0 {vdd * .5}", "Rbias victim_bias victim_input 5k",
        "Cin victim_input 0 10f", "Ckick bank_input victim_input 0.1f",
    ]
    for tag, start in (("m", "200p"), ("s", "850p")):
        common.extend((f"V{tag} c{tag} 0 PULSE(0 1 {start} 20p 20p 500p 1.5n)",
                       f"B{tag}bar nc{tag} 0 V={{v(vdd_local)*(1-v(c{tag}))}}"))
    # The transistor pass gates use rail-scaled true and complementary clocks.
    flat_logic = flat_latches(core, vdd)
    flat_logic = tuple(" ".join({"cm": "cm_rail", "cs": "cs_rail"}.get(word, word)
                                 for word in line.split()) for line in flat_logic)
    common.extend(("Bmclk cm_rail 0 V={v(vdd_local)*v(cm)}", "Bsclk cs_rail 0 V={v(vdd_local)*v(cs)}"))
    bank = []
    for cell in range(AGGRESSORS):
        bank.extend(inverter(core, f"agg{cell}", "bank_input", f"agg{cell}_out"))
    packets = tuple(ChargePacket(f"agg{cell}", event + cycle * PERIOD_S, 12e-12, 28e-12, charge)
                    for cycle in range(CYCLES) for cell in range(AGGRESSORS)
                    for event, charge in zip((650e-12, 1.35e-9), charges, strict=True))
    return engine.Circuit(
        "closed_loop_latches_and_switched_bank", corner, tuple(common),
        tuple(inverter(core, "victim", "victim_input", "victim_output")),
        flat_logic, tuple(bank), behavioral_latches(), (), packets,
        ("q", "vdd_local", "victim_output", "victim_input", "victim_bias", "cs", "supply"),
        CYCLES * PERIOD_S, 10e-12, BENCHMARK_SLEW_S, BENCHMARK_KICKBACK_V,
    )


def _calibrated_benchmark_case(corner, binary, root):
    import numpy as np

    supply, temp, _ = corner_conditions(corner)
    bank_charges = measure_charge(load_core(corner), supply, temp, binary, root)
    case = benchmark_case(corner, bank_charges)
    bank, _ = current_source(case.packets, case.stop_s)
    fragments = (*case.common, *case.victim, *case.flat_logic, bank)

    # Skip two startup cycles, then capture both directions of the toggle.
    # Bin the feedback current in 150 ps windows to retain its phase on the grid.
    bins = 10
    with TemporaryDirectory(prefix="feedback-", dir=root) as scratch:
        (time, current), _ = engine.transient(binary, Path(scratch), fragments,
                                             ("i(vfeedback_sense)",), case.step_s, 4 * PERIOD_S)
    current = np.asarray(current)
    integrated = np.r_[0., np.cumsum(np.diff(time) * (current[:-1] + current[1:]) / 2)]
    edges = np.linspace(2 * PERIOD_S, 4 * PERIOD_S, 2 * bins + 1)
    charges = np.diff(np.interp(edges, time, integrated))
    net_charge = float(charges.sum())
    if net_charge <= 0:
        raise ValueError("feedback logic switching drew no charge")
    # The rail can receive charge through parasitics. Scale the sink packets
    # to preserve the measured net charge of the two cycles.
    charges = np.maximum(charges, 0.)
    charges *= net_charge / charges.sum()

    edges = np.linspace(0., case.stop_s, CYCLES * bins + 1).tolist()
    packets = []
    for index, (start, stop) in enumerate(zip(edges, edges[1:])):
        rise = (stop - start) / 2
        packets.append(ChargePacket("feedback_logic", start, rise, stop - (start + rise),
                                    float(charges[index % len(charges)])))
    return replace(case, packets=(*case.packets, *packets))


def calibrate_benchmark(*, binary=None, work_root=None):
    binary = Path(binary or executable("ngspice")).absolute()
    pinned_version(binary)
    root = Path(work_root or ROOT / "build").resolve()
    root.mkdir(exist_ok=True, parents=True)
    cases = [_calibrated_benchmark_case(corner, binary, root) for corner in engine.CORNERS]
    return calibrate(cases, BENCHMARK_BOUNDS, expected_edges=CYCLES, binary=binary, work_root=root)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ngspice", type=Path)
    args = parser.parse_args(argv)
    try:
        print(calibrate_benchmark(binary=args.ngspice).json())
    except (OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
