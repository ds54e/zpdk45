# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fit independent BSIM4 candidates to the declared training rows."""

from env.python_requirement import require_python

require_python()

import argparse
from dataclasses import dataclass
from functools import partial
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from checks.models.grid.decks import STEP as QUALIFICATION_STEP
from checks.models.grid.readers import crossing as qualification_crossing
from checks.models.thkox import ac_criteria, criteria as thick_criteria
from models.fit import config, scoring
from models.fit.measure import Measurements, ft_peak, threshold
from models.fit.spice import ExtractionError, MeasurementError, Simulator
from models.fit.v40_targets import (
    FAMILIES, atomic_json, load_training_targets, output_parent, reject_excluded_path,
)

SEAM_M = 0.72e-6
STAGES = (
    ('electrostatics', ('dsub', 'vth0', 'ndep', 'k1', 'k2', 'dvt0', 'dvt1',
                       'dvt2', 'eta0', 'nfactor', 'voff', 'cit', 'pdiblc2', 'short_delvto')),
    ('transport', ('u0', 'vsat', 'rdsw', 'ua', 'pclm')),
    ('charge', ('ngate', 'moin', 'cgso', 'cgdo', 'cjs', 'cjd', 'cjsws', 'cjswd',
                'cjswgs', 'cjswgd', 'aigc', 'bigc', 'cigc')),
    ('temperature', ('kt1', 'ute', 'at', 'ua1', 'ub1')),
    ('noise', ('kf', 'af', 'ef')),
)
STARTS = 2
MISSING = scoring.MEASUREMENT_ERROR_RESIDUAL


def parameter_bounds(family, bin_mode, rows=()):
    if family not in FAMILIES:
        raise ValueError(f'unknown transistor family {family}')
    if bin_mode not in ('single', 'ks3_2bin'):
        raise ValueError(f'unknown bin mode {bin_mode}')
    if bin_mode == 'ks3_2bin' and not family.endswith('_thkox'):
        raise ValueError('ks3_2bin requires a thick-oxide family')
    coordinates = {key for _, keys in STAGES for key in keys}
    bounds = {key: values[:3] for key, values in config.BOUNDS.items() if key in coordinates}
    # CIT is nonnegative interface-trap capacitance per area. Its project
    # ceiling is below the thin oxide capacitance and includes the BSIM default.
    bounds.update(dsub=(0.55, 1.45, 'linear'), cit=(0, 0.02, 'linear'), at=(0, 5e4, 'linear'),
                  ua1=(-5e-9, 5e-9, 'linear'), ub1=(-5e-18, 5e-18, 'linear'))
    if family.startswith('p'):
        bounds['vsat'] = (2e4, 1e5, 'linear')
        bounds['vth0'] = (-1.2, -0.05, 'linear')
    if not family.endswith('_core'):
        bounds['kt1'] = (-0.65, -0.15, 'linear')
    if bin_mode == 'ks3_2bin':
        bounds['short_delvto'] = (-0.3, 0.3, 'linear')
    for row in rows:
        if row['kind'] == 'temperature':
            bounds.update({key: (*limits, 'linear') for key, limits in row['param_bounds'].items()})
            break
    return bounds


def validate_parameters(family, parameters, bin_mode='single'):
    """Reject invalid optimizer state before it can enter a simulator deck."""
    limits = parameter_bounds(family, bin_mode)
    fixed = {'capmod': 2, 'xpart': 0.5, 'binunit': 1}
    extra = {'toxe', 'toxp', 'toxm', 'epsrox', 'fnoimod', 'igcmod', 'igbmod'}
    for key, value in parameters.items():
        config.spice_number(value)
        if key in fixed:
            if value != fixed[key]:
                raise ValueError(f'{key} must be {fixed[key]}')
        elif key in limits:
            lo, hi, _ = limits[key]
            if not lo <= value <= hi:
                raise ValueError(f'{key} outside [{lo:g}, {hi:g}]')
        elif key not in extra:
            raise ValueError(f'unknown fit parameter {key}')


def seam_offset(length, amplitude):
    """Use a squared short-side correction whose value and slope join at 0.72 um."""
    return amplitude * max(1 - length / SEAM_M, 0)**2


def model_card(family, parameters, bin_mode):
    values = {k: v for k, v in parameters.items() if k != 'short_delvto'}
    # config.model uses an unbinned model here. Construct the two native BSIM
    # bins explicitly so the only difference at any length is the smooth offset.
    values = {'capmod': 2, 'xpart': 0.5, 'binunit': 1} | values
    model = config.model(family[0], values, binned=False).replace(
        '.model ' + family[0] + 'fet_core ', '.model candidate ', 1)
    if bin_mode == 'single':
        return model
    return ''.join(model.replace('.model candidate ', f'.model candidate.{index} ', 1)
                   .replace('+ )', f'+ lmin={lo:.17g} lmax={hi:.17g} wmin=0 wmax=1\n+ )')
                   for index, (lo, hi) in enumerate(((0, SEAM_M), (SEAM_M, 1)), 1))


def read_raw(path):
    """Read one ngspice binary plot, preserving both parts of complex vectors."""
    import numpy as np

    header, separator, data = path.read_bytes().partition(b'Binary:\n')
    if not separator:
        raise MeasurementError('ngspice did not write a binary plot')
    try:
        fields, variables = header.decode('ascii').split('\nVariables:', 1)
        fields = dict(line.split(':', 1) for line in fields.splitlines() if ':' in line)
        count, points = int(fields['No. Variables']), int(fields['No. Points'])
        names = [line.split()[1] for line in variables.splitlines() if line.strip()]
        flag = fields['Flags'].strip()
    except (ValueError, KeyError, IndexError) as exc:
        raise MeasurementError('invalid binary plot header') from exc
    if flag not in ('real', 'complex') or len(names) != count or len(set(names)) != count:
        raise MeasurementError('invalid binary plot header')
    dtype = np.dtype(np.float64 if flag == 'real' else np.complex128)
    if count < 1 or points < 1 or len(data) != count * points * dtype.itemsize:
        raise MeasurementError('wrong binary plot sample count')
    array = np.frombuffer(data, dtype=dtype)
    if not np.isfinite(array).all():
        raise MeasurementError('missing or nonfinite binary plot samples')
    return dict(zip(names, array.reshape(points, count).T, strict=True))


class BinarySimulator(Simulator):
    def __init__(self, family, bin_mode, scratch):
        super().__init__(scratch=scratch)
        self.family = family
        self.bin_mode = bin_mode
        prefix = os.environ.get('TOOLS_PREFIX')
        if prefix and 'NGSPICE' not in os.environ:
            self.executable = str(Path(prefix) / 'bin' / 'ngspice')
        self.env = os.environ | {'OMP_NUM_THREADS': '1', 'OMP_THREAD_LIMIT': '1',
                                 'ZPDK45_OPT_LOOP': '1', 'LC_ALL': 'C'}

    def invoke(self, args, *, cwd):
        output = subprocess.run([self.executable, '-n', '-Dno_spinit', *args], cwd=cwd,
                                env=self.env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, timeout=90, check=False)
        if output.returncode or re.search(
                r'(?im)^\s*(?:error\b|fatal\b)|unknown parameter|unrecognized parameter|no such (?:vector|device|model)',
                output.stdout):
            raise MeasurementError(output.stdout[-1400:])
        return output.stdout

    def version(self):
        banner = self.invoke(['--version'], cwd=self.scratch)
        if not re.search(r'ngspice[-\s]+44\.2\b', banner, re.I):
            raise MeasurementError('ngspice 44.2 is required')
        return '44.2'

    def execute(self, deck, outputs=(), allow_error=False):
        """Adapt the shared measurement decks from wrdata to binary writes."""
        import numpy as np

        reads = {}
        lines = []
        for line in deck.splitlines():
            if line == '.control':
                lines.extend((line, 'set filetype=binary', 'set num_threads=1'))
            elif line.startswith('wrdata '):
                _, name, *vectors = line.split()
                lines.append('write ' + name + '.raw ' + ' '.join(vectors))
                reads[name] = vectors
            else:
                lines.append(line)
        with TemporaryDirectory(prefix='bench-', dir=self.scratch) as work:
            path = Path(work)
            (path / 'bench.cir').write_text('\n'.join(lines) + '\n')
            self.calls += 1
            try:
                trace = self.invoke(['-b', 'bench.cir'], cwd=path)
            except MeasurementError as exc:
                if allow_error:
                    return True, str(exc)
                raise
            if allow_error:
                return False, trace[-2500:]
            if not outputs:
                return trace
            result = {}
            for name in outputs:
                vectors = reads[name]
                data = read_raw(path / (name + '.raw'))
                # Preserve the shared reader's order including its sweep column.
                result[name] = np.column_stack([next(iter(data.values())),
                                                *(data[v.lower()] for v in vectors)])
            return result

    def instance(self, name, pins, length, width, *, nf=1, mult=1, geometry=None):
        geometry = geometry or {}
        line = (f'm{name} {pins} candidate l={length:.17g} w={width:.17g} nf={nf} m={mult} '
                + ' '.join(f'{key}={geometry.get(key, 0):.17g}' for key in ('ad', 'as', 'pd', 'ps')))
        if self.bin_mode == 'ks3_2bin':
            line += f' delvto={seam_offset(length, self.short_delvto):.17g}'
        return line

    def circuit(self, polarity, parameters, devices, vg=0, vd=0, temp=27,
                gate_ac=0, drain_ac=0, save_split=False, exchanged=False):
        validate_parameters(self.family, parameters, self.bin_mode)
        self.short_delvto = parameters.get('short_delvto', 0)
        lines = super().circuit(polarity, parameters, devices, vg, vd, temp, gate_ac, drain_ac,
                                save_split, exchanged)
        lines[1] = model_card(self.family, parameters, self.bin_mode)
        for index, line in enumerate(lines):
            if line.startswith('m'):
                name, drain, gate, source, body, _, geometry = line.split(maxsplit=6)
                device = devices[int(name[1:])]
                # The qualification sweep measures source and body on one probe.
                if device.get('body_at_source'):
                    body = source
                lines[index] = f'{name} {drain} {gate} {source} {body} candidate {geometry}'
                if self.bin_mode == 'ks3_2bin':
                    offset = seam_offset(device['l'], self.short_delvto)
                    lines[index] += f' delvto={offset:.17g}'
        return lines

    def deck(self, parameters, temp):
        validate_parameters(self.family, parameters, self.bin_mode)
        self.short_delvto = parameters.get('short_delvto', 0)
        return ['BSIM4 training measurements', model_card(self.family, parameters, self.bin_mode),
                '.options reltol=1e-7 abstol=1e-18 vntol=1e-9 wnflag=1', f'.temp {temp:.17g}']

    def ac(self, *args, **kwargs):
        return [point.real for point in super().ac(*args, **kwargs)]

    def batch(self, lines, commands, vectors):
        return self.execute(self.finish([*lines, '.control', *commands, 'wrdata batch.dat ' +
                                         ' '.join(vectors)]), ['batch.dat'])['batch.dat'][:, 1:]


@dataclass(frozen=True)
class Residual:
    passed: bool
    objective: float
    relative: float


def measure_band(value, lo, hi, centre=None, *, scale=None):
    if not math.isfinite(value):
        return Residual(False, MISSING, MISSING)
    if centre is None:
        centre = (lo + hi) / 2 if math.isfinite(lo) and math.isfinite(hi) else (
            hi if math.isfinite(hi) else lo)
        delta = value - min(hi, max(lo, value)) if not all(map(math.isfinite, (lo, hi))) else value - centre
    else:
        delta = value - centre
    if scale is None:
        scale = max(abs(centre - lo), abs(hi - centre))
        if not math.isfinite(scale) or scale == 0:
            scale = max(abs(centre), 1e-30)
    relative = abs(delta) / max(abs(centre), scale if centre == 0 else 0, 1e-30)
    return Residual(lo <= value <= hi, delta / scale, relative)


def core_residual(row, values):
    key = row['id']
    value = values[key]
    result = scoring.assess(row, values)
    specification = row['value']
    if isinstance(value, dict):
        components = [abs(value[k] / specification[k if k == 'omega' else 'centre'] - 1)
                      for k in ('S_fb', 'omega')]
        relative = max(components)
    else:
        lo, hi = scoring.interval(row, values)
        if row['tolerance']['kind'] == 'bound':
            relative = abs(value - min(hi, max(lo, value))) / abs(hi)
        elif row['tolerance']['kind'] == 'derived':
            relative = measure_band(value, lo, hi).relative
        else:
            centre = specification.get('centre', (lo + hi) / 2)
            relative = abs(value - centre) / max(abs(centre), 1e-30)
    loss = max(result['residuals'], key=abs)
    return Residual(result['verdict'] == 'PASS', loss, relative)


def hvt_residual(row, values, source_edge):
    acceptance = row['acceptance']
    key = row['id']
    kind = acceptance['kind']
    if kind == 'exact':
        centre = acceptance['value']
        return measure_band(values[key], centre, centre)
    if kind == 'relative_min':
        lo = values[acceptance['reference']] + acceptance['offset']
        return measure_band(values[key], lo, math.inf, scale=abs(acceptance['offset']))
    if kind == 'max':
        return measure_band(values[key], -math.inf, acceptance['max'])
    lo, hi = acceptance['min'], min(acceptance['max'], acceptance.get('ceiling', math.inf))
    result = measure_band(values[key], lo, hi, acceptance['centre'])
    if key[-5:] in ('-P-02', '-P-03', '-P-04', '-P-05'):
        return combine((result, measure_band(source_edge[key], lo, hi, acceptance['centre'])))
    return result


def stage_for(row):
    kind, key = row['kind'], row['id']
    if kind in ('temperature', 'ac13'):
        return {'temperature': 3, 'ac13': 2}[kind]
    if kind == 'cube':
        return CUBE_STAGE[row['metric']]
    if kind == 'thkox':
        return 0 if key.endswith(('04', '05', '06')) else 1
    if key.startswith('G-'):
        return 2
    group, number = key.split('-')[1:]
    if group == 'M' or (group == 'L' and number in ('10', '11')):
        return 4
    if (group, number) in (('S', '07'), ('L', '08'), ('L', '09')):
        return 3
    if group == 'P' or (group, number) in (('S', '08'), ('L', '12')):
        return 2
    return 0 if number in ('01', '02', '04', '05', '06') else 1


def combine(results):
    results = tuple(results)
    return Residual(all(item.passed for item in results),
                    math.sqrt(sum(item.objective**2 for item in results) / len(results)),
                    max(item.relative for item in results))


def fixed_inputs(rows):
    oxide = next(row for row in rows if row['id'] == 'G-01' or row['id'].endswith('-TO-04'))
    if oxide['kind'] == 'core':
        thickness = oxide['value']['centre']
    elif oxide['kind'] == 'hvt':
        thickness = oxide['acceptance']['value']
    else:
        thickness = oxide['value']
    toxe = thickness / 1e9
    gate_current = int(oxide['kind'] != 'thkox' or any(
        row['kind'] == 'cube' and row['metric'] == 'ig_A' for row in rows))
    return dict(toxe=toxe, toxp=toxe, toxm=toxe, epsrox=3.9, capmod=2, xpart=0.5,
                binunit=1, fnoimod=0, igcmod=gate_current, igbmod=gate_current)


def measure_ft(bench):
    import numpy as np

    gates = np.linspace(0.2, 1, 33)
    dc = bench.sim.dc(bench.p, bench.parameters, bench.devices[:2], step=0.0005, maximum=1.0005)
    idx = np.rint(gates / 0.0005).astype(int)
    caps = bench.sim.ac(bench.p, bench.parameters, bench.devices[:2], [(v, 1) for v in gates])
    for device, suffix in enumerate(('S-08', 'L-12')):
        current = abs(dc[:, 3 + 3 * device])
        gm = (current[idx + 1] - current[idx - 1]) / 0.001
        bench.values[f'{bench.prefix}-{suffix}'] = float(ft_peak(
            list(zip(gates, gm, [cap[2 * device] for cap in caps], strict=True))))


def thin_values(sim, parameters, stage):
    bench = Measurements(sim, sim.family[0], parameters)
    prefix = bench.prefix
    bench.safe(['G-01', 'G-02', 'G-03', 'G-04'], bench.geometry)
    bench.iv(nominal_only=stage < 3 or sim.family.endswith('_hvt'))
    if stage >= 1:
        bench.safe([prefix + '-S-09'], bench.resistance)
    if stage >= 2:
        bench.parasitics()
        if sim.family.endswith('_core'):
            bench.safe([prefix + '-S-08', prefix + '-L-12'], partial(measure_ft, bench))
        else:
            exchanged = Measurements(sim, sim.family[0], parameters)
            exchanged.parasitics(exchanged=True)
            if exchanged.execution_errors:
                raise MeasurementError(exchanged.execution_errors[0])
            bench.values['source_edge'] = exchanged.values
    if stage >= 4 and sim.family.endswith('_core'):
        for suffix, measure in (('L-10', bench.flicker), ('L-11', bench.spectral_exponent)):
            bench.safe([prefix + '-' + suffix], measure)
    if bench.execution_errors:
        raise MeasurementError(bench.execution_errors[0])
    return bench.values


def check_gate_grid(gates, end, step):
    sign = math.copysign(1, end)
    if len(gates) != round(abs(end) / step) + 1 or any(
            not math.isclose(value, sign * i * step, rel_tol=0, abs_tol=1e-12)
            for i, value in enumerate(gates)):
        raise MeasurementError('wrong DC gate grid')


def thick_values(sim, parameters, rows, stage):
    polarity = sim.family[0]
    cuts = [row for row in rows if row['kind'] == 'thkox']
    _, *thresholds, short, long = cuts
    condition = thresholds[0]['condition']
    shapes = [{'w': row['condition']['W_nm'] * 1e-9, 'l': row['condition']['L_nm'][0] * 1e-9}
              for row in thresholds]
    common = cuts[0]['common_conditions']
    supply, temp = common['supply_V'], common['temperature_C']
    sweep_end = condition['VGS_sweep_V'][1]
    step = condition['gate_step_magnitude_V']
    signed_step = thick_criteria.number(step if sweep_end > 0 else -step)
    low_drain = abs(condition['VDS_V'])
    values = {cuts[0]['id']: parameters['toxe'] * 1e9}
    diagnostic_thresholds = {}
    for drain in (low_drain, supply):
        sweep = sim.dc(polarity, parameters, shapes, vd=drain, temp=temp,
                       maximum=abs(sweep_end), step=step)
        check_gate_grid(sweep[:, 0], sweep_end, step)
        for i, (row, shape) in enumerate(zip(thresholds, shapes, strict=True)):
            gates = abs(sweep[:, 0])
            source = abs(sweep[:, 2 + 3 * i])
            if drain == low_drain:
                bias = row['condition']
                # The drain probe reports the opposite of current into D.
                currents = {(float(j * signed_step), bias['VDS_V']): -float(current)
                            for j, current in enumerate(sweep[:, 3 + 3 * i])}
                try:
                    values[row['id']] = float(thick_criteria.threshold(
                        currents, bias, bias['W_nm'], bias['L_nm'][0]))
                except ValueError:
                    pass  # No eligible signed drain-current crossing.
            limit = row['condition']['criterion_A_per_W_L'] * shape['w'] / shape['l']
            try:
                vt = threshold(gates, source, limit)
            except ExtractionError:
                continue
            if drain == low_drain:
                diagnostic_thresholds[i] = vt
                continue
            if i in diagnostic_thresholds:
                group = 'short' if i == 0 else 'long'
                values[f'{group}_dibl_mV_V'] = (diagnostic_thresholds[i] - vt) * 1e3 / (
                    supply - low_drain)
                values[f'{group}_ss_mV_dec'] = swing(gates, source, vt)
    if stage >= 1:
        bias = short['condition']
        current = sim.point(polarity, parameters, shapes, abs(bias['VGS_V']),
                            abs(bias['VDS_V']), temp=temp)
        for i, row in enumerate((short, long)):
            values[row['id']] = -float(current[1 + 3 * i]) * 1e9 / row['condition']['W_nm']
    return values


def swing(gates, current, vt):
    import numpy as np

    good = (gates[1:-1] <= vt) & (current[:-2] > 0) & (current[2:] > current[:-2])
    if not good.any():
        return None
    slope = (np.log10(current[2:][good]) - np.log10(current[:-2][good])) / (
        gates[2:][good] - gates[:-2][good])
    return float(1e3 / slope.max())


def temperature_samples(sim, parameters, rows):
    """Use the qualification deck's combined source and body current for Vth."""
    samples = {}
    for row in rows:
        shape = {'l': row['L_nm'] * 1e-9, 'w': row['W_nm'] * 1e-9, 'body_at_source': True}
        supply = row['supply_V']
        temp = row['temperature_C']
        polarity = sim.family[0]
        sweep = sim.dc(polarity, parameters, [shape], vd=supply, temp=temp,
                       maximum=supply, step=QUALIFICATION_STEP)
        check_gate_grid(sweep[:, 0], supply if polarity == 'n' else -supply, QUALIFICATION_STEP)
        vg, source_body, drain, gate = abs(sweep[:, (0, 2, 3, 4)]).T
        try:
            vth = qualification_crossing(vg, source_body, gate, 1e-7 * row['W_nm'] / row['L_nm'])['vth']
        except ValueError:
            vth = None
        samples[temp] = (drain[0], drain[-1], vth)
    return samples


def temperature_residuals(sim, parameters, rows):
    if not rows:
        return {}
    samples = temperature_samples(sim, parameters, rows)
    nominal = samples[27]
    temperatures = sorted(samples)
    at = parameters['at']
    zero = 27 + parameters['vsat'] * 300.15 / at if at > 0 else math.inf
    result = {}
    for row in rows:
        temp = row['temperature_C']
        ioff, ion, vth = samples[temp]
        if vth is None or nominal[2] is None or nominal[0] <= 0 or nominal[1] <= 0:
            continue
        band = row['ioff_ratio_range']
        ratio = float(ioff / nominal[0])
        leakage = measure_band(math.log(max(ratio, 1e-300)), *map(math.log, band))
        checks = [Residual(band[0] <= ratio <= band[1], leakage.objective,
                           max(0, band[0] - ratio, ratio - band[1]) / math.sqrt(math.prod(band)))]
        if 'ion_ratio_range' in row:
            checks.append(measure_band(float(ion / nominal[1]), *row['ion_ratio_range']))
        if 'vth_slope_range_v_per_c' in row:
            if temp == 27:
                continue
            slope = (vth - nominal[2]) / (temp - 27)
            checks.append(measure_band(slope, *row['vth_slope_range_v_per_c']))
        if row['ion_monotonic_tt']:
            index = temperatures.index(temp)
            adjacent = temperatures[max(0, index - 1):index + 2]
            for lo, hi in zip(adjacent, adjacent[1:]):
                if samples[lo][2] is None or samples[hi][2] is None:
                    checks.append(Residual(False, MISSING, MISSING))
                    continue
                margin = float((samples[lo][1] - samples[hi][1]) / nominal[1])
                checks.append(Residual(margin > 0, min(margin, 0), max(-margin, 0)))
        minimum = row['vsat_zero_min_c']
        checks.append(measure_band(zero, minimum, math.inf) if math.isfinite(zero) else
                      Residual(True, 0, 0))
        result[row['id']] = combine(checks)
    return result


def four_terminal(sim, lines, index, bias, gate, drive='', *, sweep_gate=False, geometry=None):
    """Add an independently clamped four-terminal branch to a batch deck."""
    length, width = (float(bias[key]) * 1e-9 for key in ('L_nm', 'W_nm'))
    suffix = str(index)
    source = float(bias.get('VSB_V', 0))
    voltages = {'d': source + float(bias['VDS_V']), 's': source, 'b': 0}
    for pin, value in voltages.items():
        lines.append(f'v{pin}{suffix} {pin}{suffix} 0 dc {value:.17g} ac {int(drive == pin)}')
    node, value = ('vgate', source) if sweep_gate else ('0', source + gate)
    lines.append(f'vg{suffix} g{suffix} {node} dc {value:.17g} ac {int(drive == "g")}')
    nf = int(bias.get('NF', 1))
    multiplier = int(bias.get('M', 1)) * int(bias.get('N', 1))
    lines.append(sim.instance(suffix, ' '.join(pin + suffix for pin in 'dgsb'),
                              length, width, nf=nf, mult=multiplier, geometry=geometry))


def refine_ac_gates(sim, parameters, points, solved, temp, sign, geometry):
    """Refine the logarithmic sweep crossings against the frozen current tolerance."""
    from checks.models.thkox.ac_criteria import (
        BIAS_CURRENT_RELATIVE, BIAS_UNIT_CURRENT_FLOOR_A,
    )

    pending = [(key, bias) for key, bias in points if key in solved]
    settled = {}
    for iteration in range(4):
        if not pending:
            break
        lines, probes, currents = sim.deck(parameters, temp), [], []
        for i, (key, bias) in enumerate(pending):
            four_terminal(sim, lines, i, bias, solved[key], geometry=geometry(bias))
            probes.extend((f'@m{i}[gm]', f'@m{i}[gds]'))
            currents.append(f'i(vd{i})')
        data = sim.batch(lines, ['save all ' + ' '.join(probes), 'op'],
                         [*currents, *probes])[0]
        retry = []
        for i, (key, bias) in enumerate(pending):
            expected = bias['total_uA'] * 1e-6
            current = -sign * data[i]
            gm, gds = data[len(pending) + 2 * i:len(pending) + 2 * i + 2]
            error = expected - current
            tolerance = max(BIAS_CURRENT_RELATIVE * expected,
                            BIAS_UNIT_CURRENT_FLOOR_A * bias['N'])
            if abs(error) <= tolerance:
                settled[key] = (solved[key], float(gm), float(gds))
            elif iteration < 3 and gm > 0:
                step = max(-0.02, min(0.02, error / gm))
                gate = abs(solved[key]) + step
                if 0 <= gate <= 1.8 - abs(bias['VSB_V']):
                    solved[key] = sign * gate
                    retry.append((key, bias))
        pending = retry
    return settled


def ac13_residuals(sim, parameters, rows, stage):
    """Solve each bank's current and measure its complex four-port admittances."""
    if not rows:
        return {}, [], []
    points = {}
    for row in rows:
        key = row['key'][:-1]
        points[key] = dict(row['bias'], N=row['N'])
    points = list(points.items())
    temp, = {bias['temperature_C'] for _, bias in points}
    sign = 1 if sim.family[0] == 'n' else -1
    lines = sim.deck(parameters, temp)
    lines.append('vgate vgate 0 0')

    def geometry(bias):
        length = ac_criteria.DRAIN_EXTENSION_M
        width = bias['W_nm'] * 1e-9
        return {'ad': length * width, 'as': length * width,
                'pd': 2 * (width + length), 'ps': 2 * (width + length)}

    for index, (_, bias) in enumerate(points):
        four_terminal(sim, lines, index, bias, 0, sweep_gate=True, geometry=geometry(bias))
    gate = [f'v(g{i})' for i in range(len(points))]
    drains = [f'i(vd{i})' for i in range(len(points))]
    # A nonzero source bias reduces the gate swing available before the rail.
    sweep = sim.batch(lines, [f'dc vgate 0 {sign * 1.8} {sign * 0.005}'],
                      [*gate, *drains])
    solved = {}
    for i, (key, bias) in enumerate(points):
        current = -sign * sweep[:, i + len(points)]
        vg = abs(sweep[:, i] - bias['VSB_V'])
        allowed = vg <= 1.8 - abs(bias['VSB_V']) + 1e-12
        try:
            voltage = threshold(vg[allowed], current[allowed], bias['total_uA'] * 1e-6)
        except ExtractionError:
            continue
        solved[key] = sign * voltage

    settled = refine_ac_gates(sim, parameters, points, solved, temp, sign, geometry)
    solved = {key: values[0] for key, values in settled.items()}
    references = {row['key'][:-1]: row for row in rows}
    # The reference gate voltage supplies a body-bias fitting signal. It has
    # no published voltage band and contributes only to the stage objective.
    body_loss = [(solved[key] - row['VGS_reference_V']) / 1.8 if key in solved else 1.0
                 for key, row in references.items()]
    transport_loss = []
    if stage >= 1:
        for key, row in references.items():
            for name, index in (('gm', 1), ('gds', 2)):
                target = row['targets'][name]
                found = settled[key][index] if key in settled else math.nan
                score = measure_band(found, *ac_criteria.band(name, target), target)
                transport_loss.append(score.objective)
    if stage < 2:
        return {}, body_loss, transport_loss

    active = [(key, bias) for key, bias in points if key in solved]
    if not active:
        return {}, body_loss, transport_loss
    locations = {key: index for index, (key, _) in enumerate(active)}
    frequencies = sorted({row['bias']['frequency_Hz'] for row in rows})
    observed = {}
    for drive, off, pins in (('g', False, 'd'), ('s', False, 'g'),
                             ('d', False, 'dgb'), ('d', True, 'b')):
        lines = sim.deck(parameters, temp)
        vectors = []
        for index, (key, bias) in enumerate(active):
            four_terminal(sim, lines, index, bias, 0 if off else solved[key], drive,
                          geometry=geometry(bias))
            vectors.extend(f'i(v{pin}{index})' for pin in pins)
        commands = ['.control']
        outputs = []
        for frequency in frequencies:
            name = f'ac-{frequency:g}.dat'
            commands.extend((f'ac lin 1 {frequency:.17g} {frequency:.17g}',
                             f'wrdata {name} ' + ' '.join(vectors), 'destroy $curplot'))
            outputs.append(name)
        batches = sim.execute(sim.finish(lines + commands), outputs)
        observed[drive, off] = {f: batches[name][0, 1:]
                                for f, name in zip(frequencies, outputs, strict=True)}

    readings = {}
    for row in rows:
        key = row['key'][:-1]
        if key not in locations:
            continue
        index = locations[key]
        frequency = row['bias']['frequency_Hz']
        gm = observed['g', False][frequency][index]
        cgs = observed['s', False][frequency][index]
        gds, cgd, on = observed['d', False][frequency][3 * index:3 * index + 3]
        off = observed['d', True][frequency][index]
        omega = math.tau * frequency
        readings.setdefault(key, {})[frequency] = dict(
            gm=float(-gm.real), gds=float(-gds.real), Cgs=float(cgs.imag / omega),
            Cgd=float(cgd.imag / omega), Cdb=float(off.imag / omega),
            Cdb_on=float(on.imag / omega))
    return score_ac13(rows, readings), body_loss, transport_loss


def score_ac13(rows, readings):
    """Apply the frequency verdict to every measured row at the matched bias."""
    centre_frequency = ac_criteria.FREQUENCIES_HZ[1]
    required_frequencies = set(ac_criteria.FREQUENCIES_HZ)
    centres = {row['key'][:-1]: row['targets'] for row in rows
               if row['bias']['frequency_Hz'] == centre_frequency}
    consistency = {}
    for key, series in readings.items():
        if key not in centres or series.keys() != required_frequencies:
            consistency[key] = Residual(False, MISSING, MISSING)
            continue
        checks = []
        for name, spec in ac_criteria.OBSERVABLES.items():
            target = centres[key][name]
            observed = {frequency: values[name] for frequency, values in series.items()}
            if ac_criteria.frequency_consistent(name, target, observed):
                checks.append(Residual(True, 0, 0))
            elif not all(map(math.isfinite, observed.values())):
                checks.append(Residual(False, MISSING, MISSING))
            else:
                allowance = max(ac_criteria.FREQUENCY_RELATIVE * abs(target),
                                ac_criteria.CONSISTENCY_FLOOR_FRACTION * spec.floor)
                spread = max(observed.values()) - min(observed.values())
                checks.append(measure_band(spread, -math.inf, allowance))
        consistency[key] = combine(checks)

    result = {}
    for row in rows:
        key, frequency = row['key'][:-1], row['bias']['frequency_Hz']
        if key not in readings or frequency not in readings[key]:
            continue
        values = readings[key][frequency]
        checks = [measure_band(values[name], *ac_criteria.band(name, target), target)
                  for name, target in row['targets'].items()]
        checks.append(consistency[key])
        if row['regime'] == 'saturation':
            target = row['targets']['Cdb']
            allowance = max(ac_criteria.CDB_SATURATION_RELATIVE * abs(target),
                            ac_criteria.OBSERVABLES['Cdb'].floor)
            checks.append(measure_band(values['Cdb_on'], values['Cdb'] - allowance,
                                      values['Cdb'] + allowance, values['Cdb'], scale=allowance))
        result[row['id']] = combine(checks)
    return result


CUBE_STAGE = dict(vth_V=0, id_A=1, is_A=1, gm=1, gds=1, gm_id=1,
                  Cgs=2, Cgd=2, Cdb=2, ig_A=2, noise_psd_A2_Hz=4,
                  fdt_ratio=4, gummel_residual=4)


def cube_residual(sim, parameters, row):
    """Measure a scalar S3/S4 target in SI units at its signed bias."""
    metric = row['metric']
    temp = float(row['temperature_C'])
    vg = float(row.get('VGS_V', 0))
    vd = float(row['VDS_V'])
    vs = float(row.get('VSB_V', 0))
    target, lo, hi = (float(row[k]) for k in ('target', 'min', 'max'))
    if (not all(map(math.isfinite, (temp, vg, vd, vs, target, lo, hi))) or
            not lo <= target <= hi):
        raise ValueError(f"{row['id']}: invalid cube bias or target band")
    if row.get('corner', 'tt').casefold() != 'tt':
        return None  # The candidate is a nominal card.
    try:
        value = cube_value(sim, parameters, row, metric, temp, vg, vd, vs)
    except ExtractionError:
        return None
    return measure_band(value, lo, hi, target)


def cube_value(sim, parameters, row, metric, temp, vg, vd, vs):
    if metric == 'vth_V':
        supply = float(row['supply_V'])
        length, width = (float(row[key]) * 1e-9 for key in ('L_nm', 'W_nm'))
        sign = 1 if sim.family[0] == 'n' else -1
        lines = sim.deck(parameters, temp)
        lines.append('vgate vgate 0 0')
        four_terminal(sim, lines, 0, row, 0, sweep_gate=True)
        data = sim.batch(lines, [f'dc vgate 0 {sign * supply:.17g} {sign * 0.005}'],
                         ['v(g0)', 'i(vs0)'])
        return sign * threshold(abs(data[:, 0] - vs), abs(data[:, 1]), 1e-7 * width / length)

    def dc(bias, gate):
        lines = sim.deck(parameters, temp)
        four_terminal(sim, lines, 0, bias, gate)
        return sim.batch(lines, ['op'], ['i(vd0)', 'i(vs0)', 'i(vg0)'])[0]

    if metric in ('id_A', 'is_A', 'ig_A'):
        index = ('id_A', 'is_A', 'ig_A').index(metric)
        # A clamp branch is the negative of current into the device terminal.
        return -float(dc(row, vg)[index])
    if metric == 'gummel_residual':
        # Keep midpoint-referred gate/body voltages fixed as D and S exchange.
        other = dict(row, VDS_V=-vd, VSB_V=vs + vd)
        # The drain/source difference cancels symmetric terminal leakage.
        drain, source, _ = dc(row, vg)
        fwd = (source - drain) / 2
        drain, source, _ = dc(other, vg - vd)
        rev = (source - drain) / 2
        return float(abs(fwd + rev) / max(abs(fwd), abs(rev), 1e-15))

    def admittance(drive, sense, frequency, gate):
        lines = sim.deck(parameters, temp)
        four_terminal(sim, lines, 0, row, gate, drive)
        return -sim.batch(lines, [f'ac lin 1 {frequency:.17g} {frequency:.17g}'],
                          [f'i(v{sense}0)'])[0, 0]

    frequency = float(row.get('frequency_Hz', 1e6))
    if not math.isfinite(frequency) or frequency <= 0:
        raise ValueError(f"{row['id']}: invalid frequency")
    if metric in ('noise_psd_A2_Hz', 'fdt_ratio'):
        lines = sim.deck(parameters, temp)
        # Isolate the drain branch with a current probe and read its noise
        # through a noiseless 1 V/A transimpedance.
        four_terminal(sim, lines, 0, row, vg, 'g')
        lines[-1] = lines[-1].replace('m0 d0 ', 'm0 sense ', 1)
        lines.extend(('vprobe d0 sense 0', 'hnoise out 0 vprobe 1'))
        spectrum = sim.batch(lines, [f'noise v(out) vg0 lin 1 {frequency:.17g} {frequency:.17g}',
                                    'setplot noise1'], ['onoise_spectrum'])[0, 0]
        psd = float(spectrum**2)
        if metric == 'noise_psd_A2_Hz':
            return psd
        if vd != 0:
            raise ValueError(f"{row['id']}: FDT requires equilibrium VDS=0")
        gds = admittance('d', 'd', frequency, vg).real
        if gds <= 0:
            raise ExtractionError('FDT requires positive equilibrium conductance')
        return float(psd / (4 * 1.380649e-23 * (temp + 273.15) * gds))
    drive, sense = {'gm': ('g', 'd'), 'gm_id': ('g', 'd'), 'gds': ('d', 'd'),
                    'Cgs': ('s', 'g'), 'Cgd': ('d', 'g'), 'Cdb': ('d', 'b')}[metric]
    response = admittance(drive, sense, frequency, 0 if metric == 'Cdb' else vg)
    if metric == 'gm_id':
        current = abs(dc(row, vg)[0])
        if not current:
            raise ExtractionError('gm/Id requires nonzero drain current')
        return float(response.real / current)
    return float(-response.imag / (math.tau * frequency) if metric.startswith('C') else response.real)


def evaluate(sim, parameters, rows, stage):
    """Return one verdict per measured row, plus the AC current-bias residuals."""
    thick = sim.family.endswith('_thkox')
    if thick and rows and all(row['kind'] == 'cube' for row in rows):
        values = {}
    else:
        values = (thick_values(sim, parameters, rows, stage) if thick else
                  thin_values(sim, parameters, stage))
    by_kind = {kind: [row for row in rows if row['kind'] == kind]
               for kind in ('ac13', 'temperature', 'cube')}
    results, body, transport = ac13_residuals(sim, parameters, by_kind['ac13'], stage)
    if stage >= 3:
        results.update(temperature_residuals(sim, parameters, by_kind['temperature']))
    for row in by_kind['cube']:
        if stage_for(row) <= stage:
            found = cube_residual(sim, parameters, row)
            if found is not None:
                results[row['id']] = found
    for row in rows:
        key, kind = row['id'], row['kind']
        if key not in values or stage_for(row) > stage:
            continue
        try:
            if kind == 'core':
                results[key] = core_residual(row, values)
            elif kind == 'hvt':
                results[key] = hvt_residual(row, values, values.get('source_edge', {}))
            elif kind == 'thkox':
                lo, hi = (row['tolerance'][b] for b in ('min', 'max'))
                results[key] = measure_band(values[key], lo, hi, row['value'])
        except KeyError:
            continue  # The derived threshold row can lack its reference crossing.
    return results, values, (body, transport)


def candidate_defaults(sim, rows, bounds):
    defaults, _ = sim.defaults(sim.family[0])
    state = fixed_inputs(rows)
    for name, (lower, upper, transform) in bounds.items():
        if not state['igcmod'] and name in ('aigc', 'bigc', 'cigc'):
            continue
        value = defaults.get(name, 0)
        if transform == 'log' and value <= 0:
            value = math.sqrt(lower * upper)
        state[name] = min(upper, max(lower, value))
    validate_parameters(sim.family, state, sim.bin_mode)
    return state


def normalized(value, bounds):
    lo, hi, transform = bounds
    if transform == 'log':
        return math.log(value / lo) / math.log(hi / lo)
    return (value - lo) / (hi - lo)


def physical(value, bounds):
    lo, hi, transform = bounds
    result = lo * (hi / lo)**value if transform == 'log' else lo + (hi - lo) * value
    return float(min(hi, max(lo, result)))


def trial_start(family, defaults, bounds, rows, rng):
    """Perturb native defaults using the shipped long-channel target as an anchor."""
    state = defaults.copy()
    prefix = family[0].upper()
    if family.endswith('_thkox'):
        state['vth0'] = next(row for row in rows if row['id'] == prefix + '-TO-06')['value']
    else:
        row = next(row for row in rows if row['id'] == prefix + '-L-01')
        target = row['value' if row['kind'] == 'core' else 'acceptance']['centre']
        state['vth0'] = target if family[0] == 'n' else -target
        swing_row = next(row for row in rows if row['id'] == prefix + '-L-06')
        target_swing = swing_row['value' if row['kind'] == 'core' else 'acceptance']['centre']
        ideal_swing = 1e3 * math.log(10) * 1.380649e-23 * 300.15 / 1.602176634e-19
        oxide_cap = state['epsrox'] * config.EPS0 / state['toxe']
        state['cit'] = max(0, target_swing / ideal_swing - 1) * oxide_cap
    for name in (*STAGES[0][1], *STAGES[1][1]):
        if name in bounds:
            origin = normalized(state[name], bounds[name])
            state[name] = physical(min(1, max(0, origin + rng.normal(0, 0.04))), bounds[name])
    return state


def stage_loss(rows, outcome, stage):
    """Carry earlier row residuals forward while exposing only the current block."""
    results, _, supplements = outcome
    weights = [max(1, sum(stage_for(row) == n for row in rows)) for n in range(stage + 1)]
    vector = []
    for row in rows:
        block = stage_for(row)
        if block > stage:
            continue
        if row['kind'] == 'core' and '-M-' in row['id']:
            continue  # A deterministic nominal card has no mismatch distribution.
        item = results.get(row['id'])
        loss = item.objective if item is not None else MISSING
        vector.append(loss / math.sqrt(weights[block]))
        if row['id'] in ('P-L-05', 'P-L-06'):
            # Keep the requested pMOS long-channel criteria in every block.
            # These weights leave the published acceptance bands unchanged.
            vector.append(5 * loss)
    for group in supplements:
        if group:
            vector.extend(value / math.sqrt(len(group)) for value in group)
    return vector


def long_channel_misses(family, outcome):
    if family != 'pfet_core':
        return 0
    scores = outcome[0]
    return sum(key not in scores or not scores[key].passed for key in ('P-L-05', 'P-L-06'))


def fit_cost(vector):
    return sum(2 * (math.hypot(1, value) - 1) for value in vector)


def optimize(sim, rows, seed, max_iter):
    import numpy as np
    from scipy.optimize import least_squares

    rng = np.random.default_rng(seed)
    bounds = parameter_bounds(sim.family, sim.bin_mode, rows)
    defaults = candidate_defaults(sim, rows, bounds)
    best = None
    initial = evaluate(sim, defaults, rows, 0)[1]
    history = []
    starts = STARTS + int(sim.family == 'pfet_core')
    for start in range(starts):
        state = trial_start(sim.family, defaults, bounds, rows, rng) if start else defaults.copy()
        if start == 2:
            # Also try a lower-tunnelling starting point in the log box.
            # The drain-current and fT rows can be dominated by gate leakage.
            state['aigc'] = math.sqrt(defaults['aigc'] * bounds['aigc'][1])
            state['pdiblc2'] = bounds['pdiblc2'][0]
        for stage, (label, coordinates) in enumerate(STAGES):
            active = [key for key in coordinates if key in state]
            if not any(stage_for(row) == stage and not (row['kind'] == 'core' and
                       '-M-' in row['id']) for row in rows):
                history.append(dict(start=start, stage=label, evaluations=0))
                continue

            def trial(vector):
                return state | {key: physical(value, bounds[key])
                                for key, value in zip(active, vector, strict=True)}

            evaluations, best_trial = 0, None

            def objective(vector, *, compare=True):
                nonlocal evaluations
                nonlocal best_trial
                evaluations += 1
                outcome = evaluate(sim, trial(vector), rows, stage)
                loss = stage_loss(rows, outcome, stage)
                if compare:
                    rank = long_channel_misses(sim.family, outcome), fit_cost(loss)
                    if best_trial is None or rank < best_trial[0]:
                        best_trial = rank, vector.copy()
                return np.array(loss)

            def jacobian(vector):
                # The finite perturbation resolves a change above simulator
                # tolerances, including log controls at a projected bound.
                baseline = objective(vector, compare=False)
                columns = []
                for i, value in enumerate(vector):
                    step = 0.005 if value <= 0.995 else -0.005
                    probe = vector.copy()
                    probe[i] += step
                    columns.append((objective(probe, compare=False) - baseline) / step)
                return np.column_stack(columns)

            x0 = np.array([normalized(state[key], bounds[key]) for key in active])
            fit = least_squares(objective, x0, jac=jacobian, bounds=(0, 1), max_nfev=max_iter,
                                loss='soft_l1')
            if sim.family == 'pfet_core' and not np.array_equal(fit.x, best_trial[1]):
                # Retain early-stage acceptance while giving a shorter later
                # step a chance to improve its own rows.
                for fraction in (0.5, 0.25, 0.125):
                    objective(x0 + fraction * (fit.x - x0))
            rank, vector = best_trial
            state = trial(vector)
            history.append(dict(start=start, stage=label, evaluations=evaluations,
                                loss=rank[1]))
        outcome = evaluate(sim, state, rows, len(STAGES) - 1)
        vector = stage_loss(rows, outcome, len(STAGES) - 1)
        rank = long_channel_misses(sim.family, outcome), fit_cost(vector)
        if best is None or rank < best[0]:
            best = rank, state, outcome, start
    return defaults, initial, best, history


def diagnostic(family, values):
    if family.endswith('_thkox'):
        return {name: values.get(name) for name in ('long_dibl_mV_V', 'long_ss_mV_dec')}
    prefix = family[0].upper()
    return {f'{name}_{metric}': values.get(f'{prefix}-{group}-{suffix}')
            for name, group in (('long', 'L'), ('short', 'S'))
            for metric, suffix in (('dibl_mV_V', '05'), ('ss_mV_dec', '06'))}


def refit(family, bin_mode, seed, max_iter, targets):
    previous_env = {key: os.environ.get(key) for key in ('ZPDK45_OPT_LOOP', 'OMP_THREAD_LIMIT')}
    try:
        os.environ.update(ZPDK45_OPT_LOOP='1', OMP_THREAD_LIMIT='1')
        start = time.monotonic()
        with TemporaryDirectory(prefix='zpdk45-refit-', dir='/dev/shm') as scratch:
            sim = BinarySimulator(family, bin_mode, scratch)
            version = sim.version()
            rows = targets.rows
            defaults, initial, (rank, state, outcome, winner), history = optimize(sim, rows, seed, max_iter)
            scores, values, _ = outcome
            recommended = False
            if bin_mode == 'ks3_2bin':
                single = BinarySimulator(family, 'single', scratch)
                alternative = {key: value for key, value in state.items() if key != 'short_delvto'}
                single_outcome = evaluate(single, alternative, rows, len(STAGES) - 1)
                single_vector = stage_loss(rows, single_outcome, len(STAGES) - 1)
                recommended = rank[1] < fit_cost(single_vector)
                sim.calls += single.calls
            control = {}
            if family == 'pfet_core':
                dsub_control = state | {'dsub': defaults['dsub']}
                control = diagnostic(family, thin_values(sim, dsub_control, 0))
            passed = sum(score.passed for score in scores.values())
            max_residual = max((score.relative for score in scores.values()), default=None)
            return dict(family=family, seed=seed, bin_mode=bin_mode, ngspice_version=version,
                        candidate_parameters=state, training_target_pass_count=f'{passed}/{len(rows)}',
                        training_targets_passed=passed, training_targets_total=len(rows),
                        training_targets_measured=len(scores),
                        unmeasured_training_targets=[r['id'] for r in rows if r['id'] not in scores],
                        max_relative_training_residual=max_residual, ks3_recommended=recommended,
                        eval_seconds=time.monotonic() - start, simulator_calls=sim.calls,
                        holdout_touched=False, training_sha256s=dict(targets.sha256s),
                        exclusion_sha256s=dict(targets.exclusion_sha256s), stages=history,
                        selected_start=winner, diagnostics=diagnostic(family, values),
                        bin_seam_m=SEAM_M if bin_mode == 'ks3_2bin' else None,
                        diagnostics_with_default_dsub=control,
                        default_diagnostics=dict(dsub=defaults['dsub'], vsat=defaults['vsat'],
                                                 **diagnostic(family, initial)))
    finally:
        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--family', required=True, choices=FAMILIES)
    parser.add_argument('--seed', required=True, type=int)
    parser.add_argument('--bin-mode', required=True, choices=('single', 'ks3_2bin'))
    parser.add_argument('--max-iter', required=True, type=int)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--s3-dir', type=Path)
    parser.add_argument('--s4-dir', type=Path)
    args = parser.parse_args(argv)
    if args.seed < 0 or args.max_iter < 1:
        parser.error('seed must be nonnegative and max-iter must be positive')
    try:
        parameter_bounds(args.family, args.bin_mode)
        output = args.out.expanduser().absolute()
        reject_excluded_path(output)
        if any(output.is_relative_to(config.ROOT / 'models' / name)
               for name in ('targets', 'lib')):
            raise ValueError('candidate output must be outside shipped targets and libraries')
        with output_parent(output) as destination:
            targets = load_training_targets(args.family, s3_dir=args.s3_dir, s4_dir=args.s4_dir)
            atomic_json(destination, refit(args.family, args.bin_mode, args.seed, args.max_iter, targets))
    except (ValueError, KeyError, OSError, MeasurementError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
