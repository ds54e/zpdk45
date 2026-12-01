# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Inline BSIM4 experiments and checked terminal-admittance extraction."""
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
import math
import os
import re
import subprocess
from time import monotonic

from checks.models.thkox import ac_criteria, criteria

FREQUENCIES = (100_000, 300_000, 1_000_000)
CENTER = 300_000
FIXED = dict(tnom=27, cf=0, k2=0, binunit=1, lint=0, permod=1,
             wint=0, dwc=0, dwj=0, xw=0, rsh=0, rgeomod=0, rdsmod=0,
             acnqsmod=0, trnqsmod=0, rgatemod=0, rbodymod=0)
TIER_TWO = ('delta', 'a0', 'noff', 'pvag')
BINNED = ('vth0', 'u0', 'vsat', 'pclm', 'pdiblc1', 'pdiblc2', 'eta0', 'clc', 'voffcv', *TIER_TWO)
DENSITIES = (('cjs', 'cjd'), ('cjsws', 'cjswd'), ('cjswgs', 'cjswgd'))
GRADINGS = (('mjs', 'mjd'), ('mjsws', 'mjswd'), ('mjswgs', 'mjswgd'))
POTENTIALS = (('pbs', 'pbd'), ('pbsws', 'pbswd'), ('pbswgs', 'pbswgd'))
JUNCTION_PARAMETERS = tuple(name for pair in (*DENSITIES, *GRADINGS, *POTENTIALS) for name in pair)
DEFAULT_NAMES = (*BINNED, 'nfactor', 'cgso', 'cgdo', *JUNCTION_PARAMETERS)
ERROR_LINE = re.compile(
    r'^[ \t]*(?:error\b|fatal\b|warning:|warning from checkvalid)|unknown parameter|unrecognized parameter|'
    r'no such (?:vector|device|model)',
    re.IGNORECASE | re.MULTILINE,
)
SIMULATOR_REFUSAL_LINE = re.compile(
    r'^\s*(?:warning|fatal):\s*(?:\w+\s*=|\w+ at current temperature\b|'
    r'k[12] should be specified with k[12]\b)|'
    r'detected during BSIM4[\w.]* parameter checking|singular matrix|'
    r'(?:gmin|source) stepping failed|(?:DC|transient) (?:op|solution) failed|'
    r'timestep too small|(?:DC|transient) (?:transfer curve )?iteration limit',
    re.IGNORECASE,
)
REACH_TOLERANCE = 1e-8
BISECTION_STEPS = 56


class MeasurementError(ValueError):
    """A simulator run or its measurements could not be verified."""


class SimulatorRefusal(MeasurementError):
    """BSIM4 rejected the parameters or ngspice failed to converge."""


class Unreachable(ValueError):
    """The signed endpoint currents do not strictly bracket the request."""


@dataclass(frozen=True)
class Load:
    resistance: float
    capacitance: float
    return_voltage: float

    def admittance(self, frequency_Hz):
        return complex(1 / self.resistance, math.tau * frequency_Hz * self.capacitance)

    def deembed_YDD(self, loaded_YDD, frequency_Hz):
        return loaded_YDD - self.admittance(frequency_Hz)


@dataclass(frozen=True)
class Point:
    comparison_key: tuple
    N: int
    sign: int
    body_V: Decimal
    gate_end_VGS_V: Decimal
    drain_load: Load

    @property
    def unit_uA(self):
        return Fraction(self.comparison_key.total_uA, self.N)

    @property
    def signed_unit_uA(self):
        return self.sign * self.unit_uA

    def terminal_volts(self, vgs):
        key = self.comparison_key
        source = self.body_V + key.VSB_V
        return dict(D=source + key.VDS_V, G=source + criteria.number(vgs), S=source, B=self.body_V)

    def require_current_bracket(self, off_ID_uA, upper_ID_uA):
        low, high = (self.sign * criteria.number(value) for value in (off_ID_uA, upper_ID_uA))
        if not low < self.unit_uA < high:
            raise Unreachable('device drain current does not bracket the signed per-unit request')


def geometry(width_m):
    extension = ac_criteria.DRAIN_EXTENSION_M
    area = width_m * extension
    perimeter = 2 * width_m + 2 * extension
    return dict(ad=area, **{'as': area}, pd=perimeter, ps=perimeter)


def number(value):
    return format(float(value), '.17g')


def model_line(polarity, parameters):
    assignments = ' '.join(f'{name}={number(value)}' for name, value in parameters.items())
    return f'.model dut {polarity}mos level=54 version=4.8 {assignments}'


def model_query(parameters):
    return 'print ' + ' '.join(f'@dut[{name}]' for name in sorted(set(parameters)))


def read_model(trace, given, queried=()):
    if 'BSIM4 models (Berkeley Short Channel IGFET Model-4)' not in trace:
        raise MeasurementError('missing Level-54 BSIM4 model read-back')
    if not re.search(r'^\s*version\s+4\.8\s*$', trace, re.M):
        raise MeasurementError('missing BSIM4 4.8 model read-back')
    rows = re.findall(r'^@dut\[(\w+)\]\s*=\s*(\S+)\s*$', trace, re.M)
    values = {name: float(value) for name, value in rows}
    if (len(rows) != len(values) or values.keys() != given.keys() | set(queried)
            or not all(map(math.isfinite, values.values()))):
        raise MeasurementError('missing, duplicate or nonfinite model parameter read-back')
    for name, requested in given.items():
        expected = float(requested) + (273.15 if name == 'tnom' else 0)
        if not math.isclose(expected, values[name], rel_tol=2e-14):
            raise MeasurementError(f'model parameter {name} differs from its read-back')
    return values


def finish(lines):
    return '\n'.join([*lines, 'quit', '.endc', '.end', ''])


class Simulator:
    def __init__(self, output, executable):
        self.output = output
        self.executable = executable
        self.invocations = 0
        self._env = {**os.environ, 'HOME': str(output), 'TMPDIR': str(output), 'LC_ALL': 'C'}

    def _invoke(self, directory, args, timeout):
        cmd = [str(self.executable), '-n', '-Dno_spinit', *args]
        start = monotonic()
        log = self.output / 'commands.jsonl'
        # Retain the invocation even when it times out.
        with log.open('a') as handle:
            print(json.dumps(dict(argv=cmd, cwd=str(directory.relative_to(self.output)))), file=handle)
        try:
            proc = subprocess.run(cmd, cwd=directory, env=self._env, capture_output=True,
                                  text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise MeasurementError(f'ngspice {directory.name}: simulation timed out') from exc
        trace = proc.stdout + '\n' + proc.stderr
        (directory / 'ngspice.log').write_text(trace)
        problems = []
        error = MeasurementError
        for line in trace.splitlines():
            if SIMULATOR_REFUSAL_LINE.search(line):
                error = SimulatorRefusal
            elif not ERROR_LINE.search(line):
                continue
            problems.append(line.strip())
        if proc.returncode or problems:
            detail = ', '.join(dict.fromkeys(problems[:4])) if problems else f'exit {proc.returncode}'
            raise error(f'ngspice {directory.name}: {detail}')
        with log.open('a') as handle:
            print(json.dumps(dict(result=str(directory.relative_to(self.output)), seconds=monotonic() - start,
                                  stdout_sha256=sha256(proc.stdout.encode()).hexdigest(),
                                  stderr_sha256=sha256(proc.stderr.encode()).hexdigest())), file=handle)
        return trace

    def version(self):
        return self._invoke(self.output, ['--version'], 10)

    def run(self, deck, label):
        if re.search(r'^\s*(?:\.inc|\.?\s*(?:include|lib|source)\b)', deck, re.I | re.M):
            raise MeasurementError('deck contains an external read directive')
        self.invocations += 1
        directory = self.output / f'{self.invocations:05d}-{label}'
        directory.mkdir()
        (directory / 'bench.cir').write_text(deck, encoding='ascii')
        return directory, self._invoke(directory, ['-b', 'bench.cir'], 30)


def samples(directory, name, columns):
    result = []
    for line in (directory / (name + '.dat')).read_text(encoding='ascii').splitlines():
        values = tuple(map(float, line.split()))
        if len(values) != columns or not all(map(math.isfinite, values)):
            raise MeasurementError(f'{name}: invalid vector row')
        result.append(values)
    return result


def ac_circuit(polarity, parameters, point, gate, *, geometry_override=None):
    key = point.comparison_key
    width = float(key.W_nm) * 1e-9
    terms = dict(geometry(width), **(geometry_override or {}))
    volts = point.terminal_volts(gate)
    load = point.drain_load
    return ['Thick-oxide terminal admittance', model_line(polarity, parameters),
            '.temp 25', '.options reltol=1e-9 abstol=1e-18 vntol=1e-10',
            *(f'v{pin.lower()} {pin.lower()} 0 dc {number(value)} ac 0'
              for pin, value in volts.items()),
            'vdevice d di 0', 'vload d dl 0',
            f'vreturn ret 0 {number(load.return_voltage)}',
            f'rparallel dl ret {number(load.resistance)}',
            f'cparallel dl ret {number(load.capacitance)}',
            f'm1 di g s b dut w={number(width)} l={number(float(key.L_nm) * 1e-9)} nf=1 m=1 '
            + ' '.join(f'{name}={number(value)}' for name, value in terms.items()),
            '.control', 'set numdgt=17', 'set wr_singlescale']


def check_clamps(observed, expected):
    residuals = {pin: value - float(expected[pin]) for pin, value in zip('DGSB', observed, strict=True)}
    if max(map(abs, residuals.values())) > ac_criteria.BIAS_VOLTAGE_RESIDUAL_V:
        raise MeasurementError('DC terminal clamp voltage differs from the request')
    return residuals


def settled(directory, name):
    (_, current, d, g, s, b, saturation), = samples(directory, name, 7)
    return current, (d, g, s, b), abs(saturation)


DC_VECTOR = 'i(vdevice) v(di) v(g) v(s) v(b) @m1[vdsat]'


def endpoints(sim, polarity, parameters, point):
    lines = ac_circuit(polarity, parameters, point, 0)
    end = point.terminal_volts(point.gate_end_VGS_V)
    lines += ['op', 'wrdata low.dat ' + DC_VECTOR, 'showmod', model_query(parameters),
              f'alter vg dc={number(end["G"])}', 'op', 'wrdata high.dat ' + DC_VECTOR]
    directory, trace = sim.run(finish(lines), 'bracket')
    read_model(trace, parameters)
    low, lo_nodes, _ = settled(directory, 'low')
    high, hi_nodes, _ = settled(directory, 'high')
    check_clamps(lo_nodes, point.terminal_volts(0))
    check_clamps(hi_nodes, end)
    return low, high


def ac_steps(frequencies, *, off_only=False):
    drives = (('d', 'off'),) if off_only else (('g', 'gate'), ('s', 'source'), ('d', 'drain'), ('d', 'off'))
    vectors = 'i(vdevice) i(vd) i(vload) i(vg) i(vb) v(di) v(g) v(s) v(b) v(ret)'
    lines = ['set appendwrite']
    for drive, name in drives:
        if name == 'off' and not off_only:
            lines += ['alter vg dc = vsource', 'op', 'wrdata off_dc.dat ' + DC_VECTOR]
        lines += [f'alter @v{pin}[acmag] = {int(pin == drive)}' for pin in 'dgs']
        for frequency in frequencies:
            lines.extend((f'ac lin 1 {frequency} {frequency}', f'wrdata {name}.dat {vectors}'))
    return lines


def drive_response(directory, name, frequencies, pin):
    readings = {}
    rows = samples(directory, name, 21)
    if [row[0] for row in rows] != list(frequencies):
        raise MeasurementError(f'{name}: frequency vector differs from the discrete request')
    for frequency, *data in rows:
        device, clamp, load, gate, body, *voltages = (complex(*data[i:i+2]) for i in range(0, len(data), 2))
        if any(abs(value - (node == pin)) > 1e-12 for node, value in zip('DGSBR', voltages, strict=True)):
            raise MeasurementError(f'{name}: AC drive/clamp residual')
        readings[int(frequency)] = device, -clamp, load, -gate, -body
    return readings


def dc_gate_solve(point, low, high):
    target = float(point.signed_unit_uA) * 1e-6
    sign = point.sign
    source = float(point.terminal_volts(0)['S'])
    stop = float(point.gate_end_VGS_V)
    point.require_current_bracket(low * 1e6, high * 1e6)
    return [
        'let alo = 0', f'let ahi = {number(sign * stop)}',
        f'let target = {number(abs(target))}', f'let direction = {sign}',
        f'let vsource = {number(source)}', 'let itr = 0', 'let done = 0', 'let measured = 0',
        f'while itr < {BISECTION_STEPS} and done = 0',
        '  let middle = (alo + ahi) / 2',
        '  let new_gate = vsource + direction * middle',
        '  alter vg dc = new_gate', '  op',
        '  let const.measured = direction * i(vdevice)', '  setplot const',
        f'  if abs(measured - target) <= {number(REACH_TOLERANCE / 2)} * target',
        '    let const.done = 1', '  else',
        '    if measured < target', '      let const.alo = const.middle',
        '    else', '      let const.ahi = const.middle', '    end',
        '  end', '  let const.itr = const.itr + 1', 'end',
    ]


def measure_ac(sim, polarity, parameters, point, frequencies, *, bracket=None, gate=None, overrides=None):
    if (bracket is None) == (gate is None):
        raise ValueError('choose settled current or a fixed gate for the AC probe')
    lines = ac_circuit(polarity, parameters, point, gate or 0, geometry_override=overrides)
    source = point.terminal_volts(0)['S']
    if bracket is None:
        lines += [f'let vsource = {number(source)}', f'let new_gate = {number(point.terminal_volts(gate)["G"])}']
    else:
        lines += dc_gate_solve(point, *bracket)
    lines += ['op', 'wrdata on_dc.dat ' + DC_VECTOR + ' new_gate', 'showmod', model_query(parameters)]
    lines += ac_steps(frequencies)
    directory, trace = sim.run(finish(lines), 'ac')
    read_model(trace, parameters)
    (_, current, d_node, g_node, s_node, b_node, vdsat, gate_request), = samples(directory, 'on_dc', 8)
    vgs = g_node - s_node
    requested = point.terminal_volts(0)
    requested['G'] = gate_request
    residuals = check_clamps((d_node, g_node, s_node, b_node), requested)
    if bracket is not None:
        target = float(point.signed_unit_uA) * 1e-6
        if (not ac_criteria.bias_residual_ok(point, current, residuals)
                or abs(current - target) > abs(target) * REACH_TOLERANCE
                or not 0 < point.sign * vgs < point.sign * float(point.gate_end_VGS_V)):
            raise MeasurementError('settled device current or gate voltage fails the bias solve')
    off_current, off_nodes, _ = settled(directory, 'off_dc')
    check_clamps(off_nodes, point.terminal_volts(0))
    g, s, d, off = (drive_response(directory, name, frequencies, pin) for name, pin in
                    (('gate', 'G'), ('source', 'S'), ('drain', 'D'), ('off', 'D')))
    observed = {}
    for frequency in frequencies:
        omega = math.tau * frequency
        device, loaded, load, gate_y, body = d[frequency]
        gds = ac_criteria.deembed_gds(point_at(point, frequency), loaded, load)
        allowance = max(1e-12, 1e-8 * abs(device))
        if abs(loaded - load - device) > allowance or abs(gds - device.real) > allowance:
            raise MeasurementError('metered DUT and de-embedded drain admittance disagree')
        observed[frequency] = dict(gm=g[frequency][0].real, gds=gds,
                                   Cgs=-s[frequency][3].imag / omega, Cgd=-gate_y.imag / omega,
                                   Cdb=-off[frequency][4].imag / omega, on_Cdb=-body.imag / omega)
    return dict(values=observed, VGS_V=vgs, VDSAT_V=abs(vdsat), ID_A=current, off_ID_A=off_current,
                clamp_residuals_V=residuals)


def point_at(point, frequency):
    return replace(point, comparison_key=point.comparison_key._replace(frequency_Hz=frequency))


def measure_off(sim, polarity, parameters, point, frequencies, *, overrides=None):
    lines = ac_circuit(polarity, parameters, point, 0, geometry_override=overrides)
    lines += ['op', 'wrdata off_dc.dat ' + DC_VECTOR, 'showmod', model_query(parameters)]
    directory, trace = sim.run(finish(lines + ac_steps(frequencies, off_only=True)), 'off')
    read_model(trace, parameters)
    _, nodes, _ = settled(directory, 'off_dc')
    check_clamps(nodes, point.terminal_volts(0))
    off = drive_response(directory, 'off', frequencies, 'D')
    return {f: -off[f][4].imag / (math.tau * f) for f in frequencies}


def defaults(sim, polarity, point, oxide, capmod):
    # The default k1 is explicit so BSIM4 sees both body coefficients.
    parameters = dict(oxide, **FIXED, capmod=capmod, k1=0)
    lines = ac_circuit(polarity, parameters, point, point.sign * 1.0)
    lines += ['op', 'showmod', model_query((*parameters, *DEFAULT_NAMES))]
    _, trace = sim.run(finish(lines), 'defaults')
    return read_model(trace, parameters, DEFAULT_NAMES)


def dc_deck(polarity, rail, parameters, rows, *, drawn=True):
    _, sweep_short, sweep_long, drive_short, _ = rows
    sweep = sweep_short['condition']
    drive = drive_short['condition']
    start, stop = sweep['VGS_sweep_V']
    step = math.copysign(sweep['gate_step_magnitude_V'], stop)
    lines = ['Thick-oxide independent nominal DC', model_line(polarity, parameters),
             '.temp 27', '.options reltol=1e-7 abstol=1e-18 vntol=1e-9',
             f'vrail rail 0 {number(rail)}', 'vg g rail 0', f"vd d rail {number(sweep['VDS_V'])}"]
    for i, row in enumerate((sweep_short, sweep_long)):
        condition = row['condition']
        length, = condition['L_nm']
        terms = geometry(float(condition['W_nm']) * 1e-9)
        if not drawn:
            terms = dict.fromkeys(terms, 0)
        lines += [f'vsense{i} d d{i} 0',
                  f"m{i} d{i} g rail rail dut w={number(condition['W_nm'])}n "
                  f'l={number(length)}n nf=1 m=1 '
                  + ' '.join(f'{name}={number(value)}' for name, value in terms.items())]
    vectors = 'v(g,rail) v(d,rail) i(vsense0) i(vsense1)'
    return finish(lines + ['.control', 'set numdgt=17', 'set wr_singlescale',
                           f'dc vg {number(start)} {number(stop)} {number(step)}',
                           'wrdata transfer.dat ' + vectors,
                           f"alter vg dc={number(drive['VGS_V'])}",
                           f"alter vd dc={number(drive['VDS_V'])}",
                           'op', 'wrdata drive.dat ' + vectors, 'showmod', model_query(parameters)])


def measure_dc(sim, polarity, rail, parameters, rows, *, drawn=True):
    directory, trace = sim.run(dc_deck(polarity, rail, parameters, rows, drawn=drawn), 'dc')
    read_model(trace, parameters)
    transfer = samples(directory, 'transfer', 5)
    _, *dc_rows = rows
    result = {}
    for i, row in enumerate(dc_rows[:2]):
        cond = row['condition']
        end = criteria.number(cond['VGS_sweep_V'][1])
        step = criteria.number(cond['gate_step_magnitude_V']).copy_sign(end)
        gates = [float(j * step) for j in range(int(end / step) + 1)]
        drain = cond['VDS_V']
        if len(gates) != len(transfer):
            raise MeasurementError('DC transfer sample count differs')
        currents = {}
        for expected, (scale, g, d, *branch) in zip(gates, transfer, strict=True):
            if max(abs(scale - expected), abs(g - expected), abs(d - float(drain))) > 1e-12:
                raise MeasurementError('DC transfer terminal voltage differs')
            currents[expected, drain] = branch[i]
        length, = cond['L_nm']
        try:
            result[row['id']] = float(criteria.threshold(currents, cond, cond['W_nm'], length))
        except ValueError:
            result[row['id']] = None
    (_, gate, drain, *branch), = samples(directory, 'drive', 5)
    for i, row in enumerate(dc_rows[2:]):
        cond = row['condition']
        if max(abs(gate - float(cond['VGS_V'])), abs(drain - float(cond['VDS_V']))) > 1e-12:
            raise MeasurementError('DC drive terminal voltage differs')
        result[row['id']] = branch[i] * 1e9 / cond['W_nm']
    return result
