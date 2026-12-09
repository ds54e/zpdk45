# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the predictive regulator with one set of limits for both views.

Run one circuit and condition with run_case(), then pass all matched cases
to compare_views(). Batch decks, logs and full-precision tables are retained.
assess() scores synthetic tables independently of the simulator for tests.
"""
from bisect import bisect_left
import cmath
from dataclasses import dataclass
from decimal import Decimal
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from checks.examples import waveforms
from env.lock import load_lock
from examples.analog.ldo import bench
from generators.klayout.manifest import executable

# Readback tolerances only cover simulator serialization and source arithmetic.
# Electrical verdicts use the inclusive limits in the specification.
DRIVE_V_ATOL = 1e-9
DRIVE_A_ATOL = 1e-13
NATIVE_ERROR = re.compile(
    r"\berror\b|\bfatal\b|\babort(?:ed|ing)?\b|no such (?:vector|plot)|"
    r"timestep too small|simulation interrupted|singular matrix|"
    r"unknown (?:model|param)|unrecogni[sz]ed param|invalid param|"
    r"can.t find.*model|could not find.*model|no matching.*bin|redefinition of .subckt",
    re.I,
)
NATIVE_IGNORED_LINE = re.compile(
    r"\b(?:ignored|dropped|skipped)[.!]?$|\bline (?:ignored|dropped|skipped)\b|"
    r"\bnot a valid .+ instance line\b",
    re.I,
)


@dataclass(frozen=True)
class Trace:
    wave: str
    operating_point: str | None = None


@dataclass(frozen=True)
class Score:
    measured: dict
    failed_checks: tuple[str, ...]


@dataclass(frozen=True)
class CaseRun:
    case: bench.Case
    score: Score
    directory: Path
    wall_seconds: dict[bench.Acquisition, float]


def _decimal(value):
    return Decimal(str(value))


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError('nonfinite_measurement')
    return number


def _table(text, scale, columns, count=None):
    names = [scale, *columns]
    lines = [line.split() for line in text.splitlines() if line.strip()]
    if not lines or lines[0] != names:
        raise ValueError('waveform_header')
    if len(lines) < 2 or (count is not None and len(lines) != count+1):
        raise ValueError('point_count')
    rows = []
    for fields in lines[1:]:
        if len(fields) != len(names):
            raise ValueError('waveform_columns')
        try:
            values = list(map(float, fields))
        except ValueError as exc:
            raise ValueError('waveform_number') from exc
        if not all(map(math.isfinite, values)):
            raise ValueError('waveform_nonfinite')
        rows.append(dict(zip(names, values, strict=True)))
    return rows


def _close(value, expected, atol, name):
    if not math.isclose(value, expected, rel_tol=0, abs_tol=atol):
        raise ValueError(f'{name}: expected {expected}, read {value}')


def _check_drives(spec, row, vin, load):
    interface = spec['interface']
    for name, expected in [('vin_v', vin), ('vss_v', interface['vss_v']),
                           ('vref_v', interface['vref_v']), ('fb_v', row['vout_v'])]:
        _close(row[name], expected, DRIVE_V_ATOL, name)
    for name, expected in [('bias_a', interface['bias_a']), ('load_a', load)]:
        _close(row[name], expected, DRIVE_A_ATOL, name)


def _dc_rows(spec, acquisition, trace):
    axis = bench.dc_axis(spec, acquisition)
    rows = _table(trace.wave, 'v-sweep', bench.DC_VECTORS, len(axis))
    for row, vin in zip(rows, axis, strict=True):
        _close(row['v-sweep'], vin, DRIVE_V_ATOL, 'dc_axis')
        _check_drives(spec, row, vin, acquisition.load_a)
    return rows


def _dc(spec, grid, failed):
    cfg = spec['dc']
    reference = _decimal(spec['interface']['vref_v'])
    voltage = [[_decimal(row['vout_v']) for row in sweep] for sweep in grid]
    currents = [sum((_decimal(row[name]) for name in ('vin_a', 'vref_a', 'bias_a')), Decimal(0))
                - _decimal(row['load_a']) for sweep in grid for row in sweep]
    accuracy = max(abs(output-reference) for sweep in voltage for output in sweep)
    line_span = max(max(sweep)-min(sweep) for sweep in voltage)
    load_span = max(max(point)-min(point) for point in zip(*voltage, strict=True))
    lo, hi = min(currents), max(currents)
    if accuracy > _decimal(cfg['accuracy_v']):
        failed.append('dc_accuracy')
    if line_span > _decimal(cfg['line_span_v']):
        failed.append('line_span')
    if load_span > _decimal(cfg['load_span_v']):
        failed.append('load_span')
    if lo < _decimal(cfg['iq_a'][0]) or hi > _decimal(cfg['iq_a'][1]):
        failed.append('quiescent_current')
    return dict(vin_v=cfg['vin_v'], load_a=cfg['load_a'],
                vout_v=[[float(v) for v in row] for row in voltage],
                maximum_error_v=_finite_float(accuracy), maximum_line_span_v=_finite_float(line_span),
                maximum_load_span_v=_finite_float(load_span), iq_range_a=list(map(_finite_float, (lo, hi))))


def _dropout(spec, rows, failed):
    cfg = spec['dropout']
    first_output = _decimal(rows[0]['vout_v'])
    if abs(first_output-_decimal(spec['interface']['vref_v'])) > _decimal(spec['dc']['accuracy_v']):
        failed.append('dropout_initial_regulation')
        return dict(headroom_v=None, tested_upper_bound=False)
    loss = next((i for i, row in enumerate(rows) if row['vout_v'] < cfg['threshold_v']), len(rows))
    if any(row['vout_v'] >= cfg['threshold_v'] for row in rows[loss:]):
        failed.append('dropout_reentry')
    axis = bench.dc_axis(spec, bench.Acquisition('dropout', cfg['load_a']))
    # The verified programmed supply points are exact. A descending SPICE
    # sweep can carry a few binary rounding bits in the voltage readback.
    headroom = _decimal(axis[loss-1]) - _decimal(rows[loss-1]['vout_v'])
    if headroom > _decimal(cfg['headroom_v']):
        failed.append('dropout_headroom')
    return dict(headroom_v=float(headroom), tested_upper_bound=loss == len(rows),
                vin_v=axis[loss-1], vout_v=rows[loss-1]['vout_v'])


def _transient_rows(spec, trace):
    cfg = spec['transient']
    rows = _table(trace.wave, 'time', bench.DC_VECTORS)
    times = [row['time'] for row in rows]
    stop = cfg['stop_s']
    if times[0] != 0 or not math.isclose(times[-1], stop, rel_tol=0, abs_tol=2*math.ulp(stop)):
        raise ValueError('transient_endpoints')
    if any(not 0 < b-a <= cfg['max_step_s'] + 2*math.ulp(b) for a, b in zip(times, times[1:])):
        raise ValueError('transient_time_step')
    knots = bench.load_knots(spec)
    segment = 0
    for t, row in zip(times, rows, strict=True):
        while segment < len(knots)-2 and t > knots[segment+1][0]:
            segment += 1
        t0, i0 = knots[segment]
        t1, i1 = knots[segment+1]
        load = waveforms.crossing(i0, i1, t0, t1, t)
        _check_drives(spec, row, cfg['vin_v'], load)
    return rows


def _at_time(samples, times, t):
    index = bisect_left(times, t)
    if times[index] == t:
        return samples[index]
    (t0, v0), (t1, v1) = samples[index-1:index+1]
    return t, waveforms.crossing(v0, v1, t0, t1, t)


def _transient(spec, rows, failed):
    cfg = spec['transient']
    reference = _decimal(spec['interface']['vref_v'])
    samples = [(_decimal(row['time']), _decimal(row['vout_v'])) for row in rows]
    # The endpoint has already been checked against the programmed stop time.
    samples[-1] = (_decimal(cfg['stop_s']), samples[-1][1])
    times = [t for t, _ in samples]
    excursion = max(abs(v-reference) for _, v in samples)
    if excursion > _decimal(cfg['excursion_v']):
        failed.append('transient_excursion')

    band = _decimal(cfg['recovery_v'])
    lo, hi = reference-band, reference+band
    start_up, start_down = map(_decimal, cfg['ramp_start_s'])
    if any(not lo <= v <= hi for t, v in samples if t < start_up) or not (
            lo <= _at_time(samples, times, start_up)[1] <= hi):
        failed.append('transient_initial_regulation')

    duration = _decimal(cfg['ramp_duration_s'])
    delays = []
    for label, edge, next_edge in [('rise', start_up, start_down), ('fall', start_down, times[-1])]:
        end = edge+duration
        window = [_at_time(samples, times, end), *[p for p in samples if end < p[0] < next_edge],
                  _at_time(samples, times, next_edge)]
        last_outside = next((i for i in range(len(window)-1, -1, -1)
                             if not lo <= window[i][1] <= hi), None)
        recovery = Decimal(0)
        if last_outside == len(window)-1:
            recovery = None
        elif last_outside is not None:
            (t0, v0), (t1, v1) = window[last_outside:last_outside+2]
            recovery = waveforms.crossing(t0, t1, v0, v1, lo if v0 < lo else hi)-end
        if recovery is None or recovery > _decimal(cfg['recovery_s']):
            failed.append(f'transient_{label}_recovery')
        delays.append(None if recovery is None else float(recovery))
    return dict(maximum_excursion_v=float(excursion), recovery_s=delays)


def _ac_rows(spec, acquisition, trace):
    cfg = spec['ac']
    if trace.operating_point is None:
        raise ValueError('missing_ac_operating_point')
    op, = _table(trace.operating_point, 'op_index', bench.DC_VECTORS, 1)
    if op['op_index'] != 0:
        raise ValueError('ac_operating_point_axis')
    _check_drives(spec, op, cfg['vin_v'], acquisition.load_a)
    first, last = cfg['frequency_hz']
    density = cfg['points_per_decade']
    count = round(math.log10(last/first)*density) + 1
    rows = _table(trace.wave, 'frequency', bench.AC_VECTORS, count)
    for i, row in enumerate(rows):
        expected = first*10**(i/density)
        _close(row['frequency'], expected, expected*1e-12, 'ac_axis')
        _close(row['fb_real']-row['vout_real'], 1, DRIVE_V_ATOL, 'ac_fb_injection_real')
        _close(row['fb_imag']-row['vout_imag'], 0, DRIVE_V_ATOL, 'ac_fb_injection_imag')
    return rows, op


def _ac(spec, rows, op, failed):
    cfg = spec['ac']
    loop = []
    for row in rows:
        feedback = complex(row['fb_real'], row['fb_imag'])
        if not feedback:
            raise ValueError('ac_zero_feedback')
        # A positive disturbance at FB must be returned with opposite sign.
        loop.append(-complex(row['vout_real'], row['vout_imag'])/feedback)
    magnitude = [abs(value) for value in loop]
    if not all(math.isfinite(value) for value in magnitude):
        raise ValueError('ac_nonfinite_ratio')
    first = magnitude[0]
    if first <= cfg['low_frequency_gain_v_v_exclusive_min']:
        failed.append('ac_low_frequency_gain')
    if loop[0].real <= 0:
        failed.append('ac_feedback_sign')

    descending = [i for i, (a, b) in enumerate(zip(magnitude, magnitude[1:])) if a >= 1 > b]
    ascending = any(a <= 1 < b for a, b in zip(magnitude, magnitude[1:]))
    result = dict(low_frequency_gain_v_v=first, low_frequency_phase_deg=math.degrees(cmath.phase(loop[0])),
                  unity_gain_hz=None, phase_margin_deg=None, operating_point=op)
    if (len(descending) != cfg['descending_unity_crossings'] or ascending or magnitude[-1] >= 1
            or any(a == b == 1 for a, b in zip(magnitude, magnitude[1:]))):
        failed.append('ac_unity_crossing')
        return result

    phase = [cmath.phase(loop[0])]
    for value in loop[1:]:
        phase.append(phase[-1] + math.remainder(cmath.phase(value)-phase[-1], math.tau))
    i = descending[0]
    a, b = magnitude[i:i+2]
    fraction = (-math.log(a)/(math.log(b)-math.log(a)) if b else (a-1)/a)
    left, right = (math.log(row['frequency']) for row in rows[i:i+2])
    result['unity_gain_hz'] = math.exp(left + fraction*(right-left))
    margin = 180+math.degrees(phase[i] + fraction*(phase[i+1]-phase[i]))
    result['phase_margin_deg'] = margin
    if margin < cfg['phase_margin_deg']:
        failed.append('ac_phase_margin')
    return result


def assess(spec, traces):
    """Score one complete case from named tables, or refuse invalid input."""
    if traces.keys() != set(bench.acquisitions(spec)):
        raise ValueError('acquisition_inventory: missing or unexpected analysis/load')
    failed = []
    grid, ac = [], {}
    for acquisition in bench.acquisitions(spec):
        kind = acquisition.kind
        trace = traces[acquisition]
        if kind != 'ac' and trace.operating_point is not None:
            raise ValueError('unexpected_ac_operating_point')
        if kind == 'dc':
            grid.append(_dc_rows(spec, acquisition, trace))
        elif kind == 'dropout':
            dropout = _dropout(spec, _dc_rows(spec, acquisition, trace), failed)
        elif kind == 'transient':
            transient = _transient(spec, _transient_rows(spec, trace), failed)
        else:
            rows, op = _ac_rows(spec, acquisition, trace)
            ac[acquisition.load_a] = _ac(spec, rows, op, failed)
    dc = _dc(spec, grid, failed)
    return Score(dict(dc=dc, dropout=dropout, transient=transient, ac=ac), tuple(failed))


def _batch_log(status, log, token, temperature_c, version, analyses):
    lines = [line.strip() for line in log.splitlines() if line.strip()]
    for line in lines:
        if NATIVE_IGNORED_LINE.search(line):
            raise ValueError(f'ngspice_ignored_line: {line}')
    if status:
        raise ValueError(f'ngspice_exit_status: {status}')
    if match := NATIVE_ERROR.search(log):
        raise ValueError(f'ngspice_native_error: {match[0]}')
    title = f'Circuit: ldo_batch {token.lower()}'
    done = f'LDO_COMPLETE {token}'
    if (lines.count(title) != 1 or lines.count(done) != 1
            or lines[-2:] != [done, f'ngspice-{version} done']):
        raise ValueError('ngspice_batch_completion')
    temperatures = re.findall(r'^Doing analysis at TEMP = ([^\s]+) and TNOM = ', log, re.M)
    if len(temperatures) != analyses or any(float(t) != temperature_c for t in temperatures):
        raise ValueError('ngspice_temperature')
    counts = tuple(map(int, re.findall(r'^No\. of Data Rows\s*:\s*(\d+)\s*$', log, re.M)))
    if len(counts) != analyses or any(count < 1 for count in counts):
        raise ValueError('ngspice_analysis_count')
    return counts


def _read_run_table(directory, filename, count):
    path = directory/filename
    if not path.is_file() or path.is_symlink():
        raise ValueError(f'ngspice_missing_table: {filename}')
    text = path.read_text(encoding='utf-8')
    if not text.endswith('\n') or sum(bool(line.strip()) for line in text.splitlines()) != count+1:
        raise ValueError(f'ngspice_table_count: {filename}')
    return text


def read_probed_batch(acquisition, directory, status, log, token, temperature_c, version):
    """Read the bench tables when a separate probe OP precedes the bench commands."""
    ac = acquisition.kind == 'ac'
    counts = _batch_log(status, log, token, temperature_c, version, 3 if ac else 2)
    if counts[0] != 1:
        raise ValueError('ngspice_probe_point_count')
    wave = _read_run_table(directory, 'wave.dat', counts[-1])
    op = _read_run_table(directory, 'op.dat', counts[1]) if ac else None
    return Trace(wave, op)


def _run_batch(spec, case, acquisition, circuit, cell, library_dir, simulator, version, directory):
    # A directory allocated for this batch cannot contain a previous run's
    # tables. The token binds the log title and completion to this invocation.
    directory.mkdir()
    token = 'run_' + re.sub(r'[^A-Za-z0-9_]', '_', directory.parent.name) + '_' + directory.name
    (directory/'bench.cir').write_text(
        bench.deck(spec, case, acquisition, circuit, cell, library_dir, token), encoding='utf-8')
    start = time.monotonic()
    # This bench is also installed as a standalone scorer with its own imports.
    env = dict(os.environ, LC_ALL='C', TMPDIR=str(directory), OMP_NUM_THREADS='1',
               OMP_THREAD_LIMIT='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1')
    process = subprocess.run([simulator, '-n', '-b', 'bench.cir'], cwd=directory, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    seconds = time.monotonic()-start
    log = process.stdout
    (directory/'ngspice.log').write_text(log, encoding='utf-8')
    (directory/'wall_seconds.txt').write_text(f'{seconds:.9f}\n', encoding='utf-8')
    ac = acquisition.kind == 'ac'
    counts = _batch_log(process.returncode, log, token, case.temperature_c, version, 2 if ac else 1)
    wave = _read_run_table(directory, 'wave.dat', counts[-1])
    op = _read_run_table(directory, 'op.dat', counts[0]) if ac else None
    return Trace(wave, op), seconds


def run_case(circuit, cell, *, view, corner, temperature_c, routed_rc=None, library_dir=None,
             build=None, spec_path=bench.SPEC_PATH):
    """Run one approved view and condition using the ngspice in TOOLS_PREFIX.

    Pass a subcircuit with the declared port order. For an extracted view,
    pass the routed resistance and capacitance selection used to build it.
    """
    spec = bench.load_spec(spec_path)
    case = bench.select_case(spec, view, corner, temperature_c, routed_rc)
    if library_dir is None:
        library_dir = bench.ROOT/('libs.tech/ngspice' if (bench.ROOT/'libs.tech/ngspice').is_dir() else 'models/lib')
    build = Path(build or bench.ROOT/'build/ldo').resolve()
    build.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=f'{view}-{corner}-', dir=build))
    simulator = executable('ngspice')
    version, = (pin['version'] for pin in load_lock() if pin['name'] == 'ngspice')
    probe = subprocess.run([simulator, '--version'], cwd=directory, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True)
    (directory/'ngspice-version.log').write_text(probe.stdout, encoding='utf-8')
    if probe.returncode or not re.search(r'\bngspice-' + re.escape(version) + r'\s*:', probe.stdout):
        raise ValueError(f'ngspice_version: expected the pinned {version}')

    traces, wall_seconds = {}, {}
    for i, acquisition in enumerate(bench.acquisitions(spec)):
        work = directory/f'{i}_{acquisition.kind}'
        try:
            traces[acquisition], wall_seconds[acquisition] = _run_batch(
                spec, case, acquisition, circuit, cell, library_dir, simulator, version, work)
        except ValueError as exc:
            raise ValueError(f'{work}: {exc}') from exc
    return CaseRun(case, assess(spec, traces), directory, wall_seconds)


def _case_inventory(spec, view, runs):
    expected = {(row['corner'], row['temperature_c']) for row in spec['cases']}
    cases = {}
    for run in runs:
        case = run.case
        if case.view != view:
            raise ValueError(f'case_inventory: expected {view} view')
        bench.select_case(spec, view, case.corner, case.temperature_c, case.routed_rc)
        key = (case.corner, case.temperature_c)
        if key in cases:
            raise ValueError(f'case_inventory: duplicate {view} {key}')
        cases[key] = run.score
    if cases.keys() != expected:
        raise ValueError(f'case_inventory: missing {view} condition')
    return cases


def compare_views(schematic, extracted, *, spec_path=bench.SPEC_PATH):
    """Require all absolute checks and compare DC and phase margin at each matched point."""
    spec = bench.load_spec(spec_path)
    left = _case_inventory(spec, 'schematic', schematic)
    right = _case_inventory(spec, 'extracted', extracted)
    failed, measured = [], {}
    for (corner, temperature), before in left.items():
        after = right[corner, temperature]
        for view, score in [('schematic', before), ('extracted', after)]:
            failed.extend(f'{corner}/{temperature}/{view}/{fault}' for fault in score.failed_checks)
        a, b = (score.measured for score in (before, after))
        dc = max(abs(_decimal(v)-_decimal(w))
                 for va, vb in zip(a['dc']['vout_v'], b['dc']['vout_v'], strict=True)
                 for v, w in zip(va, vb, strict=True))
        phase = {}
        for load in spec['ac']['load_a']:
            x, y = (entry['ac'][load]['phase_margin_deg'] for entry in (a, b))
            phase[load] = None if x is None or y is None else abs(_decimal(x)-_decimal(y))
        prefix = f'{corner}/{temperature}'
        if dc > _decimal(spec['matched']['dc_v']):
            failed.append(f'{prefix}/matched_dc')
        for load, delta in phase.items():
            if delta is None:
                failed.append(f'{prefix}/matched_phase_margin_unavailable/{load:g}')
            elif delta > _decimal(spec['matched']['phase_margin_deg']):
                failed.append(f'{prefix}/matched_phase_margin/{load:g}')
        measured[prefix] = dict(maximum_dc_delta_v=_finite_float(dc),
                                phase_margin_delta_deg={load: None if delta is None else float(delta)
                                                        for load, delta in phase.items()})
    return Score(measured, tuple(failed))
