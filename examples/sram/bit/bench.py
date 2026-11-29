# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise and measure a single 6T SRAM bit in the predictive core models."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile

from env.python_requirement import require_python
if __name__ == "__main__":
    require_python()

from checks.common import CheckFailure, ROOT, write_json
from checks.mixed.execution import timed_run
from generators.digital.liberty.config import CORNERS
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs

from .measure import functional_errors, load_samples, readback, static_noise_margin, write_trip


PULL_DOWN = (225, 50)
ACCESS = PULL_UP = (90, 50)
WEAK_PULL_DOWN = (PULL_DOWN[0], 1000)  # Deliberate control on the Q side only.
COLUMN_LOAD_FF = 5
SENSE_DELAY_PS = 100
STOP_PS = 6300
DC_STEP_V = .001
LIMITS_V = {"hold_snm": .100, "read_snm": .050, "write_trip": .050, "read_delta": .050}
INIT_WRITE = (100, 400)
# Bit, write WL pulse, read WL pulse. Pulse times are 50% crossings in ps.
CYCLES = ((0, (600, 900), (2900, 3200)), (1, (3500, 3800), (5800, 6100)))
STORAGE = ("v(q)", "v(qb)")
TRANSIENT_VECTORS = (*STORAGE, "v(bl)", "v(blb)")
DECK_HANG_GUARD_S = 60
VERSION_HANG_GUARD_S = 60


def mos(name, drain, gate, source, body, device, size):
    width, length = size
    Inputs().parameters(device, {"W": width, "L": length, "NF": 1, "M": 1})
    return f"X{name} {drain} {gate} {source} {body} {device}_x w={width}n l={length}n nf=1 m=1"


def half_cell(q, qb, bitline, *, pull_down=PULL_DOWN):
    return [
        mos(f"{q}pd", q, qb, "0", "0", "nfet_core", pull_down),
        mos(f"{q}pu", q, qb, "vdd", "vdd", "pfet_core", PULL_UP),
        mos(f"{q}access", bitline, "wl", q, "0", "nfet_core", ACCESS),
    ]


def cell(pull_down=PULL_DOWN):
    return [*half_cell("q", "qb", "bl", pull_down=pull_down), *half_cell("qb", "q", "blb")]


def pulse(intervals, high):
    points = [(0, 0)]
    for start, stop in sorted(intervals):
        points.extend(((start - 5, 0), (start + 5, high), (stop - 5, high), (stop + 5, 0)))
    return "PWL(" + " ".join(f"{at}p {voltage:g}" for at, voltage in points) + ")"


def transient(vdd, fault):
    select = [INIT_WRITE]
    write_one = [INIT_WRITE]
    precharge = []
    for bit, write, read in CYCLES:
        if not (fault == "missed_write" and bit == 0):
            select.append(write)
        select.append(read)
        if bit == 1:
            write_one.append(write)
        precharge.append((read[0] - 200, read[0] - 50))
    write_zero = [write for bit, write, _ in CYCLES if bit == 0]
    # Separate driver and precharge enables open before each read. The driver
    # can still put data on the lines when the word line is inhibited.
    control = {
        "wl": pulse(select, vdd),
        "pre": pulse(precharge, vdd),
        "wr0": pulse([(a - 50, b + 50) for a, b in write_zero], vdd),
        "wr1": pulse([(a - 50, b + 50) for a, b in write_one], vdd),
    }
    lines = [*cell(WEAK_PULL_DOWN if fault == "weak_pull_down" else PULL_DOWN),
             f".nodeset v(q)=0 v(qb)={vdd:g}",
             f".model driver SW(Ron=1 Roff=1e15 Vt={vdd / 2:g})",
             *(f"V{name} {name} 0 {signal}" for name, signal in control.items())]
    for line, high_for in (("bl", 1), ("blb", 0)):
        lines += [f"C{line} {line} 0 {COLUMN_LOAD_FF}f", f"Sp{line} {line} vdd pre 0 driver"]
        for bit in (0, 1):
            rail = "vdd" if bit == high_for else "0"
            lines.append(f"Sw{bit}{line} {line} {rail} wr{bit} 0 driver")
    return lines


def butterfly(vdd, reading):
    return [*half_cell("q", "in", "bl"), *half_cell("qb", "in", "blb"),
            "Vin in 0 0", f"Vwl wl 0 {vdd if reading else 0:g}",
            "Vbl bl vdd 0", "Vblb blb vdd 0"]


def trip_cell(vdd, bit):
    low, high = ("q", "qb") if bit == 0 else ("qb", "q")
    swept, fixed = ("bl", "blb") if bit == 0 else ("blb", "bl")
    return [*cell(), f".nodeset v({low})={vdd:g} v({high})=0",
            f"Vwl wl 0 {vdd:g}", f"Vlow {swept} 0 {vdd:g}", f"Vhigh {fixed} vdd 0"]


def simulate(spice, work, corner, name, circuit, analysis, vectors, axis, start, stop):
    vdd, temp, _ = CORNERS[corner]
    lib = "zpdk45_mc.lib" if corner == "tt" else "zpdk45_corner.lib"
    deck, log, data = (work / f"{name}.{suffix}" for suffix in ("cir", "log", "dat"))
    deck.write_text("\n".join([
        f"SRAM bit {name} at {corner}",
        f'.lib "{ROOT / "models/lib" / lib}" {corner}',
        f"Vdd vdd 0 {vdd:g}", f".temp {temp}", ".options tnom=27",
        *circuit, ".control", "set wr_vecnames", "set wr_singlescale", "set numdgt=15",
        analysis, "wrdata " + " ".join([data.name, *vectors]), "quit", ".endc", ".end", "",
    ]))
    data.unlink(missing_ok=True)
    with log.open("w") as output:
        process = timed_run([spice, "-n", "-b", deck.name], log, mode="bit-or-column", tool="ngspice",
                            cwd=work, stdout=output, stderr=subprocess.STDOUT, timeout=DECK_HANG_GUARD_S)
    if process.returncode or not data.is_file() or re.search(
        r"^\s*(?:error\b|.*simulation\(s\) aborted)", log.read_text(), re.IGNORECASE | re.MULTILINE
    ):
        raise RuntimeError(f"ngspice failed for {name}. See {log}")
    return load_samples(data, axis, vectors, start, stop)


def simulate_readback(spice, work, corner, fault=None):
    vdd = CORNERS[corner][0]
    time, nodes = simulate(spice, work, corner, f"{corner}-{fault or 'transient'}",
                           transient(vdd, fault), f"tran 1p {STOP_PS}p 0 1p",
                           TRANSIENT_VECTORS, "time", 0, STOP_PS * 1e-12)
    time_ps = [t * 1e12 for t in time]
    return {
        str(bit): readback(time_ps, nodes, vdd, write, read, SENSE_DELAY_PS)
        for bit, write, read in CYCLES
    }


def simulate_margins(spice, work, corner):
    vdd = CORNERS[corner][0]
    snm, trip = {}, {}
    for mode in ("hold", "read"):
        vin, nodes = simulate(spice, work, corner, f"{corner}-{mode}-snm",
                              butterfly(vdd, mode == "read"), f"dc Vin 0 {vdd:g} {DC_STEP_V:g}",
                              STORAGE, "v-sweep", 0, vdd)
        snm[mode] = static_noise_margin(vin, *(nodes[node] for node in STORAGE))
    for bit in (0, 1):
        residual, nodes = simulate(spice, work, corner, f"{corner}-write-trip-{bit}",
                                   trip_cell(vdd, bit), f"dc Vlow {vdd:g} 0 {-DC_STEP_V:g}",
                                   STORAGE, "v-sweep", vdd, 0)
        low, high = STORAGE if bit == 0 else STORAGE[::-1]
        trip[str(bit)] = write_trip(residual, nodes[low], nodes[high])
    return snm, trip


def margin_errors(reads, snm, trips):
    measured = [(f"{mode}_snm", min(lobes)) for mode, lobes in snm.items()]
    measured += [(f"write_trip {bit}", trip) for bit, trip in trips.items()]
    measured += [(f"read_delta {bit}", row["bl_minus_blb_v"] * (1 if bit == "1" else -1))
                 for bit, row in reads.items()]
    errors = []
    for quantity, value in measured:
        limit = LIMITS_V[quantity.split()[0]]
        if value is None:
            errors.append(f"{quantity} did not cross")
        elif value < limit:
            errors.append(f"{quantity} is {value * 1000:.1f} mV, below {limit * 1000:.0f} mV")
    return errors


def control_detected(fault, row):
    errors = functional_errors(0, row)
    if fault == "missed_write":
        return ("readback after write 0 returned the wrong bit" in errors
                and row["prior_bit"] == row["written_bit"] == 1
                and row["hold_retained"] and row["read_retained"])
    if fault == "weak_pull_down":
        return ("read after write 0 disturbed the stored state" in errors
                and row["prior_bit"] == 1 and row["written_bit"] == row["held_bit"] == 0
                and row["hold_retained"] and row["post_read_bit"] == 1
                and row["min_read_node_separation_v"] < 0)
    raise ValueError(f"unknown control {fault}")


def run(work, spice):
    version = timed_run([spice, "--version"], work/"ngspice-version.log", mode="version", tool="ngspice",
                        capture_output=True, text=True, check=True, timeout=VERSION_HANG_GUARD_S).stdout
    match = re.search(r"\bngspice-(\d+\.\d+(?:\.\d+)?)\b", version)
    if match is None:
        raise ValueError("could not identify ngspice version")
    versions = {"ngspice": match[1]}
    measurements = {"corners": {}, "controls": {}}
    errors = []
    for corner, (vdd, temp, _) in CORNERS.items():
        reads = simulate_readback(spice, work, corner)
        snm, trips = simulate_margins(spice, work, corner)
        failures = [error for bit, row in reads.items() for error in functional_errors(int(bit), row)]
        measurements["corners"][corner] = dict(supply_v=vdd, temperature_c=temp, readbacks=reads,
                                               snm_lobes_v=snm, write_trip_v=trips)
        errors.extend(f"{corner}: {error}" for error in failures + margin_errors(reads, snm, trips))
        if failures:
            break

    else:
        for fault in ("missed_write", "weak_pull_down"):
            row = simulate_readback(spice, work, "tt", fault)["0"]
            detected = control_detected(fault, row)
            measurements["controls"][fault] = dict(detected=detected, readback=row)
            if not detected:
                errors.append(f"tt: {fault} control did not produce the expected failure")

    counts = {"corners": len(measurements["corners"]), "controls": len(measurements["controls"])}
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, measurements=measurements, tool_versions=versions)


def spice_command():
    pinned = executable("ngspice")
    return pinned if "TOOLS_PREFIX" in os.environ or Path(pinned).is_file() else "ngspice"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="sram-bit-", dir=build))
    print(f"SRAM bit results in {work.relative_to(ROOT)}", flush=True)
    try:
        result = run(work, spice_command())
    except CheckFailure as failure:
        write_json(work / "result.json", dict(status="fail", measurements=failure.measurements,
                                              counts=failure.counts, tool_versions=failure.versions,
                                              error=str(failure)))
        parser.exit(1, f"{failure}\n")
    write_json(work / "result.json", dict(status="pass", **result))
    print("SRAM bit passed")


if __name__ == "__main__":
    main()
