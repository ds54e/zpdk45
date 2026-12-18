#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fit temperature coefficients in a separate candidate library using a SHA-256-pinned JSON contract.

Version 1 uses temperature-keyed objects for targets and holdout_targets. Vth
slopes are secants to 27 C, Ioff and Ion ratios use the 27 C reference, and TT
Ion is checked against adjacent samples. The 27 C row can omit the slope range.
If it supplies one, the secant uses the next sample, or the preceding one
at the end of the grid. Diagnostic temperatures outside both grids are
sampled during fitting. Holdout temperatures are sampled only after selection.
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
from hashlib import sha256
import json
import math
from multiprocessing import get_context
import os
from pathlib import Path
import random
import re
import subprocess
import sys
sys.dont_write_bytecode = True
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

from checks.common import single_thread_env
from checks.models import qualification_matrix as qualification
from generators.klayout.manifest import executable
from tools import temp_qualification_diag as diagnostics

DEVICES = ('nfet_hvt', 'pfet_hvt', 'nfet_thkox', 'pfet_thkox')
TEMPERATURE_PARAMS = ('kt1', 'kt1l', 'ute', 'at', 'ua1', 'ub1')
BODY_BIAS_PARAMS = ('kt2', 'uc1')
BSIM4_DEFAULTS = dict(zip(TEMPERATURE_PARAMS, (-0.11, 0, -1.5, 33000, 1e-9, -1e-18), strict=True))
NGSPICE_VERSION = '44.2'
NOMINAL_C = 27.0
NOMINAL_TOLERANCE = 1e-9
MIN_VSAT_ZERO_C = 150.0
SPEC_FIELDS = {
    'schema_version', 'device', 'supply_v', 'length_nm', 'width_nm',
    'fit_temperatures_c', 'holdout_temperatures_c', 'param_bounds', 'targets', 'holdout_targets',
}
TT_SECTION = re.compile(rb'^[ \t]*\.lib[ \t]+tt[ \t]*\r?\n(.*?)^[ \t]*\.endl[ \t]+tt[ \t]*\r?$',
                        re.I | re.M | re.S)
ASSIGNMENT_LINE = re.compile(rb'[ \t]*\+[ \t]*(\w+)[ \t]*=[ \t]*[^ \t\r\n]+[ \t]*(\r?\n)', re.I)


def _number(value, label):
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return float(value)
    except OverflowError:
        pass
    raise ValueError(f'{label} must be a finite number')


def _range(value, label):
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError(f'{label} must be [lo, hi]')
    lo, hi = (_number(endpoint, label) for endpoint in value)
    if lo >= hi:
        raise ValueError(f'{label} requires lo < hi')
    return lo, hi


def _check_param_keys(params):
    if isinstance(params, dict):
        for key in BODY_BIAS_PARAMS:
            if key in params:
                raise ValueError(f'{key} is unobservable at Vbs=0; requires body-bias targets')
    if not isinstance(params, dict) or not params or not params.keys() <= set(TEMPERATURE_PARAMS):
        raise ValueError('parameters must be a nonempty mapping of supported temperature coefficients')


def _temperatures(spec, key):
    values = spec[key]
    if not isinstance(values, list):
        raise ValueError(f'{key} must be a sorted list of unique temperatures')
    temperatures = tuple(_number(value, key) for value in values)
    if list(temperatures) != sorted(set(temperatures)):
        raise ValueError(f'{key} must be a sorted list of unique temperatures')
    return temperatures


def _target_rows(rows, temperatures, label):
    if not isinstance(rows, dict):
        raise ValueError(f'{label} must be an object keyed by temperature')
    validated = {}
    for key, row in rows.items():
        try:
            if not isinstance(key, str):
                raise ValueError('expected a JSON temperature key')
            temperature = _number(float(key), label)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError(f'{label} has an invalid temperature key {key!r}') from exc
        if temperature not in temperatures or temperature in validated:
            raise ValueError(f'{label} has an unexpected or repeated temperature {key!r}')
        required = {'ioff_ratio_range', 'ion_monotonic_tt', 'vsat_zero_min_c'}
        allowed = required | {'vth_slope_range_v_per_c', 'ion_ratio_range', 'ss_ztc_policy'}
        if temperature != NOMINAL_C:
            required.add('vth_slope_range_v_per_c')
        if not isinstance(row, dict) or not required <= row.keys() <= allowed:
            raise ValueError(f'{label}[{key}] has missing or unknown thresholds')

        leakage = _range(row['ioff_ratio_range'], 'ioff_ratio_range')
        if leakage[0] <= 0 or type(row['ion_monotonic_tt']) is not bool:
            raise ValueError('ioff_ratio_range must be positive and ion_monotonic_tt must be a boolean')
        minimum = _number(row['vsat_zero_min_c'], 'vsat_zero_min_c')
        if minimum < MIN_VSAT_ZERO_C:
            raise ValueError('vsat_zero_min_c must be at least 150 C')
        if 'ss_ztc_policy' in row and row['ss_ztc_policy'] not in ('strict_decreasing', 'ztc_bounded'):
            raise ValueError('ss_ztc_policy must be strict_decreasing or ztc_bounded')
        validated[temperature] = dict(row, ioff_ratio_range=leakage, vsat_zero_min_c=minimum)
        if 'ion_ratio_range' in row:
            ion_ratio_range = _range(row['ion_ratio_range'], 'ion_ratio_range')
            if ion_ratio_range[0] <= 0:
                raise ValueError('ion_ratio_range must be positive')
            validated[temperature]['ion_ratio_range'] = ion_ratio_range
        if 'vth_slope_range_v_per_c' in row:
            validated[temperature]['vth_slope_range_v_per_c'] = _range(
                row['vth_slope_range_v_per_c'], 'vth_slope_range_v_per_c')
    if validated.keys() != set(temperatures):
        raise ValueError(f'{label} must cover its temperature grid exactly')
    return {temp: validated[temp] for temp in temperatures}


def validate_target_spec(spec):
    """Validate a version 1 JSON object and return normalized, independent data."""
    if (not isinstance(spec, dict) or spec.keys() != SPEC_FIELDS
            or type(spec['schema_version']) is not int or spec['schema_version'] != 1):
        raise ValueError('expected exactly the fields of target schema version 1')
    if spec['device'] not in DEVICES:
        raise ValueError('target specifies an unsupported device')
    dimensions = {key: _number(spec[key], key) for key in ('supply_v', 'length_nm', 'width_nm')}
    if min(dimensions.values()) <= 0:
        raise ValueError('supply_v, length_nm, and width_nm must be positive')
    fit = _temperatures(spec, 'fit_temperatures_c')
    holdout = _temperatures(spec, 'holdout_temperatures_c')
    if not holdout:
        raise ValueError('holdout_temperatures_c must be nonempty')
    if NOMINAL_C not in fit or not set(fit).isdisjoint(holdout):
        raise ValueError('fit must include 27 C and the fit and holdout temperatures must be disjoint')

    bounds = spec['param_bounds']
    _check_param_keys(bounds)
    if 'kt1l' in bounds:
        raise ValueError('kt1l is unobservable in single-length schema v1; requires multi-L targets')
    return dict(spec, **dimensions, fit_temperatures_c=fit, holdout_temperatures_c=holdout,
                param_bounds={key: _range(bounds[key], key) for key in TEMPERATURE_PARAMS if key in bounds},
                targets=_target_rows(spec['targets'], fit, 'targets'),
                holdout_targets=_target_rows(spec['holdout_targets'], holdout, 'holdout_targets'))


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'quoted JSON key appears twice: {key!r}')
        result[key] = value
    return result


def load_target_spec(path, expected_sha256):
    """Verify the exact frozen JSON bytes against an independently supplied SHA-256."""
    if not isinstance(expected_sha256, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', expected_sha256):
        raise ValueError('target spec SHA-256 must be 64 hexadecimal digits')
    raw = Path(path).read_bytes()
    actual = sha256(raw).hexdigest()
    if actual != expected_sha256.lower():
        raise ValueError('target spec SHA-256 mismatch')
    spec = validate_target_spec(json.loads(raw, object_pairs_hook=_unique_object))
    return dict(spec, target_spec_sha256=actual)


def _shipped_library(device):
    if device not in DEVICES:
        raise ValueError(f'unsupported device {device!r}')
    root = qualification.ROOT
    matrix = qualification.read_json(root / qualification.MATRIX_PATH, 'qualification matrix')
    row = qualification.qualification_row(matrix, device)
    source = qualification.library_sources(root, device, 'tt', row['libraries']['tt'])[0]
    if device.endswith('_hvt') and source.name != 'zpdk45_hvt.lib':
        raise ValueError(f'{device}: expected the shipped HVT model library')
    return source, row


def _model_body(library, model):
    sections = list(TT_SECTION.finditer(library))
    if len(sections) != 1:
        raise ValueError('expected one .lib tt section')
    name = re.escape(model.encode('ascii'))
    pattern = (rb'^[ \t]*\.model[ \t]+' + name + rb'(?:\.1)?[ \t]+[np]mos[ \t]*\([ \t]*(\r?\n)'
               rb'((?:[ \t]*\+[^\r\n]*\r?\n)*?)^[ \t]*\+[ \t]*\)[ \t]*\r?$')
    section_start, section_end = sections[0].span(1)
    models = list(re.compile(pattern, re.I | re.M).finditer(library, section_start, section_end))
    if len(models) != 1:
        raise ValueError(f'{model}: expected one generated BSIM4 card in .lib tt')
    return models[0]


def _parameter_name(line):
    match = ASSIGNMENT_LINE.fullmatch(line)
    if match is None:
        raise ValueError('expected a generated one-parameter BSIM4 continuation line')
    return match[1].decode('ascii').lower()


def _unchanged_lines(card, params):
    return b''.join(line for line in card[2].splitlines(keepends=True) if _parameter_name(line) not in params)


def _without_updates(library, model, params):
    card = _model_body(library, model)
    before, after = card.span(2)
    return library[:before] + _unchanged_lines(card, params) + library[after:]


def _render_candidate(base, model, params):
    _check_param_keys(params)
    card = _model_body(base, model)
    before, after = card.span(2)
    additions = b''.join(f'+ {key}={_number(params[key], key):.12g}'.encode('ascii') + card[1]
                         for key in TEMPERATURE_PARAMS if key in params)
    return base[:before] + _unchanged_lines(card, params) + additions + base[after:]


def _audit_candidate(path, base, model, params, length_nm):
    if _without_updates(path.read_bytes(), model, params) != _without_updates(base, model, params):
        raise ValueError('candidate changed bytes outside the selected temperature parameters')
    audit = diagnostics.audit_model_temperature_params(path, model, length_nm=length_nm)
    if any(audit[key] != float(f'{value:.12g}') for key, value in params.items()):
        raise ValueError('candidate temperature coefficients differ from the requested values')
    if (audit['tnom_eff_c'] != NOMINAL_C or audit['unsupported_vsat_params'] != {}
            or audit['extra_bins'] or not (audit['vsat_eff_m_s'] is not None and audit['vsat_eff_m_s'] > 0)):
        raise ValueError('candidate has an unsupported nominal temperature or Vsat model')
    return audit


def _vsat_margin_ok(audit, minimum):
    return diagnostics.vsat_margin_ok(audit['at_eff_m_s'], audit['t_vsat_zero_c'], minimum)


def _stage_candidate(path, base, model, params, length_nm):
    _write_synced(path, _render_candidate(base, model, params))
    audit = _audit_candidate(path, base, model, params, length_nm)
    if not _vsat_margin_ok(audit, MIN_VSAT_ZERO_C):
        if audit['at_eff_m_s'] is not None and audit['at_eff_m_s'] < 0:
            raise ValueError(f"candidate Vsat zero at {audit['t_vsat_zero_c']} C is not below the -65 C cold margin")
        raise ValueError('candidate Vsat falls to zero below 150 C')
    return audit


def _write_synced(path, data):
    with path.open('wb') as stream:
        os.fchmod(stream.fileno(), 0o644)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _candidate_name(device):
    return f'{device}_v21_candidate.lib'


def emit_candidate_library(device, params, *, out, length_nm):
    """Publish a new, audited tt library preserving all unselected bytes."""
    _check_param_keys(params)
    length = _number(length_nm, 'length_nm')
    if length <= 0:
        raise ValueError('model length must be positive')
    source, row = _shipped_library(device)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    name = _candidate_name(device)
    with TemporaryDirectory(prefix='.v21-candidate-', dir=out) as folder:
        staged = Path(folder) / name
        _stage_candidate(staged, source.read_bytes(), row['spice_model'], params, length)
        # A new directory entry publishes the synced file without replacing an existing library.
        os.link(staged, out / name)
    return out / name


@dataclass(frozen=True)
class Probe:
    device: str
    declaration: dict
    spice: Path
    supply_v: float
    length_nm: float
    width_nm: float


def _measure(probe, library, temperatures, directory):
    signed_supply = -probe.supply_v if probe.device.startswith('p') else probe.supply_v
    # The shared extractor normalizes the source current for 1000 nm width.
    extraction_length = probe.length_nm / (probe.width_nm / 1000)
    samples = {}
    for index, temperature in enumerate(temperatures):
        deck = qualification.make_deck(probe.device, probe.declaration, library,
                                       temperature, signed_supply, probe.length_nm)
        deck = deck.replace(' w=1u l=', f' w={probe.width_nm}n l=', 1)
        samples[temperature] = qualification.measure(probe.spice, directory / str(index),
                                                      deck, signed_supply, extraction_length)
    return samples


def _band_errors(value, bounds, *, logarithmic=False):
    """Return the hard violation and the residual for a slightly inset band."""
    if value is None or (logarithmic and value <= 0):
        return 2.0, 2.0
    lo, hi = bounds
    in_band = lo <= value <= hi
    if logarithmic:
        value, lo, hi = map(math.log, (value, lo, hi))
    scale = max(abs(lo), abs(hi), 1e-300)
    # Compare against the original endpoints even if a log or normalization collapses the difference.
    violation = 0.0 if in_band else min(2.0, max(max(lo - value, value - hi) / scale, math.ulp(0.0)))
    inner_lo, inner_hi = 0.95 * lo + 0.05 * hi, 0.95 * hi + 0.05 * lo
    residual = min(2.0, max(inner_lo - value, value - inner_hi, 0.0) / scale)
    return violation, residual


def _ordering_errors(first, second):
    """Require first > second and favor at least a 0.1% separation."""
    if first is None or second is None:
        return 2.0, 2.0
    separation = (first - second) / max(abs(first), abs(second), 1e-300)
    violation = 0.0 if first > second else max(-separation, math.ulp(0.0))
    return violation, max(0.0, 0.001 - separation)


def _target_metrics(samples, temperatures, targets, audit):
    """Compute fixed-size residuals and auditable threshold results for a single split."""
    grid = sorted(samples)
    violations, residuals, metrics = [], [], []
    for temp in temperatures:
        target = targets[temp]
        index = grid.index(temp)
        previous = grid[index - 1:index]
        following = grid[index + 1:index + 2]
        intervals = [(lo, temp) for lo in previous] + [(temp, hi) for hi in following]
        slope = None
        if temp != NOMINAL_C:
            slope = diagnostics.interval_rate(samples, *sorted((temp, NOMINAL_C)), 'vth_v', 1)['slope']
        elif intervals:
            slope = diagnostics.interval_rate(samples, *intervals[-1], 'vth_v', 1)['slope']
        ioff_ratio = diagnostics.sample_ratio(samples, temp, 'ioff_a')
        ion_ratio = diagnostics.sample_ratio(samples, temp, 'ion_a')
        ion_intervals = [(diagnostics.sample_value(samples, lo, 'ion_a'),
                          diagnostics.sample_value(samples, hi, 'ion_a')) for lo, hi in intervals]
        decreases = all(lo is not None and hi is not None and lo > hi for lo, hi in ion_intervals)
        convergence = 0.0 if diagnostics.dc_succeeded(samples[temp]) else 2.0
        checks = {'convergence': (convergence, convergence),
                  'ioff_ratio_range': _band_errors(ioff_ratio, target['ioff_ratio_range'], logarithmic=True)}
        if 'ion_ratio_range' in target:
            checks['ion_ratio_range'] = _band_errors(ion_ratio, target['ion_ratio_range'])
        if 'vth_slope_range_v_per_c' in target:
            checks['vth_slope_range_v_per_c'] = _band_errors(slope, target['vth_slope_range_v_per_c'])
        if target['ion_monotonic_tt']:
            errors = [_ordering_errors(lo, hi) for lo, hi in ion_intervals]
            checks['ion_monotonic_tt'] = (max((error for error, _ in errors), default=0.0),
                                          max((residual for _, residual in errors), default=0.0))
        zero = audit['t_vsat_zero_c']
        minimum = target['vsat_zero_min_c']
        shortfall = diagnostics.vsat_shortfall_c(audit['at_eff_m_s'], zero, minimum)
        passes = diagnostics.vsat_margin_ok(audit['at_eff_m_s'], zero, minimum)
        # A root exactly on the strict limit fails with the smallest positive error.
        checks['vsat_zero_min_c'] = ((0.0, 0.0) if shortfall is None else
                                    (1.0, 1.0) if shortfall == math.inf else
                                    (max(shortfall / minimum, 0.0 if passes else math.ulp(1.0)),
                                     max(0.0, 0.02 + shortfall / minimum)))
        if 'ss_ztc_policy' in target:
            # The input bindings have no slow-slow library. There is no SS verdict from TT data.
            checks['ss_ztc_policy'] = (2.0, 2.0)
        violations.extend(error for error, _ in checks.values())
        residuals.extend(residual for _, residual in checks.values())
        metrics.append(dict(samples[temp], temperature_c=temp, vth_slope_v_per_c=slope, ioff_ratio=ioff_ratio,
                            ion_ratio=ion_ratio, ion_monotonic_tt=decreases, t_vsat_zero_c=zero,
                            failed_targets=[name for name, (error, _) in checks.items() if error > 0]))
    return violations, residuals, metrics


def _fit_gate_errors(probe, audit, samples, baseline):
    """Score only diagnostic constraints that can be decided on the fit grid."""
    gate = diagnostics.evaluate_requalification_gate(probe.device, audit, samples, supply_v=probe.supply_v,
                                                     dc_baseline=baseline)
    # The full gate reports missing required temperatures as failures. Score the observed portions below.
    incomplete = {'convergence_failure', 'vth_slope_out_of_bounds', 'leakage_nonmonotonic', 'ion_nonmonotonic'}
    static_error = 2.0 if set(gate['reasons']) - incomplete else 0.0
    dc_error = 2.0 if samples.keys() & set(gate['metrics']['failed_temperatures_c']) else 0.0
    nominal_error = 0.0
    if diagnostics.dc_succeeded(samples[NOMINAL_C]):
        nominal_error = max(0.0, _relative_dc_delta(samples[NOMINAL_C], baseline) - NOMINAL_TOLERANCE)
    yield static_error, static_error
    yield dc_error, dc_error
    yield nominal_error, nominal_error

    required = set(diagnostics.REQUIRED_TEMPERATURES)
    for row in gate['metrics']['vth_intervals_v_per_c']:
        if {row['lo_c'], row['hi_c']} <= samples.keys():
            yield _band_errors(row['slope'], (-2.5e-3, -0.15e-3))
    for row in gate['metrics']['ion_intervals_a_per_c']:
        lo, hi = row['lo_c'], row['hi_c']
        # Required pairs and pairs at the minimum 2 C spacing survive adding holdout samples.
        if {lo, hi} <= samples.keys() and ({lo, hi} <= required or hi - lo == 2.0):
            yield _ordering_errors(diagnostics.sample_value(samples, lo, 'ion_a'),
                                   diagnostics.sample_value(samples, hi, 'ion_a'))
    leakage = [diagnostics.sample_value(samples, temp, 'ioff_a') for temp in (-40, 27, 125) if temp in samples]
    for low, high in zip(leakage, leakage[1:]):
        yield _ordering_errors(high, low)


def _candidate_rank(violations, residuals, seed_index):
    gate_passes = not any(violations)
    return (0 if gate_passes else 1, math.hypot(*violations), math.hypot(*residuals), seed_index)


def _fit_start(seed_index, probe, base, baseline, bounds, fit_temperatures, gate_only, targets, max_nfev):
    from scipy.optimize import least_squares

    generator = random.Random(seed_index)
    names = tuple(bounds)
    model = probe.declaration['spice_model']
    fit_measure_temps = tuple(sorted(set(fit_temperatures) | set(gate_only)))
    start = [generator.random() for _ in names]
    if seed_index == 0:
        start = [_default_fraction(name, *bounds[name]) for name in names]

    def parameters(unit_values):
        return {name: float(f'{(1 - value) * lo + value * hi:.12g}')
                for name, value, (lo, hi) in zip(names, unit_values, bounds.values(), strict=True)}

    with TemporaryDirectory(prefix='v21-temp-start-') as folder:
        library = Path(folder) / _candidate_name(probe.device)
        best = None

        def objective(unit_values):
            nonlocal best
            params = parameters(unit_values)
            library.write_bytes(_render_candidate(base, model, params))
            audit = _audit_candidate(library, base, model, params, probe.length_nm)
            with TemporaryDirectory(prefix='trial-', dir=folder) as trial:
                samples = _measure(probe, library, fit_measure_temps, Path(trial))
            violations, residuals, _ = _target_metrics(samples, fit_temperatures, targets, audit)
            for violation, residual in _fit_gate_errors(probe, audit, samples, baseline):
                violations.append(violation)
                residuals.append(residual)
            rank = _candidate_rank(violations, residuals, seed_index)
            # Keep feasible trials even if TRF later finds a smaller interior loss outside the gate.
            if best is None or rank < best[0]:
                best = rank, params
            return residuals

        # A narrow target band can produce small gradients even when a trial is outside it.
        least_squares(objective, start, bounds=(0.0, 1.0), method='trf', max_nfev=max_nfev, gtol=1e-14)
    return best


def _default_fraction(name, lo, hi):
    value = BSIM4_DEFAULTS[name]
    if value <= lo:
        return 0.0
    if value >= hi:
        return 1.0
    return (value / 2 - lo / 2) / (hi / 2 - lo / 2)


def _emittable_bounds(bounds):
    # Move endpoints inward to numbers representable by the library's .12g format.
    result = {}
    with localcontext() as context:
        context.prec = 100
        for key, endpoints in bounds.items():
            inside = []
            for endpoint, rounding in zip(endpoints, (ROUND_CEILING, ROUND_FLOOR), strict=True):
                value = Decimal(str(endpoint))
                quantum = Decimal(1).scaleb(value.adjusted() - 11)
                inside.append(float(value.quantize(quantum, rounding=rounding)))
            if inside[0] > inside[1]:
                raise ValueError(f'{key} bounds contain no coefficient at .12g precision')
            result[key] = tuple(inside)
    return result


def _pinned_ngspice():
    spice = Path(executable('ngspice'))
    banner = subprocess.run([spice, '--version'], check=True, capture_output=True, text=True, timeout=5,
                            env=single_thread_env(extra={'LC_ALL': 'C'}))
    if not re.search(r'\bngspice-44\.2(?![\w.-])', banner.stdout):
        raise RuntimeError(f'pinned ngspice {NGSPICE_VERSION} is required')
    return spice


def _relative_dc_delta(nominal, baseline):
    return max(abs(nominal[field] - baseline[field]) / abs(baseline[field]) for field in diagnostics.DC_FIELDS)


def _nominal_delta(samples, baseline):
    nominal = samples[NOMINAL_C]
    if not diagnostics.dc_succeeded(baseline) or not diagnostics.dc_succeeded(nominal):
        raise ValueError('shipped and candidate 27 C DC measurements must converge')
    if any(not baseline[field] for field in diagnostics.DC_FIELDS):
        raise ValueError('shipped 27 C reference must be nonzero for Ion, Ioff, and Vth')
    delta = _relative_dc_delta(nominal, baseline)
    if delta > NOMINAL_TOLERANCE:
        raise ValueError(f'27 C relative DC delta {delta:.12g} exceeds {NOMINAL_TOLERANCE:g}')
    return delta


def _publish_fit(out, library, receipt):
    out.mkdir(parents=True, exist_ok=True)
    destination = out / library.name
    with TemporaryDirectory(prefix='.v21-fit-', dir=out) as folder:
        candidate = Path(folder) / library.name
        report = Path(folder) / 'fit-receipt.json'
        _write_synced(candidate, library.read_bytes())
        _write_synced(report, (json.dumps(receipt, indent=2, allow_nan=False) + '\n').encode('ascii'))
        os.link(candidate, destination)
        try:
            os.link(report, out / report.name)
        except OSError:
            destination.unlink()
            raise


def fit_temperature_params(target_spec, *, target_spec_sha256, out, starts=4, max_nfev=30, jobs=1):
    """Run bounded parallel fits, then validate one frozen candidate and publish its receipt."""
    import scipy

    for name, value in dict(starts=starts, max_nfev=max_nfev, jobs=jobs).items():
        if type(value) is not int or value < 1:
            raise ValueError(f'{name} must be a positive integer')
    spec = load_target_spec(target_spec, target_spec_sha256)
    device = spec['device']
    fit_temperatures = spec['fit_temperatures_c']
    holdout_temperatures = spec['holdout_temperatures_c']
    gate_only = tuple(sorted(set(diagnostics.REQUIRED_TEMPERATURES)
                             - set(fit_temperatures) - set(holdout_temperatures)))
    bounds = _emittable_bounds(spec['param_bounds'])
    source, declaration = _shipped_library(device)
    supply = spec['supply_v']
    if supply > declaration['max_v'] or not math.isclose(supply, round(supply / qualification.STEP)
                                                          * qualification.STEP, rel_tol=0, abs_tol=1e-12):
        raise ValueError('supply_v must satisfy the device limit and the qualification DC sweep grid')
    probe = Probe(device, declaration, _pinned_ngspice(), supply, spec['length_nm'], spec['width_nm'])
    base = source.read_bytes()

    with TemporaryDirectory(prefix='v21-temp-final-') as folder:
        work = Path(folder)
        shipped = work / source.name
        shipped.write_bytes(base)
        baseline = _measure(probe, shipped, (NOMINAL_C,), work)[NOMINAL_C]
        _nominal_delta({NOMINAL_C: baseline}, baseline)
        with ProcessPoolExecutor(max_workers=jobs, mp_context=get_context('spawn')) as executor:
            futures = [executor.submit(_fit_start, index, probe, base, baseline, bounds, fit_temperatures,
                                       gate_only, spec['targets'], max_nfev) for index in range(starts)]
            _, params = min((future.result() for future in futures), key=lambda result: result[0])

        library = work / _candidate_name(device)
        audit = _stage_candidate(library, base, declaration['spice_model'], params, probe.length_nm)
        final_cases = work / 'final'
        final_cases.mkdir()
        final_temps = tuple(sorted(set(fit_temperatures) | set(holdout_temperatures) | set(gate_only)))
        samples = _measure(probe, library, final_temps, final_cases)
        gate = diagnostics.evaluate_requalification_gate(device, audit, samples, supply_v=supply,
                                                         dc_baseline=baseline)
        nominal_delta = _nominal_delta(samples, baseline)
        _, _, fit_metrics = _target_metrics(samples, fit_temperatures, spec['targets'], audit)
        _, _, holdout_metrics = _target_metrics(samples, holdout_temperatures, spec['holdout_targets'], audit)
        failures = {row['temperature_c']: row['failed_targets'] for row in fit_metrics + holdout_metrics
                    if row['failed_targets']}
        if gate['status'] != 'pass' or gate['reasons'] or failures:
            raise ValueError(f"candidate failed requalification: gate={gate['reasons']}, targets={failures}")

        receipt = dict(schema_version=1, target_spec_sha256=spec['target_spec_sha256'],
                       starts=starts, max_nfev=max_nfev,
                       base_library_sha256=sha256(base).hexdigest(),
                       candidate_library_sha256=sha256(library.read_bytes()).hexdigest(),
                       fitted_params=params, nominal_27c_max_rel_delta=nominal_delta,
                       fit_metrics=fit_metrics, holdout_metrics=holdout_metrics, gate_verdict=gate,
                       tool_versions={'ngspice': NGSPICE_VERSION, 'scipy': scipy.__version__})
        _publish_fit(Path(out), library, receipt)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target-spec', required=True, type=Path, help='frozen version 1 JSON contract')
    parser.add_argument('--target-spec-sha256', required=True, help='expected SHA-256 of the frozen contract')
    parser.add_argument('--out', required=True, type=Path, help='directory for the new candidate and receipt')
    parser.add_argument('--starts', type=int, default=4)
    parser.add_argument('--max-nfev', type=int, default=30)
    parser.add_argument('--jobs', type=int, default=1)
    args = parser.parse_args(argv)
    try:
        fit_temperature_params(args.target_spec, target_spec_sha256=args.target_spec_sha256, out=args.out,
                               starts=args.starts, max_nfev=args.max_nfev, jobs=args.jobs)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f'Could not complete the temperature fit: {exc}', file=sys.stderr)
        return 1
    print(args.out / 'fit-receipt.json')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
