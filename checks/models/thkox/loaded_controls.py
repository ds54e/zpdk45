# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Isolated faults for the installed loaded DC acceptance rules."""
from copy import deepcopy
import re

from checks.models.thkox import bench, loaded, loaded_bench as fixture


def isolated(label, rule, evaluate):
    audit = loaded.Audit()
    evaluate(audit)
    if {item['rule'] for item in audit.failures} != {rule}:
        raise AssertionError(f'{label}: expected only {rule}, observed {audit.failures}')
    ablation = loaded.Audit(disabled=rule)
    evaluate(ablation)
    if ablation.failures:
        raise AssertionError(f'{label}: fault still detected without {rule}: {ablation.failures}')
    return dict(rule=rule, detected=audit.failures, passed_without_rule=True)


def altered_currents(observation, **changes):
    """Change selected terminal currents while conserving terminal KCL at S."""
    fault = deepcopy(observation)
    currents = fault['per_unit_A']
    for key, value in changes.items():
        currents['IS_A'] -= value - currents[key]
        currents[key] = value
    return fault


def output_faults(executable, work, paths, contracts, ranges, rows, circuits, points, states, expected=None):
    controls = {}
    good = states[0]
    state = good['state']

    def record(label, rule, evaluate):
        controls[label] = isolated(label, rule, evaluate)

    open_circuit = fixture.output_circuit(paths, contracts, 0, termination=False)
    opened = read_point(open_circuit, executable, work / 'open', state)
    record('open_100_ohm', 'termination', lambda audit:
           loaded.output_state(open_circuit, opened, 0, ranges, rows, audit))

    # Repeat each latch node from the other drive independently.
    for side, rule in [('plus', 'latch_low'), ('minus', 'latch_high')]:
        key = f'v(latch_{side})'
        repeated = {**points[1], key: points[0][key]}
        record('repeat_' + rule, rule, lambda audit:
               loaded.output_state(circuits[1], repeated, 1, ranges, rows, audit))
    record('repeat_output_polarity', 'output_polarity', lambda audit:
           loaded.output_pair(audit, [good, good]))

    def shift_source_reach(audit):
        changed = dict(points[0])
        # Move the shared sink node and both source readings tied to it.
        for node in ('sink', 'steer_n_plus_s', 'steer_n_minus_s'):
            changed[f'v({node})'] += 0.002
        shifted = loaded.output_state(circuits[0], changed, 0, ranges, rows, audit)
        loaded.check_output_reach(audit, [shifted, states[1]], contracts, expected)

    record('shift_loaded_source_reach', 'loaded_vsb_reach', shift_source_reach)

    name = contracts['n']['name']
    omitted_states = deepcopy(states)
    # Keep the state with the largest nMOS reading so the original reach still holds.
    omitted = min(omitted_states, key=lambda state: max(
        device['VSB_V'] for device in state['devices'].values() if device['model'] == name))
    omitted['devices'] = {bank: device for bank, device in omitted['devices'].items()
                          if device['model'] != name}
    label = 'drop_loaded_vsb_group'
    record(label, 'loaded_vsb_coverage', lambda audit:
           loaded.check_output_reach(audit, omitted_states, contracts, expected))
    groups = [(failure['state'], failure['device']) for failure in controls[label]['detected']]
    if groups != [(omitted['state'], name)]:
        raise AssertionError(f'{label}: expected the missing group {(omitted["state"], name)}, observed {groups}')
    intact = loaded.Audit()
    loaded.check_output_reach(intact, states, contracts, expected)
    if intact.failures:
        raise AssertionError(f'{label}: intact states failed: {intact.failures}')

    missing = work / 'drop-solution'
    deck = circuits[1].deck(loaded.OP)
    # Solve the other drive as usual while dropping just this solved table.
    dropped, count = re.subn(r'^wrdata op\.dat .*\n', '', deck, flags=re.M)
    if count != 1:
        raise ValueError('expected one table to drop from the second drive')
    code, log = bench.execute(executable, missing, dropped)
    record('drop_solution', 'observations', lambda audit:
           list(loaded.score_receipt(circuits[1], loaded.OP, missing, code, log, audit, states[1]['state'])))

    # Reverse the interpretation of one bank's measured side. Keep the
    # underlying current observations intact for the independent KCL checks.
    steering = deepcopy(good['steering_A'])
    steering['p']['plus'], steering['p']['minus'] = steering['p']['minus'], steering['p']['plus']
    record('wrong_diagonal', 'diagonal', lambda audit:
           loaded.check_diagonal(audit, state, steering, good['differential_V']))

    label = 'shift_arm_pad_voltage'
    pad_shift = dict(points[0])
    pad_shift['v(pad_plus)'] += 0.010
    record(label, 'arm_current', lambda audit:
           loaded.output_state(circuits[0], pad_shift, 0, ranges, rows, audit))
    failures = [(item['state'], item['device']) for item in controls[label]['detected']]
    if failures != [(state, 'rarm_plus')]:
        raise AssertionError(f'{label}: expected only {state}/rarm_plus, observed {failures}')
    restored = loaded.Audit()
    loaded.output_state(circuits[0], points[0], 0, ranges, rows, restored)
    if restored.failures:
        raise AssertionError(f'{label}: restored point failed: {restored.failures}')
    controls[label]['restored'] = True

    shifted = dict(points[0])
    increment = 1e-6
    shifted['i(vrarm_plus)'] += increment
    shifted['v(pad_plus)'] += fixture.ARM_OHM * increment
    record('branch_current', 'node_kcl', lambda audit:
           loaded.output_state(circuits[0], shifted, 0, ranges, rows, audit))

    device_kcl = dict(points[0])
    # The two gate ammeters share a latch node. Use opposite perturbations
    # to conserve node current while inducing terminal residuals.
    device_kcl['i(vbuffer_n_plus_g)'] += 1e-7
    device_kcl['i(vbuffer_p_plus_g)'] -= 1e-7
    record('terminal_current', 'device_kcl', lambda audit:
           loaded.output_state(circuits[0], device_kcl, 0, ranges, rows, audit))

    for label, rule, field in [('temperature', 'nominal_conditions', 'v(celsius)'),
                               ('raw_supply', 'nominal_conditions', 'v(raw)'),
                               ('held_core', 'stimulus', 'v(core)'),
                               ('held_input', 'stimulus', 'v(drive)'),
                               ('held_complement', 'stimulus', 'v(complement)')]:
        changed = {**points[0], field: points[0][field] + 0.01}
        record(label, rule, lambda audit:
               loaded.output_state(circuits[0], changed, 0, ranges, rows, audit))

    for p, delta in [('n', 1e-8), ('p', -1e-8)]:
        label = f'reference_{p}_A'
        altered = deepcopy(circuits[0])
        branch = f'gref_{p} '
        conductance = (fixture.REFERENCE_A + delta) / fixture.CORE_V
        altered.lines = [f"{line.rsplit(' ', 1)[0]} {conductance}" if line.startswith(branch) else line
                         for line in altered.lines]
        changed = read_point(altered, executable, work / label, state)
        record(label, 'stimulus', lambda audit:
               loaded.output_state(altered, changed, 0, ranges, rows, audit))

    # ngspice can exit zero after a failed control command. Force that
    # diagnostic with a misspelled sweep source in this control deck.
    failed = [('op', ['dc vmissing 0 1 1'], 2)]
    bad = work / 'failed'
    code, log = bench.execute(executable, bad, circuits[0].deck(failed))
    record('failed_analysis', 'convergence', lambda audit:
           list(loaded.score_receipt(circuits[0], failed, bad, code, log, audit, state)))
    return controls


def read_point(circuit, executable, work, state):
    audit = loaded.Audit()
    solutions = list(loaded.solve(circuit, loaded.OP, executable, work, audit, state))
    if audit.failures:
        raise AssertionError(f'control solve failed for {state}: {audit.failures}')
    (_, (point,)), = solutions
    return point


def bias_faults(executable, work, paths, contracts, ranges, rows):
    controls = {}
    n = contracts['n']
    upper = n['bench']['VDS_V'][1]
    upper_p = upper * fixture.sign(contracts['p'])
    endpoint_n = fixture.reverse_axis(ranges[n['name']])[-1]
    endpoint_p = fixture.reverse_axis(ranges[contracts['p']['name']])[-1]
    cases = [('drain_high_n', 'voltage_box', 'n', 0, upper + .01, .5),
             ('drain_high_p', 'voltage_box', 'p', 0, upper_p - .01, -.5),
             ('forward_source', 'junction', 'n', -.01, .1, .5),
             ('reverse_n', 'reverse_source', 'n', float(endpoint_n) + .01, .1, .25),
             ('reverse_p', 'reverse_source', 'p', float(endpoint_p) - .01, -.1, -.25)]
    body_limits = {}
    for p, contract in contracts.items():
        sign = fixture.sign(contract)
        bounds = ranges[contract['name']]
        axis = fixture.reverse_axis(bounds)
        middle, endpoint = float(axis[len(axis) // 2]), float(axis[-1])
        gate_limit = max(map(abs, bounds['VGB_V']))
        drain_limit = max(map(abs, bounds['VDB_V']))
        gate_label, drain_label = f'gate_body_{p}', f'drain_body_{p}'
        cases.extend([(gate_label, 'voltage_box', p, middle, sign * .1, sign * (gate_limit + .01) - middle),
                      (drain_label, 'voltage_box', p, endpoint, sign * (drain_limit + .05) - endpoint, sign * .5)])
        body_limits.update({gate_label: 'VGB_V', drain_label: 'VDB_V'})

    for label, rule, p, vsb, vds, vgs in cases:
        contract = contracts[p]
        circuit = fixture.bias_circuit(paths, contract, vsb, vds, vgs)
        point = read_point(circuit, executable, work / label, label)
        group = circuit.banks['dut']
        readings = loaded.device_readings(group, point)

        def evaluate(audit):
            loaded.condition_checks(circuit, point, label, audit, contract['bench'])
            loaded.device_checks(group, readings, label, audit, ranges[contract['name']],
                                 rows[contract['name'], group.length])

        result = isolated(label, rule, evaluate)
        if label in body_limits:
            limits = [failure['measured']['limit'] for failure in result['detected']]
            if limits != [body_limits[label]]:
                raise AssertionError(f'{label}: expected only {body_limits[label]}, observed {limits}')
        controls[label] = result

    circuit = fixture.bias_circuit(paths, n, 0, upper, upper)
    point = read_point(circuit, executable, work / 'full_drive', 'full drive')
    group = circuit.banks['dut']
    readings = loaded.device_readings(group, point)
    row = rows[n['name'], group.length]
    nominal = loaded.Audit()
    actual = loaded.device_checks(group, readings, 'full drive', nominal, ranges[n['name']], row)
    if nominal.failures:
        raise AssertionError(f'full drive control baseline failed: {nominal.failures}')

    dc = readings['per_unit_A']['ID_A']
    body = readings['per_unit_A']['IB_A']
    wrong_body = deepcopy(readings)
    wrong_body['nets']['B'] = 'other_well'
    partial = fixture.bias_circuit(paths, n, 0, upper, n['bench']['slices']['probe_VGS_V'][0])
    partial_point = read_point(partial, executable, work / 'partial_drive', 'partial drive')
    partial_readings = loaded.device_readings(group, partial_point)
    partial_dc = partial_readings['per_unit_A']['ID_A']
    faults = [('wrong_well_net', 'body_rail', 'full drive', wrong_body),
              ('drive_sign', 'drive_polarity', 'partial drive', altered_currents(partial_readings, ID_A=-partial_dc)),
              ('drive_ceiling', 'drive_ceiling', 'partial drive',
               altered_currents(partial_readings, ID_A=1.01*actual['drive_ceiling_A'])),
              ('full_drive_low', 'full_drive_band', 'full drive', altered_currents(readings, ID_A=dc/10)),
              ('body_current_sign', 'leakage_sign', 'full drive', altered_currents(readings, IB_A=-body)),
              ('body_current_magnitude', 'leakage_magnitude',
               'full drive', altered_currents(readings, IB_A=-2*loaded.LEAKAGE_LIMIT_A))]
    for label, rule, state, fault in faults:
        controls[label] = isolated(label, rule, lambda audit:
                                   loaded.device_checks(group, fault, state, audit, ranges[n['name']], row))
    return controls


def sweep_faults(executable, work, paths, contracts, fits, ranges, first):
    controls = {}

    def evaluate_coverage(audit, sweep):
        loaded.check_reverse_coverage(audit, sweep, ranges[sweep['device']])
        loaded.threshold_direction(audit, sweep['device'], sweep['steps'])

    repeated = dict(first, steps=[dict(step) for step in first['steps']])
    repeated['steps'][-1]['VSB_V'] = repeated['steps'][-2]['VSB_V']
    label = 'repeat_reverse_bias'
    controls[label] = isolated(label, 'reverse_vsb_coverage',
                               lambda audit: evaluate_coverage(audit, repeated))
    intact = loaded.Audit()
    evaluate_coverage(intact, first)
    if intact.failures:
        raise AssertionError(f'{label}: intact sweep failed: {intact.failures}')

    steps = [{key: step[key] for key in ('state', 'VSB_V', 'Vth_V')} for step in first['steps']]
    group = fixture.Bank('dut', contracts['n'], ('drain', 'gate', 'source', '0'),
                         first['W_nm'], first['L_nm'], 1)
    step = steps[1]
    previous = steps[0]
    step['Vth_V'] = previous['Vth_V'] - 0.001
    if abs(steps[-1]['Vth_V']) <= abs(previous['Vth_V']):
        raise AssertionError('interior step control must preserve the net threshold rise')
    controls['interior_step'] = isolated('interior_step', 'threshold_direction', lambda audit:
                                         loaded.threshold_direction(audit, first['device'], steps))
    samples = first['steps'][0]['samples']
    sample = samples[2]
    observed = {key: sample[key] for key in ('VGS_V', 'VDS_V', 'VSB_V')}
    expected = dict(observed, VGS_V=sample['VGS_V'] - .01)
    controls['wrong_sweep_gate'] = isolated('wrong_sweep_gate', 'sweep_bias', lambda audit:
                                            loaded.check_sweep_bias(audit, previous['state'], group, observed, expected))

    condition = fits['n'][1]['condition']
    currents = {(row['VGS_V'], row['VDS_V']): 0.0 for row in samples}
    controls['missing_crossing'] = isolated('missing_crossing', 'crossing', lambda audit:
                                            loaded.crossing(audit, previous['state'], group, condition, currents))

    changed = work / paths[-1].name
    original = paths[-1].read_text()
    # Make the normally positive body-effect contribution negative. Supplying
    # both K1 and K2 makes BSIM4 use these coefficients instead of deriving them.
    # Put the fault last in each model block so it overrides fitted parameters.
    fault, count = re.subn(r'(^\.model [np]fet_thkox [np]mos \(\n(?:\+ [^\n]*\n)*?)(^\+ \)$)',
                          r'\g<1>+ k1=-0.15\n+ k2=0\n\g<2>', original, flags=re.M)
    if count != 2:
        raise ValueError('expected both installed model branches for the body-effect control')
    changed.write_text(fault)
    for p, contract in contracts.items():
        label = 'reversed_body_effect_' + p
        width, length = fixture.loaded_geometry(contract)

        def evaluate(audit):
            directory = work / (label if not audit.disabled else label + '-ablated')
            loaded.sweep(executable, directory, [*paths[:-1], changed], contract,
                         width, length, fits[p], ranges[contract['name']], audit)

        controls[label] = isolated(label, 'threshold_direction', evaluate)
    return controls
