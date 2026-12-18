# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Deterministic pre-layout benches using project sampling values.

The temperature check assumes this module supplies the title, temperature line
and simulation commands.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from decimal import Decimal
import re

from examples.analog.sim import netlist
from generators.symbols.generate import number

SAMPLING_LABEL = "project bench sampling; not a performance target"
BENCH_SAMPLING = {
    "dc_v": [0, 1, 0.005], "pulse_edges_s": 20e-12, "pulse_delay_s": 0.5e-9,
    "pulse_period_s": 2e-9, "tran_max_step_s": 5e-12,
    "tran_stop_s": 8e-9, "load_f": 10e-15,
    "bias_a": 10e-6, "ota_common_mode_v": 0.6,
    "ac_hz": [1, 1e11], "ac_points_per_decade": 20,
    "feedback_h": 1e9, "coupling_f": 1,
}
SUPPLY_V = Decimal("1.0")
COMPARATOR_BITS = 4
COMPARATOR_RANGE_V = (Decimal("0.55"), Decimal("0.95"))
COMPARATOR_OFFSET_LIMIT_V = (COMPARATOR_RANGE_V[1]-COMPARATOR_RANGE_V[0])/2**COMPARATOR_BITS
COMPARATOR_RAIL_FRACTION = Decimal("0.10")
COMPARATOR_RANGE_STEP_V = Decimal("0.01")
COMPARATOR_EDGE_STEP_V = Decimal("0.001")
COMPARATOR_STATIC_STEP_V = Decimal("0.0001")
COMPARATOR_INPUTS_V = {
    "comparator_low": COMPARATOR_RANGE_V[0],
    "comparator_mid": sum(COMPARATOR_RANGE_V)/2,
    "comparator_high": COMPARATOR_RANGE_V[1],
}
COMPARATOR_STATIC_INPUTS_V = {
    name.replace("_", "_static_", 1): vin for name, vin in COMPARATOR_INPUTS_V.items()
}
COMPARATOR_SAMPLING = {
    "conversion_ns": Decimal("32"),
    "hold_ns": Decimal("8"),
    "max_step_ps": Decimal("5"),
    "load_fF": Decimal("6.2"),
}
CORNER_BENCHES = ("inv_dc", "inv_tran", "mirror_dc", "ota5t_op", "ota5t_ac", "ota5t_dc",
                  *COMPARATOR_INPUTS_V)
BENCHES = (*CORNER_BENCHES, *COMPARATOR_STATIC_INPUTS_V)
LIBRARY_DIR = '../../../libs.tech/ngspice'


def comparator_range_points():
    lo, hi = COMPARATOR_RANGE_V
    intervals, remainder = divmod(hi-lo, COMPARATOR_RANGE_STEP_V)
    if remainder:
        raise ValueError("COMPARATOR_RANGE_GRID")
    return tuple(lo + i*COMPARATOR_RANGE_STEP_V for i in range(int(intervals)+1))


def comparator_slope_v_per_ns():
    lo, hi = COMPARATOR_RANGE_V
    return (hi-lo) / COMPARATOR_SAMPLING["conversion_ns"]


def sampled(key, scale=1, suffix=""):
    return number(Decimal(str(BENCH_SAMPLING[key])) / Decimal(str(scale))) + suffix


def lint(text, corner="tt", temperature=27):
    """Fail closed on directives that override the library or expose internals."""
    return _lint(text, corner, temperature, LIBRARY_DIR)


def _stripped_lines(text):
    # Only LF and CRLF end a line; ngspice ignores any other separator that splitlines() honors.
    text = text.replace("\r\n", "\n")
    if re.search("[\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]", text):
        raise ValueError("UNSUPPORTED_BENCH_DIRECTIVE")
    return [line.strip() for line in text.split("\n")]


def _physical_cards(text):
    raw = _stripped_lines(text)
    if any(line.startswith("*#") for line in raw):
        raise ValueError("UNSUPPORTED_BENCH_DIRECTIVE")
    return [line for line in raw if line and not line.startswith(("*", "#", "//", "$"))]


def _check_circuit_continuations(circuit_text):
    removable = re.compile(r"(?i)^\.(?:title|end|lib)\b")
    can_continue = False
    for line in _physical_cards(circuit_text):
        if line.startswith("+"):
            if not can_continue:
                raise ValueError("EXPECTED_TEMPERATURE")
        else:
            # ngspice can remove these cards before joining continuations.
            can_continue = not removable.match(line)
            if not can_continue and line.endswith("\\\\"):
                raise ValueError("EXPECTED_TEMPERATURE")


def _fold_cards(physical, *, strip_comments=False):
    lines = []
    backslash_continuation = False
    for line in physical:
        continued = backslash_continuation
        # Only backslashes at the physical line ending continue the card.
        backslash_continuation = line.endswith("\\\\")
        if backslash_continuation:
            line = line[:-2].rstrip()
        if strip_comments:
            line = _strip_inline_comment(line)
        if line.startswith("+") and lines:
            line = line[1:].lstrip()
            continued = True
        if continued and lines:
            lines[-1] += " " + line
        else:
            lines.append(line)
    return lines


def _strip_inline_comment(line):
    # ngspice recognizes a dollar comment after whitespace or a comma.
    for token in re.finditer(r"""'[^']*(?:'|$)|"[^"]*(?:"|$)|;|(?<=[\s,])\$""", line):
        if token[0] in (";", "$"):
            return line[:token.start()].rstrip()
    return line


def _lint(text, corner, temperature, library_dir):
    from examples.analog.schematic import selectors

    if re.search(r"(?i)(?<![A-Za-z0-9_])(?:listing|showmod|show|wnflag)(?![A-Za-z0-9_])", text):
        raise ValueError("FORBIDDEN_BENCH_TOKEN")
    physical = _physical_cards(text)
    folded = _fold_cards(physical)
    cards = physical + folded

    temp_assignment = re.compile(r"(?i)\btemp['\"]?\s*=")
    uncommented = [_strip_inline_comment(line) for line in physical] + _fold_cards(physical, strip_comments=True)
    # ngspice parses every card that starts with .opt (.opti, .optio, .option, .options) as options.
    option_card = lambda line: line.lower().startswith(".opt")
    if any(option_card(line) for line in cards):
        has_temp = any(option_card(line) and temp_assignment.search(line) for line in uncommented)
        raise ValueError("EXPECTED_TEMPERATURE" if has_temp else "FORBIDDEN_BENCH_OPTION")
    if any(re.match(r"(?i)^(?:\.inc|(?:\.save|save|source|shell|write|echo|print)\b)", line)
           for line in cards):
        raise ValueError("UNSUPPORTED_BENCH_DIRECTIVE")

    # ngspice reads library selectors from physical lines before folding.
    selected = []
    for line in physical:
        if line.lower().startswith(".lib"):
            match = re.fullmatch(r'(?i)\.lib\s+(?:"([^"]+)"|(\S+))\s+(\S+)', line)
            if not match:
                raise ValueError("EXPECTED_ONE_TRANSISTOR_AND_ONE_PASSIVE_SECTION")
            selected.append((match[1] or match[2], match[3]))
    expected = [(f"{library_dir}/{name}", section) for name, section in selectors(corner)]
    if sorted(selected) != sorted(expected):
        raise ValueError("EXPECTED_ONE_TRANSISTOR_AND_ONE_PASSIVE_SECTION")

    # A generated bench has one control block. An extra marker can also be
    # active on a physical line that the continuation pass would hide.
    for lines in (physical, folded):
        markers = [line.lower() for line in lines if line.lower().startswith((".control", ".endc"))]
        if markers and markers != [".control", ".endc"]:
            raise ValueError("UNSUPPORTED_BENCH_DIRECTIVE")
    # Inside .control ngspice's shell expands quotes, backslashes, $variables, aliases,
    # foreach and ';' separators, so a denylist of option/set spellings can be evaded.
    # Allow only the literal commands deck() emits, with a plain-character argument
    # list, and the four whole-line stock set variables. Cards outside .control
    # (device names such as "opt" or "set") are unaffected.
    # Raw lines: blank or comment-looking lines inside the block are not skipped.
    raw = _stripped_lines(text)
    lowered = [line.lower() for line in raw]
    control = raw[lowered.index(".control") + 1:lowered.index(".endc")] if ".control" in lowered else []
    stock = re.compile(r"set (?:noaskquit|wr_singlescale|wr_vecnames|numdgt=17)"
                       r"|(?:ac|dc|let|op|quit|setscale|tran|wrdata)(?: [\w.#()=+*/ -]*)?")
    if not all(stock.fullmatch(line) for line in control):
        raise ValueError("UNSUPPORTED_BENCH_DIRECTIVE" if any(temp_assignment.search(line) for line in control)
                         else "FORBIDDEN_BENCH_OPTION")

    temp_card = re.compile(r"(?i)^\.temp\b(.*)$")
    temperatures = [match[1].split() for line in uncommented[len(physical):] if (match := temp_card.match(line))]
    # A physical temperature card can still override the bench even when
    # folding hides it in another card, such as a preceding .title.
    if sum(bool(temp_card.match(line)) for line in physical) != 1 or temperatures != [[str(temperature)]]:
        raise ValueError("EXPECTED_TEMPERATURE")
    return text


def deck(bench, circuit_text, corner="tt", temperature=27, library_dir=LIBRARY_DIR,
         *, comparator_vin=None):
    if bench not in BENCHES:
        raise ValueError("UNKNOWN_BENCH")
    circuit = bench.split("_", 1)[0]
    design = netlist.load(circuit)
    from examples.analog.schematic import selectors
    if temperature not in (-40, 27, 125):
        raise ValueError("UNKNOWN_TEMPERATURE")
    _check_circuit_continuations(circuit_text)
    selected = selectors(corner)
    libraries = ([] if re.search(r"(?im)^\s*\.lib\s", circuit_text) else
                 [f'.lib "{library_dir}/{lib}" {section}' for lib, section in selected])
    comparator_static = bench in COMPARATOR_STATIC_INPUTS_V
    lines = ["* Pre-layout finite-data bench; " + SAMPLING_LABEL,
             *libraries, f".temp {temperature}", circuit_text.rstrip(),
             "VS vss 0 0", f"VDD vdd vss {SUPPLY_V}"]
    lines += ["XDUT " + " ".join(p.lower() for p in design["pins"]) + " " + netlist.circuit_name(circuit)]
    if circuit == "inv":
        edge = sampled("pulse_edges_s",1e-12,"p")
        delay = sampled("pulse_delay_s",1e-9,"n")
        period = sampled("pulse_period_s",1e-9,"n")
        high = number((Decimal(str(BENCH_SAMPLING["pulse_period_s"]))/2
                       - Decimal(str(BENCH_SAMPLING["pulse_edges_s"]))) / Decimal("1e-9"))+"n"
        lines += ["VIN in vss " + (f"PULSE(0 1 {delay} {edge} {edge} {high} {period})" if bench.endswith("tran") else "0"),
                  "CLOAD out vss " + sampled("load_f",1e-15,"f")]
    elif circuit == "mirror":
        lines += ["IREF vdd iref " + sampled("bias_a",1e-6,"u"), "VOUT iout vss 0"]
    elif circuit == "comparator":
        inputs = COMPARATOR_STATIC_INPUTS_V if comparator_static else COMPARATOR_INPUTS_V
        vin = inputs[bench] if comparator_vin is None else Decimal(str(comparator_vin))
        if not vin.is_finite() or not 0 < vin < SUPPLY_V:
            raise ValueError("COMPARATOR_INPUT_OUTSIDE_SUPPLY")
        hold = COMPARATOR_SAMPLING["hold_ns"]
        rise_end = hold + SUPPLY_V / comparator_slope_v_per_ns()
        ramp = ("0" if comparator_static else
                f"PWL(0 0 {number(hold)}n 0 {number(rise_end)}n {number(SUPPLY_V)})")
        lines += [f"VIN vin vss {number(vin)}",
                  f"VRAMP vramp vss {ramp}",
                  "IBIAS vdd ibias " + sampled("bias_a",1e-6,"u"),
                  f"CLOAD cmp vss {number(COMPARATOR_SAMPLING['load_fF'])}f"]
    else:
        cm = sampled("ota_common_mode_v")
        lines += ["IBIAS vdd ibias " + sampled("bias_a",1e-6,"u"), "VINP inp vss " + cm + " AC 1",
                  "CLOAD out vss " + sampled("load_f",1e-15,"f")]
        if bench == "ota5t_dc":
            lines += ["VINN inn vss " + cm]
        else:
            lines += ["VCM cm vss " + cm, "LFB out inn " + sampled("feedback_h",1e9,"G"),
                      "CAC inn cm " + sampled("coupling_f")]
    control = [".control", "set noaskquit", "set wr_singlescale", "set wr_vecnames", "set numdgt=17"]
    if bench in ("inv_dc", "ota5t_dc"):
        axis = "VIN" if circuit == "inv" else "VINP"
        node = "in" if circuit == "inv" else "inp"
        grid = " ".join(number(v) for v in BENCH_SAMPLING["dc_v"])
        control += [f"dc {axis} {grid}", f"let input_v = v({node})", "let output_v = v(out)",
                    "wrdata wave.dat input_v output_v"]
        columns, points = ["v-sweep", "input_v", "output_v"], 201
    elif bench == "inv_tran":
        step,stop = sampled("tran_max_step_s",1e-12,"p"),sampled("tran_stop_s",1e-9,"n")
        control += [f"tran {step} {stop} 0 {step}", "let input_v = v(in)", "let output_v = v(out)",
                    "wrdata wave.dat input_v output_v"]
        columns, points = ["time", "input_v", "output_v"], None
    elif bench == "mirror_dc":
        grid = " ".join(number(v) for v in BENCH_SAMPLING["dc_v"])
        control += ["dc VOUT " + grid, "let output_v = v(iout)", "let output_a = -vout#branch",
                    "wrdata wave.dat output_v output_a"]
        columns, points = ["v-sweep", "output_v", "output_a"], 201
    elif bench == "ota5t_op":
        nodes = ["vdd", "vss", "inp", "inn", "out", "ibias", "xdut.load", "xdut.tail", "cm"]
        control += ["op", "let op_index = 0", "setscale op_index"] + [f"let node_{i} = v({n})" for i, n in enumerate(nodes)]
        control += ["wrdata wave.dat " + " ".join(f"node_{i}" for i in range(len(nodes)))]
        columns, points = ["op_index"] + [f"node_{i}" for i in range(len(nodes))], 1
    elif comparator_static:
        control += [f"dc VRAMP 0 {number(SUPPLY_V)} {number(COMPARATOR_STATIC_STEP_V)}",
                    "let ramp_v = v(vramp)", "let input_v = v(vin)", "let cmp_v = v(cmp)",
                    "wrdata wave.dat ramp_v input_v cmp_v"]
        columns = ["v-sweep", "ramp_v", "input_v", "cmp_v"]
        points = int(SUPPLY_V/COMPARATOR_STATIC_STEP_V) + 1
    elif circuit == "comparator":
        stop = rise_end + hold
        step = COMPARATOR_SAMPLING["max_step_ps"]
        control += [f"tran {number(step)}p {number(stop)}n 0 {number(step)}p",
                    "let ramp_v = v(vramp)", "let input_v = v(vin)", "let cmp_v = v(cmp)",
                    "let supply_a = -vdd#branch", "wrdata wave.dat ramp_v input_v cmp_v supply_a"]
        columns, points = ["time", "ramp_v", "input_v", "cmp_v", "supply_a"], None
    else:
        start,stop = BENCH_SAMPLING["ac_hz"]
        ac = "ac dec " + sampled("ac_points_per_decade") + " " + number(start) + " " + number(stop/1e9) + "G"
        control += [ac, "let gain_real = real(v(out))", "let gain_imag = imag(v(out))",
                    "wrdata wave.dat gain_real gain_imag"]
        columns, points = ["frequency", "gain_real", "gain_imag"], 221
    text = "\n".join(lines + control + ["quit 0", ".endc", ".end", ""])
    _lint(text, corner, temperature, library_dir)
    meta = dict(bench=bench, circuit=circuit, file=bench + ".cir", waveform="wave.dat",
                columns=columns, points=points, sampling_label=SAMPLING_LABEL,
                section=corner, temperature_c=temperature, vdd_v=float(SUPPLY_V), nf=1, m=1)
    if circuit == "comparator":
        meta.update(vin_v=float(vin), rail_fraction=float(COMPARATOR_RAIL_FRACTION))
        if comparator_static:
            meta.update(dc_step_v=float(COMPARATOR_STATIC_STEP_V))
        else:
            meta.update(ramp_start_s=float(hold * Decimal("1e-9")),
                        ramp_end_s=float(rise_end * Decimal("1e-9")),
                        stop_s=float(stop * Decimal("1e-9")),
                        max_step_s=float(step * Decimal("1e-12")),
                        offset_limit_v=float(COMPARATOR_OFFSET_LIMIT_V))
    return text, meta


def generate(out, root=netlist.ROOT):
    refs = {name: netlist.render(netlist.load(name, root), root) for name in netlist.DESIGN_NAMES}
    contents = {bench: deck(bench, refs[bench.split("_", 1)[0]]) for bench in BENCHES}
    destination = Path(out)
    destination.mkdir(parents=True, exist_ok=True)
    for text, meta in contents.values():
        (destination / meta["file"]).write_text(text, encoding="utf-8")
    return contents


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    generate(args.out)


if __name__ == "__main__":
    main()
