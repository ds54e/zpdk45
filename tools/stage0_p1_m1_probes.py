# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the shipped BSIM4 baseline with the locked ngspice.

Probe geometries, biases and switch timing are project values. The probes use
the released card coefficients directly, without fitting or executing wrappers
that restrict the released geometry (the thick-oxide seam is inside that gap).
"""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, replace
from itertools import product
import json
import math
import os
import re
import secrets
import stat
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

THREAD_ENV = {"OMP_NUM_THREADS": "1", "OMP_THREAD_LIMIT": "1", "OPENBLAS_NUM_THREADS": "1"}
if __name__ == "__main__":
    # NumPy initializes its BLAS thread pool at import time.
    os.environ.update(THREAD_ENV)

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
LIBRARIES = {
    f"{polarity}fet_{option}": ROOT / "models/lib" / f"zpdk45{suffix}.lib"
    for polarity in ("n", "p")
    for option, suffix in (("core", ""), ("hvt", "_hvt"), ("thkox", "_thkox"))
}
LEGACY_THKOX = ROOT / "models/fit/v21_temp/zpdk45_thkox.lib"
NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?"
# NGCON is declared real, but BSIM4 accepts only one or two gate contacts.
SELECTORS = frozenset("""
    cvchargemod capmod diomod rdsmod trnqsmod acnqsmod mobmod rbodymod rgatemod
    permod geomod rgeomod fnoimod tnoimod mtrlmod mtrlcompatmod igcmod igbmod
    tempmod gidlmod paramchk binunit ngcon
""".split())
PERTURBATION = 0.01
DOMINANT = 0.1
# Absolute project-value steps for the setup-derived body coefficients.
ZERO_DEFAULT_STEPS = {"k1": 0.01, "k2": 0.01}
SPICE_TIMEOUT_SECONDS = 120
TERMINALS = "gdsb"
OP_METRICS = ("id", "vth", "gm", "gds", "cgg", "cgd")
SIM_ERROR = re.compile(
    r"^\s*(?:error\b|fatal\b)|unrecognized parameter|no such (?:parameter|vector)"
    r"|timestep too small|simulation interrupted|singular matrix|iteration limit",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class Card:
    name: str
    kind: str
    parameters: dict

    @property
    def instance_name(self):
        return self.name.split(".")[0]

    def render(self, name=None, **changes):
        values = {**self.parameters, **changes}
        parameters = "\n".join(f"+ {key}={value}" for key, value in values.items())
        return f".model {name or self.name} {self.kind} (\n{parameters}\n+ )"


def load_card(family, path=None):
    text = (path or LIBRARIES[family]).read_text(encoding="ascii").lower()
    cards = re.findall(
        rf"^\.model\s+({family}(?:\.\d+)?)\s+([np]mos)\s*\((.*?)\n\+\s*\)",
        text, re.MULTILINE | re.DOTALL,
    )
    if len(cards) != 1:
        raise ValueError(f"expected a single {family} BSIM4 card")
    name, kind, body = cards[0]
    pairs = re.findall(rf"^\+\s*(\w+)=({NUMBER})\s*$", body, re.MULTILINE)
    parameters = dict(pairs)
    if (len(pairs) != len(body.strip().splitlines()) or len(parameters) != len(pairs)
            or parameters.get("level") != "54" or parameters.get("version") != "4.8"):
        raise ValueError(f"invalid or unsupported {family} model card")
    return Card(name, kind, parameters)


@contextmanager
def output_parent(path):
    """Anchor the destination in a directory opened without following symlinks."""
    path = path.absolute()
    if ".." in path.parts or path == path.parent:
        raise ValueError("invalid output path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for component in path.parent.parts[1:]:
            next_directory = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = next_directory
        if os.fstat(directory).st_mode & stat.S_IWOTH:
            raise ValueError("output parent is world-writable")
        try:
            os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("output already exists")
        yield directory, path.name
    finally:
        os.close(directory)


def atomic_json(directory, name, receipt):
    payload = (json.dumps(receipt, sort_keys=True, allow_nan=False, indent=2) + "\n").encode()
    temporary = ".p1-" + secrets.token_hex(16)
    staged = temporary + ".json"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory,
    )
    pending = temporary
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, staged, src_dir_fd=directory, dst_dir_fd=directory)
        pending = staged
        # A concurrent creator must win even after the initial destination check.
        os.link(staged, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        os.unlink(pending, dir_fd=directory)


def scratch_directory():
    try:
        return TemporaryDirectory(prefix="zpdk45-p1-", dir="/dev/shm")
    except OSError:
        return TemporaryDirectory(prefix="zpdk45-p1-", dir=os.environ.get("TMPDIR"))


def raw_plots(path):
    """Decode concatenated native-endian, point-major ngspice binary plots."""
    plots = []
    with path.open("rb") as stream:
        while title := stream.readline():
            if not title.startswith(b"Title: "):
                raise ValueError("invalid ngspice raw title")

            def line():
                row = stream.readline()
                if not row.endswith(b"\n"):
                    raise ValueError("truncated ngspice raw header")
                return row.decode("ascii").strip()

            header = {}
            while (row := line()) != "Variables:":
                match = re.fullmatch(r"([\w. ]+): (.+)", row)
                if not match or match[1] in header:
                    raise ValueError("invalid ngspice raw header")
                header[match[1]] = match[2]
            count = header.get("No. Variables", "")
            points = header.get("No. Points", "")
            flags = header.get("Flags")
            if (not count.isdecimal() or not points.isdecimal()
                    or flags not in ("real", "complex") or not header.get("Plotname")):
                raise ValueError("invalid ngspice raw dimensions or encoding")
            count, points = int(count), int(points)
            dtype = np.dtype("=f8" if flags == "real" else "=c16")
            byte_count = count * points * dtype.itemsize
            if count == 0 or points == 0 or byte_count > os.fstat(stream.fileno()).st_size:
                raise ValueError("invalid ngspice raw payload length")
            names = []
            for index in range(count):
                fields = line().split()
                if len(fields) != 3 or fields[0] != str(index):
                    raise ValueError("invalid ngspice raw variable table")
                names.append(fields[1].lower())
            if line() != "Binary:" or len(set(names)) != count:
                raise ValueError("invalid ngspice raw encoding or duplicate variables")
            data = stream.read(byte_count)
            if len(data) != byte_count:
                raise ValueError("truncated ngspice raw payload")
            array = np.frombuffer(data, dtype=dtype).reshape(points, count)
            if not np.isfinite(array).all():
                raise ValueError("nonfinite ngspice raw data")
            plots.append((names, array))
    if not plots:
        raise ValueError("empty ngspice raw file")
    return plots


def parse_raw(path):
    """Read exactly one binary plot and return named vector views."""
    plots = raw_plots(path)
    if len(plots) != 1:
        raise ValueError("expected exactly one ngspice raw plot")
    names, array = plots[0]
    return dict(zip(names, array.T, strict=True))


class Spice:
    def __init__(self, work):
        self.work = work
        prefix = os.environ.get("TOOLS_PREFIX")
        self.binary = str((Path(prefix) / "bin/ngspice").absolute()) if prefix else "ngspice"
        lock = json.loads((ROOT / "env/tools.lock.json").read_text())
        self.version = next(item["version"] for item in lock["inputs"] if item["name"] == "ngspice")
        self.env = dict(os.environ, **THREAD_ENV, LC_ALL="C")
        version = subprocess.run(
            [self.binary, "--version"], env=self.env, cwd=work, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=True, timeout=SPICE_TIMEOUT_SECONDS,
        ).stdout
        if not re.search(rf"(?m)^\*\* ngspice-{re.escape(self.version)}\s+:", version):
            raise ValueError(f"expected locked ngspice-{self.version}")

    def run(self, deck):
        for raw in self.work.glob("*.raw"):
            raw.unlink()
        circuit = self.work / "probe.cir"
        circuit.write_text(deck, encoding="ascii")
        with (self.work / "probe.log").open("w+b") as output:
            start = perf_counter()
            child = subprocess.run(
                [self.binary, "-n", "-Dno_spinit", "-b", circuit.name],
                cwd=self.work, env={**self.env, "OMP_THREAD_LIMIT": "1"},
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                timeout=SPICE_TIMEOUT_SECONDS,
            )
            elapsed = perf_counter() - start
            output.seek(0)
            log = output.read().decode("utf-8", errors="replace")
        failure = SIM_ERROR.search(log)
        if child.returncode or failure:
            detail = log[failure.start():].strip().splitlines()[0] if failure else log[-600:].strip()
            raise ValueError(f"ngspice simulation failed ({child.returncode}): {detail}")
        return log, elapsed

    def raw(self, name):
        return parse_raw(self.work / name)


def num(value):
    return format(value, ".17g")


def control(circuit, commands, *, temperature=27):
    temp = f".temp {num(temperature)}\n" if temperature is not None else ""
    return (
        "ZPDK45 BSIM4 baseline probe\n.options wnflag=1\n" + temp + "\n".join(circuit)
        + "\n.control\nset numdgt=17\nset filetype=binary\n"
        + "\n".join(commands) + "\nquit\n.endc\n.end\n"
    )


def instance(index, model, width, length, bias, *, fingers=1, ac=None, diffusion=False):
    """Create an independent MOS with ideal gate, drain, source and body drives."""
    nodes = [f"{terminal}{index}" for terminal in TERMINALS]
    drives = [f"v{node} {node} 0 {num(value)}" for node, value in zip(nodes, bias, strict=True)]
    if ac is not None:
        drives = [f"{drive} ac {num(amplitude)}" for drive, amplitude in zip(drives, ac, strict=True)]
    # Matched project-value diffusions, with 0.15 um drawn extension.
    junctions = ""
    if diffusion:
        area, perimeter = num(width * 0.15e-6), num(2 * (width + fingers * 0.15e-6))
        junctions = f" ad={area} as={area} pd={perimeter} ps={perimeter}"
    g, d, s, b = nodes
    return [
        *drives,
        f"m{index} {d} {g} {s} {b} {model} w={num(width)} l={num(length)} nf={fingers}{junctions}",
    ]


def op_save(indices, metrics):
    return [f"@m{index}[{metric}]" for index in indices for metric in metrics]


def save_commands(vectors):
    return ["save " + " ".join(vectors[i:i + 32]) for i in range(0, len(vectors), 32)]


def mos_value(raw, index, metric):
    name = f"@m{index}[{metric}]"
    if metric == "id":
        name = f"i({name})"
    elif metric == "vth":
        name = f"v({name})"
    vector = raw[name]
    if vector.shape != (1,) or vector.dtype.kind != "f":
        raise ValueError(f"expected one real operating point for {name}")
    return float(vector[0])


def model_table(log, model):
    match = re.search(rf"(?m)^\s*model\s+{re.escape(model)}\s*$", log)
    if not match:
        raise ValueError(f"showmod did not list model {model}")
    rows = []
    for line in log[match.end():].lstrip("\n").splitlines():
        if not line.strip():
            break
        row = re.fullmatch(rf"\s*(\w+)\s+({NUMBER})\s*", line)
        if not row:
            raise ValueError(f"unrecognized showmod row: {line.strip()}")
        # ngspice truncates this field to its 11-character table width.
        name = "mtrlcompatmod" if row[1] == "mtrlcompatm" else row[1]
        rows.append((name, float(row[2])))
    if len(rows) < 800 or len(dict(rows)) != len(rows):
        raise ValueError(f"incomplete or duplicate BSIM4 showmod fields for {model}")
    return dict(rows)


def readbacks(log):
    return {
        (model, parameter): float(value)
        for model, parameter, value in re.findall(
            rf"(?m)^@([\w.]+)\[(\w+)\]\s*=\s*({NUMBER})\s*$", log,
        )
    }


def model_limits(log):
    """Find geometry-specific limits that the model parameter query cannot see."""
    blocks = re.findall(
        r"(?m)^Checking parameters for BSIM 4\.8 model (\S+)\n((?:Warning:[^\n]*\n)*)", log,
    )
    return {model: tuple(line for line in warnings.splitlines() if "set to" in line.lower())
            for model, warnings in blocks}


@dataclass(frozen=True)
class SensitivitySample:
    metrics: dict
    requested: float | None = None
    readback: float | None = None
    limit_warnings: tuple = ()

    def limiting_evidence(self):
        if self.requested is None:
            return None
        if self.limit_warnings or not math.isclose(self.readback, self.requested, rel_tol=1e-10):
            return {"requested": self.requested, "readback": self.readback,
                    "limit_warnings": list(self.limit_warnings)}
        return None


def metric_delta(baseline, measured):
    return {metric: measured[metric] - value for metric, value in baseline.items()}


def zero_step_shift(baseline, explicit):
    if any(not math.isclose(explicit[metric], value, rel_tol=1e-9, abs_tol=1e-30)
           for metric, value in baseline.items()):
        return metric_delta(baseline, explicit)
    return None


def central_sensitivity(baseline, minus, plus):
    limited = {side: evidence for side, sample in (("minus", minus), ("plus", plus))
               if (evidence := sample.limiting_evidence()) is not None}
    if limited:
        return None, limited
    scores = {metric: (plus.metrics[metric] - minus.metrics[metric]) / (2 * PERTURBATION * value)
              for metric, value in baseline.items()}
    return scores, {}


def geometry(family):
    return (1e-6, 0.18e-6, 1.8) if family.endswith("thkox") else (1e-6, 0.06e-6, 1.0)


def showmod(spice, family, injection=None):
    card = load_card(family)
    width, length, rail = geometry(family)
    sign = 1 if card.kind == "nmos" else -1
    circuit = [card.render(), *instance(0, card.instance_name, width, length,
                                        (sign * rail, sign * rail, 0, 0))]
    log, _ = spice.run(control(circuit, ["op", "showmod all"]))
    table = model_table(log, card.name)
    expressions = [f"@{card.name}[{key}]" for key in table if key != "version"]
    prints = ["print " + " ".join(expressions[i:i + 16]) for i in range(0, len(expressions), 16)]
    log, _ = spice.run(control(circuit, ["op", *prints]))
    exact = readbacks(log)
    values = {"version": str(table["version"])}
    for key in table.keys() - values.keys():
        value = exact.get((card.name, key))
        if value is None or not math.isclose(value, table[key], rel_tol=5e-6):
            raise ValueError(f"missing or inconsistent full precision showmod readback for {key}")
        values[key] = value

    reference, = measure_sensitivity(spice, card, family, [(None, None)])
    baseline = reference.metrics
    if injection:
        if injection in card.parameters:
            raise ValueError(f"injection requires an omitted default: {injection} is declared")
        original = values[injection]
        # A stored zero needs an absolute step. Use 20% of its zero-default probe step.
        changed = original * 1.2 if original else 0.2 * ZERO_DEFAULT_STEPS[injection]
        injected, = measure_sensitivity(spice, card, family, [(injection, changed)])
        if injected.limiting_evidence():
            status = "ignored" if math.isclose(injected.readback, original, rel_tol=1e-10) else "limited"
            raise ValueError(f"sensitivity validation failed for {injection}: {status} injection "
                             f"(requested {changed}, read back {injected.readback})")
        effect = ("changed measured metrics" if zero_step_shift(baseline, injected.metrics)
                  else "left measured metrics equivalent")
        raise ValueError(f"sensitivity validation failed for {injection}: applied injection "
                         f"(omitted {original}, read back {injected.readback}) {effect}")

    zero_defaults = sorted(key for key, value in values.items()
                           if value == 0 and key not in SELECTORS)
    omitted_zero = set(zero_defaults) - card.parameters.keys()
    perturbable = sorted(key for key, value in values.items()
                         if key != "version" and key not in SELECTORS and value != 0)
    derived, bounded, zero_probes = {}, {}, {}
    for key in sorted(omitted_zero & ZERO_DEFAULT_STEPS.keys()):
        step = ZERO_DEFAULT_STEPS[key]
        zero, minus, plus = measure_sensitivity(spice, card, family, [(key, v) for v in (0, -step, step)])
        zero_probes[key] = {
            "absolute_step": step, "zero_step_delta": metric_delta(baseline, zero.metrics),
            "minus_step_delta": metric_delta(baseline, minus.metrics),
            "plus_step_delta": metric_delta(baseline, plus.metrics),
        }
        for side, sample in (("zero", zero), ("minus", minus), ("plus", plus)):
            if evidence := sample.limiting_evidence():
                bounded.setdefault(key, {})[side] = evidence
        if shift := zero_step_shift(baseline, zero.metrics):
            derived[key] = shift

    ledger = {}
    dominant = []
    for start in range(0, len(perturbable), 24):
        keys = perturbable[start:start + 24]
        omitted = [key for key in keys if key not in card.parameters]
        if omitted:
            samples = measure_sensitivity(spice, card, family, [(key, values[key]) for key in omitted])
            for key, sample in zip(omitted, samples, strict=True):
                if evidence := sample.limiting_evidence():
                    bounded[key] = {"zero": evidence}
                if shift := zero_step_shift(baseline, sample.metrics):
                    derived[key] = shift
        keys = [key for key in keys if key not in derived and key not in bounded]
        if not keys:
            continue
        variants = [(key, values[key] * factor)
                    for key in keys for factor in (1 - PERTURBATION, 1 + PERTURBATION)]
        results = measure_sensitivity(spice, card, family, variants)
        for index, key in enumerate(keys):
            minus, plus = results[2 * index:2 * index + 2]
            scores, limits = central_sensitivity(baseline, minus, plus)
            if limits:
                bounded[key] = limits
                continue
            if key not in card.parameters and max(map(abs, scores.values())) > DOMINANT:
                dominant.append(key)
            ledger[key] = scores
    parameters = {
        key: {"value": value, "declared": key in card.parameters,
              "normalized_sensitivity": ledger.get(key)}
        for key, value in values.items()
    }
    parameters["level"] = {"value": 54, "declared": True, "normalized_sensitivity": None}
    return {
        "ledger": "DefaultDominanceLedger v0", "family": family, "parameters": parameters,
        "operating_point": {"width_m": width, "length_m": length, "rail_v": rail,
                            "temperature_c": 27, "vbs_v": 0, "linear_drain_magnitude_v": 0.05,
                            "ss_gate_magnitude_v": 0.1, "ss_difference_step_v": 0.001},
        "baseline_metrics": baseline, "relative_parameter_step": PERTURBATION,
        "metric_units": {"Vth": "V", "Ion": "A", "Ioff": "A", "SS": "V/decade", "DIBL": "V/V",
                         "gm": "S", "gds": "S", "Cgg": "F", "Cgd": "F"},
        "model_tnom_unit": "K",
        "dominance_threshold": DOMINANT, "undeclared_dominant_params": dominant,
        "undeclared_dominant_count": len(dominant),
        "undeclared_dominant_complete": not (omitted_zero or derived or
                                             (bounded.keys() - card.parameters.keys())),
        "unassessed_zero_default_count": len(omitted_zero - zero_probes.keys()),
        "zero_default_probes": zero_probes,
        "non_perturbed": {"discrete": sorted(SELECTORS), "identifier": ["level", "version"],
                          "zero_relative_step": zero_defaults, "derived_override_shift": derived,
                          "bounded_at_limit": bounded},
    }


def measure_sensitivity(spice, card, family, variants):
    width, length, rail = geometry(family)
    sign = 1 if card.kind == "nmos" else -1
    biases = [(rail, rail), (0, rail), (0, 0.05), (0.099, 0.05), (0.101, 0.05)]
    circuit, prints = [], []
    for index, (parameter, value) in enumerate(variants):
        model = f"probe{index:03d}"
        name = model + (".1" if "." in card.name else "")
        changes = {}
        if parameter:
            # The BSIM4 query returns Kelvin, but the card expects Celsius.
            argument = value - 273.15 if parameter == "tnom" else value
            changes[parameter] = num(argument)
            prints.append(f"print @{name}[{parameter}]")
        circuit.append(card.render(name, **changes))
        for offset, (gate, drain) in enumerate(biases):
            circuit.extend(instance(5 * index + offset, model, width, length,
                                    (sign * gate, sign * drain, 0, 0)))
    vectors = op_save(range(5 * len(variants)), OP_METRICS)
    log, _ = spice.run(control(circuit, [*save_commands(vectors), "op", *prints, "write op.raw all"]))
    exact = readbacks(log)
    limits = model_limits(log)
    raw = spice.raw("op.raw")
    results = []
    for index, (parameter, value) in enumerate(variants):
        name = f"probe{index:03d}" + (".1" if "." in card.name else "")
        readback = exact.get((name, parameter))
        if parameter and (readback is None or not math.isfinite(readback)):
            raise ValueError(f"sensitivity validation failed for {parameter}: missing finite readback")
        on, off, linear, ss_lo, ss_hi = range(5 * index, 5 * index + 5)
        current_lo, current_hi = [abs(mos_value(raw, point, "id")) for point in (ss_lo, ss_hi)]
        slope = (math.log10(current_hi) - math.log10(current_lo)) / 0.002
        metrics = {
            "Vth": mos_value(raw, linear, "vth"),
            "Ion": abs(mos_value(raw, on, "id")),
            "Ioff": abs(mos_value(raw, off, "id")),
            "SS": 1 / slope,
            "DIBL": (mos_value(raw, linear, "vth") - mos_value(raw, off, "vth")) / (rail - 0.05),
            **{metric: mos_value(raw, on, source)
               for metric, source in (("gm", "gm"), ("gds", "gds"), ("Cgg", "cgg"), ("Cgd", "cgd"))},
        }
        if not all(map(math.isfinite, metrics.values())):
            raise ValueError("nonfinite sensitivity metric")
        results.append(SensitivitySample(metrics, value, readback, limits.get(name, ())))
    return results


def batch600(spice):
    card = load_card("nfet_core")
    # Same 120 distinct geometries and biases at five temperatures.
    points = list(product(
        (0.25e-6, 0.5e-6, 1e-6), (0.06e-6, 0.09e-6, 0.18e-6, 0.72e-6, 1.8e-6),
        (0.25, 1.0), (0.05, 0.8), (-0.2, 0),
    ))
    temperatures = (-40, 0, 27, 85, 125)
    metrics = ("id", "gm", "gds", "cgg", "cgd")
    circuit = [card.render()]
    for index, (width, length, gate, drain, body) in enumerate(points):
        circuit.extend(instance(index, card.instance_name, width, length, (gate, drain, 0, body)))
    commands = save_commands(op_save(range(len(points)), metrics))
    # Linux's wait4 high-water mark can carry the Python parent's RSS through
    # fork/exec. Read the simulator's own post-exec high-water mark after writing.
    (spice.work / "peak-rss.sh").write_text(
        'while IFS= read -r row; do\n'
        '    case "$row" in VmHWM:*) printf "%s\\n" "$row" > peak-rss.txt; exit 0;; esac\n'
        'done < "/proc/$PPID/status"\n'
        'exit 1\n',
        encoding="ascii",
    )
    commands.extend(("foreach temperature " + " ".join(map(str, temperatures)),
                     "set temp=$temperature", "op", "write batch.raw all",
                     "set appendwrite", "destroy $curplot", "end",
                     "shell exec /bin/sh peak-rss.sh"))
    _, eval_seconds = spice.run(control(circuit, commands, temperature=None))
    memory = re.fullmatch(r"VmHWM:[ \t]+([1-9][0-9]*) kB\n",
                          (spice.work / "peak-rss.txt").read_text(encoding="ascii"))
    if not memory:
        raise ValueError("could not measure the ngspice resident-memory high-water mark")
    start = perf_counter()
    plots = raw_plots(spice.work / "batch.raw")
    if len(plots) != len(temperatures):
        raise ValueError(f"expected {len(temperatures)} temperature plots")
    result = []
    for names, array in plots:
        raw = dict(zip(names, array.T, strict=True))
        if array.shape != (1, len(points) * len(metrics)):
            raise ValueError(f"unexpected temperature plot dimensions {array.shape}")
        result.append([[mos_value(raw, index, metric) for metric in metrics]
                       for index in range(len(points))])
    parse_seconds = perf_counter() - start
    checks = []
    relative_tolerance, zero_tolerance = 1e-12, 1e-30
    for temp_index, point_index in enumerate((0, 29, 59, 89, 119)):
        temperature = temperatures[temp_index]
        width, length, gate, drain, body = points[point_index]
        lines = instance(0, card.instance_name, width, length, (gate, drain, 0, body))
        log, _ = spice.run(control(
            [card.render(), *lines],
            ["op", *(f"print {vector}" for vector in op_save([0], metrics))],
            temperature=temperature,
        ))
        scalars = readbacks(log)
        if set(scalars) != {("m0", metric) for metric in metrics}:
            raise ValueError("missing or unexpected ASCII control scalars")
        ascii_values = np.array([scalars["m0", metric] for metric in metrics])
        binary_values = np.array(result[temp_index][point_index])
        nonzero = binary_values != 0
        absolute_error = np.abs(ascii_values - binary_values)
        relative_error = absolute_error[nonzero] / np.abs(binary_values[nonzero])
        max_relative_error = float(np.max(relative_error, initial=0))
        if not (max_relative_error <= relative_tolerance
                and np.all(absolute_error[~nonzero] <= zero_tolerance)):
            raise ValueError(f"binary and ASCII outputs disagree at {temperature} C, point {point_index}")
        checks.append({
            "point_index": temp_index * len(points) + point_index, "temperature_c": temperature,
            "max_nonzero_relative_error": max_relative_error,
            "ascii_values": dict(zip(metrics, ascii_values.tolist(), strict=True)),
            "binary_values": dict(zip(metrics, binary_values.tolist(), strict=True)),
        })
    targets, families = 84, len(LIBRARIES)
    return {
        "point_count": len(points) * len(temperatures), "family": "nfet_core",
        "temperatures_c": temperatures, "points_per_temperature": len(points),
        "ascii_control_count": len(checks), "ascii_controls": checks, "ascii_control_pass": True,
        "ascii_relative_tolerance": relative_tolerance, "ascii_exact_zero_tolerance": zero_tolerance,
        "eval_seconds": eval_seconds, "parse_seconds": parse_seconds, "peak_rss_kb": int(memory[1]),
        "scratch_storage": "dev_shm" if spice.work.parent == Path("/dev/shm") else "tmpdir",
        "projection": {"targets": targets, "families": families, "batches_per_target_family": 1,
                       "includes": ["eval_seconds", "parse_seconds"]},
        "projected_84t_hours": (eval_seconds + parse_seconds) * targets * families / 3600,
    }


def legacy_thkox():
    nmos = load_card("nfet_thkox", LEGACY_THKOX).parameters
    pmos = load_card("pfet_thkox", LEGACY_THKOX).parameters
    vsat = float(nmos["vsat"])
    n_capmod, p_capmod = int(nmos["capmod"]), int(pmos["capmod"])
    return {
        "source": LEGACY_THKOX.relative_to(ROOT).as_posix(),
        "nfet_thkox_vsat_m_per_s": vsat, "nfet_thkox_vsat_ceiling_m_per_s": 1.6e5,
        "nfet_thkox_vsat_over_ceiling": vsat > 1.6e5,
        "nfet_thkox_capmod": n_capmod, "pfet_thkox_capmod": p_capmod,
        "capmod_mismatch": n_capmod != p_capmod,
    }


def ks3_seam(spice, *, upper_vth0_offset=0):
    seam = 0.72e-6
    # ngspice accepts either bin within 1 nm of an edge. Probe on both sides
    # beyond that overlap, and independently record the actual at-seam choice.
    half_step = 1.25e-9
    lengths = [seam + offset * half_step for offset in range(-4, 5)]
    results = {}
    for family in ("nfet_thkox", "pfet_thkox"):
        card = load_card(family)
        sign = 1 if card.kind == "nmos" else -1
        upper = {}
        if upper_vth0_offset:
            upper["vth0"] = num(float(card.parameters["vth0"]) + sign * upper_vth0_offset)
        circuit = [
            card.render("single"),
            card.render("split.1", lmin="0", lmax=num(seam), wmin="0", wmax="20u"),
            card.render("split.2", lmin=num(seam), lmax="20u", wmin="0", wmax="20u", **upper),
        ]
        biases = list(product((0.4, 0.9, 1.8), (0.05, 1.8)))
        count = len(lengths) * len(biases)
        for index, (model, (gate, drain), length) in enumerate(product(
            ("single", "split"), biases, lengths,
        )):
            circuit.extend(instance(index, model, 1e-6, length, (sign * gate, sign * drain, 0, 0)))
        center = len(lengths) // 2
        indices = [f"m{count + center + offset}" for offset in (-1, 0, 1)]
        log, _ = spice.run(control(
            circuit, [*save_commands(op_save(range(2 * count), ["id"])), "op",
                      "show " + " ".join(indices), "write op.raw all"],
        ))
        selection = {}
        for devices, models in re.findall(r"(?m)^ +device +(.+)\n +model +(.+)$", log):
            selection.update(zip(devices.split(), models.split(), strict=True))
        chosen = [selection.get(index) for index in indices]
        if chosen[0] != "split.1" or chosen[1] not in ("split.1", "split.2") or chosen[2] != "split.2":
            raise ValueError(f"{family} bin-seam bin selection did not straddle the seam: {chosen}")
        raw = spice.raw("op.raw")
        data = np.array([mos_value(raw, index, "id") for index in range(2 * count)])
        single, split = data.reshape(2, len(biases), len(lengths))
        # Second-order one-sided derivatives at h and h/2. For an identical
        # bin split the residual must converge like the single-card control.
        def slope_gap(values, stride):
            left = (3 * values[:, center] - 4 * values[:, center - stride]
                    + values[:, center - 2 * stride]) / (2 * stride * half_step)
            right = (-3 * values[:, center] + 4 * values[:, center + stride]
                     - values[:, center + 2 * stride]) / (2 * stride * half_step)
            return np.abs(left - right)

        fine, coarse = slope_gap(split, 1), slope_gap(split, 2)
        results[family] = {
            "max_single_vs_split_a": float(np.max(np.abs(single - split))),
            "max_fine_slope_gap_a_per_m": float(np.max(fine)),
            "max_coarse_slope_gap_a_per_m": float(np.max(coarse)),
            "bins_below_at_above_seam": chosen,
            "c1": bool(np.array_equal(single, split) and np.all(fine <= coarse)),
        }
    return {
        "pass": all(result["c1"] for result in results.values()),
        "comparison": "single shipped card versus two geometry bins",
        "upper_bin_vth0_magnitude_offset_v": upper_vth0_offset,
        "seam_m": seam, "fine_step_m": half_step, "families": results,
    }


def clamp_probe(spice, card):
    circuit = [card.render(capmod=3, xpart=0.5)]
    for index, fingers in enumerate((2, 4)):
        circuit.extend(instance(index, card.instance_name, fingers * 1e-6, 0.06e-6,
                                (0.9, 0.1, 0.1, 0), fingers=fingers))
    log, _ = spice.run(control(circuit, ["op", "showmod all"]))
    effective = model_table(log, card.name)["capmod"]
    if effective != 2:
        raise ValueError(f"CAPMOD=3 clamp probe expected CAPMOD=2, read back {effective}")
    return {"requested_capmod": 3, "effective_capmod": int(effective), "fingers": [2, 4]}


def vds_bias(gate, differential):
    return gate, 0.1 + differential / 2, 0.1 - differential / 2, 0


def ac_bench(spice, card, fingers, points):
    """Measure terminal currents driven by specified AC voltage directions."""
    circuit = [card.render()]
    for index, (bias, ac) in enumerate(points):
        circuit.extend(instance(index, card.instance_name, fingers * 1e-6, 0.06e-6,
                                bias, fingers=fingers, ac=ac, diffusion=True))
    currents = [f"i(v{terminal}{index})" for index in range(len(points)) for terminal in TERMINALS]
    voltages = [f"v({terminal}{index})" for index in range(len(points)) for terminal in TERMINALS]
    charges = op_save(range(len(points)), [f"q{terminal}" for terminal in TERMINALS])
    commands = [*save_commands(currents + charges + voltages), "op", "write dc.raw all",
                "ac lin 1 1meg 1meg", "write ac.raw all"]
    spice.run(control(circuit, commands))
    dc, ac = spice.raw("dc.raw"), spice.raw("ac.raw")
    if dc[currents[0]].shape != (1,) or ac[currents[0]].shape != (1,):
        raise ValueError("expected one point for each circuit in the AC probe")
    frequency = ac["frequency"][0]
    if frequency != 1e6 or ac[currents[0]].dtype.kind != "c":
        raise ValueError("expected complex 1 MHz AC results")
    capacitance = (-np.array([ac[name][0].imag for name in currents]) / (2 * math.pi * frequency.real))
    current = -np.array([dc[name][0] for name in currents])
    charge = np.array([dc[name][0] for name in charges])
    voltage = np.array([dc[name][0] for name in voltages])
    return tuple(values.reshape(-1, 4) for values in (capacitance, current, charge, voltage))


def closed_loop_residual(weights, capacitance, charge):
    residual = np.array(weights) @ capacitance
    qmax = float(np.max(np.abs(charge)))
    if qmax <= 0:
        raise ValueError("closed-loop normalization requires nonzero measured charge")
    relative = float(max(abs(residual)) / qmax)
    return {
        "qmax_intrinsic_c": qmax, "terminal_residual_c": residual.tolist(),
        "relative_residual": relative, "threshold": 1e-5, "pass": relative <= 1e-5,
    }


def closed_loop(spice, card, fingers):
    # Split the Vds edges before sampling so the quadrature stays one-sided at zero.
    corners = ((0.65, -0.07), (0.65, 0), (0.65, 0.11), (0.95, 0.11),
               (0.95, 0), (0.95, -0.07), (0.65, -0.07))
    samples_per_segment = 128
    points, weights, expected_coordinates = [], [], []

    def terminal_bias(vgs, vds):
        source = 0.1 - vds / 2
        return np.array(vds_bias(source + vgs, vds))

    for start, end in zip(corners, corners[1:]):
        start, end = np.array(start), np.array(end)
        voltage = terminal_bias(*start)
        delta = terminal_bias(*end) - voltage
        amplitude = max(abs(delta))
        direction = delta / amplitude
        for index in range(samples_per_segment):
            midpoint = (index + 0.5) / samples_per_segment
            points.append((voltage + midpoint * delta, direction))
            weights.append(amplitude / samples_per_segment)
            expected_coordinates.append(start + midpoint * (end - start))
    capacitance, _, charge, voltage = ac_bench(spice, card, fingers, points)
    measured_coordinates = voltage[:, :2] - voltage[:, 2, None]
    coordinate_error = float(np.max(np.abs(measured_coordinates - expected_coordinates)))
    if coordinate_error > 1e-14:
        raise ValueError(f"measured (Vgs, Vds) contour differs from the rectangle by {coordinate_error} V")
    return {
        "samples": len(points), "samples_per_segment": samples_per_segment,
        "terminal_order": list(TERMINALS), "vgs_vds_vertices_v": corners,
        "max_vgs_vds_coordinate_error_v": coordinate_error,
        **closed_loop_residual(weights, capacitance, charge),
    }


def zero_bias(spice, card, fingers):
    step = 1e-6
    differentials = step * np.array([-2, -1, 0, 1, 2])
    points = [(vds_bias(0.9, value), excitation)
              for value, excitation in product(differentials, np.eye(4))]
    columns, current, _, _ = ac_bench(spice, card, fingers, points)
    matrices = columns.reshape(-1, 4, 4).transpose(0, 2, 1)
    left = 2 * matrices[1] - matrices[0]
    right = 2 * matrices[3] - matrices[4]
    exact_zero = matrices[2]
    off_diagonal = ~np.eye(4, dtype=bool)
    cusp = np.abs(right - left)
    dominant = np.unravel_index(np.argmax(cusp * off_diagonal), cusp.shape)
    def gate_symmetry(values):
        error = float(abs((values[2] - values[1]) / exact_zero[0, 0]))
        return {"relative_error": error, "threshold": 1e-6, "pass": error <= 1e-6}

    minimum = float(np.min(np.diagonal(matrices, axis1=1, axis2=2)))
    # Source/drain differential current cancels common gate and junction current.
    terminals = current.reshape(-1, 4, 4)[:, 0, :]
    drain = terminals[:, 1]
    ids = (drain - terminals[:, 2]) / 2
    dc = np.column_stack((drain, ids))
    drain_left, slope_left = (3 * dc[2] - 4 * dc[1] + dc[0]) / (2 * step)
    drain_right, slope_right = (-3 * dc[2] + 4 * dc[3] - dc[4]) / (2 * step)
    return {
        "vds_v": differentials.tolist(), "gate_v": 0.9, "common_mode_v": 0.1,
        "terminal_order": list(TERMINALS), "zero_capacitance_matrix_f": exact_zero.tolist(),
        "minimum_self_capacitance_f": minimum, "minimum_self_capacitance_pass": minimum > 0,
        "gate_row_sd_asymmetry": gate_symmetry(exact_zero[0, :]),
        "gate_col_sd_asymmetry": gate_symmetry(exact_zero[:, 0]),
        "gummel": {
            "differential_current_a": ids.tolist(), "terminal_drain_current_a": drain.tolist(),
            "max_terminal_drain_odd_residual_a": float(max(abs(drain + drain[::-1]))),
            "terminal_drain_left_slope_s": float(drain_left),
            "terminal_drain_right_slope_s": float(drain_right),
            "max_differential_odd_residual_a": float(max(abs(ids + ids[::-1]))),
            "left_slope_s": float(slope_left), "right_slope_s": float(slope_right),
            "slope_gap_s": float(abs(slope_left - slope_right)),
            "relative_slope_gap": float(abs(slope_left - slope_right)
                                        / max(abs(slope_left), abs(slope_right))),
        },
        "mutual_cusp": {
            "one_sided_step_f": float(cusp[dominant]),
            "terminal_pair": "".join(TERMINALS[index] for index in dominant),
            "zero_vs_left_max_f": float(np.max(abs(exact_zero - left)[off_diagonal])),
            "zero_vs_right_max_f": float(np.max(abs(exact_zero - right)[off_diagonal])),
            "left_limit_matrix_f": left.tolist(), "right_limit_matrix_f": right.tolist(),
        },
    }


def switch_bench(spice, card, fingers):
    vin = np.linspace(0, 1, 1025)
    hold_time = 5.25e-9
    circuit = [card.render(), ".options reltol=1e-6 vntol=1e-9 abstol=1e-15",
               "vclock clk 0 pulse(0 1 0.1n 0.05n 0.05n 5n 20n)"]
    nodes = {"bootstrapped": [], "plain": []}
    for index, value in enumerate(vin):
        circuit.append(f"vin{index} in{index} 0 {num(value)}")
        for mode in nodes:
            name = f"{mode}{index}"
            gate = "clk"
            if mode == "bootstrapped":
                gate = f"g{name}"
                circuit.append(f"e{name} {gate} 0 clk 0 {num(1 + value)}")
            circuit.extend([
                f"m{name} o{name} {gate} in{index} 0 {card.instance_name} "
                f"w={fingers}u l=60n nf={fingers}",
                f"c{name} o{name} 0 200f",
                f".ic v(o{name})=0",
            ])
            nodes[mode].append(f"v(o{name})")
    commands = save_commands(nodes["bootstrapped"] + nodes["plain"])
    commands += [f"tran 20p {num(hold_time)} 0 20p", "write switch.raw all"]
    spice.run(control(circuit, commands))
    raw = spice.raw("switch.raw")
    time = raw["time"]
    if time.dtype.kind != "f" or len(time) < 2 or not (np.diff(time) > 0).all() or time[-1] < hold_time:
        raise ValueError("incomplete or invalid switch transient")
    results = {}
    lsb = 1 / 1024
    for mode, vectors in nodes.items():
        sampled = np.array([np.interp(hold_time, time, raw[node]) for node in vectors])
        fitted_line = sampled[0] + vin * (sampled[-1] - sampled[0])
        results[mode] = {
            "max_endpoint_inl_lsb": float(np.max(np.abs(sampled - fitted_line)) / lsb),
            "max_absolute_sample_error_lsb": float(np.max(np.abs(sampled - vin)) / lsb),
            "output_at_zero_v": float(sampled[0]), "output_at_full_scale_v": float(sampled[-1]),
        }
    threshold = 0.002
    return {
        "sample_codes": len(vin), "lsb_v": lsb, "hold_time_s": hold_time,
        "clock_delay_s": 0.1e-9, "track_time_s": 5e-9, "clock_edge_time_s": 0.05e-9,
        "hold_capacitance_f": 200e-15, "threshold_lsb": threshold, **results,
        "ks4_pass": results["bootstrapped"]["max_endpoint_inl_lsb"] < threshold,
    }


def vds0(spice):
    card = load_card("nfet_core")
    clamp = clamp_probe(spice, card)
    card = replace(card, parameters={**card.parameters, "capmod": "2", "xpart": "0.5"})
    seam = ks3_seam(spice)
    mismatched_seam = ks3_seam(spice, upper_vth0_offset=0.05)
    if any(family["c1"] for family in mismatched_seam["families"].values()):
        raise ValueError("bin-seam C1 check missed the mismatched-bin control")
    fingers_results = {}
    for fingers in (2, 4):
        fingers_results[str(fingers)] = {
            "closed_loop": closed_loop(spice, card, fingers),
            **zero_bias(spice, card, fingers),
            "switch": switch_bench(spice, card, fingers),
        }
    return {
        "family": "nfet_core", "requested_capmod": 2, "effective_capmod": 2, "xpart": 0.5,
        "fingers": fingers_results, "ks3_pass": seam["pass"], "tests_shipped_seam": False,
        "ks3_identical_split_c1": seam["pass"], "ks3": seam,
        "ks3_mismatched_split_control": mismatched_seam,
        "ks4_pass": all(row["switch"]["ks4_pass"] for row in fingers_results.values()),
        "legacy_thkox": legacy_thkox(),
        "model_form_limits_v0": {
            "model": "BSIM4.8", "source_file": "b4ld.c",
            "vds0_mutual_capacitance_cusp": {
                "description": "Drain/source mode selection at Vds=0 can give different "
                               "one-sided terminal charge derivatives at the exact origin.",
                "observed": all(row["mutual_cusp"]["one_sided_step_f"] > 0
                                for row in fingers_results.values()),
            },
            "capmod3_clamp_probe": clamp, "capmod3_unsupported_clamped_to_2": True,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="probe", required=True)
    ledger = commands.add_parser("showmod", help="measure default parameter dominance")
    ledger.add_argument("--family", choices=LIBRARIES, required=True)
    ledger.add_argument("--inject-default", choices=["dsub", "k1"], help="run the 20%% negative control")
    timing = commands.add_parser("batch600", help="measure batch runtime and check binary results")
    capacitance = commands.add_parser("vds0", help="measure the zero-drain crossover and hold error")
    capacitance.add_argument("--capmod", type=int, choices=[2, 3], default=2)
    for command in (ledger, timing, capacitance):
        command.add_argument("--out", type=Path, required=True, help="new private JSON receipt")
    args = parser.parse_args(argv)
    if args.probe == "vds0" and args.capmod == 3:
        parser.error("BSIM4 CAPMOD=3 unsupported in ngspice-44.2 (clamped to 2)")
    try:
        with output_parent(args.out) as destination, scratch_directory() as work:
            spice = Spice(Path(work))
            if args.probe == "showmod":
                result = showmod(spice, args.family, args.inject_default)
            elif args.probe == "batch600":
                result = batch600(spice)
            else:
                result = vds0(spice)
            receipt = {"schema_version": 1, "probe": args.probe, "ngspice_version": spice.version,
                       **result}
            atomic_json(*destination, receipt)
    except (OSError, ValueError, ArithmeticError, KeyError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
