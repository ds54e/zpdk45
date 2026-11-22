# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure and report path residuals using signed picosecond differences."""

from dataclasses import asdict

from .spice import LAUNCH

# Project value for differences due to waveform and load modeling.
RELATIVE_TOLERANCE = .10


def difference(sta, spice):
    delta = spice - sta
    return dict(sta_ps=sta, spice_ps=spice, delta_ps=delta,
                delta_pct=100*delta/abs(sta) if sta else None)


def arrival_interval(early, late, spice):
    early_margin, late_margin = spice-early, late-spice
    early_tolerance = RELATIVE_TOLERANCE*abs(early)
    late_tolerance = RELATIVE_TOLERANCE*abs(late)
    return dict(spice_ps=spice, early_ps=early, late_ps=late,
                early_margin_ps=early_margin, late_margin_ps=late_margin,
                early_tolerance_ps=early_tolerance, late_tolerance_ps=late_tolerance,
                passed=early <= late and early_margin >= -early_tolerance and late_margin >= -late_tolerance)


def blocked_control(trace, blocked_output, capture, start, stop):
    observed = {pin: sum(len(trace.crossings(pin, .5, rising, start, stop))
                         for rising in (True, False))
                for pin in (blocked_output, capture)}
    return dict(edges_50_percent=observed, blocked=not any(observed.values()))


def load_control(sta, sta_loaded, spice, spice_loaded):
    sta_shift, spice_shift = sta_loaded-sta, spice_loaded-spice
    shift = difference(sta_shift, spice_shift)
    tolerance_ps = RELATIVE_TOLERANCE * abs(sta_shift)
    return dict(baseline=difference(sta, spice), loaded=difference(sta_loaded, spice_loaded),
                shift=shift, tolerance_pct=100*RELATIVE_TOLERANCE, tolerance_ps=tolerance_ps,
                passed=sta_shift > 0 and spice_shift > 0 and abs(shift['delta_ps']) <= tolerance_ps)


def metric(name, sta, spice, lookup=None, *, lookup_kind='cell'):
    row = dict(metric=name, **difference(sta, spice))
    if lookup:
        row['lookup'] = dict(asdict(lookup), extrapolated=lookup.extrapolated, kind=lookup_kind)
    return row


def summarize(path, edges, setup, lookups, branch, phase):
    launch, data, capture, captured_q, clock_level = edges
    delay_rows = []
    for label, points, measured in (
        ('Launch clock', path.launch_clock if branch else (), launch),
        ('Data', (path.launch_clock[-1], *path.data), {**launch, **data}),
        ('Capture clock', path.capture_clock if branch else (), capture),
    ):
        for a, b in zip(points, points[1:]):
            lookup = lookups.get((a.pin, b.pin))
            description = f'{label} `{a.pin} → {b.pin}`'
            arrival = measured[b.pin][0]
            delay_rows.append(metric(description + ' delay', b.delay_ps,
                                     arrival - measured[a.pin][0], lookup))
            delay_rows.append(metric(description + ' output slew', b.slew_ps,
                                     measured[b.pin][1], lookup))
    clk1, clk2, d = path.launch_clock[-1], path.capture_clock[-1], path.data[-1]
    clk1_latency, clk2_latency = launch[clk1.pin][0]-LAUNCH, capture[clk2.pin][0]-LAUNCH-path.period_ps
    sta_clk1_latency = clk1.time_ps - path.origin_ps
    sta_clk2_latency = path.capture_latency_ps
    arrival, capture_setup = data[d.pin][0]-LAUNCH, setup['estimate_ps']
    sta_budget = path.arrival_ps+path.setup_ps-sta_clk2_latency
    spice_budget = arrival+capture_setup-clk2_latency
    delay_rows += [
        metric('Launch clock pin latency', sta_clk1_latency, clk1_latency),
        metric('Launch clock pin slew', clk1.slew_ps, launch[clk1.pin][1]),
        metric('Capture clock pin latency', sta_clk2_latency, clk2_latency),
        metric('Capture clock pin slew', clk2.slew_ps, capture[clk2.pin][1]),
        metric('Capture D arrival from source clock', path.arrival_ps, arrival),
        metric('Capture D arrival from launch pin', path.arrival_ps-sta_clk1_latency, arrival-clk1_latency),
        metric('Capture setup', path.setup_ps, capture_setup, lookups[clk2.pin, d.pin],
               lookup_kind='setup'),
        metric('Setup budget including clock skew', sta_budget, spice_budget),
        metric('Setup slack before CRPR', path.period_ps-sta_budget, path.period_ps-spice_budget),
    ]
    return dict(rows=delay_rows, setup=setup, capture_data_phase=phase,
                capture_clock_volts_at_data_50_percent=clock_level,
                setup_budget_mixes_phases=phase == 'high',
                capture_q_delay_ps=captured_q[0]-capture[clk2.pin][0],
                capture_q_slew_ps=captured_q[1])


def partition(path, distributed, lumped, lookup_delay, lookup_setup, branch, selections):
    def sums(values):
        data = sum(values[arc.key] for arc in path.data_arcs)
        launch, capture = (
            (sum(values[arc.key] for arc in arcs) for arcs in path.clock_arcs)
            if branch else (0., 0.))
        return data + launch, data + launch - capture

    arrival, budget = sums(lookup_delay)
    selection = dict(zip(('arrival', 'budget'), sums(selections)))
    result = {}
    for label, contribution in (('arrival', arrival), ('budget', budget+lookup_setup)):
        dist, lump = distributed[label], lumped[label]
        sense = selection[label]
        components = {'table': contribution, 'wire': dist['spice_ps']-lump['spice_ps'],
                      'arc_sense': sense, 'remaining': lump['delta_ps']-contribution-sense}
        dominant = max(components, key=lambda key: abs(components[key]))
        result[label] = dict(total=dist['delta_ps'], **components, dominant=dominant,
                             after_arc_sense_ps=dist['delta_ps']-sense)
    return result


def summary_values(summary):
    by_metric = {row['metric']: row for row in summary['rows']}
    return {'arrival': by_metric['Capture D arrival from source clock'],
            'budget': by_metric['Setup budget including clock skew']}


def signed(number):
    return '—' if number is None else f'{number:+.3f}'


def markdown_table(rows, *, mixed_phases=False):
    lines = [
        '| Quantity | STA ps | SPICE ps | Δ ps | Δ % | Lookup slew ps | Load fF or clock slew ps | Table |',
        '| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |',
    ]
    for row in rows:
        lookup = row.get('lookup')
        x = f"{lookup['input_ps']:.3f}" if lookup else '—'
        y = f"{lookup['second']:.3f}" if lookup else '—'
        grid = ('extrapolated' if lookup['extrapolated'] else 'inside') if lookup else '—'
        name = row['metric']
        if mixed_phases and (name == 'Capture setup' or name.startswith(('Setup budget', 'Setup slack'))):
            name += ' (mixed phases)'
        lines.append(f"| {name} | {row['sta_ps']:.3f} | {row['spice_ps']:.3f} | "
                     f"{signed(row['delta_ps'])} | {signed(row['delta_pct'])} | {x} | {y} | {grid} |")
    return '\n'.join(lines)


def render(result):
    lines = [f"# {result['design']} typical path",
             '', 'Differences are SPICE minus STA. A zero STA reference has no percentage.',
             'For propagation arcs the second lookup coordinate is effective capacitance.',
             'For setup it is the related clock slew. Each setup bracket is at most 1 ps.',
             'The isolated comparison uses the condition of the sensitizing vector at the STA lookup coordinates.',
             'The Liberty arc-sense term replaces the STA-selected table with the sensitizing condition at the same axes.',
             'The setup budget is D arrival plus setup minus capture clock latency, before CRPR.',
             'High-phase capture setup replays D from the closed master latch near capture with the latch open.',
             'The high-phase budget and slack carry the same mixed-phase label.',
             '', '## Isolated cells at STA lookup coordinates', '',
             markdown_table(result['isolated'])]
    if result.get('setup_fallback_reason'):
        worst, measured = result['worst_setup_path'], result['timing_path']
        lines += ['', f"The worst STA path runs from `{worst['data'][0]['pin']}` to "
                  f"`{worst['data'][-1]['pin']}` ({worst['slack_ps']:.3f} ps setup slack). "
                  f"The worst path with stable side inputs runs from `{measured['data'][0]['pin']}` "
                  f"to `{measured['data'][-1]['pin']}` ({measured['slack_ps']:.3f} ps setup slack)."]
    proof = result['reachability']
    if 'initialization' in proof:
        state = f"Verified from {proof['initialization']} at launch edge {proof['launch_edge']}."
        lines += ['', state]
    else:
        lines += ['', 'The controller is a combinational slice. Sequential reachability was not established.',
                  f"The routed cone is {proof['combinational_cone']}."]
    mismatches = [row for row in result['isolated']
                  if abs(row.get('condition_delta_ps', 0.)) > .002]
    if mismatches:
        lines += ['', '| Arc | STA condition | Slice condition | Slice table minus STA ps |',
                  '| --- | --- | --- | ---: |']
        for row in mismatches:
            sta_when = row['path_condition'].replace('|', r'\|') or 'always'
            active_when = row['lookup']['condition'].replace('|', r'\|') or 'always'
            lines.append(f"| {row['metric']} | {sta_when} | {active_when} | "
                         f"{signed(row['condition_delta_ps'])} |")
    for name, mode in result['modes'].items():
        lines += ['', f'## {name}']
        for phase, mode_phase in mode['capture_phases'].items():
            distributed = mode_phase['distributed']
            mixed = distributed['setup_budget_mixes_phases']
            lines += ['', f'### Capture clock {phase} at D arrival', '',
                      markdown_table(distributed['rows'], mixed_phases=mixed), '']
            if bounds := mode_phase.get('arrival_interval'):
                lines += [f"Early arrival {bounds['early_ps']:.3f} ps. "
                          f"Late arrival {bounds['late_ps']:.3f} ps. "
                          f"SPICE minus early {signed(bounds['early_margin_ps'])} ps. "
                          f"Late minus SPICE {signed(bounds['late_margin_ps'])} ps.", '']
            if lumped := mode_phase.get('lumped_arrival_interval'):
                lines += [f"With lumped wires the arrival is {lumped['spice_ps']:.3f} ps. "
                          f"SPICE minus early {signed(lumped['early_margin_ps'])} ps. "
                          f"Late minus SPICE {signed(lumped['late_margin_ps'])} ps.", '']
            q = distributed['setup']
            voltage = distributed['capture_clock_volts_at_data_50_percent']
            lines.append(f"The capture clock was {voltage:.3f} V at the D crossing. "
                         f"The setup sweep replayed this run's D and clock edges "
                         f"({q['data_slew_ps']:.3f} ps and {q['clock_slew_ps']:.3f} ps slew) "
                         f"with a {q['q_load_ff']:.3f} fF routed Q load. "
                         f"The setup bracket was {q['fail_ps']:.3f} to {q['pass_ps']:.3f} ps. "
                         f"In the full trace the capture Q edge had "
                         f"{distributed['capture_q_delay_ps']:.3f} ps clock-to-Q delay "
                         f"and {distributed['capture_q_slew_ps']:.3f} ps slew.")
            lines += ['', '| Residual | Total ps | Table ps | Wire ps | Liberty arc sense ps | '
                      'Remaining ps | After subtracting arc sense ps | Largest |',
                      '| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |']
            for label, row in mode_phase['split'].items():
                label = 'budget (mixed phases)' if mixed and label == 'budget' else label
                lines.append(f"| {label} | {signed(row['total'])} | {signed(row['table'])} | "
                             f"{signed(row['wire'])} | {signed(row['arc_sense'])} | "
                             f"{signed(row['remaining'])} | {signed(row['after_arc_sense_ps'])} | "
                             f"{row['dominant'].replace('_', ' ')} |")
        last_arc = mode['last_arc']
        lines += ['', f"Last arc {last_arc['arc']}, distributed in-path delay minus isolated delay "
                  f"at the STA lookup axes. High {signed(last_arc['high_minus_isolated_ps'])} ps, "
                  f"low {signed(last_arc['low_minus_isolated_ps'])} ps. "
                  f"Low minus high in-path delay {signed(last_arc['low_minus_high_ps'])} ps."]
    control = result['controls']
    load, blocked = control['load'], control['blocked']
    lines += ['', '## Controls', '',
              f"Added {load['added_ff']:g} fF at `{load['driver']}` on `{load['net']}` "
              f"with the capture clock low at D arrival. Both arrival shifts must be positive "
              f"and agree within {load['tolerance_pct']:g}% of the STA shift (project value). "
              f"Load control {'passed' if load['passed'] else 'failed'}.",
              '', markdown_table([dict(metric='D arrival shift', **load['shift'])]),
              '', f"Forced `{blocked['pin']}` to {blocked['value']}. The blocked run had these 50% edge counts. "
              + ', '.join(f"`{pin}` {count}" for pin, count in blocked['edges_50_percent'].items())
              + '.', '']
    if swapped := control.get('exchanged_libraries'):
        verdict = 'rejected' if swapped['detected'] else 'accepted'
        lines.append(f'The comparison {verdict} the exchanged Liberty libraries.')
    return '\n'.join(lines)
