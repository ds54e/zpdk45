# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Judge sampled voltages against the write history and read phase timing."""

from examples.sram.bit.bench import LIMITS_V, SENSE_DELAY_PS
from examples.sram.bit.measure import interpolate, stored_bit, window
from examples.sram.column.bench import OPERATIONS, PERIOD_PS, WL_OFF, WL_ON


def measure(time, nodes, vdd):
    state = {0: None, 3: None}
    results = []
    for i, (op, row, data) in enumerate(OPERATIONS):
        begin = i * PERIOD_PS
        end = (i + 1) * PERIOD_PS
        select = begin + WL_ON
        release = begin + WL_OFF
        other = 3 - row
        errors = []
        expected = data if op == 'write' else state[row]
        sign = 2 * expected - 1

        def at(name, t):
            return interpolate(time, nodes[name], t)

        def span(name, first, last):
            return window(time, nodes[name], first, last)

        def bit(site, t):
            return stored_bit(at(f'q{site}', t), at(f'qb{site}', t), vdd)

        def require(condition, reason):
            if not condition:
                errors.append(reason)

        previous = bit(row, begin)
        final = bit(row, end)
        wl_max = max(span(f'wl{other}', begin, end))
        result = dict(operation=op, row=row, expected=expected, previous=previous,
                      final=final, unselected_wl_max_v=wl_max, errors=errors)
        require(wl_max <= .2*vdd, 'unselected wordline high')
        require(min(span(f'wl{row}', select+5, release-5)) >= .8*vdd,
                'selected wordline low')
        if state[row] is not None:
            require(previous == state[row], 'wrong prior state')
        if state[other] is not None:
            # Check every sample, including precharge, switching and recovery.
            q = span(f'q{other}', begin, end)
            qb = span(f'qb{other}', begin, end)
            held = all(stored_bit(a, b, vdd) == state[other] for a, b in zip(q, qb))
            result.update(unselected_expected=state[other], unselected_held=held)
            require(held, 'unselected storage disturbed')

        if op == 'read':
            # Sample after precharge release, before the wordline rises.
            pairs = [(at('bl'+tap, select-15), at('blb'+tap, select-15))
                     for tap in ('', '0', '3')]
            pre_min = min(min(pair) for pair in pairs)
            pre_imbalance = max(abs(a-b) for a, b in pairs)
            pre_gate = at('pre_b', select-60)
            result.update(precharge_lowest_v=pre_min, precharge_imbalance_v=pre_imbalance,
                          precharge_gate_v=pre_gate)
            require(pre_gate <= .2*vdd, 'precharge pulse missing')
            require(pre_min >= .8*vdd and pre_imbalance <= LIMITS_V['read_delta'],
                    'bitlines not precharged')
            require(min(span('pre_b', select-15, release)) >= .8*vdd, 'precharge still active')
            require(all(max(span(wr, begin, end)) <= .2*vdd for wr in ('wr0', 'wr1')),
                    'write driver active during read')
            t = select + SENSE_DELAY_PS
            deltas = {tap or 'sense': sign*(at('bl'+tap, t) - at('blb'+tap, t))
                      for tap in ('', '0', '3')}
            result['signed_differential_v'] = deltas
            require(deltas['sense'] >= LIMITS_V['read_delta'], 'sense differential')
            require(min(deltas['0'], deltas['3']) >= LIMITS_V['read_delta'], 'row tap differential')
            sample = release - 50
            require(at('sense', t) <= .2*vdd and at('sense', sample) >= .8*vdd,
                    'sense enable mistimed')
            result['sensed'] = stored_bit(at('out', sample), at('out_b', sample), vdd)
            require(result['sensed'] == expected, 'sense output')
            separation = min(sign*(a-b) for a, b in zip(span(f'q{row}', begin, end),
                                                         span(f'qb{row}', begin, end)))
            result['selected_min_separation_v'] = separation
            require(separation > 0, 'read upset')
        state[row] = expected
        require(final == expected, 'stored bit after release')
        results.append(result)
    return results


def control_detected(fault, results):
    """Demand the physical signature at the injected operation after a clean prefix."""
    # Check the operation at the injection cycle before interpreting its evidence.
    if fault == 'unselected_wordline':
        index = 5
        expected = ('write', 3, 0)
    elif fault in ('short', 'missing_precharge'):
        index = 2
        expected = ('read', 0, 0)
    else:
        raise ValueError(f'unknown fault {fault}')
    if len(results) <= index or any(r['errors'] for r in results[:index]):
        return False
    row = results[index]
    if (row['operation'], row['row'], row['expected']) != expected:
        return False

    errors = row['errors']
    if fault == 'unselected_wordline':
        return 'unselected wordline high' in errors and not row['unselected_held']
    if fault == 'short':
        return ('sense differential' in errors
                and abs(row['signed_differential_v']['sense']) < LIMITS_V['read_delta']
                and 'bitlines not precharged' not in errors)
    return {'precharge pulse missing', 'bitlines not precharged'} <= set(errors)
