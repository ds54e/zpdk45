# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Validate the installed loaded DC range and stepped reverse source bias."""
from collections import defaultdict
from dataclasses import dataclass, field
import json
import math
import re
from stat import S_ISREG

from checks.common import ROOT
from checks.models.thkox import bench, criteria
from checks.models.thkox import loaded_bench as fixture

DECLARATION = 'devices/thkox/loaded_range.json'
DECLARATION_LABEL = f'build/pdk/{DECLARATION}'
DECLARATION_MISMATCH = f'Installed kit file differs from source: {DECLARATION_LABEL}'
LOADED_VSB_REACH_V = {'n': 0.509, 'p': -0.501}
LOADED_VSB_REACH_AC13_V = {'n': 0.582, 'p': -0.542}
KCL_ABS_A = 1e-9
KCL_REL = 1e-4
LEAKAGE_LIMIT_A = 1e-9
LEAKAGE_SIGN_FLOOR_A = 1e-15
LATCH_LOW_V = 0.18
LATCH_HIGH_V = 1.62
OP = [('op', ['op'], 1)]
PADS = ('plus', 'minus')


def stage_range(kit, work):
    """Verify the installed range against the checkout and stage the checked bytes."""
    missing = f'Missing installed kit file: {DECLARATION_LABEL}'
    try:
        kit = kit.resolve(strict=True)
        resolved = (kit / DECLARATION).resolve(strict=True)
        if not resolved.is_relative_to(kit):
            raise AssertionError(f'Installed kit file resolves outside kit: {DECLARATION_LABEL}')
        if not S_ISREG(resolved.stat().st_mode):
            raise AssertionError(missing)
        data = resolved.read_bytes()
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise AssertionError(missing) from exc
    except (OSError, RuntimeError) as exc:
        raise AssertionError(f'Cannot read installed kit file: {DECLARATION_LABEL}') from exc
    try:
        expected = (ROOT / DECLARATION).read_bytes()
    except OSError as exc:
        raise AssertionError(f'Cannot read source view for installed kit file: {DECLARATION_LABEL}') from exc
    if data != expected:
        raise AssertionError(DECLARATION_MISMATCH)

    staged = work / DECLARATION
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(data)
    return staged


def read_range(path, contracts):
    try:
        doc = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f'cannot read loaded range declaration {path}: {exc}') from exc
    if not isinstance(doc, dict):
        raise ValueError('loaded range declaration must be a JSON object')
    version = doc.get('schema_version')
    if type(version) is not int or version != 1 or doc.get('mode') != 'loaded settled DC':
        raise ValueError('expected the loaded settled DC declaration')
    devices = doc.get('devices')
    if not isinstance(devices, dict) or devices.keys() != {c['name'] for c in contracts.values()}:
        raise ValueError('loaded range must cover both installed devices')
    for contract in contracts.values():
        name = contract['name']
        bounds = devices[name]
        if not isinstance(bounds, dict) or bounds.keys() != {'VSB_V', 'VGB_V', 'VDB_V'}:
            raise ValueError(f'{name}: incomplete or unknown loaded voltage limits')
        sign = fixture.sign(contract)
        rail_span = criteria.number(contract['bench']['supply_V'])
        for key, interval in bounds.items():
            if not isinstance(interval, list) or len(interval) != 2:
                raise ValueError(f'{name}: expected two bounds for {key}')
            try:
                lo, hi = map(criteria.number, interval)
            except ValueError as exc:
                raise ValueError(f'{name}: invalid {key} bounds: {exc}') from exc
            inner, outer = (lo, hi) if sign == 1 else (-hi, -lo)
            if not inner == 0 < outer <= rail_span:
                raise ValueError(f'{name}: invalid signed {key} interval')
        fixture.reverse_axis(bounds)
    return doc


def shortened_range_control(work, staged, pmos):
    original = staged.read_bytes()
    bounds = json.loads(original)['devices'][pmos['name']]
    shortened = fixture.reverse_axis(bounds)[-2]
    if shortened == criteria.number(bounds['VSB_V'][0]):
        raise AssertionError('shortened range: pMOS lower endpoint did not change')
    # Keep all bytes outside the first VSB_V token in the pMOS object.
    device = re.escape(pmos['name'].encode())
    lower_endpoint = rb'("' + device + rb'"\s*:\s*\{[^{}]*?"VSB_V"\s*:\s*\[\s*)[^,\s]+(?=\s*,)'
    changed, replacements = re.subn(lower_endpoint, lambda match: match[1] + str(shortened).encode(), original)
    if replacements != 1:
        raise AssertionError(f'shortened range: expected one pMOS lower endpoint, found {replacements}')
    kit = work / 'shortened-range'
    path = kit / DECLARATION
    path.parent.mkdir(parents=True)
    path.write_bytes(changed)

    try:
        stage_range(kit, work / 'verified')
    except AssertionError as exc:
        if str(exc) != DECLARATION_MISMATCH:
            raise
        return str(exc)
    raise AssertionError(f'shortened range: expected {DECLARATION_MISMATCH}')


@dataclass
class Audit:
    disabled: str = ''
    failures: list = field(default_factory=list)

    def require(self, rule, passed, state, device, measured, residual):
        if not passed and rule != self.disabled:
            self.failures.append(dict(rule=rule, state=state, device=device,
                                      measured=measured, residual=residual))
        return passed


def v(point, node):
    return point[f'v({node})']


def i(point, branch):
    return point[f'i({branch})']


def difference(a, b):
    # Like the frozen DC reader, discard sub-picovolt stepper roundoff.
    return round(a - b, 12)


def ammeters(group, point):
    return {f'I{pin.upper()}_A': i(point, meter) / group.count for pin, meter in group.meters.items()}


def kcl(currents):
    largest = max(map(abs, currents))
    return dict(residual_A=math.fsum(currents), largest_branch_A=largest,
                limit_A=KCL_ABS_A + KCL_REL * largest)


def check_kcl(audit, rule, state, device, currents):
    result = kcl(currents)
    audit.require(rule, abs(result['residual_A']) <= result['limit_A'], state, device,
                  result, abs(result['residual_A']) - result['limit_A'])
    return result


def condition_checks(circuit, point, state, audit, settings):
    observed = {'supply_V': v(point, 'raw'), 'temperature_C': v(point, 'celsius')}
    residual = {k: difference(value, settings[k]) for k, value in observed.items()}
    audit.require('nominal_conditions', not any(residual.values()), state, 'fixture', observed, residual)
    currents = defaultdict(list)
    for branch, (start, end) in circuit.branches.items():
        amps = i(point, branch)
        currents[start].append(amps)
        if end is not None:
            currents[end].append(-amps)
    node_kcl = {node: check_kcl(audit, 'node_kcl', state, node, branches)
                for node, branches in currents.items()}
    return dict(observed, node_kcl=node_kcl)


def device_readings(group, point):
    pins = ('D', 'G', 'S', 'B')
    terminals = dict(zip(pins, (v(point, node) for node in group.pins.values()), strict=True))
    return dict(device=group.name, model=group.contract['name'], W_nm=group.width, L_nm=group.length,
                count=group.count, NF=1, M=1, terminal_V=terminals,
                nets=dict(zip(pins, group.nets, strict=True)), per_unit_A=ammeters(group, point))


def device_checks(group, readings, state, audit, bounds, drive_row):
    contract = group.contract
    sign = fixture.sign(contract)
    bias = contract['bench']
    d, g, s, b = (readings['terminal_V'][pin] for pin in 'DGSB')
    gs, gd, ds, sb, gb, db = (difference(a, z) for a, z in
                              [(g, s), (g, d), (d, s), (s, b), (g, b), (d, b)])
    voltages = dict(VGS_V=gs, VGD_V=gd, VDS_V=ds, VSB_V=sb, VGB_V=gb, VDB_V=db)
    amps = readings['per_unit_A']
    name = group.name

    body_error = difference(b, bias['source_and_body_V'])
    audit.require('body_rail', readings['nets']['B'] == fixture.body_rail(contract) and body_error == 0,
                  state, name, dict(voltages, body_V=b, body_net=readings['nets']['B']), body_error)
    forward = max(-sign * sb, -sign * db)
    audit.require('junction', forward <= 0, state, name, voltages, forward)
    reverse_limit = max(map(abs, bounds['VSB_V']))
    audit.require('reverse_source', sign * sb <= reverse_limit, state, name, voltages,
                  sign * sb - reverse_limit)

    # The junction check owns the forward side of the VDB interval. VGS can
    # extend toward -VSB by moving the gate to the body rail.
    gs_limit = max(map(abs, bias['VGS_V']))
    gs_extensions = sorted((-sb, sign * gs_limit))
    intervals = dict(VGB_V=bounds['VGB_V'], VDS_V=bias['VDS_V'], VGD_V=bias['VGD_V'],
                     VGS_V=gs_extensions)
    box_excess = {key: max(lo - voltages[key], voltages[key] - hi) for key, (lo, hi) in intervals.items()}
    box_excess['VDB_V'] = sign * db - max(map(abs, bounds['VDB_V']))
    for key, excess in box_excess.items():
        if excess > 0:
            audit.require('voltage_box', False, state, name, dict(voltages, limit=key), excess)

    drain, body = amps['ID_A'], amps['IB_A']
    audit.require('drive_polarity', sign * drain >= 0, state, name,
                  dict(voltages, ID_A=drain), -sign * drain)
    full = drive_row['condition']
    tolerance = drive_row['tolerance']
    lo, hi = (tolerance[k] * group.width * 1e-9 for k in ('min', 'max'))
    limit = max(abs(lo), abs(hi))
    audit.require('drive_ceiling', abs(drain) <= limit, state, name,
                  dict(voltages, ID_A=drain, limit_A=limit, row=drive_row['id']), abs(drain) - limit)
    if gs == full['VGS_V'] and ds == full['VDS_V']:
        scored = criteria._score_dc(drive_row, criteria.number(group.width), group.length,
                                    {(gs, ds): drain}, {}, None)
        audit.require('full_drive_band', scored['status'] == 'pass', state, name,
                      dict(voltages, ID_A=drain, interval_A=[lo, hi], row=drive_row['id']),
                      max(lo - drain, drain - hi))
    audit.require('leakage_magnitude', abs(body) <= LEAKAGE_LIMIT_A, state, name,
                  dict(voltages, IB_A=body), abs(body) - LEAKAGE_LIMIT_A)
    audit.require('leakage_sign', abs(body) < LEAKAGE_SIGN_FLOOR_A or sign * body < 0,
                  state, name, dict(voltages, IB_A=body), sign * body)
    terminal_kcl = check_kcl(audit, 'device_kcl', state, name, list(amps.values()))
    return dict(readings, **voltages, drive_ceiling_A=limit, terminal_kcl=terminal_kcl)


def score_receipt(circuit, analyses, work, code, log, audit, state):
    for label, points, error in circuit.read(work, analyses, code, log):
        if label is None:
            audit.require('convergence', False, state, 'fixture', error, None)
        elif error:
            audit.require('observations', False, f'{state}/{label}', 'fixture', error, None)
        else:
            yield label, points


def solve(circuit, analyses, executable, work, audit, state):
    code, log = bench.execute(executable, work, circuit.deck(analyses))
    yield from score_receipt(circuit, analyses, work, code, log, audit, state)


def check_stimulus(audit, state, observed, drive):
    wanted = dict(core_V=fixture.CORE_V, input_V=drive * fixture.CORE_V,
                  complement_V=(1 - drive) * fixture.CORE_V,
                  reference_n_A=fixture.REFERENCE_A, reference_p_A=fixture.REFERENCE_A)
    residuals = {key: observed[key] - intended for key, intended in wanted.items()}
    passed = all(abs(delta) <= (KCL_ABS_A + KCL_REL * wanted[key] if key.endswith('_A') else 1e-12)
                 for key, delta in residuals.items())
    audit.require('stimulus', passed, state, 'fixture', observed, residuals)


def check_latch(audit, state, levels, drive):
    low, high = ('plus', 'minus') if drive else ('minus', 'plus')
    audit.require('latch_low', levels[low] <= LATCH_LOW_V, state, 'latch_n_' + low,
                  levels, levels[low] - LATCH_LOW_V)
    audit.require('latch_high', levels[high] >= LATCH_HIGH_V, state, 'latch_p_' + high,
                  levels, LATCH_HIGH_V - levels[high])


def check_resistor_current(audit, rule, state, resistor, measured, calculated):
    result = dict(kcl([measured, -calculated]), measured_A=measured, calculated_A=calculated)
    excess = abs(result['residual_A']) - result['limit_A']
    audit.require(rule, excess <= 0, state, resistor, result, excess)
    return result


def check_termination(audit, state, differential, measured):
    calculated = differential / fixture.TERMINATION_OHM
    return check_resistor_current(audit, 'termination', state, 'r100', measured, calculated)


def check_diagonal(audit, state, steering, differential):
    high, low = PADS if differential > 0 else PADS[::-1]
    for polarity, active, inactive, sign in [('p', high, low, -1), ('n', low, high, 1)]:
        on = sign * steering[polarity][active]
        off = sign * steering[polarity][inactive]
        audit.require('diagonal', on > 0 and on > off, state, f'steer_{polarity}_{active}',
                      steering[polarity], min(on, on - off))


def output_state(circuit, point, drive, ranges, rows, audit):
    clk = {side: v(point, 'clk_' + side) for side in PADS}
    pad = {side: v(point, 'pad_' + side) for side in PADS}
    land = {side: v(point, 'land_' + side) for side in PADS}
    diff = clk['plus'] - clk['minus']
    state = 'positive' if diff > 0 else 'negative' if diff < 0 else 'zero'
    settings = circuit.banks['ref_n'].contract['bench']
    conditions = condition_checks(circuit, point, state, audit, settings)
    stimulus = dict(core_V=v(point, 'core'), input_V=v(point, 'drive'),
                    complement_V=v(point, 'complement'),
                    reference_n_A=i(point, 'vgref_n'), reference_p_A=i(point, 'vgref_p'))
    check_stimulus(audit, state, stimulus, drive)
    latch = {side: v(point, 'latch_' + side) for side in PADS}
    check_latch(audit, state, latch, drive)

    devices = {}
    for group in circuit.banks.values():
        model = group.contract['name']
        devices[group.name] = device_checks(group, device_readings(group, point), state, audit,
                                             ranges[model], rows[model, group.length])
    measured = i(point, 'vr100')
    termination = check_termination(audit, state, diff, measured)
    steering = {p: {side: i(point, f'vsteer_{p}_{side}_d') for side in PADS} for p in 'np'}
    check_diagonal(audit, state, steering, diff)

    direction = 1 if diff > 0 else -1
    high, low = PADS if direction == 1 else PADS[::-1]
    diagonal = {'source_A': -steering['p'][high], 'sink_A': steering['n'][low],
                'source_bank': f'steer_p_{high}', 'sink_bank': f'steer_n_{low}'}
    arms = {side: i(point, 'vrarm_' + side) for side in PADS}
    arm_node = v(point, 'arm')
    arm_currents = {
        side: check_resistor_current(audit, 'arm_current', state, 'rarm_' + side,
                                     arms[side], (pad[side] - arm_node) / fixture.ARM_OHM)
        for side in PADS
    }
    mean = (clk['plus'] + clk['minus']) / 2
    pad_diff = pad['plus'] - pad['minus']
    land_diff = land['plus'] - land['minus']
    raw = -i(point, 'vraw')
    goal = fixture.BoardPath().goal()
    pin_offset = direction * goal['differential_V'] / 2
    return dict(state=state, held_input_V=drive * fixture.CORE_V, **conditions, stimulus=stimulus,
                latch_V=latch, devices=devices, termination_V=clk, termination_mean_V=mean,
                differential_V=diff, termination_current=termination, differential_pad_V=pad_diff,
                differential_land_V=land_diff, pad_V=pad, arm_V=arm_node,
                pad_arm_A=arms, arm_currents=arm_currents, steering_A=steering,
                diagonal=diagonal, raw_supply_A=raw, core_supply_A=-i(point, 'vcore'),
                deviations=dict(termination_V={'plus': clk['plus'] - (fixture.ARM_V + pin_offset),
                                               'minus': clk['minus'] - (fixture.ARM_V - pin_offset)},
                                differential_V=diff - direction * goal['differential_V'],
                                termination_mean_V=mean - goal['termination_mean_V'],
                                I_100_A=measured - direction * goal['I_100_A'],
                                differential_pad_V=pad_diff - direction * goal['differential_pad_V'],
                                differential_land_V=land_diff - direction * goal['differential_land_V'],
                                pad_arm_A={high: arms[high] - goal['arm_A'], low: arms[low] + goal['arm_A']},
                                diagonal_A={end: diagonal[end] - goal['diagonal_A']
                                            for end in ('source_A', 'sink_A')},
                                mirror_unit_A={p: abs(devices['mirror_' + p]['per_unit_A']['ID_A'])
                                               - goal['mirror_unit_A'] for p in 'np'},
                                steering_unit_A={end: abs(devices[diagonal[bank]]['per_unit_A']['ID_A'])
                                                 - goal['steering_unit_A']
                                                 for end, bank in [('source', 'source_bank'), ('sink', 'sink_bank')]},
                                raw_supply_A=raw - goal['raw_supply_A']))


def output_pair(audit, states):
    by_sign = {state['state']: state for state in states}
    differentials = [state['differential_V'] for state in states]
    has_both_signs = set(by_sign) == {'positive', 'negative'}
    audit.require('output_polarity', has_both_signs,
                  'both drives', 'CLK+/CLK-', differentials, math.prod(differentials))
    if not has_both_signs:
        return {}
    swing = by_sign['positive']['differential_V'] - by_sign['negative']['differential_V']
    goal = 2 * fixture.BoardPath().goal()['differential_V']
    return dict(differential_swing_V=swing, goal_V=goal, deviation_V=swing - goal)


def expected_vsb_reach(ac_selected):
    return LOADED_VSB_REACH_AC13_V if ac_selected else LOADED_VSB_REACH_V


def check_output_reach(audit, states, contracts, expected=None):
    if expected is None:
        expected = LOADED_VSB_REACH_V
    if not states:
        audit.require('loaded_vsb_coverage', False, 'loaded output states', 'fixture',
                      dict(states=0, minimum_states=1), 1)
        return {}

    reach = {}
    for polarity, extremum in [('n', max), ('p', min)]:
        name = contracts[polarity]['name']
        biases = []
        complete = True
        for index, state in enumerate(states):
            state_biases = [device['VSB_V'] for device in state['devices'].values()
                            if device['model'] == name]
            count = len(state_biases)
            if not audit.require('loaded_vsb_coverage', count > 0, state.get('state', index), name,
                                 dict(VSB_readings=count, minimum_readings=1), 1 - count):
                complete = False
            biases.extend(state_biases)
        if not complete or not biases:
            continue
        voltage = reach[polarity] = extremum(biases)
        rounded = round(voltage, 3)
        target = expected[polarity]
        audit.require('loaded_vsb_reach', rounded == target, 'both drives', name,
                      dict(VSB_V=voltage, rounded_VSB_V=rounded, expected_VSB_V=target),
                      difference(rounded, target))
    return reach


def check_sweep_bias(audit, state, group, readings, expected):
    measured = {key: readings[key] for key in expected}
    residuals = {key: difference(measured[key], want) for key, want in expected.items()}
    return audit.require('sweep_bias', not any(residuals.values()), state, group.name, measured, residuals)


def crossing(audit, state, group, condition, currents):
    try:
        return float(criteria.threshold(currents, condition, criteria.number(group.width), group.length))
    except (ValueError, KeyError) as exc:
        target = condition['criterion_A_per_W_L'] * group.width / group.length
        largest = max(map(abs, currents.values()), default=None)
        audit.require('crossing', False, state, group.name,
                      dict(reason=str(exc), threshold_ID_A=target, largest_abs_ID_A=largest),
                      None if largest is None else largest - target)
        return None


def threshold_direction(audit, name, steps):
    for previous, current in zip(steps, steps[1:]):
        # Leave missing crossings to the extraction rule.
        if previous['Vth_V'] is None or current['Vth_V'] is None:
            continue
        delta = abs(current['Vth_V']) - abs(previous['Vth_V'])
        current['delta_abs_Vth_V'] = delta
        audit.require('threshold_direction', delta > 0, current['state'], name,
                      dict(previous_VSB_V=previous['VSB_V'], VSB_V=current['VSB_V'],
                           previous_Vth_V=previous['Vth_V'], Vth_V=current['Vth_V']), delta)


def check_reverse_coverage(audit, sweep, bounds):
    expected = [float(bias) for bias in fixture.reverse_axis(bounds)]
    observed = [step['VSB_V'] for step in sweep['steps']]
    audit.require('reverse_vsb_coverage', observed == expected, 'reverse sweep', sweep['device'],
                  dict(W_nm=sweep['W_nm'], L_nm=sweep['L_nm'],
                       expected_VSB_V=expected, observed_VSB_V=observed),
                  dict(missing_VSB_V=[bias for bias in expected if bias not in observed]))


def sweep(executable, work, paths, contract, width, length, fit, bounds, audit):
    (vth, drive), = ((vth, drive) for vth, drive in zip(fit[1:3], fit[3:5], strict=True)
                     if length in vth['condition']['L_nm'])
    condition = vth['condition']
    reverse = fixture.reverse_axis(bounds)
    circuit, analyses = fixture.transfer_circuit(paths, contract, width, length, condition, bounds, reverse)
    group = circuit.banks['dut']
    settings = contract['bench']
    step = criteria.number(condition['gate_step_magnitude_V']) * fixture.sign(contract)
    drain = condition['VDS_V']
    label = f"{contract['name']}/W{width:g}-L{length}"
    steps = []
    for name, points in solve(circuit, analyses, executable, work, audit, label):
        vsb = float(reverse[int(name.split('_')[1])])
        state = f'{label}/VSB={vsb:g}'
        currents, samples = {}, []
        for j, point in enumerate(points):
            gate = float(j * step)
            sample = f'{state}/VGS={gate:g}'
            quality = condition_checks(circuit, point, sample, audit, settings)
            device = device_checks(group, device_readings(group, point), sample, audit, bounds, drive)
            if check_sweep_bias(audit, sample, group, device, dict(VGS_V=gate, VDS_V=drain, VSB_V=vsb)):
                currents[gate, drain] = device['per_unit_A']['ID_A']
            samples.append(dict(device, **quality))
        # Avoid a duplicate crossing diagnostic if a force voltage was wrong.
        vth_value = None
        if len(currents) == len(points):
            local = dict(condition, VGS_sweep_V=[0, float((len(points) - 1) * step)])
            vth_value = crossing(audit, state, group, local, currents)
        leak = [row['per_unit_A']['IB_A'] for row in samples]
        steps.append(dict(state=state, VSB_V=vsb, Vth_V=vth_value,
                          threshold_ID_A=condition['criterion_A_per_W_L'] * width / length,
                          IB_min_A=min(leak), IB_max_A=max(leak), samples=samples))
    threshold_direction(audit, group.contract['name'], steps)
    return dict(device=contract['name'], W_nm=width, L_nm=length, threshold_row=vth['id'], steps=steps)


def run(executable, work, kit, paths, contracts, tables, widths, expected=None):
    from checks.models.thkox import loaded_controls

    work.mkdir()
    audit = Audit()
    staged = stage_range(kit, work)
    declaration = read_range(staged, contracts)
    ranges = declaration['devices']
    fits = {p: criteria.fit_rows(table) for p, table in tables.items()}
    rows = {(contracts[p]['name'], length): row
            for p, fit in fits.items() for row in fit[3:5] for length in row['condition']['L_nm']}
    circuits = [fixture.output_circuit(paths, contracts, drive) for drive in (0, 1)]
    points, states = [], []
    for drive, circuit in enumerate(circuits):
        for _, (point,) in solve(circuit, OP, executable, work / f'drive-{drive}', audit, f'drive={drive}'):
            points.append(point)
            states.append(output_state(circuit, point, drive, ranges, rows, audit))
    swing, reach = {}, {}
    if len(states) == len(circuits):
        swing = output_pair(audit, states)
        reach = check_output_reach(audit, states, contracts, expected)

    sweeps = []
    first = None
    for p, contract in contracts.items():
        bounds = ranges[contract['name']]
        for width in widths(contract):
            for length in contract['parameters']['L']['values']:
                directory = work / f'{p}-W{width:g}-L{length}'
                measured = sweep(executable, directory, paths, contract, width, length, fits[p], bounds, audit)
                check_reverse_coverage(audit, measured, bounds)
                if first is None:
                    first = measured
                evidence = directory / 'measurements.json'
                with evidence.open('w') as stream:
                    json.dump(measured, stream, allow_nan=False, separators=(',', ':'))
                    stream.write('\n')
                steps = [dict({key: val for key, val in step.items() if key != 'samples'},
                              sample_count=len(step['samples'])) for step in measured['steps']]
                sweeps.append(dict(measured, steps=steps, measurements_file=str(evidence.relative_to(work))))

    controls = {}
    control_error = []
    if not audit.failures:
        controls_dir = work / 'controls'
        controls_dir.mkdir()
        try:
            controls['shortened_installed_range'] = shortened_range_control(controls_dir, staged, contracts['p'])
        except (AssertionError, ValueError) as exc:
            control_error.append(str(exc))
        for group, args in [
            (loaded_controls.output_faults, (paths, contracts, ranges, rows, circuits, points, states, expected)),
            (loaded_controls.bias_faults, (paths, contracts, ranges, rows)),
            (loaded_controls.sweep_faults, (paths, contracts, fits, ranges, first)),
        ]:
            try:
                controls.update(group(executable, controls_dir, *args))
            except (AssertionError, ValueError) as exc:
                control_error.append(str(exc))
    report = dict(mode=declaration['mode'], limits=ranges, board_path=vars(fixture.BoardPath()),
                  project_goals=fixture.BoardPath().goal(),
                  simulator_options='default tolerances', loaded_states=states, **swing,
                  loaded_VSB_reach_V=reach, reverse_sweeps=sweeps, controls=controls, failures=audit.failures)
    errors = [json.dumps(failure) for failure in audit.failures] + control_error
    return report, errors
