# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fit-only objectives, deterministic starts and unscored diagnostic probes."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import gzip
from hashlib import sha256
import os
from dataclasses import replace
from decimal import Decimal
import json
import math
from time import monotonic

from . import bench, inputs

from checks.models.thkox import ac_criteria

LENGTHS = (180, 1800)
STAGE_LENGTH = dict(S=180, L=1800)
EPSILON_0 = 8.8541878128e-12
CONTINUITY_LIMIT = 1e-4


def read_json(name):
    return json.loads((inputs.ROOT / name).read_bytes(), parse_float=Decimal)


def method():
    # The checked-in YAML document uses JSON syntax below its licence header.
    content = (inputs.ROOT / inputs.METHOD).read_text()
    return json.loads('\n'.join(line for line in content.splitlines() if not line.startswith('#')))


def points(polarity, rows):
    declaration = read_json('devices/thkox/ac_range.json')
    sign = 1 if polarity == 'n' else -1
    contract = read_json(declaration['devices'][polarity + 'fet_thkox']['contract'])
    load = declaration['drain_load']
    fixture = bench.Load(*(float(load[name]) for name in ('resistance_ohm', 'capacitance_F', 'return_DC_V')))
    upper = declaration['gate_window']['end_abs_VGB_V']
    rail = contract['bench']['source_and_body_V']
    return {key: bench.Point(key[1], row['N'], sign, rail, sign * upper - key[1].VSB_V, fixture)
            for key, row in rows.items()}


def bias_key(point):
    key = point.comparison_key
    return key.L_nm, key.VDS_V, key.VSB_V, point.unit_uA


def reverse(point):
    key = point.comparison_key
    return abs(key.VDS_V + key.VSB_V)


def inventory(rows, dc, by_key):
    center = [point for point in by_key.values() if point.comparison_key.frequency_Hz == bench.CENTER]
    return dict(fit_rows=len(rows), center_rows=len(center), unique_decks=len({bias_key(p) for p in center}),
                reverse_biases_V=sorted({float(reverse(p)) for p in center}),
                dc_rows=[row['id'] for row in dc])


def length_pair(short, long):
    if short == long:
        return short, 0.0
    return (10 * long - short) / 9, 0.2 * (short - long)


def starting_value(name, defaults):
    if name in ('density_scale', 'grading_scale'):
        return 1.0
    return defaults['cgso' if name == 'cgso_cgdo' else name.split('_')[0]]


def stage_coordinates(stage, config, *, tier_two=False):
    coordinates = dict(config['stages'][stage]['coordinates'])
    if tier_two:
        coordinates.update((name, spec) for name, spec in config['tier_two']['coordinates'].items()
                           if spec['stage'] == stage)
    return coordinates


def parameter_value(default, kind, coordinate):
    return {'absolute': lambda: coordinate, 'offset': lambda: default + coordinate,
            'ratio': lambda: default * coordinate, 'log2': lambda: default * 2**coordinate}[kind]()


def band_residual(observed, target, lo, hi):
    # Both frozen edges must normalize to exactly one after float rounding.
    width = hi - target if observed >= target else target - lo
    return (observed - target) / width


def stage_start(stage, config, defaults, index, *, tier_two=False):
    values = {}
    for name, spec in stage_coordinates(stage, config, tier_two=tier_two).items():
        default = starting_value(name, defaults)
        kind = spec['kind']
        origin = {'absolute': default, 'offset': 0, 'ratio': 1, 'log2': 0}[kind]
        offset = spec['start_offsets'][index - 1] if index else 0
        coordinate = origin + offset
        lo, hi = spec['bounds']
        if not lo <= coordinate <= hi:
            raise ValueError(f'{stage} start {index} exceeds the bound for {name}')
        values[name] = parameter_value(default, kind, coordinate)
    return values


def model(oxide, defaults, capmod, vector):
    parameters = dict(bench.FIXED, **oxide, capmod=capmod)
    for pairs, scale in ((bench.DENSITIES, 'density_scale'), (bench.GRADINGS, 'grading_scale'),
                         (bench.POTENTIALS, None)):
        for source, drain in pairs:
            if defaults[source] != defaults[drain]:
                raise ValueError('BSIM4 source and drain junction defaults differ')
            parameters[source] = parameters[drain] = defaults[source] * vector.get(scale, 1)
    for name in ('nfactor', 'k1'):
        parameters[name] = vector.get(name, defaults[name])
    parameters['cgso'] = parameters['cgdo'] = vector.get('cgso_cgdo', defaults['cgso'])
    for name in bench.BINNED:
        pair = [vector.get(f'{name}_{length}', defaults[name]) for length in LENGTHS]
        base, term = length_pair(*pair)
        if name in ('pdiblc2', 'eta0') and min(pair) == 0 < max(pair):
            # Reconstructing a zero endpoint subtracts two nearly equal
            # terms. Keep that endpoint nonnegative after BSIM4 evaluates it.
            base += 4 * math.ulp(max(pair))
        parameters[name], parameters['l' + name] = base, term
    return parameters


def diagnostic_point(point, *, length=None, width=None, drain=None, body=None):
    key = point.comparison_key
    fields = dict(L_nm=length, W_nm=width, VDS_V=drain, VSB_V=body, frequency_Hz=bench.CENTER)
    return replace(point, comparison_key=key._replace(**{k: v for k, v in fields.items() if v is not None}))


def threshold_continuity(sim, polarity, defaults, parameters, point):
    """Measure each threshold coordinate on both sides of the explicit start."""
    results = []
    oxide = {name: parameters[name] for name in ('toxe', 'epsrox')}
    baseline = {name: parameters[name] for name in (*bench.FIXED, 'toxe', 'epsrox', 'capmod', 'k1')}
    baseline.update(vth0=defaults['vth0'], lvth0=0)
    for length in LENGTHS:
        probe = diagnostic_point(point, length=length, drain=Decimal('0.9') * point.sign, body=Decimal(0))
        gate = point.sign * 1.2
        assembled = bench.measure_ac(sim, polarity, parameters, probe, bench.FREQUENCIES, gate=gate)
        expected = bench.measure_ac(sim, polarity, baseline, probe, bench.FREQUENCIES, gate=gate)
        if assembled != expected:
            raise bench.MeasurementError(f'assembled defaults change the explicit BSIM4 response at {length} nm')

        changes = {'ID_A': 0}
        for ratio in (1 - 1e-6, 1 + 1e-6):
            card = model(oxide, defaults, parameters['capmod'], {f'vth0_{length}': defaults['vth0'] * ratio})
            reading = bench.measure_ac(sim, polarity, card, probe, bench.FREQUENCIES, gate=gate)
            current = expected['ID_A']
            changes['ID_A'] = max(changes['ID_A'], abs(reading['ID_A'] - current) / max(abs(current), 1e-12))
            for f in bench.FREQUENCIES:
                for name, value in expected['values'][f].items():
                    floor = 1e-12 if name in ('gm', 'gds') else 1e-23
                    change = abs(reading['values'][f][name] - value) / max(abs(value), floor)
                    changes[name] = max(changes.get(name, 0), change)
        if not all(0 <= change <= CONTINUITY_LIMIT for change in changes.values()):
            raise bench.MeasurementError(f'vth0 response is discontinuous at the default for {length} nm')
        results.append(dict(length_nm=length, max_relative_changes=changes))
    return results


def identities(sim, polarity, defaults, parameters, point):
    junction = []
    drain = Decimal('0.9') * point.sign
    extension = ac_criteria.DRAIN_EXTENSION_M
    cleared = dict(parameters, **dict.fromkeys((name for pair in bench.DENSITIES for name in pair), 0))
    for width in (1000, 1250):
        p = diagnostic_point(point, width=width, drain=drain, body=Decimal(0))
        w = width * 1e-9
        zero = bench.measure_off(sim, polarity, cleared, p, (bench.CENTER,))[bench.CENTER]
        for pair, grading, potential, geometry in zip(
                bench.DENSITIES, bench.GRADINGS, bench.POTENTIALS, (extension*w, w+2*extension, w), strict=True):
            name = pair[1]
            card = dict(cleared, **dict.fromkeys(pair, defaults[name]))
            expected = defaults[name] * geometry * (1 + float(reverse(p)) / defaults[potential[1]])**(-defaults[grading[1]])
            total = bench.measure_off(sim, polarity, card, p, (bench.CENTER,))[bench.CENTER]
            component = total - zero
            error = abs(total / expected - 1)
            if error > 1e-6:
                raise bench.MeasurementError(f'junction identity differs for {name} at W={width} nm')
            junction.append(dict(width_nm=width, parameter=name, observed_F=component, expected_F=expected,
                                 total_F=total, zero_density_F=zero, relative_error=error))
        # Only the isolated sidewall capacitance distinguishes these perimeters.
        pair = bench.DENSITIES[1]
        sidewall = dict(cleared, **dict.fromkeys(pair, defaults[pair[1]]))
        correct = junction[-2]['expected_F']
        for label, permod, perimeter in (('sidewall_only', 1, w+2*extension),
                                          ('gate_edge_with_permod_zero', 0, 2*w+2*extension),
                                          ('zero_perimeter', 1, 0)):
            value = bench.measure_off(sim, polarity, dict(sidewall, permod=permod), p, (bench.CENTER,),
                                      overrides={'pd': perimeter})[bench.CENTER] - zero
            relative_error = abs(value / correct - 1)
            if relative_error <= 1e-6:
                raise bench.MeasurementError(f'wrong junction perimeter escaped: {label}')
            junction.append(dict(width_nm=width, control=label, relative_error=relative_error))

    pairs = {name: (defaults[name] * 0.9, defaults[name] * 1.1) for name in bench.BINNED}
    combined = dict(parameters)
    for name, pair in pairs.items():
        combined[name], combined['l' + name] = length_pair(*pair)
    lengths = []
    for index, length in enumerate(LENGTHS):
        separate = dict(parameters)
        for name, pair in pairs.items():
            separate[name], separate['l' + name] = pair[index], 0
        p = diagnostic_point(point, length=length, drain=drain, body=Decimal(0))
        a = bench.measure_ac(sim, polarity, combined, p, bench.FREQUENCIES, gate=p.sign * 1.0)
        b = bench.measure_ac(sim, polarity, separate, p, bench.FREQUENCIES, gate=p.sign * 1.0)
        differences = {}
        for frequency in bench.FREQUENCIES:
            for name in a['values'][frequency]:
                x, y = (reading['values'][frequency][name] for reading in (a, b))
                tolerance = 1e-12 * max(abs(y), ac_criteria.OBSERVABLES.get(name, ac_criteria.OBSERVABLES['Cdb']).floor)
                error = abs(x - y)
                differences[name] = max(differences.get(name, 0), error)
                if error > tolerance:
                    raise bench.MeasurementError(f'length-pair identity differs for {length} nm {name}')
        lengths.append(dict(length_nm=length, maximum_absolute_differences=differences))
    continuity = threshold_continuity(sim, polarity, defaults, parameters, point)

    first = diagnostic_point(point, drain=drain, body=Decimal(0))
    controls = {}
    warning = dict(parameters)
    del warning['k2']
    for label, card, expected in (
            ('unknown_parameter', dict(parameters, invalid_parameter_name=1), 'unrecognized parameter'),
            ('bsim4_warning', warning, 'warning:')):
        lines = bench.ac_circuit(polarity, card, first, point.sign * 1.0)
        try:
            sim.run(bench.finish(lines + ['op']), label)
        except bench.MeasurementError as exc:
            if expected not in str(exc).lower():
                raise
            controls[label] = str(exc)
        else:
            raise bench.MeasurementError(f'BSIM4 control escaped: {label}')
    return dict(junction=junction, length_pair=lengths, defaults_identity=True,
                threshold_continuity=continuity, simulator_controls=controls)


def charge_sweep(sim, polarity, parameters, point):
    results = []
    p = diagnostic_point(point, body=Decimal(0))
    for length in LENGTHS:
        cox_wl = EPSILON_0 * parameters['epsrox'] / parameters['toxe'] * float(p.comparison_key.W_nm) * length * 1e-18
        for gate in (0.4, 0.9, 1.4):
            for factor in (0.25, 1, 4):
                card = dict(parameters, clc=parameters['clc'] * factor, cgso=0, cgdo=0)
                sweep = []
                for step in range(19):
                    trial = diagnostic_point(p, length=length, drain=Decimal(step * p.sign) / 10)
                    reading = bench.measure_ac(sim, polarity, card, trial, (bench.CENTER,), gate=p.sign * gate)
                    values = reading['values'][bench.CENTER]
                    sweep.append(dict(VDS_V=step / 10, VDSAT_V=reading['VDSAT_V'],
                                      Cgd_over_CoxWL=values['Cgd'] / cox_wl, Cgs_F=values['Cgs'],
                                      delta_BD_over_CoxWL=(values['on_Cdb'] - values['Cdb']) / cox_wl))
                tail = [sample for sample in sweep if sample['VDS_V'] >= sample['VDSAT_V']]
                results.append(dict(length_nm=length, abs_VGS_V=gate, clc_factor=factor, sweep=sweep,
                                    saturation_crossing_V=tail[0]['VDS_V'] if tail else None,
                                    tail_max_Cgd_over_CoxWL=max((abs(x['Cgd_over_CoxWL']) for x in tail), default=None),
                                    tail_max_delta_BD_over_CoxWL=max((abs(x['delta_BD_over_CoxWL']) for x in tail), default=None)))
    return results


class Objective:
    def __init__(self, sim, polarity, oxide, defaults, capmod, by_key, rows, dc, config):
        self.sim, self.polarity, self.oxide, self.defaults, self.capmod = sim, polarity, oxide, defaults, capmod
        self.rows, self.dc = rows, dc
        self.points = by_key
        self.center = [point for point in by_key.values() if point.comparison_key.frequency_Hz == bench.CENTER]
        self.rail = self.center[0].body_V
        self.config = config['objective']

    def evaluate(self, vector, stage, frequencies):
        began = monotonic()
        calls = self.sim.invocations
        card = model(self.oxide, self.defaults, self.capmod, vector)
        try:
            result = self._measure(card, stage, frequencies)
        except bench.SimulatorRefusal as exc:
            loss = self.config['refusal_loss']
            result = dict(refusal=inputs.diagnostic(exc), passed=False, meets_optimizer_goal=False,
                          loss=loss, max_abs_residual=loss, row_pass=[], failed_rows=0,
                          failed_DC_rows=[], dc={}, observations=[], cache_hits=0, unique_biases=0,
                          unreachable=0, unique_reverse_biases=None)
        return dict(result, stage=stage, frequencies_Hz=frequencies, vector=vector, capmod=self.capmod,
                    seconds=monotonic()-began, simulator_calls=self.sim.invocations-calls)

    def _measure(self, card, stage, frequencies):
        groups, failed, observations = defaultdict(list), set(), []
        row_pass = {}
        bracket_cache, bias_cache = {}, {}
        reuse = unreachable = 0
        settings = self.config
        missing_ac_penalty = settings['missing_ac_residual']
        missing_dc_penalty = settings['missing_dc_residual']
        unique = {}
        for point in self.center:
            unique.setdefault(reverse(point), point)
        candidates = unique.values() if stage == 'J' else self.center
        for point in candidates:
            key = point.comparison_key
            if stage in STAGE_LENGTH and key.L_nm != STAGE_LENGTH[stage]:
                continue
            bkey = bias_key(point)
            # All off-state geometry here shares W, and the same reverse bias
            # may be encountered on different instances during a J evaluation.
            if stage == 'J':
                value = bench.measure_off(self.sim, self.polarity, card, point, frequencies)
                reading = dict(values={f: {'Cdb': value[f]} for f in frequencies})
                status = None
            else:
                if bkey in bias_cache:
                    reuse += 1
                else:
                    if bkey[:3] not in bracket_cache:
                        bracket_cache[bkey[:3]] = bench.endpoints(self.sim, self.polarity, card, point)
                    low, high = bracket_cache[bkey[:3]]
                    target = float(point.unit_uA) * 1e-6
                    headroom = (high * point.sign - target) / target
                    reach = max(0, 1 - headroom / settings['headroom_fraction'])
                    try:
                        reading = bench.measure_ac(self.sim, self.polarity, card, point, frequencies,
                                                   bracket=(low, high))
                    except bench.Unreachable:
                        unreachable += 1
                        reached = False
                        # A strict bracket can also miss at the low endpoint.
                        shortfall = (low * point.sign - target) / target
                        reach = max(math.nextafter(1.0, math.inf), reach,
                                    1 + shortfall / settings['headroom_fraction'])
                        off = bench.measure_off(self.sim, self.polarity, card, point, frequencies)
                        reading = dict(values={f: {'Cdb': off[f]} for f in frequencies})
                    else:
                        reached = True
                    status = dict(low_A=low, high_A=high, headroom=headroom, reach=reach, reached=reached)
                    bias_cache[bkey] = reading, status
                reading, status = bias_cache[bkey]
            if status is not None:
                groups['reach'].append(status['reach'])
            per_frequency, targets_all = {}, {}
            for f in frequencies:
                comparison = bench.point_at(point, f).comparison_key
                row = self.rows[25, comparison]
                observed = {name: value * point.N for name, value in reading['values'][f].items()}
                targets_all[f] = row['targets']
                per_frequency[f] = observed
                residuals = {}
                names = ('Cdb',) if stage == 'J' else ac_criteria.OBSERVABLES
                for name in names:
                    if status is not None and not status['reached'] and name != 'Cdb':
                        residuals[name] = missing_ac_penalty
                        continue
                    target = float(row['targets'][name])
                    lo, hi = ac_criteria.band(name, target)
                    residuals[name] = band_residual(observed[name], target, lo, hi)
                if stage != 'J' and row['regime'] == 'saturation':
                    target = float(row['targets']['Cdb'])
                    width = max(ac_criteria.CDB_SATURATION_RELATIVE * abs(target), ac_criteria.OBSERVABLES['Cdb'].floor)
                    residuals['saturation_Cdb_difference'] = (
                        (observed['on_Cdb'] - observed['Cdb']) / width if status['reached'] else missing_ac_penalty)
                for name, value in residuals.items():
                    groups[name].append(value)
                passed = all(abs(r) <= settings['acceptance_max_absolute_residual'] for r in residuals.values())
                if stage != 'J':
                    passed = passed and status['reached'] and ac_criteria.cdb_accepted(
                        row, off_B_from_D=observed['Cdb'], on_B_from_D=observed['on_Cdb']) and all(
                        ac_criteria.accepts(name, float(row['targets'][name]), observed[name])
                        for name in ac_criteria.OBSERVABLES)
                row_pass[tuple(map(str, (25, *comparison)))] = passed
                if not passed:
                    failed.add(tuple(map(str, (25, *comparison))))
            if len(frequencies) > 1:
                for name in (n for n in ac_criteria.OBSERVABLES if n in next(iter(per_frequency.values()))):
                    values = {f: per_frequency[f][name] for f in frequencies}
                    if not ac_criteria.frequency_consistent(name, float(targets_all[bench.CENTER][name]), values):
                        raise bench.MeasurementError(f'{name} changes across the three discrete frequencies')
            observations.append(dict(key=list(map(str, key)), N=point.N, bias=status, unit=reading,
                                     scaled=per_frequency))
        dc_results, failed_dc = {}, []
        if stage != 'J':
            all_dc = bench.measure_dc(self.sim, self.polarity, self.rail, card, self.dc)
            for row in self.dc[1:]:
                name = row['id']
                if stage in STAGE_LENGTH and row['condition']['L_nm'] != [STAGE_LENGTH[stage]]:
                    continue
                lo, hi = (float(row['tolerance'][k]) for k in ('min', 'max'))
                value = dc_results[name] = all_dc[name]
                groups['DC'].append(
                    band_residual(value, float(row['value']), lo, hi) if value is not None else missing_dc_penalty)
                if value is None or not lo <= value <= hi:
                    failed_dc.append(name)
        maximum = max(abs(r) for values in groups.values() for r in values)
        loss = sum(sum(r*r for r in values) / len(values) + settings['penalty_weight'] *
                   max(0, max(map(abs, values)) - settings['penalty_knee'])
                   for values in groups.values()) / len(groups)
        passed = not (failed or failed_dc) and maximum <= settings['acceptance_max_absolute_residual']
        return dict(signed_residuals=dict(groups), cache_hits=reuse, unique_biases=len(bias_cache), unreachable=unreachable,
                    row_pass=[dict(key=key, passed=value) for key, value in row_pass.items()],
                    unique_reverse_biases=len(unique) if stage == 'J' else None,
                    dc=dc_results, failed_rows=len(failed), failed_DC_rows=failed_dc,
                    max_abs_residual=maximum, loss=loss, observations=observations,
                    passed=passed, meets_optimizer_goal=passed and maximum <= settings['goal_max_absolute_residual'])


def frequency_agreement(inner, full):
    for result in (inner, full):
        if 'refusal' in result:
            raise bench.MeasurementError(result['refusal'])

    def center_checks(result):
        return {tuple(row['key'][:-1]): row['passed'] for row in result['row_pass']
                if row['key'][-1] == str(bench.CENTER)}

    expected = center_checks(inner)
    if expected != center_checks(full) or inner['dc'] != full['dc']:
        raise bench.MeasurementError('center-frequency objective disagrees with the three-frequency result')
    if any(row['passed'] != expected.get(tuple(row['key'][:-1])) for row in full['row_pass']):
        raise bench.MeasurementError('one-frequency and three-frequency band outcomes disagree')
    for name in ('max_abs_residual', 'loss'):
        if not math.isclose(inner[name], full[name], rel_tol=1e-9, abs_tol=1e-12):
            raise bench.MeasurementError(f'one-frequency and three-frequency {name} disagree')


def rank(result):
    failures = result['failed_rows'] + len(result.get('failed_DC_rows', ()))
    return ('refusal' in result, failures, result['max_abs_residual'], result['loss'], result['capmod'], result['start'])


def verify_smoke_candidate(objective, inner, stage):
    full = objective.evaluate(inner['vector'], stage, bench.FREQUENCIES)
    if 'refusal' not in inner and 'refusal' not in full:
        frequency_agreement(inner, full)
    elif 'refusal' not in full:
        full.update(refusal=inner['refusal'], loss=inner['loss'], max_abs_residual=inner['max_abs_residual'],
                    passed=False, meets_optimizer_goal=False)
    return full


def smoke(objectives, config, cap):
    if not 2 <= cap <= 3:
        raise ValueError('smoke evaluation cap must be 2 or 3 per start and stage')
    candidates, finals = [], []
    for objective in objectives:
        frozen = {}
        for stage in config['stages']:
            contenders = []
            for index in range(3):
                vector = dict(frozen, **stage_start(stage, config, objective.defaults, index))
                inner = objective.evaluate(vector, stage, (bench.CENTER,))
                inner_seconds = [inner['seconds']]
                inner_refusals = [inner['refusal']] if 'refusal' in inner else []
                if cap == 3:
                    neighbor = stage_start(stage, config, objective.defaults, 0 if index else 1)
                    trial = dict(frozen, **{name: (vector[name] + value) / 2 for name, value in neighbor.items()})
                    alternative = objective.evaluate(trial, stage, (bench.CENTER,))
                    inner_seconds.append(alternative['seconds'])
                    if 'refusal' in alternative:
                        inner_refusals.append(alternative['refusal'])
                    inner = min((inner, alternative), key=lambda row: rank(dict(row, start=index)))
                full = verify_smoke_candidate(objective, inner, stage)
                full.update(start=index, evaluation_count=cap, inner_seconds=inner['seconds'],
                            inner_evaluation_seconds=inner_seconds,
                            inner_refusals=inner_refusals,
                            inner_cache_hits=inner['cache_hits'])
                contenders.append(full)
            selected = min(contenders, key=rank)
            if 'refusal' in selected:
                raise bench.SimulatorRefusal(f'no verified smoke contender in stage {stage}: {selected["refusal"]}')
            selected['selected_for_next_stage'] = True
            frozen = selected['vector']
            candidates.extend(contenders)
        inner = objective.evaluate(frozen, 'final', (bench.CENTER,))
        final = verify_smoke_candidate(objective, inner, 'final')
        finals.append(dict(final, start=selected['start'], evaluation_count=2, inner_seconds=inner['seconds']))
    return dict(evaluation_cap_per_start=cap, evaluations=cap*len(candidates)+2*len(finals), tier_two_used=False,
                stage_candidates=candidates, final_candidates=finals, best_smoke_candidate=min(finals, key=rank))


def sensitivities(objective, config):
    """Change one coordinate at the gate measured on the explicit baseline card."""
    results = []
    base_card = model(objective.oxide, objective.defaults, objective.capmod, {})
    bases, brackets = {}, {}
    for point in objective.center:
        key = bias_key(point)
        if key in bases:
            continue
        if key[:3] not in brackets:
            brackets[key[:3]] = bench.endpoints(objective.sim, objective.polarity, base_card, point)
        low, high = brackets[key[:3]]
        try:
            reading = bench.measure_ac(objective.sim, objective.polarity, base_card, point,
                                       (bench.CENTER,), bracket=(low, high))
        except bench.Unreachable:
            # Use the nearer endpoint for an unreached default. Keep the
            # applied terminal voltages fixed from baseline to perturbation.
            gate = 0 if point.sign * low * 1e6 >= point.unit_uA else point.gate_end_VGS_V
            reading = bench.measure_ac(objective.sim, objective.polarity, base_card, point,
                                       (bench.CENTER,), gate=float(gate))
            reached = False
        else:
            reached = True
        bases[key] = point, reading, reached

    candidates = [(name, STAGE_LENGTH.get(stage) if name.endswith(('_180', '_1800')) else None,
                   spec['kind'])
                  for stage in config['stages']
                  for name, spec in stage_coordinates(stage, config, tier_two=True).items()]
    floors = dict(gm=1e-12, gds=1e-12, Cgs=1e-23, Cgd=1e-23, Cdb=1e-23)
    for name, length, kind in candidates:
        default = starting_value(name, objective.defaults)
        if name == 'cgso_cgdo':
            changed = default + 1e-10
        elif default == 0:
            changed = 0.1
        else:
            changed = default * (2**0.25 if kind == 'log2' else 1.1)
        def perturb(condition):
            card = model(objective.oxide, objective.defaults, objective.capmod, {**condition, name: changed})
            baseline = model(objective.oxide, objective.defaults, objective.capmod, condition)
            deltas = []
            maximum = dict.fromkeys(floors, 0)
            for key, (point, base, reached) in bases.items():
                if length is not None and key[0] != length:
                    continue
                gate = base['VGS_V']
                if condition:
                    base = bench.measure_ac(objective.sim, objective.polarity, baseline, point,
                                            (bench.CENTER,), gate=gate)
                perturbed = bench.measure_ac(objective.sim, objective.polarity, card, point,
                                             (bench.CENTER,), gate=gate)
                diff = {n: perturbed['values'][bench.CENTER][n] - base['values'][bench.CENTER][n] for n in floors}
                for observable, value in diff.items():
                    maximum[observable] = max(maximum[observable], abs(value))
                deltas.append(dict(bias=list(map(str, key)), reached=reached, VGS_V=gate, delta=diff))
            return dict(maximum_absolute_delta=maximum, measurable=any(maximum[n] > floors[n] for n in floors),
                        points=deltas)

        result = dict(coordinate=name, default=default, perturbed=changed, **perturb({}))
        if name.startswith('a0_') and not result['measurable']:
            # a0 affects the bulk-charge factor through the body coefficient.
            result['conditional'] = dict(fixed={'k1': 0.1}, **perturb({'k1': 0.1}))
        results.append(result)
    return dict(measurement_floors=floors, coordinates=results)


METHOD_SHA256 = '46f5e8cf104818da4282f771ccc01218b0f66a1a22186a98f7792c26cb3c1bb7'
ALGORITHM = dict(name='bounded successive linear minimax', initial_radius=0.05,
                 largest_radius=0.18, smallest_radius=2e-6, difference=0.00015,
                 expansion=1.4, contraction=0.45, pvag_step=0.04,
                 backtracking=[1, 0.5, 0.25, 0.125, 0.0625],
                 simplex_epsilon=1e-10, simplex_pivots=200, cutting_planes=12)


def linear_minimax(residuals, columns, lower, upper):
    """Minimize the largest linearized absolute residual inside the step box.

    The origin is feasible. Solve in positive and negative step variables
    plus a nonnegative improvement in the current peak. Constraint generation
    keeps the simplex dictionaries small even for hundreds of bank readings.
    """
    rows = [(r, a) for r, *a in zip(residuals, *columns, strict=True) if any(abs(v) > 1e-12 for v in a)]
    n = len(columns)
    if not rows:
        return [0.] * n
    peak = max(abs(r) for r, _ in rows)
    cuts = {}
    for r, a in rows:
        if abs(r) == peak:
            sign = math.copysign(1, r)
            cuts[tuple(sign * x for x in a)] = peak - abs(r)
    best = [0.] * n
    best_peak = peak
    for _ in range(ALGORITHM['cutting_planes']):
        count = 2*n + 1
        tableau = []
        for j, bound in enumerate([*upper, *(-x for x in lower)]):
            row = [0.] * count
            row[j] = 1.
            tableau.append([*row, bound])
        for a, slack in cuts.items():
            tableau.append([*a, *(-x for x in a), 1., slack])
        basic = list(range(count, count + len(tableau)))
        nonbasic = list(range(count))
        tableau.append([0.] * (2*n) + [-1., 0.])
        eps = ALGORITHM['simplex_epsilon']
        for _ in range(ALGORITHM['simplex_pivots']):
            entering = [j for j, v in enumerate(tableau[-1][:-1]) if v < -eps]
            if not entering:
                break
            j = min(entering, key=nonbasic.__getitem__)
            ratios = [(max(0., row[-1]) / row[j], basic[i], i)
                      for i, row in enumerate(tableau[:-1]) if row[j] > eps]
            if not ratios:
                break
            _, _, i = min(ratios)
            pivot = tableau[i][j]
            tableau[i][j] = 1.
            line = tableau[i] = [v / pivot for v in tableau[i]]
            for k, row in enumerate(tableau):
                if k != i and row[j]:
                    multiplier, row[j] = row[j], 0.
                    tableau[k] = [v - multiplier*w for v, w in zip(row, line)]
            basic[i], nonbasic[j] = nonbasic[j], basic[i]
        x = dict(zip(basic, (row[-1] for row in tableau)))
        step = [max(lower[j], min(upper[j], x.get(j, 0.) - x.get(j+n, 0.))) for j in range(n)]
        errors = [(r + math.sumprod(a, step), r, a) for r, a in rows]
        worst = max(abs(e) for e, _, _ in errors)
        if worst < best_peak:
            best, best_peak = step, worst
        previous = len(cuts)
        for e, r, a in errors:
            if abs(e) >= worst - eps:
                sign = math.copysign(1., e)
                key = tuple(sign*v for v in a)
                cuts[key] = min(cuts.get(key, math.inf), peak - sign*r)
        if len(cuts) == previous:
            break
    return best


def search_start(objective, config, stage, tier, index, frozen, directory):
    """One deterministic start. The last evaluation always verifies its contender."""
    started = monotonic()
    directory.mkdir()
    sim = bench.Simulator(directory, objective.sim.executable)
    obj = Objective(sim, objective.polarity, objective.oxide, objective.defaults, objective.capmod,
                    objective.points, objective.rows, objective.dc, config)
    specs = stage_coordinates(stage, config, tier_two=tier == 2)
    limits = [spec['bounds'] for spec in specs.values()]
    cap = config['evaluation_caps'][stage]
    initial = stage_start(stage, config, obj.defaults, index, tier_two=tier == 2)
    origin = []
    for name, spec in specs.items():
        base = {'absolute': starting_value(name, obj.defaults), 'log2': 0., 'ratio': 1., 'offset': 0.}[spec['kind']]
        value = base + (spec['start_offsets'][index-1] if index else 0.)
        lo, hi = spec['bounds']
        origin.append((value-lo)/(hi-lo))

    def vector(x):
        result = dict(frozen)
        for (name, spec), u, u0 in zip(specs.items(), x, origin, strict=True):
            lo, hi = spec['bounds']
            result[name] = (initial[name] if u == u0 else
                            parameter_value(starting_value(name, obj.defaults), spec['kind'], lo + u*(hi-lo)))
        return result

    refusals = []
    count = 0
    with gzip.open(directory / 'evaluations.jsonl.gz', 'wt') as journal:
        def evaluate(x, frequencies=(bench.CENTER,)):
            nonlocal count
            count += 1
            result = obj.evaluate(vector(x), stage, frequencies)
            if 'refusal' in result:
                refusals.append(dict(evaluation=count, diagnostic=result['refusal']))
            data = {k: result[k] for k in ('vector', 'loss', 'max_abs_residual', 'seconds', 'frequencies_Hz',
                                           'signed_residuals', 'refusal') if k in result}
            print(json.dumps(dict(evaluation=count, **data), allow_nan=False), file=journal)
            return result

        x = origin.copy()
        best = evaluate(x)
        radius = ALGORITHM['initial_radius']

        def merit(result):
            return 'refusal' in result, result['max_abs_residual'], result['loss']

        while count < cap-1:
            base = best
            base_x = x.copy()
            slopes = []
            for j, name in enumerate(specs):
                if count == cap-1:
                    break
                h = min(ALGORITHM['difference'], radius / 4)
                if base_x[j] + h > 1.:
                    h = -h
                trial = base_x.copy()
                trial[j] += h
                sample = evaluate(trial)
                if merit(sample) < merit(best):
                    x, best = trial, sample
                if 'refusal' in base:
                    continue
                residual = [v for values in base['signed_residuals'].values() for v in values]
                if 'refusal' in sample:
                    slopes.append([0.] * len(residual))
                else:
                    measured = (v for group in base['signed_residuals'] for v in sample['signed_residuals'][group])
                    slopes.append([(v-r)/h for r, v in zip(residual, measured, strict=True)])
            if count == cap-1:
                break
            if 'refusal' in base:
                # Poll toward the declared read-back start, keeping every refusal.
                center = []
                for (name, spec), (lo, hi) in zip(specs.items(), limits):
                    start = {'absolute': starting_value(name, obj.defaults), 'offset': 0., 'ratio': 1., 'log2': 0.}
                    center.append((start[spec['kind']]-lo)/(hi-lo))
                x = [(u+v)/2 for u, v in zip(base_x, center)]
                best = evaluate(x)
                continue
            widths = [min(radius, ALGORITHM['pvag_step']/(hi-lo)) if name.startswith('pvag_') else radius
                      for name, (lo, hi) in zip(specs, limits)]
            step = linear_minimax(residual, slopes, [-min(w, u) for w, u in zip(widths, base_x)],
                                  [min(w, 1-u) for w, u in zip(widths, base_x)])
            for scale in ALGORITHM['backtracking']:
                trial = [max(0., min(1., u+scale*d)) for u, d in zip(base_x, step)]
                sample = evaluate(trial)
                if merit(sample) < merit(best):
                    x, best = trial, sample
                    break
                if count == cap-1:
                    break
            factor = ALGORITHM['expansion'] if merit(best) < merit(base) else ALGORITHM['contraction']
            radius = max(ALGORITHM['smallest_radius'], min(ALGORITHM['largest_radius'], radius * factor))
        full = evaluate(x, bench.FREQUENCIES)
        if 'refusal' not in best and 'refusal' not in full:
            frequency_agreement(best, full)
    assert count == cap
    full.update(start=index, tier=tier, initial_vector=dict(frozen, **initial), evaluation_count=count,
                stop_reason='evaluation cap', refusals=refusals, seconds=monotonic()-started,
                simulator_calls=sim.invocations)
    return full


def admissible(result):
    return (result['passed'] and not result.get('refusals') and 'refusal' not in result
            and result['max_abs_residual'] <= 1 and math.isfinite(result['loss'])
            and not result['failed_rows'] and not result['failed_DC_rows'])


def full_fit(objectives, config, output):
    if sha256((inputs.ROOT / inputs.METHOD).read_bytes()).hexdigest() != METHOD_SHA256:
        raise ValueError('full fit requires the frozen AC method')
    active = {obj.capmod: {} for obj in objectives}
    obj_by_mode = {obj.capmod: obj for obj in objectives}
    candidates, finals, selected = [], [], {}
    defaults_checks = {}
    for obj in objectives:
        inner = obj.evaluate({}, 'final', (bench.CENTER,))
        full = obj.evaluate({}, 'final', bench.FREQUENCIES)
        frequency_agreement(inner, full)
        defaults_checks[obj.capmod] = dict(evaluation_count=2, loss=full['loss'], maximum=full['max_abs_residual'])

    workers = max(1, min(4, int(os.environ.get('ZPDK45_JOBS', '1'))))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for stage in config['stages']:
            pending = list(active)
            advanced = {}
            for tier in ([1] if stage == 'J' else [1, 2]):
                jobs = [(m, i, pool.submit(search_start, obj_by_mode[m], config, stage, tier, i, active[m],
                                           output / f'{stage}-{tier}-{m}-{i}')) for m in pending for i in range(3)]
                for mode in pending.copy():
                    starts = [job.result() for m, _, job in jobs if m == mode]
                    winners = [r for r in starts if admissible(r)]
                    for r in starts:
                        label = f"{stage}-{tier}-{mode}-{r['start']}"
                        (output / label / 'contender.json').write_text(json.dumps(r, allow_nan=False))
                        candidates.append({k: v for k, v in r.items()
                                           if k not in ('observations', 'signed_residuals', 'row_pass')})
                    if winners:
                        winner = min(winners, key=rank)
                        advanced[mode] = winner['vector']
                        selected[stage, mode] = winner['start'], tier
                        pending.remove(mode)
            active = advanced
    for mode, frozen in active.items():
        obj = obj_by_mode[mode]
        inner = obj.evaluate(frozen, 'final', (bench.CENTER,))
        full = obj.evaluate(frozen, 'final', bench.FREQUENCIES)
        if 'refusal' not in inner and 'refusal' not in full:
            frequency_agreement(inner, full)
        full.update(start=selected['L', mode][0], evaluation_count=2,
                    refusals=[r['refusal'] for r in (inner, full) if 'refusal' in r])
        finals.append(full)
    choices = [r for r in finals if admissible(r)]
    chosen = min(choices, key=rank) if choices else None
    if chosen:
        obj = obj_by_mode[chosen['capmod']]
        vector_data = dict(polarity=obj.polarity, capmod=obj.capmod, vector=chosen['vector'],
                           parameters=model(obj.oxide, obj.defaults, obj.capmod, chosen['vector']))
        raw = (json.dumps(vector_data, allow_nan=False, sort_keys=True, indent=2)+'\n').encode()
        (output / 'chosen.json').write_bytes(raw)
        (output / 'chosen.sha256').write_text(sha256(raw).hexdigest()+'\n')
    return dict(algorithm=ALGORITHM, evaluation_caps=config['evaluation_caps'], verified_defaults=defaults_checks,
                selection_order=config['tie_break'], starts=candidates, final_candidates=finals,
                stage_selections={f'{s}-{m}': v for (s, m), v in selected.items()},
                chosen_sha256=sha256(raw).hexdigest() if chosen else None,
                evaluations=sum(r['evaluation_count'] for r in candidates) + 2*(len(finals)+len(objectives)))
