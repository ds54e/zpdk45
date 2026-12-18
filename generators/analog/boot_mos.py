# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Source-tied sampling MOS, optional series cascode and SPICE fixtures."""

import math
import re
import subprocess
from dataclasses import dataclass, replace
from types import MappingProxyType

from checks.common import single_thread_env
from generators.klayout.manifest import executable
from generators.pcells.mos import MOSGeometry, mos
from generators.pcells.tapvia import Inputs, ROOT, tap
from generators.pcells.thkox import contracts, thkox
from tools.strict_io import SIM_ERROR, parse_strict_json

CORE, THKOX = "nfet_core", "nfet_thkox"
PINS = ("IN", "G", "OUT")

MODEL = ROOT / "models/lib/v40/zpdk45_v40_corner.lib"
VDD = 1.0
STEP_S = 50e-12
PAIRS = (("Vgs", 1, 2), ("Vds", 0, 2), ("Vgd", 1, 0), ("Vgb", 1, 3))
CASES = ("nominal", "bypass", "repaired")


@dataclass(frozen=True)
class Transistor:
    name: str
    nodes: tuple[str, str, str, str]  # D, G, S, B
    device: str
    W: float
    L: float

    def cdl(self):
        return f"{self.name} {' '.join(self.nodes)} {self.device} W={self.W:g}n L={self.L:g}n"


def switches(*, W=1000, L=None, device=CORE, cascode=False, root=ROOT):
    """Validate nm dimensions. The device option selects the cascode family."""
    if type(cascode) is not bool or device not in (CORE, THKOX) or (device == THKOX and not cascode):
        raise ValueError("Choose a core sampler with an optional core or thick-oxide cascode")
    inputs = Inputs(root)
    core_params = dict(W=W, L=50, NF=1, M=1)
    inputs.parameters(CORE, core_params)
    if device == THKOX:
        contract = contracts(root)[THKOX]
        length = contract["parameters"]["L"]
        L = length["values"][0] if L is None else L
        inputs.validate_parameters(contract, core_params | dict(L=L, body="tied", dummies="off"))
        if L not in length["values"]:
            raise ValueError("L must be a declared thick-oxide length")
    else:
        L = 50 if L is None else L
        inputs.parameters(CORE, core_params | dict(L=L))
        if L != 50:
            raise ValueError("L must be 50 nm for the calibrated core switch")
    sampler = Transistor("Msample", ("MID" if cascode else "IN", "G", "OUT", "OUT"), CORE, float(W), 50)
    if not cascode:
        return (sampler,)
    return sampler, Transistor("Mcascode", ("IN", "CAS", "MID", "MID"), device, float(W), float(L))


def _box(r):
    return r.x1, r.y1, r.x2, r.y2


def _layer(inputs, name, purpose="drawing"):
    layer = inputs.layers[name]
    return layer["gds_layer"], layer["purposes"][purpose]


def _space(inputs, layer):
    return max(inputs.rule_dbu(rule) for rule in inputs.rules
               if layer in rule["layers"] and rule["kind"] in ("space", "wide_space"))


def _move(r, dx=0, dy=0):
    return replace(r, x1=r.x1 + dx, x2=r.x2 + dx, y1=r.y1 + dy, y2=r.y2 + dy)


def _tied_core(inputs, **params):
    unit = mos(CORE, **params)
    well, = unit.terminals["B"]
    source, = unit.terminals["S"]
    size = inputs.resolve({"tap_minimum": True})
    stack = tap(kind="ptap", W=size, L=size, root=inputs.root)
    pad, = (r for r in stack if r.layer == source.layer)
    # Centre the tap vertically for the full single-finger width range.
    dx = int(well.x1 - max(r.x2 for r in stack) - _space(inputs, "metal1"))
    dy = int((well.y1 + well.y2) // (2 * inputs.grid) * inputs.grid)
    local = [_move(r, dx, dy) for r in stack]
    tap_well, = (r for r in local if r.layer == well.layer)
    pad = _move(pad, dx, dy)
    body = inputs.rectangle("pwell", (tap_well.x1, min(well.y1, tap_well.y1), well.x2,
                                      max(well.y2, tap_well.y2)))
    width = inputs.rule("METAL1.1")
    strap_top = source.y1 + width
    # Fill any subminimum notch between the source strap and the tap pad.
    leg_right = pad.x2 if 0 < pad.y1 - strap_top < inputs.rule("METAL1.2") else pad.x1 + width
    routes = (inputs.rectangle("metal1", (pad.x1, source.y1, leg_right, pad.y2)),
              inputs.rectangle("metal1", (pad.x1, source.y1, source.x2, strap_top)))
    shapes = tuple(r for r in (*unit.rectangles, *local) if r.layer != well.layer)
    return MOSGeometry((*shapes, body, *routes), dict(unit.terminals, B=(pad,)))


def _unit(inputs, transistor):
    params = dict(W=transistor.W, L=transistor.L, NF=1, M=1, root=inputs.root)
    unit = thkox(THKOX, **params) if transistor.device == THKOX else _tied_core(inputs, **params)
    pwell = _layer(inputs, "pwell")
    body, = (r for r in unit.rectangles if (r.layer, r.datatype) == pwell)
    minimum, band, enclosure = (inputs.rule(f"PRJ.DNW34.{i}") for i in (1, 2, 3))
    ring = max(band, inputs.rule("WELL.4"))
    border = ring + max(enclosure, inputs.rule("WELL.2"))
    left, bottom = body.x1 - border, body.y1 - border
    right = max(body.x2 + border, left + minimum)
    top = max(body.y2 + border, bottom + minimum)
    tub = inputs.rectangle("dnwell_iso", (left, bottom, right, top))
    # Cover the entire inner edge of the tub, keeping the pwell clear of the ring.
    walls = ((left, bottom, right, bottom + ring), (left, top - ring, right, top),
             (left, bottom + ring, left + ring, top - ring),
             (right - ring, bottom + ring, right, top - ring))
    size = inputs.resolve({"tap_minimum": True})
    stack = tap(kind="ntap", W=size, L=size, root=inputs.root)
    nwell, metal1 = (_layer(inputs, name) for name in ("nwell", "metal1"))
    well, = (r for r in stack if (r.layer, r.datatype) == nwell)
    # The bottom wall already encloses the tap active.
    tap_shapes = tuple(_move(r, tub.x1 - well.x1, tub.y1 - well.y1) for r in stack if r != well)
    pad, = (r for r in tap_shapes if (r.layer, r.datatype) == metal1)
    return MOSGeometry((*unit.rectangles, tub, *(inputs.rectangle("nwell", box) for box in walls), *tap_shapes),
                       dict(unit.terminals, DNW=(pad,)))


def _series(inputs, a, b):
    # Both single-finger diffusions have the same pad height when placed at y=0.
    size, enc = (inputs.rule(rule) for rule in ("VIA1.1", "METAL1.4"))
    cuts = [(r.x1 + enc, r.y2 - enc - size, r.x1 + enc + size, r.y2 - enc) for r in (a, b)]
    if cuts[0][1] != cuts[1][1]:
        raise ValueError("Series terminals must share a routing track")
    vias = tuple(inputs.rectangle("via1", cut) for cut in cuts)
    strap = inputs.rectangle("metal2", inputs.landing("metal2", [("via1", cut) for cut in cuts]))
    return vias, strap


def _layout(inputs, devices):
    overlay = parse_strict_json((inputs.root / "tech/dnwell_erc.json").read_bytes(), "Deep n-well rules")
    inputs.layers.update({row["name"]: row for row in overlay["layers"]})
    inputs.rules.extend(overlay["rules"])
    unit = _unit(inputs, devices[0])
    shapes = list(unit.rectangles)
    ports = dict(zip(PINS, (unit.terminals[t] for t in ("D", "G", "S")), strict=True))
    series_strap = None
    if len(devices) == 2:
        cascode = _unit(inputs, devices[1])
        gap = max(_space(inputs, "metal1"), _space(inputs, "metal2"), inputs.rule("WELL.2"))
        dx = int(max(r.x2 for r in shapes) - min(r.x1 for r in cascode.rectangles) + gap)
        shapes.extend(_move(r, dx) for r in cascode.rectangles)
        drain, gate, source, bias = (_move(cascode.terminals[t][0], dx) for t in ("D", "G", "S", "DNW"))
        vias, series_strap = _series(inputs, ports["IN"][0], source)
        shapes.extend((*vias, series_strap))
        sampler_bias, = unit.terminals["DNW"]
        shapes.append(inputs.rectangle("metal1", (sampler_bias.x1, min(sampler_bias.y1, bias.y1),
                                                  bias.x2, max(sampler_bias.y2, bias.y2))))
        ports.update(IN=(drain,), CAS=(gate,))
    ports["DNW"] = unit.terminals["DNW"]
    if series_strap is not None:
        ports["MID"] = (series_strap,)
    return MOSGeometry(tuple(shapes), MappingProxyType(ports))


def boot_mos(*, root=ROOT, **parameters):
    """Return layout rectangles and port access without loading KLayout."""
    return _layout(Inputs(root), switches(root=root, **parameters))


def write_views(gds, cdl, *, root=ROOT, **parameters):
    """Write deterministic GDS and matching CDL with a shared DNW bias port."""
    inputs = Inputs(root)
    devices = switches(root=root, **parameters)
    geometry = _layout(inputs, devices)
    from klayout import db

    name = "boot_mos_cascode" if len(devices) == 2 else "boot_mos"
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm / 1000)
    cell = layout.create_cell(name)
    for r in geometry.rectangles:
        cell.shapes(layout.layer(r.layer, r.datatype)).insert(db.Box(*_box(r)))
    grid = int(inputs.grid)
    for pin, (r,) in geometry.terminals.items():
        metal = "metal2" if pin == "MID" else "metal1"
        labels = cell.shapes(layout.layer(*_layer(inputs, metal, "label")))
        x = (r.x1 + r.x2) // (2 * grid) * grid
        y = (r.y1 + r.y2) // (2 * grid) * grid
        labels.insert(db.Text(pin, db.Trans(x, y)))
    options = db.SaveLayoutOptions()
    options.set_format_from_filename("switch.gds")
    options.gds2_write_timestamps = False
    layout.write(str(gds), options)
    with open(cdl, "w", encoding="ascii", newline="\n") as out:
        out.write("\n".join((f".SUBCKT {name} {' '.join(geometry.terminals)}",
                             *(device.cdl() for device in devices), f".ENDS {name}", "")))


def pelgrom_sigma(transistor):
    """Single-device local threshold spread in volts using drawn area."""
    variation = parse_strict_json((ROOT / "tech/variation.json").read_bytes(), "MOS variation")
    coefficients = variation["local"]["mos"][transistor.device]
    if "by_drawn_length_nm" in coefficients:
        coefficients = coefficients["by_drawn_length_nm"][f"{transistor.L:g}"]
    a_vt = coefficients["A_VT_mv_um"] * 1e-3
    w, length = transistor.W * 1e-3, transistor.L * 1e-3
    return a_vt / math.sqrt(2.0 * w * length)


def _trace(tool, circuit, names, stop_ns):
    """Read all accepted simulator points through stdout; create no waveform file."""
    deck = ["Sampling switch fixture", f'.lib "{MODEL}" tt', ".temp 27",
            ".options reltol=1e-6 abstol=1e-14 vntol=1e-9",
            *circuit, ".control", "set width=300", "set nobreak", "set numdgt=17",
            f"tran 50p {stop_ns}n 0 50p", "echo TRACE_START",
            "print " + " ".join(names), "echo TRACE_END", "quit", ".endc", ".end", ""]
    result = subprocess.run([tool, "-n", "-Dno_spinit", "-b"], input="\n".join(deck),
                            text=True, capture_output=True, timeout=600, check=True, env=single_thread_env())
    # The shipped cards set nsub and xt together with explicit body-effect parameters.
    expected = r"(?m)^[ \t]*Warning: (?:nsub|xt) is ignored because k1 or k2 is given\.[ \t]*$"
    stderr = re.sub(expected, "", result.stderr).strip()
    diagnostics = re.sub(expected, "", result.stdout) + "\n" + stderr
    issue = SIM_ERROR.search(diagnostics) or re.search(r"(?im)^\s*warning\b[^\n]*", diagnostics)
    if stderr or issue:
        raise ValueError("ngspice diagnostics: " + (stderr or issue[0].strip()))
    return _samples(result.stdout, names, stop_ns)


def _samples(output, names, stop_ns):
    blocks = re.findall(r"(?ms)^TRACE_START\n(.*?)^TRACE_END$", output)
    counts = re.findall(r"(?m)^No\. of Data Rows\s*:\s*(\d+)\s*$", output)
    if len(blocks) != 1 or len(counts) != 1 or len(re.findall(r"(?m)^TRACE_(?:START|END)$", output)) != 2:
        raise ValueError("Missing or repeated ngspice transient data")
    lines = [line.split() for line in blocks[0].splitlines()]
    headers = [i for i, line in enumerate(lines) if line[:1] == ["Index"]]
    if len(headers) != 1 or lines[headers[0]] != ["Index", "time", *names]:
        raise ValueError("Unexpected ngspice transient columns")
    rows = []
    for line in lines[headers[0] + 2:]:
        if not line:
            continue
        if len(line) != len(names) + 2 or line[0] != str(len(rows)):
            raise ValueError("Missing or malformed ngspice transient row")
        values = tuple(map(float, line[1:]))
        if not all(map(math.isfinite, values)):
            raise ValueError("Nonfinite ngspice transient data")
        rows.append(values)
    stop = stop_ns * 1e-9
    if (len(rows) != int(counts[0]) or len(rows) < 2 or rows[0][0] != 0
            or not math.isclose(rows[-1][0], stop, rel_tol=1e-12)
            or any(not 0 < b[0] - a[0] <= STEP_S * (1 + 1e-9) for a, b in zip(rows, rows[1:]))):
        raise ValueError("Incomplete ngspice transient coverage")
    return rows


def _driver(turn_off, bootstrap=True):
    # Project test values. Complementary conductances leave a dead band when
    # the clock crosses midrail. Only the capacitor supplies the lifted gate.
    lines = [f"Vdd dd 0 {VDD}", f"Vclk clk 0 PWL(0 0 1n 0 1.2n 1 {turn_off})",
             "Rg g 0 100g"]
    track, hold = "v(clk)", "1-v(clk)"
    paths = [("drive", "top" if bootstrap else "dd", "g", track), ("reset", "g", "0", hold)]
    if bootstrap:
        lines += ["Cfly top foot 2p", "Vcas_bias cas_bias 0 .9"]
        paths += [("charge", "top", "dd", hold), ("park", "foot", "0", hold),
                  ("lift", "foot", "out", track), ("cas_track", "top", "cas", track),
                  ("cas_hold", "cas", "cas_bias", hold)]
    else:
        lines.append("Vcas cas dd 0")
    for name, a, b, control in paths:
        lines.append(f"G{name} {a} {b} value={{v({a},{b})*(1e-12+max(0,({control})-0.6)^2/0.16)}}")
    return lines


def _terminal_peaks(devices, nodes, rows):
    peaks = {}
    for device in devices:
        pins = tuple(nodes.index(node) + 1 for node in device.nodes)
        for pair, a, b in PAIRS:
            peaks[device.name, pair] = max((abs(row[pins[a]] - row[pins[b]]), row[0]) for row in rows)
    return peaks


def _stack_trace(tool, devices, circuit, turn_off, stop_ns, outputs, bootstrap=True):
    nodes = tuple(sorted({node for device in devices for node in device.nodes}))
    deck = [*_driver(turn_off, bootstrap), *(device.cdl() for device in devices), *circuit]
    return nodes, _trace(tool, deck, (*(f"v({node.lower()})" for node in nodes), *outputs), stop_ns)


def _linearity(tool, devices, bootstrap):
    # Seven plateaux allow the longest cascode to settle with a 1 mV path drop.
    drop = .001
    plateau_ns = 24
    edge_ns = 7 * plateau_ns
    points = "0 0.1 " + " ".join(f"{i * plateau_ns}n {i/10:g} {i * plateau_ns + .4:g}n {(i+1)/10:g}"
                                  for i in range(1, 7))
    circuit = [f"Vin in 0 PWL({points})", f"Vdrop in out {drop}"]
    nodes, rows = _stack_trace(tool, devices, circuit, f"{edge_ns}n 1 {edge_ns + .2:g}n 0", edge_ns + 2,
                               ("i(vdrop)",), bootstrap)
    vin_pin, out_pin, gate_pin = (nodes.index(node) + 1 for node in ("IN", "OUT", "G"))
    tag = "boot" if bootstrap else "boot_disabled" if len(devices) == 2 else "unboot"
    metrics, lift, resistance = {}, [], []
    for i in range(1, 8):
        t = (i * plateau_ns - .5) * 1e-9
        row = min(rows, key=lambda row: abs(row[0] - t))
        vin, out, gate, current = row[vin_pin], row[out_pin], row[gate_pin], -row[-1]
        if (abs(row[0] - t) > STEP_S or not math.isclose(vin, VDD*i/10, abs_tol=1e-9)
                or not math.isclose(vin - out, drop, abs_tol=1e-9) or current <= 0):
            raise ValueError("Invalid settled on-resistance sample")
        resistance.append(drop / current)
        lift.append(gate - out)
        metrics.update({f"vin_{i}_v": vin, f"ron_{tag}_{i}_ohm": resistance[-1]})
    metrics[f"flat_{tag}"] = (max(resistance) - min(resistance)) / (sum(resistance) / len(resistance))
    if bootstrap:
        metrics.update(boot_vgs_min_v=min(lift), boot_vgs_max_v=max(lift))
    elif "CAS" in nodes:
        cas_pin = nodes.index("CAS") + 1
        metrics["boot_disabled_cas_peak_v"] = max(row[cas_pin] for row in rows)
        if metrics["boot_disabled_cas_peak_v"] > VDD + 1e-9:
            raise ValueError("Bootstrap-disabled cascode gate exceeded VDD")
    return metrics, _terminal_peaks(devices, nodes, rows)


def _stress(tool, devices, case):
    pulse = VDD if case == "nominal" else 1.25 * VDD
    # Hold OUT at 100 mV and apply 20 mV across the conducting path before the off-state pulse.
    circuit = [f"Vin in 0 PWL(0 .12 6n .12 8n {pulse} 14n {pulse} 16n .12)", "Vhold out 0 .1"]
    if case == "bypass":
        circuit.append("Vbypass in mid 0")
    nodes, rows = _stack_trace(tool, devices, circuit, "4n 1 4.2n 0", 20, ("i(vhold)",))
    if not math.isclose(max(row[nodes.index("IN") + 1] for row in rows), pulse, abs_tol=1e-9):
        raise ValueError("Overvoltage stimulus did not reach its declared peak")
    on, off = (min(rows, key=lambda row: abs(row[0] - sample))[-1] for sample in (3.5e-9, 5.5e-9))
    if on <= abs(off):
        raise ValueError("Sampling path did not conduct more current in track than in hold")
    return _terminal_peaks(devices, nodes, rows), dict(track_current_a=on, hold_current_a=off, input_peak_v=pulse)


def measure_switch(devices, ngspice=None):
    """Measure Ron and accepted-point terminal peaks with the pinned simulator."""
    if len(devices) != 2:
        raise ValueError("Transient verification requires the sampler and cascode")
    tool = ngspice or executable("ngspice")
    version = subprocess.run([tool, "--version"], text=True, capture_output=True, timeout=10,
                             check=True, env=single_thread_env())
    if not re.search(r"\bngspice-44\.2\s*:", version.stdout):
        raise ValueError("Expected ngspice-44.2")
    metrics, peaks = _linearity(tool, devices, True)
    disabled, disabled_peaks = _linearity(tool, devices, False)
    # Calibrate the flatness bound against a conventional single sampling MOS.
    sampler = devices[0]
    reference, _ = _linearity(tool, (replace(sampler, nodes=("IN", *sampler.nodes[1:])),), False)
    metrics |= disabled | reference
    for part in devices:
        metrics.update({f"{part.name}_{name}": value for name, value in
                        dict(w_nm=part.W, l_nm=part.L, pelgrom_sigma_v=pelgrom_sigma(part)).items()})
    stresses = {"linearity": peaks, "bootstrap_disabled": disabled_peaks}
    for case in CASES:
        peaks, measured = _stress(tool, devices, case)
        metrics.update({f"{case}_{name}": value for name, value in measured.items()})
        stresses[case] = peaks
    for trace, peaks in stresses.items():
        metrics.update({f"{trace}_{part}_{pair}_peak_v": peak for (part, pair), (peak, _) in peaks.items()})
    if not all(map(math.isfinite, metrics.values())):
        raise ValueError("Nonfinite derived metric")
    return metrics, stresses
