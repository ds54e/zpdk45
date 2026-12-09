#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Diagnose shipped MOS temperature behavior and run a necessary re-qualification pre-screen."""
import argparse
from hashlib import sha256
from itertools import combinations
import math
from pathlib import Path
import re
import subprocess
import sys
sys.dont_write_bytecode = True
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

from checks.common import write_json
from checks.models import qualification_matrix as qualification

TEMPERATURE_PARAMS = ('kt1', 'kt1l', 'kt2', 'ute', 'at', 'ua1', 'ub1', 'uc1')
VSAT_LENGTH_OFFSETS = ('lint', 'xl', 'll', 'lw', 'lwl')
VSAT_MODEL_PARAMS = ('wvsat', 'pvsat', 'lat', 'wat', 'pat', 'tempmod')
MODEL_PARAMS = ('tnom', 'vsat', 'lvsat', 'binunit', *TEMPERATURE_PARAMS, *VSAT_LENGTH_OFFSETS, *VSAT_MODEL_PARAMS)
COLLAPSE_TEMPERATURES = (85, 95, 98, 98.4, 98.5, 99, 100, 125)
ION_TEMPERATURES = (-40, 0, 20, 24, 25, 27, 30, 40, 60, 85)
NEAR_NOMINAL_TEMPERATURES = (24, 25, 27, 30)
REQUIRED_TEMPERATURES = (-40.0, 25.0, 27.0, 40.0, 85.0, 100.0, 125.0)
GATE_ROLE = 'necessary_diagnostic_screen_only'
CORE_TEMP_PARAMS = {'kt1', 'kt1l', 'kt2', 'ute'}
DC_FIELDS = ('ion_a', 'ioff_a', 'vth_v')
ANCHOR_LIMITS = {'ion_a': (0.01, True), 'vth_v': (0.005, False), 'ioff_a': (0.20, True)}
VSAT_ABORT = re.compile(r'^Fatal: Vsat at current temperature = (\S+) is not positive\.$', re.M)
MODEL_ASSIGNMENT = re.compile(r'(?<![\w.])(' + '|'.join(MODEL_PARAMS) + r')[\s,=()]+([^\s,=()]*)')


def audit_model_temperature_params(library_path, model_name, *, length_nm):
    """Audit explicit coefficients and predict linear BSIM4 Vsat only for supported cards."""
    if not qualification.finite_number(length_nm) or length_nm <= 0:
        raise ValueError('model length must be finite and positive')
    library = Path(library_path)
    text = qualification.read_text(library, 'model library')
    lines = [re.split(r'\$|;|//', line, maxsplit=1)[0].strip().lower() for line in text.splitlines()
             if not line.lstrip().startswith('*')]
    tt_sections = [index for index, line in enumerate(lines) if line.split() == ['.lib', 'tt']]
    if len(tt_sections) != 1:
        raise ValueError(f'{library.name}: expected a single .lib tt section')

    cards = []
    for line in lines[tt_sections[0] + 1:]:
        if not line:
            continue
        directive = line.split()[0]
        if directive == '.endl' and line.split()[1:] in ([], ['tt']):
            break
        if directive in ('.lib', '.endl'):
            raise ValueError(f'{library.name}: unclosed .lib tt section')
        if line.startswith('+') and cards:
            cards[-1] += ' ' + line[1:]
        else:
            cards.append(line)
    else:
        raise ValueError(f'{library.name}: unclosed .lib tt section')

    name = model_name.lower()
    definition = re.compile(rf'^\.model\s+({re.escape(name)}(?:\.\S+)?)(?:\s|$)')
    models, extra_bins = [], set()
    for card in cards:
        match = definition.match(card)
        if not match:
            continue
        if match[1] in (name, f'{name}.1'):
            models.append(card[match.end():])
        else:
            extra_bins.add(match[1])
    if len(models) != 1:
        raise ValueError(f'{library.name}: expected a single .model {model_name} in .lib tt')

    params = dict.fromkeys(MODEL_PARAMS)
    for key, literal in MODEL_ASSIGNMENT.findall(models[0]):
        try:
            value = float(literal)
        except ValueError as exc:
            raise ValueError(f'{model_name}: invalid {key} value {literal!r}') from exc
        if not math.isfinite(value) or params[key] is not None:
            raise ValueError(f'{model_name}: non-finite or repeated {key}')
        params[key] = value

    unsupported = {key: params[key] for key in VSAT_MODEL_PARAMS if params[key]}
    # Effective length affects Vsat only through length-dependent velocity or temperature terms.
    if any(params[key] for key in ('lvsat', 'pvsat', 'lat', 'pat')):
        unsupported.update({key: params[key] for key in VSAT_LENGTH_OFFSETS if params[key]})
    if params['binunit'] not in (None, 1):
        unsupported['binunit'] = params['binunit']
    tnom = 27.0 if params['tnom'] is None else params['tnom']
    at = 33000.0 if params['at'] is None else params['at']
    vsat = None if unsupported or extra_bins else params['vsat']
    if vsat is not None and params['lvsat']:
        vsat += params['lvsat'] * (1000.0 / length_nm)
    zero = tnom + vsat * (tnom + 273.15) / at if vsat is not None and at > 0 else None
    if any(value is not None and not math.isfinite(value) for value in (vsat, zero)):
        raise ValueError(f'{model_name}: non-finite analytical Vsat')
    return dict(params, length_nm=length_nm, tnom_eff_c=tnom, at_eff_m_s=at,
                vsat_eff_m_s=vsat, t_vsat_zero_c=zero,
                unsupported_vsat_params=unsupported, extra_bins=sorted(extra_bins),
                explicit_temp_param_count=sum(params[key] is not None for key in TEMPERATURE_PARAMS))


def dc_succeeded(row):
    return (isinstance(row, dict) and row.get('converged') is True
            and type(row.get('returncode')) is int and row['returncode'] == 0
            and row.get('error_summary') == ''
            and all(qualification.finite_number(row.get(key)) for key in DC_FIELDS))


def sample_value(samples, temperature, field):
    row = samples.get(temperature)
    return row[field] if dc_succeeded(row) else None


def interval_rate(samples, lo, hi, field, units):
    low = sample_value(samples, lo, field)
    high = sample_value(samples, hi, field)
    rate = (high - low) / (hi - lo) * units if low is not None and high is not None else None
    return dict(lo_c=lo, hi_c=hi, slope=rate if qualification.finite_number(rate) else None)


def interval_rates(samples, temperatures, field, units=1):
    return [interval_rate(samples, lo, hi, field, units) for lo, hi in zip(temperatures, temperatures[1:])]


def ion_screen_intervals(samples, temperatures):
    pairs = set(combinations(REQUIRED_TEMPERATURES, 2))
    # The nearest eligible high endpoint can only move forward as the low endpoint rises.
    hi = 1
    for lo in temperatures:
        while hi < len(temperatures) and temperatures[hi] - lo < 2.0:
            hi += 1
        if hi == len(temperatures):
            break
        pairs.add((lo, temperatures[hi]))
    return [interval_rate(samples, lo, hi, 'ion_a', 1) for lo, hi in sorted(pairs)]


def sample_ratio(samples, temperature, field):
    base = sample_value(samples, 27, field)
    value = sample_value(samples, temperature, field)
    ratio = value / base if base and value is not None else None
    return ratio if qualification.finite_number(ratio) else None


def anchor_drift(samples, baseline):
    """Return fractional current drift, absolute voltage drift and the anchor verdict."""
    drift = {}
    within_limits = True
    for field, (limit, relative) in ANCHOR_LIMITS.items():
        base = baseline.get(field)
        value = sample_value(samples, 27, field)
        if not qualification.finite_number(base) or base <= 0 or value is None:
            drift[field] = None
            within_limits = False
            continue
        tolerance = base * limit if relative else limit
        delta = abs(value - base) / (base if relative else 1)
        drift[field] = delta if qualification.finite_number(delta) else None
        within_limits &= base - tolerance <= value <= base + tolerance
    return drift, within_limits


def evaluate_requalification_gate(device, param_audit, samples, *, supply_v, dc_baseline=None):
    """Screen candidate tt temperature behavior from numeric temperatures mapped to DC rows.

    This is a necessary diagnostic pre-screen only. Widening qualification_matrix.json still
    requires Clean-Room Rules 4/5 frozen-target and holdout verification and project approval.
    The thresholds are provisional. An optional caller-supplied dc_baseline provides a
    diagnostic comparison at 27 C and cannot replace frozen targets.
    """
    finite = qualification.finite_number
    reasons = []
    kt1, ute = param_audit.get('kt1'), param_audit.get('ute')
    if not (finite(kt1) and finite(ute)):
        reasons.append('missing_temp_params')
    elif kt1 == 0.0 or ute == 0.0:
        reasons.append('degenerate_temp_params')
    elif -0.11 - 1e-6 <= kt1 <= -0.11 + 1e-6 and -1.5 - 1e-6 <= ute <= -1.5 + 1e-6:
        reasons.append('unfitted_bsim4_defaults')

    unsupported = bool(param_audit.get('unsupported_vsat_params') or param_audit.get('extra_bins'))
    if unsupported:
        reasons.append('vsat_model_unsupported')
    vsat, zero = param_audit.get('vsat_eff_m_s'), param_audit.get('t_vsat_zero_c', math.nan)
    at = param_audit.get('at_eff_m_s')
    margin = (finite(at) and at <= 0) if zero is None else (finite(zero) and zero >= 150)
    if unsupported or not finite(vsat) or vsat <= 0 or not margin:
        reasons.append('vsat_margin_insufficient')

    temperatures = {temp for temp in samples if finite(temp)}
    required = set(REQUIRED_TEMPERATURES)
    supply_valid = finite(supply_v) and supply_v > 0
    failed = []
    for temperature in sorted(required.union(temperatures)):
        row = samples.get(temperature)
        if not dc_succeeded(row) or (temperature in required and
                                     not (supply_valid and qualification.meets_limits(row, supply_v))):
            failed.append(temperature)
    if failed or len(temperatures) != len(samples):
        reasons.append('convergence_failure')

    vth = interval_rates(samples, REQUIRED_TEMPERATURES, 'vth_v')
    if any(row['slope'] is None or not -2.5e-3 <= row['slope'] <= -0.15e-3 for row in vth):
        reasons.append('vth_slope_out_of_bounds')
    leakage = [sample_value(samples, temp, 'ioff_a') for temp in (-40, 27, 125)]
    leakage_ordered = None if None in leakage else leakage[0] < leakage[1] < leakage[2]
    if leakage_ordered is not True:
        reasons.append('leakage_nonmonotonic')

    ion = ion_screen_intervals(samples, sorted(temp for temp in temperatures if -40 <= temp <= 125))
    if any(row['slope'] is None or row['slope'] >= 0 for row in ion):
        reasons.append('ion_nonmonotonic')

    drift = None
    if dc_baseline is not None:
        drift, within_limits = anchor_drift(samples, dc_baseline)
        if not within_limits:
            reasons.append('nominal_anchor_drift')
    metrics = dict(supply_v=supply_v if finite(supply_v) else None, vsat_eff_m_s=vsat if finite(vsat) else None,
                   t_vsat_zero_c=zero if finite(zero) else None,
                   failed_temperatures_c=failed, vth_intervals_v_per_c=vth, ioff_ordered=leakage_ordered,
                   ion_intervals_a_per_c=ion, nominal_anchor_drift=drift)
    return dict(device=device, status='fail' if reasons else 'pass', reasons=reasons, metrics=metrics,
                gate_role=GATE_ROLE, provisional_thresholds_pending_spec=True,
                nominal_anchor_checked=dc_baseline is not None)


def collapse_summary(samples, audit, supply):
    rows = []
    for temperature in COLLAPSE_TEMPERATURES:
        row = samples[temperature]
        diagnostic = VSAT_ABORT.search(row['error_summary'])
        reported_vsat = float(diagnostic[1]) if diagnostic else None
        prediction = (audit['vsat_eff_m_s'] - audit['at_eff_m_s'] * (temperature - audit['tnom_eff_c'])
                      / (audit['tnom_eff_c'] + 273.15)) if audit['vsat_eff_m_s'] is not None else None
        rows.append(dict(row, temperature_c=temperature, vsat_analytical_m_s=prediction,
                         vsat_ngspice_m_s=reported_vsat if qualification.finite_number(reported_vsat) else None))
    converged = [row['temperature_c'] for row in rows if dc_succeeded(row)]
    aborted = [row['temperature_c'] for row in rows if not dc_succeeded(row) and row['vsat_ngspice_m_s'] is not None]
    last = max(converged, default=None)
    first = min(aborted, default=None)
    zero = audit['t_vsat_zero_c']
    threshold = sample_value(samples, last, 'vth_v')
    current_ratio = sample_ratio(samples, last, 'ion_a')
    artifact = (threshold is not None and threshold > 0.5 * supply
                and current_ratio is not None and current_ratio < 0.05)
    return dict(samples=rows, last_converged_c=last, first_abort_c=first, t_vsat_zero_c=zero,
                residual_c=abs(first - zero) if first is not None and zero is not None else None,
                last_converged_ion_ratio_vs_27c=current_ratio, vth_collapse_artifact=artifact)


def ion_reversal_summary(samples):
    rising = [row for row in interval_rates(samples, ION_TEMPERATURES, 'ion_a')
              if row['slope'] is not None and row['slope'] > 0]
    near_nominal = {temp: sample_value(samples, temp, 'ion_a') for temp in NEAR_NOMINAL_TEMPERATURES}
    valley = peak = excursion = None
    inverted = False
    if None not in near_nominal.values() and near_nominal[27] > 0:
        valley = min(near_nominal, key=near_nominal.__getitem__)
        peak = max(near_nominal, key=near_nominal.__getitem__)
        excursion = 100 * (near_nominal[peak] - near_nominal[valley]) / near_nominal[27]
        inverted = near_nominal[25] < near_nominal[27]
    return dict(samples=[dict(samples[temp], temperature_c=temp) for temp in ION_TEMPERATURES],
                detected=bool(rising), increasing_intervals_a_per_c=rising, valley_c=valley, peak_c=peak,
                excursion_pct=excursion, ion_25_below_27=inverted)


def drift_comparison(all_samples):
    devices = {}
    endpoints = (REQUIRED_TEMPERATURES[0], REQUIRED_TEMPERATURES[-1])
    for device, samples in all_samples.items():
        devices[device] = dict(
            samples=[dict(samples[temp], temperature_c=temp) for temp in REQUIRED_TEMPERATURES],
            vth_intervals_mv_per_k=interval_rates(samples, REQUIRED_TEMPERATURES, 'vth_v', 1000),
            vth_overall_mv_per_k=interval_rates(samples, endpoints, 'vth_v', 1000)[0]['slope'],
            ion_125_to_27=sample_ratio(samples, 125, 'ion_a'), ioff_125_to_27=sample_ratio(samples, 125, 'ioff_a'))
    ratios = {}
    for polarity in ('nfet', 'pfet'):
        hvt = devices[f'{polarity}_hvt']['vth_overall_mv_per_k']
        core = devices[f'{polarity}_core']['vth_overall_mv_per_k']
        ratios[polarity] = abs(hvt / core) if hvt is not None and core else None
    slope = devices['nfet_thkox']['vth_intervals_mv_per_k'][-1]['slope']
    return dict(devices=devices, hvt_to_core_abs_slope_ratio=ratios,
                nfet_thkox_high_t_vth_sign_reversal=slope is not None and slope > 0)


def diagnostic_errors(report, all_samples):
    errors = []
    for device, audit in report['param_audits'].items():
        explicit = {field for field in TEMPERATURE_PARAMS if audit[field] is not None}
        core = device.endswith('_core')
        if core and (explicit != CORE_TEMP_PARAMS or audit['lvsat'] is not None):
            errors.append(f'{device}: unexpected core temperature coefficients')
        if not core and explicit:
            errors.append(f'{device}: unexpected fitted temperature coefficients')
        if device.endswith('_hvt') and (audit['tnom'] != 27 or audit['vsat'] is None):
            errors.append(f'{device}: missing nominal temperature or saturation velocity')
        gate = report['requalification_gates'][device]
        if (gate['status'] == 'pass') != core:
            errors.append(f'{device}: unexpected re-qualification gate verdict')
        for temperature, row in all_samples[device].items():
            expected_abort = device == 'pfet_thkox' and temperature in COLLAPSE_TEMPERATURES and temperature >= 98.5
            if not dc_succeeded(row) and not expected_abort:
                errors.append(f'{device} at {temperature} C: {row["error_summary"] or "incomplete DC measurements"}')

    collapse = report['pfet_thkox_collapse']
    if (collapse['last_converged_c'] != 98.4 or collapse['first_abort_c'] != 98.5
            or collapse['residual_c'] is None or collapse['residual_c'] > 0.2
            or not collapse['vth_collapse_artifact']
            or any(row['vsat_ngspice_m_s'] is None or row['vsat_ngspice_m_s'] > 0
                   for row in collapse['samples'] if row['temperature_c'] >= 98.5)):
        errors.append('pfet_thkox: expected the Vsat abort bracket and threshold extraction artifact')
    reversal = report['pfet_thkox_nonmonotonicity']
    if (not reversal['detected'] or reversal['valley_c'] != 24 or reversal['peak_c'] != 30
            or reversal['excursion_pct'] is None or reversal['excursion_pct'] <= 2 or not reversal['ion_25_below_27']):
        errors.append('pfet_thkox: expected the near-nominal Ion reversal')
    comparison = report['hvt_core_drift_comparison']
    if not comparison['nfet_thkox_high_t_vth_sign_reversal']:
        errors.append('nfet_thkox: expected a positive 100 to 125 C threshold slope')
    return errors


def run_diagnostics(*, out):
    """Sweep shipped tt bindings and report the necessary diagnostic pre-screen without a baseline."""
    matrix = qualification.load_matrix()
    executable, version = qualification.pinned_ngspice()
    libraries, audits, all_samples, gates = {}, {}, {}, {}
    with TemporaryDirectory(prefix='v21-temp-sweep-') as scratch:
        for device, declaration in matrix['devices'].items():
            library = qualification.library_sources(
                qualification.ROOT, device, 'tt', declaration['libraries']['tt'])[0]
            libraries[device] = dict(path=library.relative_to(qualification.ROOT).as_posix(),
                                     sha256=sha256(library.read_bytes()).hexdigest())
            supply = declaration['nominal_v']
            signed_supply = -supply if device.startswith('p') else supply
            length = 180 if device.endswith('_thkox') else 50
            audits[device] = audit_model_temperature_params(library, declaration['spice_model'], length_nm=length)
            temperatures = set(REQUIRED_TEMPERATURES)
            if device == 'pfet_thkox':
                temperatures.update(COLLAPSE_TEMPERATURES, ION_TEMPERATURES)
            rows = {}
            for temperature in sorted(temperatures):
                case = Path(scratch) / f'{device}_{temperature}c'
                deck = qualification.make_deck(device, declaration, library, temperature, signed_supply, length)
                rows[temperature] = qualification.measure(executable, case, deck, signed_supply, length)
            all_samples[device] = rows
            gates[device] = evaluate_requalification_gate(device, audits[device], rows, supply_v=supply)

    pfet = all_samples['pfet_thkox']
    report = dict(tool_versions={'ngspice': version}, corner='tt', width_nm=1000,
                  gate_role=GATE_ROLE, provisional_thresholds_pending_spec=True, nominal_anchor_checked=False,
                  probe_count=sum(map(len, all_samples.values())), probe_libraries=libraries, param_audits=audits,
                  pfet_thkox_collapse=collapse_summary(pfet, audits['pfet_thkox'],
                                                      matrix['devices']['pfet_thkox']['nominal_v']),
                  pfet_thkox_nonmonotonicity=ion_reversal_summary(pfet),
                  hvt_core_drift_comparison=drift_comparison(all_samples), requalification_gates=gates)
    report['errors'] = diagnostic_errors(report, all_samples)
    report['status'] = 'fail' if report['errors'] else 'pass'
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.v21-temp-report-', dir=out) as stage:
        staged = Path(stage) / 'report.json'
        write_json(staged, report)
        staged.replace(out / staged.name)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path, help='output directory for report.json')
    args = parser.parse_args(argv)
    try:
        report = run_diagnostics(out=args.out)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f'Could not complete the temperature diagnostic: {exc}', file=sys.stderr)
        return 1
    for error in report['errors']:
        print(error, file=sys.stderr)
    print(f"{report['status']}: {args.out / 'report.json'}")
    return int(report['status'] != 'pass')


if __name__ == '__main__':
    raise SystemExit(main())
