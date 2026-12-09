#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Probe the pinned ngspice and OpenSTA and measure their pinned-tool fallbacks."""

import argparse
from bisect import bisect_right
from contextlib import contextmanager
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python

require_python()

from checks.common import single_thread_env
from checks.digital.paths.physical import _SPEF_TOKEN, _spef_code
from env.lock import load_lock
from tools._receipt_io import canonical, trusted_parent, write_private_file
from tools.release_closure import open_directory, output_lock, safe_path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / 'build'
CM_NAMES = ('analog.cm', 'digital.cm', 'spice2poly.cm', 'xtradev.cm', 'xtraevt.cm')
GPL_NAME = re.compile(r'(?<![\w.])table\.cm(?![\w.])', re.I)
TOOL_DIAGNOSTIC = re.compile(
    r'(?im)\b(?:error|fatal|warning)(?:[ \t]+\d+)?:|^[ \t]*(?:error|fatal|warning)\b')
CYCLES = 32
STOP_S = CYCLES * 1e-9
SPEED_TARGET = 10
SPICE_OPTIONS = ('-n', '-Dno_spinit', '-b')
STA_OPTIONS = ('-no_splash', '-exit', '-threads', '1')
# OpenSTA stores delay in single precision. This is 0.1 fs in the fixture's ns units.
STA_ROUNDING_NS = 1e-7
DELAYS_NS = (0.1, 0.2)
SIGMAS_NS = (0.03, 0.04)
# Synthetic per-instance bounds on fractional delay change over a 50 mV swing.
SUPPLY_SWING_V = 0.05
DELAY_SENSITIVITY_PER_V = (2.0, 4.0)
DERATE_FRACTIONS = tuple(SUPPLY_SWING_V * sensitivity for sensitivity in DELAY_SENSITIVITY_PER_V)


class ProbeError(ValueError):
    """The measured behavior did not satisfy the probe."""


def require(condition, detail):
    if not condition:
        raise ProbeError(detail)


@contextmanager
def output_parent(path, prefix):
    path = safe_path(path)
    require(not path.is_relative_to(prefix.resolve()), 'Output inside tool installation')
    require(not path.is_relative_to(ROOT) or (path.is_relative_to(BUILD) and path != BUILD),
            'Output inside the repository must be under build/')
    with open_directory(path.parent) as parent:
        trusted_parent(parent)
        check_destination(parent, path.name)
        yield path, parent


def check_destination(parent, name):
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    require(stat.S_ISREG(info.st_mode), 'Output must be a regular file')


def publish(path, parent, receipt):
    with output_lock(parent):
        trusted_parent(parent)
        require(os.path.samestat(safe_path(path).parent.stat(), os.fstat(parent)),
                'Output parent changed')
        check_destination(parent, path.name)
        with tempfile.TemporaryDirectory(prefix='.p4-receipt-', dir=f'/proc/self/fd/{parent}') as stage:
            staged = Path(stage) / 'receipt.json'
            write_private_file(staged, canonical(receipt))
            os.replace(f'{Path(stage).name}/receipt.json', path.name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)


def run_tool(prefix, name, args, work, log_name, seed='1'):
    # Keep any launcher-provided tmpfile shim for sandboxes with read-only /tmp.
    base = {key: os.environ[key] for key in ('LD_PRELOAD',) if key in os.environ}
    env = single_thread_env(base=base, extra={
        'PATH': os.defpath, 'HOME': str(work), 'TMPDIR': str(work),
        'LC_ALL': 'C', 'TZ': 'UTC', 'OMP_DYNAMIC': 'FALSE',
        'PYTHONHASHSEED': seed, 'SPICE_LIB_DIR': str(prefix / 'share/ngspice'),
    })
    command = [prefix / 'bin' / name, *args]
    log_path = work / log_name
    started = time.perf_counter_ns()
    try:
        result = subprocess.run(command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                encoding='utf-8', errors='replace', timeout=60, check=False)
    except subprocess.TimeoutExpired as error:
        log_path.write_bytes(error.output or b'')
        raise ProbeError(f'{name} timed out in {log_name}') from error
    elapsed = time.perf_counter_ns() - started
    log_path.write_text(result.stdout, encoding='utf-8')
    if result.returncode:
        detail = f'{name} exited {result.returncode} in {log_name}'
        check_log(result.stdout, detail)
        raise ProbeError(detail)
    return result.stdout, elapsed


def check_log(log, label):
    diagnostic = TOOL_DIAGNOSTIC.search(log)
    if diagnostic:
        line = log[diagnostic.start():].splitlines()[0]
        raise ProbeError(f'{label}: {line}')


def verify_version(prefix, probe, work):
    try:
        pins = {item['name']: item for item in load_lock()}
        if probe == 'xspice':
            binary, option = 'ngspice', '--version'
            version = pins[binary]['version']
            pattern = rf'(?m)^\*\* ngspice-{re.escape(version)}\s*:'
        else:
            binary, option = 'sta', '-version'
            version = pins['openroad']['components']['opensta']['version']
            pattern = rf'\A{re.escape(version)}\s*\Z'
    except (AttributeError, KeyError, TypeError) as error:
        raise ProbeError('Invalid tool pins in env/tools.lock.json') from error
    log, _ = run_tool(prefix, binary, (option,), work, 'version.log')
    require(re.search(pattern, log), f'{binary} {version} required by env/tools.lock.json')
    return version


def find_codemodels(prefix, override):
    scripts = set(prefix.rglob('spinit'))
    scripts.add(prefix / 'share/ngspice/scripts/spinit')
    scripts.add(prefix / 'share/ngspice/spinit')
    if override is not None:
        require(override.is_dir(), '--cm-dir must be a directory')
        require(all(entry.name.lower() != 'table.cm' for entry in override.iterdir()),
                'GPL table.cm forbidden')
        scripts.add(override / 'spinit')
    for spinit in sorted(scripts):
        if not os.path.lexists(spinit):
            continue
        require(spinit.is_file(), f'Invalid startup file {spinit}')
        for line in spinit.read_text(encoding='utf-8').splitlines():
            if not line.lstrip().startswith(('*', '#', ';')) and GPL_NAME.search(line):
                raise ProbeError(f'GPL table.cm forbidden ({spinit})')

    directories = [override] if override is not None else sorted(
        {entry.parent for entry in prefix.rglob(CM_NAMES[0])})
    for directory in directories:
        files = [directory / name for name in CM_NAMES]
        if all(path.is_file() for path in files):
            require(not any(path.resolve().name.lower() == 'table.cm' for path in files),
                    'GPL table.cm forbidden')
            return files
    return []


BRIDGE = """XSPICE ADC/LUT/DAC feedback
Vin vin 0 PULSE(0 1 1n 50p 50p 2n 5n)
Rin vin sense 1k
Rfb dac sense 10k
Cin sense 0 10f
Aadc [sense] [din] adc
Alut [din] dout lut
Adac [dout] [dac] dac_model
.options trtol=1
.model adc adc_bridge(in_low=0.3 in_high=0.7 rise_delay=20p fall_delay=20p)
.model lut d_lut(table_values="10" rise_delay=10p fall_delay=10p)
.model dac_model dac_bridge(out_low=0 out_high=1 out_undef=0.5 t_rise=20p t_fall=20p)
.end
"""


def bridge_probe(prefix, work, files):
    for path in files:
        shutil.copyfile(path, work / path.name)
    (work / 'feedback.cir').write_text(BRIDGE, encoding='ascii')
    loads = '\n'.join(f'codemodel ./{name}' for name in CM_NAMES)
    (work / 'driver.cir').write_text(f"""Load only the five permitted XSPICE codemodels
Vdummy dummy 0 0
.control
{loads}
source feedback.cir
set num_threads=1
set filetype=ascii
set numdgt=16
set wr_singlescale
save v(sense) v(dac)
tran 10p 12n
write feedback.raw v(sense) v(dac)
wrdata bridge.dat v(dac) v(sense)
.endc
.end
""", encoding='ascii')
    # ngspice embeds the wall-clock second in Date. Retry only when a pair
    # crosses that boundary and require the complete native files to match.
    seeds = ('1', '42')
    for _ in range(3):
        raw = []
        for seed in seeds:
            (work / 'feedback.raw').unlink(missing_ok=True)
            (work / 'bridge.dat').unlink(missing_ok=True)
            log, _ = run_tool(prefix, 'ngspice', (*SPICE_OPTIONS, 'driver.cir'),
                              work, f'seed-{seed}.log', seed)
            check_log(log, 'XSPICE bridge')
            raw_path = work / f'seed-{seed}.raw'
            (work / 'feedback.raw').replace(raw_path)
            data = raw_path.read_bytes().split(b'\n', 2)
            require(len(data) == 3 and data[1].startswith(b'Date: '), 'Invalid ngspice raw header')
            raw.append(data)
            axis, dac, sense = trace(work / 'bridge.dat', 12e-9)
            require(all(sample(axis, sense, t) < 0.3 and sample(axis, dac, t) > 0.9 for t in (0.5e-9, 4e-9))
                    and all(sample(axis, sense, t) > 0.7 and sample(axis, dac, t) < 0.1 for t in (2e-9, 7e-9)),
                    'ADC/LUT/DAC loop did not produce the expected levels')
        payload = raw[0][0] + b'\n' + raw[0][2]
        require(payload == raw[1][0] + b'\n' + raw[1][2], 'XSPICE raw outputs differ')
        if raw[0] == raw[1]:
            return {'passed': True, 'bit_identical_raw': True,
                    'payload_sha256': hashlib.sha256(payload).hexdigest(),
                    'pythonhashseeds': list(map(int, seeds)), 'warnings': 0}
    raise ProbeError('XSPICE raw dates did not match in three pairs')


def transistor_logic():
    # Project fixture: 17 inverters feed two transmission-gate latches
    # clocked in nonoverlapping phases to form a closed-loop toggle.
    def inverter(name, inp, out):
        return [f'Mn{name} {out} {inp} 0 0 nfet_core W=0.12u L=0.052u',
                f'Mp{name} {out} {inp} vdd_local vdd_local pfet_core W=0.24u L=0.052u',
                f'C{name} {out} 0 2f']

    def gate(name, inp, out, clk, clkb):
        return [f'Mn{name} {out} {clk} {inp} 0 nfet_core W=0.12u L=0.052u',
                f'Mp{name} {out} {clkb} {inp} vdd_local pfet_core W=0.24u L=0.052u']

    lib = ROOT / 'models/lib/zpdk45.lib'
    lines = [f'.lib "{lib}" tt']
    chain = ['q', *(f'i{i}' for i in range(16)), 'd']
    for i, (inp, out) in enumerate(zip(chain, chain[1:])):
        lines.extend(inverter(f'f{i}', inp, out))
    for tag, inp, out in (('m', 'd', 'm'), ('s', 'm', 'q')):
        lines.extend(gate(f'{tag}in', inp, f'x{tag}', f'c{tag}', f'nc{tag}'))
        lines.extend(gate(f'{tag}hold', out, f'x{tag}', f'nc{tag}', f'c{tag}'))
        lines.extend(inverter(f'{tag}a', f'x{tag}', f'z{tag}'))
        lines.extend(inverter(f'{tag}b', f'z{tag}', out))
    return lines + ['.ic v(q)=0 v(m)=0']


def behavioral_logic():
    # Sample into a normalized state capacitor while each phase is open.
    # Hold the state when closed. The rail sets both drive level and sampling rate.
    lines = ['Bd d 0 V={V(vdd_local)*(V(q)<0.5*V(vdd_local))}']
    for tag, inp, out in (('m', 'd', 'm'), ('s', 'm', 'q')):
        lines.extend([
            f'B{tag}state 0 x{tag} I={{V(c{tag})>0.5 ? '
            f'((V({inp})>0.5*V(vdd_local))-V(x{tag}))*pow(V(vdd_local)/0.95,2)/80500 : 0}}',
            f'C{tag}state x{tag} 0 1f',
            f'B{tag}drive drv{tag} 0 V={{V(vdd_local)*min(1,max(0,(V(x{tag})-0.46)/0.08))}}',
            f'R{tag} drv{tag} {out} 5k',
            f'C{tag} {out} 0 2f',
        ])
    return lines + ['.ic v(xm)=0 v(xs)=0']


def latch_deck(logic):
    lines = ['Closed-loop latch benchmark', 'Vrail vdd_local 0 SIN(0.95 0.05 170MEG)']
    for tag, delay in (('m', 200), ('s', 650)):
        lines.extend([f'V{tag} c{tag} 0 PULSE(0 1 {delay}p 5p 5p 300p 1n)',
                      f'V{tag}bar nc{tag} 0 PULSE(1 0 {delay}p 5p 5p 300p 1n)'])
    return '\n'.join(lines + logic + [
        '.control', 'set num_threads=1', 'set wr_singlescale', 'set numdgt=16',
        'save v(q) v(vdd_local)', f'tran 10p {CYCLES}n', 'wrdata trace.dat v(q) v(vdd_local)',
        '.endc', '.end', '',
    ])


def trace(path, stop):
    rows = [tuple(map(float, line.split())) for line in path.read_text(encoding='ascii').splitlines()]
    require(len(rows) >= 2 and all(len(row) == 3 and all(map(math.isfinite, row)) for row in rows),
            f'Invalid waveform in {path.name}')
    axis, signal, rail = zip(*rows)
    require(axis[0] == 0 and math.isclose(axis[-1], stop, rel_tol=1e-12)
            and all(a < b for a, b in zip(axis, axis[1:])), f'Invalid time axis in {path.name}')
    return axis, signal, rail


def sample(axis, values, t):
    i = bisect_right(axis, t)
    if i == len(axis):
        return values[-1]
    weight = (t - axis[i-1]) / (axis[i] - axis[i-1])
    return values[i-1] + weight * (values[i] - values[i-1])


def switching_edges(axis, signal, rail):
    relative = [v - supply / 2 for v, supply in zip(signal, rail, strict=True)]
    return [(ta - a * (tb - ta) / (b - a), b >= 0)
            for ta, tb, a, b in zip(axis, axis[1:], relative, relative[1:]) if (a >= 0) != (b >= 0)]


def compare_latches(flat, behavioral):
    reference, measured = switching_edges(*flat), switching_edges(*behavioral)
    expected = [i % 2 == 0 for i in range(CYCLES)]
    require([rise for _, rise in reference] == [rise for _, rise in measured] == expected,
            'Latch waveform does not toggle once per cycle')
    require(all((i + 0.65) * 1e-9 <= t <= (i + 0.95) * 1e-9
                for edges in (reference, measured) for i, (t, _) in enumerate(edges)),
            'Latch edge outside the slave sampling phase')
    # Pick the widest rail swing between two samples in the same slave hold.
    # The midpoint of the flat output levels separates the two reference highs.
    def flat_rail(t):
        return sample(flat[0], flat[2], t)

    holds = (((i + 1.0) * 1e-9, (i + 1.5) * 1e-9) for i in range(0, CYCLES, 2))
    pair = max(holds, key=lambda times: abs(flat_rail(times[1]) - flat_rail(times[0])))
    low, high = sorted(pair, key=flat_rail)
    flat_low, flat_high = (sample(*flat[:2], t) for t in (low, high))
    midpoint = (flat_low + flat_high) / 2
    axis, signal, rail = behavioral
    require(flat_rail(low) < flat_rail(high) and flat_low < flat_high
            and sample(axis, rail, low) < sample(axis, rail, high)
            and sample(axis, signal, low) < midpoint < sample(axis, signal, high),
            'Held-high latch output did not follow the local rail')
    t_error = max(abs(a - b) for (a, _), (b, _) in zip(reference, measured, strict=True))
    # For piecewise linear waveforms the maximum is at a knot of either trace.
    times = sorted(set(flat[0]) | set(behavioral[0]))
    v_error = max(abs(sample(*flat[:2], t) - sample(*behavioral[:2], t)) for t in times)
    require(math.isfinite(v_error), 'Invalid latch voltage error')
    return {'edges': len(reference), 'max_timing_error_s': t_error, 'max_voltage_error_v': v_error}


def latch_benchmark(prefix, work):
    traces, elapsed = [], []
    for name, logic in (('flat', transistor_logic()), ('b-source', behavioral_logic())):
        directory = work / name
        directory.mkdir(mode=0o700)
        (directory / 'latch.cir').write_text(latch_deck(logic), encoding='utf-8')
        log, wall_ns = run_tool(prefix, 'ngspice', (*SPICE_OPTIONS, 'latch.cir'),
                                directory, 'ngspice.log')
        check_log(log, name)
        traces.append(trace(directory / 'trace.dat', STOP_S))
        elapsed.append(wall_ns)
    result = compare_latches(*traces)
    speedup = elapsed[0] / elapsed[1]
    return dict(result, speedup=speedup, target_speedup=SPEED_TARGET, passed=speedup >= SPEED_TARGET,
                flat_wall_ns=elapsed[0], b_source_wall_ns=elapsed[1])


LIB_HEADER = """library (probe) {
  delay_model : table_lookup;
  time_unit : "1ns";
  voltage_unit : "1V";
  capacitive_load_unit (1,pf);
  input_threshold_pct_rise : 50;
  input_threshold_pct_fall : 50;
  output_threshold_pct_rise : 50;
  output_threshold_pct_fall : 50;
  slew_lower_threshold_pct_rise : 20;
  slew_lower_threshold_pct_fall : 20;
  slew_upper_threshold_pct_rise : 80;
  slew_upper_threshold_pct_fall : 80;
  lu_table_template (delay) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    index_1 ("0.01, 1.0"); index_2 ("0.001, 1.0");
  }
"""


def liberty(variation):
    cells = [LIB_HEADER]
    for i, (delay, sigma) in enumerate(zip(DELAYS_NS, SIGMAS_NS, strict=True), 1):
        cells.append(f"""  cell (INV{i}) {{
    pin (A) {{ direction : input; capacitance : 0.001; }}
    pin (Y) {{ direction : output; function : "!A";
      timing () {{ related_pin : "A"; timing_sense : negative_unate;""")
        for edge in ('rise', 'fall'):
            values = f'"{delay:.3f}, {delay + 0.4:.3f}"'
            cells.append(f'        cell_{edge} (delay) {{ values ({values}, {values}); }}')
            cells.append(f'        {edge}_transition (scalar) {{ values ("0.02"); }}')
            if variation:
                cells.append(f'        ocv_sigma_cell_{edge} (scalar) {{ sigma_type : early_and_late; '
                             f'values ("{sigma}"); }}')
                cells.append(f'        ocv_sigma_{edge}_transition (scalar) {{ sigma_type : early_and_late; '
                             f'values ("{(i + 1) / 1000}"); }}')
        cells.append('      }\n    }\n  }')
    return '\n'.join(cells) + '\n}\n'


VERILOG = """module probe(input a, output y);
wire n;
INV1 u1(.A(a),.Y(n));
INV2 u2(.A(n),.Y(y));
endmodule
"""

SPEF = """*SPEF "IEEE 1481-1998"
*DESIGN "probe"
*DATE "2000-01-01"
*VENDOR "ZPDK45"
*PROGRAM "P4"
*VERSION "1"
*DESIGN_FLOW "PIN_CAP NONE"
*DIVIDER /
*DELIMITER :
*BUS_DELIMITER [ ]
*T_UNIT 1 NS
*C_UNIT 1 PF
*R_UNIT 1 OHM
*L_UNIT 1 HENRY
*D_NET n 0.102
*CONN
*I u1:Y O
*I u2:A I
*CAP
1 u1:Y 0.001
2 u2:A 0.001
3 u2:A y 0.100
*RES
1 u1:Y u2:A 100
*END
*D_NET y 0.101
*CONN
*I u2:Y O
*P y O
*CAP
1 y 0.001
2 y u2:A 0.100
*RES
1 u2:Y y 100
*END
"""

STA_SETUP = """read_liberty probe.lib
read_verilog probe.v
link_design probe
create_clock -name ref -period 10
set_input_delay -clock ref 0 [get_ports a]
set_output_delay -clock ref 0 [get_ports y]
set_load 0.001 [get_ports y]
"""
REPORT = 'report_checks -path_delay min_max -digits 9\n'
VARIATION_REPORT = """sta::set_pocv_mode normal
sta::set_pocv_quantile 1
if {[catch {report_checks -variation -path_delay min_max -digits 9} detail]} {
    if {![string match {*report_checks -variation is not a known keyword or flag.*} $detail]} {
        error $detail
    }
    puts "P4_VARIATION_UNSUPPORTED"
}
puts P4_ARRIVALS
report_checks -fields slew -rise_to [get_ports y] -path_delay min_max -digits 9
report_checks -fields slew -fall_to [get_ports y] -path_delay min_max -digits 9
"""

SI_REPORT = """read_spef -coupling_reduction_factor 0 probe.spef
""" + REPORT + """read_spef -keep_capacitive_coupling probe.spef
""" + REPORT + 'report_parasitic_annotation\n'


def derate_report():
    lines = [REPORT]
    for side, sign in (('early', -1), ('late', 1)):
        for i, fraction in enumerate(DERATE_FRACTIONS, 1):
            lines.append(f'set_timing_derate -{side} -cell_delay {1 + sign * fraction:g} [get_cells u{i}]\n')
    return ''.join(lines) + REPORT


def sta_run(prefix, work, report, lib):
    (work / 'probe.lib').write_bytes(lib)
    (work / 'probe.v').write_text(VERILOG, encoding='ascii')
    (work / 'probe.tcl').write_text(STA_SETUP + report + 'puts P4_DONE\n', encoding='ascii')
    log, _ = run_tool(prefix, 'sta', (*STA_OPTIONS, 'probe.tcl'), work, 'sta.log')
    check_log(log, work.name)
    require(log.splitlines()[-1:] == ['P4_DONE'], f'Incomplete OpenSTA {work.name} run')
    return log


def arrivals(log, pairs):
    blocks = re.split(r'(?m)^Path Type: (min|max)\s*$', log)
    require(blocks[1::2] == ['min', 'max'] * pairs, 'Unexpected OpenSTA paths')
    values = []
    for block in blocks[2::2]:
        match = re.findall(r'(?m)^\s*([+-]?\d+\.\d+)\s+data arrival time\s*$', block)
        require(len(match) == 2, 'Missing or ambiguous OpenSTA arrival time')
        time_ns, subtracted = map(float, match)
        require(math.isfinite(time_ns) and time_ns == -subtracted, 'Invalid OpenSTA arrival time')
        values.append(time_ns)
    return values


def check_values(observed, expected, label):
    require(len(observed) == len(expected) and
            all(math.isclose(a, b, rel_tol=0, abs_tol=STA_ROUNDING_NS)
                for a, b in zip(observed, expected, strict=True)),
            f'{label}: expected {expected}, observed {observed}')


def lvf_probe(prefix, work, supplied):
    log = sta_run(prefix, work, VARIATION_REPORT,
                  supplied.read_bytes() if supplied else liberty(variation=True).encode('ascii'))
    require('\nP4_ARRIVALS\n' in log, 'OpenSTA variation report did not reach the timing query')
    paths = log.split('\nP4_ARRIVALS\n', 1)[1]
    measured = arrivals(paths, 2)
    rss = math.hypot(*SIGMAS_NS)
    nominal = sum(DELAYS_NS)
    check_values(measured, [nominal - rss, nominal + rss] * 2, 'LVF arrival')
    slews = list(map(float, re.findall(
        r'(?m)^\s*(\d+\.\d+)\s+\S+\s+\S+\s+[v^] u[12]/Y \(INV[12]\)', paths)))
    check_values(slews, [0.018, 0.017, 0.022, 0.023] * 2, 'LVF transition')
    supported = 'P4_VARIATION_UNSUPPORTED' not in log.splitlines()
    return {'passed': supported, 'report_checks_variation_supported': supported,
            'rss_matches': True, 'transition_sigma_matches': True, 'analytical_sigma_ns': rss,
            'observed_rise_sigma_ns': (measured[1] - measured[0]) / 2,
            'observed_fall_sigma_ns': (measured[3] - measured[2]) / 2}


SPEF_ALIAS = re.compile(r'\*[0-9]+')
SPEF_NUMBER = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
SPEF_CAP = re.compile(
    rf'[0-9]+\s+(?P<left>{_SPEF_TOKEN.pattern})\s+'
    # Try a one-node ground capacitor before reading a second endpoint.
    rf'(?:(?P<right>{_SPEF_TOKEN.pattern})\s+)??'
    rf'(?P<value>{SPEF_NUMBER}(?:\s*:\s*{SPEF_NUMBER}){{2}}|{SPEF_NUMBER})(?=\s|$)')


def without_spef_coupling(text):
    """Zero only n-to-y capacitances in the two timed nets."""
    # Use the linked Verilog's pin ownership, even for an overridden fixture.
    terminals = {'u1:Y': 'n', 'u2:A': 'n', 'u2:Y': 'y', 'y': 'y'}
    names = {}
    delimiter = ':'
    net, section = None, None
    source = _spef_code(text)
    tokens = _SPEF_TOKEN.finditer(source)
    spans = []
    positive = False

    def owner(token):
        base, sep, suffix = names.get(token, token).partition(delimiter)
        base = names.get(base, base)
        if sep and re.fullmatch(r'[0-9]+', suffix):
            return base  # The timing control tests whether this node has an effect.
        return terminals.get(base + (':' + suffix if sep else ''))

    cap_end = 0
    for token in tokens:
        if token.start() < cap_end:
            continue
        key = token[0]
        alias = SPEF_ALIAS.fullmatch(key)
        if section == '*NAME_MAP' and alias:
            label = next(tokens, None)
            require(label is not None, 'Incomplete SPEF name map entry')
            names[key] = label[0]
        elif section == '*CAP' and net in ('n', 'y') and key not in ('*RES', '*INDUC', '*END'):
            cap = SPEF_CAP.match(source, token.start())
            require(cap is not None, 'Invalid SPEF capacitor record')
            cap_end = cap.end()
            if cap['right'] is not None and {owner(cap['left']), owner(cap['right'])} == {'n', 'y'}:
                amounts = tuple(map(float, cap['value'].split(':')))
                require(all(map(math.isfinite, amounts)), 'Nonfinite SPEF coupling capacitance')
                positive |= all(amount > 0 for amount in amounts)
                spans.append(cap.span('value'))
        elif key.startswith('*') and not alias:
            section = key
            if key in ('*DELIMITER', '*D_NET'):
                value = next(tokens, None)
                require(value is not None, f'Missing SPEF {key} value')
                if key == '*DELIMITER':
                    delimiter = value[0]
                else:
                    net = names.get(value[0], value[0])
            elif key == '*END':
                net = None
    require(positive, 'No positive SPEF coupling capacitor between n and y')
    # Keep the header totals, which OpenSTA reads as metadata, and all other
    # electrical elements. In particular, keep capacitors within either net.
    parts, start = [], 0
    for left, right in spans:
        parts.extend((text[start:left], '0'))
        start = right
    return ''.join(parts) + text[start:]


def si_arrivals(prefix, work, lib):
    log = sta_run(prefix, work, SI_REPORT, lib)
    lines = log.splitlines()
    require('Found 1 unannotated drivers.' in lines and 'Found 0 partially unannotated drivers.' in lines,
            'Incomplete two-net SPEF annotation')
    return arrivals(log, 2)


def si_probe(prefix, work, supplied):
    spef = supplied.read_bytes() if supplied else SPEF.encode('ascii')
    (work / 'probe.spef').write_bytes(spef)
    lib = liberty(variation=False).encode('ascii')
    early_zero, late_zero, early, late = si_arrivals(prefix, work, lib)
    control_spef = without_spef_coupling(spef.decode('utf-8'))
    control = work / 'without-coupling'
    control.mkdir(mode=0o700)
    (control / 'probe.spef').write_text(control_spef, encoding='utf-8')
    _, _, early_control, late_control = si_arrivals(prefix, control, lib)
    require(early > early_control and late > late_control,
            'No arrival shift from the SPEF coupling capacitor between n and y')
    require(early > early_zero and late > late_zero, 'No arrival shift from the SPEF coupling capacitor')
    return {'passed': True, 'zero_coupling_arrival_ns': [early_zero, late_zero],
            'coupled_arrival_ns': [early, late]}


def derate_probe(prefix, work):
    log = sta_run(prefix, work, derate_report(), liberty(variation=False).encode('ascii'))
    *baseline, early, late = arrivals(log, 2)
    nominal = sum(DELAYS_NS)
    shift = sum(delay * fraction for delay, fraction in zip(DELAYS_NS, DERATE_FRACTIONS, strict=True))
    expected = [nominal - shift, nominal + shift]
    check_values(baseline, [nominal, nominal], 'Nominal arrival')
    check_values([early, late], expected, 'Derated arrival')
    return {'passed': True, 'nominal_arrival_ns': baseline, 'expected_arrival_ns': expected,
            'observed_arrival_ns': [early, late], 'analytical_shift_ns': [-shift, shift]}


def attempt(receipt, work, label, action, prefix, *args):
    try:
        directory = work / label
        directory.mkdir(mode=0o700)
        result = action(prefix, directory, *args)
    except (OSError, ValueError) as error:
        result = {'passed': False, 'error': str(error)}
        receipt['errors'].append(f'{label}: {error}')
    receipt[label] = result


def probe_xspice(args, prefix, work, receipt):
    files = find_codemodels(prefix, args.cm_dir)
    receipt['xspice_cm_present'] = bool(files)
    receipt['tool_version'] = verify_version(prefix, args.probe, work)
    if files:
        attempt(receipt, work, 'xspice_bridge', bridge_probe, prefix, files)
        receipt['ks1_xspice_triggered'] = not receipt['xspice_bridge']['passed']
    attempt(receipt, work, 'b_source_benchmark', latch_benchmark, prefix)
    if not receipt['b_source_benchmark']['passed'] and 'speedup' in receipt['b_source_benchmark']:
        receipt['errors'].append(f'B-source benchmark missed {SPEED_TARGET}x speed target')


def probe_opensta(args, prefix, work, receipt):
    receipt['tool_version'] = verify_version(prefix, args.probe, work)
    for label, action, inputs in (('lvf', lvf_probe, (args.lib,)),
                                  ('coupled_spef', si_probe, (args.spef,)),
                                  ('timing_derate', derate_probe, ())):
        attempt(receipt, work, label, action, prefix, *inputs)
    receipt['ks1_opensta_triggered'] = not (receipt['lvf']['passed'] and receipt['coupled_spef']['passed'])
    if receipt['lvf'].get('report_checks_variation_supported') is False:
        receipt['refusals'].append('report_checks -variation is unsupported by the pinned OpenSTA')


def preserve_repro(work, receipt):
    with tempfile.TemporaryDirectory(prefix='p4-save-', dir=BUILD) as staging:
        destination = Path(staging) / 'bundle'
        shutil.copytree(work, destination, ignore=shutil.ignore_patterns('*.cm', '*.dat'))
        write_private_file(destination / 'failure.json', canonical(receipt))
        bundle = Path(tempfile.mkdtemp(prefix='p4-repro-', dir=BUILD))
        os.replace(destination, bundle)
    return str(bundle.relative_to(ROOT))


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='probe', required=True)
    xspice = commands.add_parser('xspice', allow_abbrev=False)
    opensta = commands.add_parser('opensta', allow_abbrev=False)
    for command in (xspice, opensta):
        command.add_argument('--out', type=Path, required=True, help='JSON receipt path')
    xspice.add_argument('--cm-dir', type=Path, help='directory containing the five permitted codemodels')
    opensta.add_argument('--lib', type=Path, help='override the LVF fixture')
    opensta.add_argument('--spef', type=Path, help='override the coupled SPEF fixture')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    prefix = Path(os.environ.get('TOOLS_PREFIX') or BUILD / 'tools').absolute()
    receipt = {'probe': args.probe, 'errors': [], 'refusals': [],
               'ks1_xspice_triggered': args.probe == 'xspice',
               'ks1_opensta_triggered': args.probe == 'opensta'}
    if args.probe == 'xspice':
        receipt['xspice_cm_present'] = False
    try:
        BUILD.mkdir(mode=0o700, exist_ok=True)
        with open_directory(safe_path(BUILD)) as directory:
            trusted_parent(directory)
        with tempfile.TemporaryDirectory(prefix='p4-', dir=BUILD) as temporary:
            work = Path(temporary)
            try:
                with output_parent(args.out, prefix) as (path, parent):
                    probe = probe_xspice if args.probe == 'xspice' else probe_opensta
                    try:
                        probe(args, prefix, work, receipt)
                    except (OSError, ValueError) as error:
                        receipt['errors'].append(str(error))
                    if receipt['errors'] or receipt['refusals']:
                        receipt['repro_bundle'] = preserve_repro(work, receipt)
                    publish(path, parent, receipt)
                    if not receipt['errors']:
                        return 0
            except (OSError, ValueError) as error:
                receipt['errors'].append(str(error))
                if 'repro_bundle' not in receipt:
                    receipt['repro_bundle'] = preserve_repro(work, receipt)
    except (OSError, ValueError) as error:
        receipt['errors'].append(str(error))
    print(canonical(receipt).decode('utf-8'), end='', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
