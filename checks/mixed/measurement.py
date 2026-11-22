# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Decode loaded pad voltages and compare the completion cycle with ramp equality."""
from bisect import bisect_left, bisect_right

from checks.mixed.converter import (END_PS, PERIOD_PS, RAMP_BASE_V, SLOPE_V_NS, START_EDGE,
                                    START_PS, STEP_PS, SUPPLY_V, TIMEOUT_CODE)

# The loaded enable pad integrates to about 57 ps less charge than an ideal
# step by equality. Allow 100 ps for that edge shape and transient sampling.
EQUALITY_TOLERANCE_PS = 100
IDLE_RAMP_TOLERANCE_V = 1e-6
# DFF_X1 typical Liberty rising-data setup peaks at 36.5 ps and hold is
# negative throughout the table. Round setup up and allow one step after CLK.
CAPTURE_SETUP_PS = 40
CAPTURE_HOLD_PS = STEP_PS


def expected(edges, projected_equality, measured_equality, trip):
    """Predict capture from CMP and limit the code shift from ideal ramp equality."""
    if (not edges[0] < projected_equality < edges[-1]
            or not edges[0] < measured_equality <= trip < edges[-1]
            or trip-measured_equality >= PERIOD_PS):
        raise AssertionError('Comparator trip must follow equality within one clock period')
    nominal = bisect_left(edges, projected_equality)
    first = max(nominal, bisect_left(edges, trip-CAPTURE_HOLD_PS))
    last = min(nominal+1, bisect_right(edges, trip+CAPTURE_SETUP_PS))
    codes = {min(TIMEOUT_CODE, capture+1) for capture in range(first, last+1)}
    if not codes:
        raise AssertionError('Comparator capture differs from ideal ramp equality by more than one code')
    return {code: min(TIMEOUT_CODE, code+1) for code in codes}


def logic(value):
    if value <= .2:
        return 0
    if value >= .8:
        return 1
    raise AssertionError(f'Unsettled output pad at {value:g} V')


def assess(trace, vin):
    if max(b[0]-a[0] for a, b in zip(trace.samples, trace.samples[1:])) > STEP_PS*1.000001:
        raise AssertionError('Maximum transient step exceeded')
    rises = trace.crossings('core_clk', .5, True, 0, END_PS)
    if len(rises) != START_EDGE + 18:
        raise AssertionError('Missing or extra buffered clock edge')
    edges = rises[START_EDGE:]
    idle = START_PS - PERIOD_PS / 4
    for rail, nominal in (('VDD', SUPPLY_V), ('VSS', 0.)):
        value = trace.at('controller_'+rail.lower(), idle)
        if abs(value-nominal) > 1e-6:
            raise AssertionError(f'Controller {rail} off supply: measured {value:.6f} V')
    if abs(trace.at('core_input', idle) - vin) > 1e-6:
        raise AssertionError('Input pad does not carry VIN to the core input net')
    ramp_idle = trace.at('vramp', idle)
    if abs(ramp_idle - RAMP_BASE_V) > IDLE_RAMP_TOLERANCE_V:
        raise AssertionError(f'Incorrect idle ramp base: got {ramp_idle:.6f} V, expected {RAMP_BASE_V:g} V')
    if logic(trace.at('cmp', idle)) != 0:
        raise AssertionError('Comparator polarity reversed before the ramp')

    enable_rises = trace.crossings('ramp_en', .5, True, edges[0], END_PS)
    if len(enable_rises) != 1:
        raise AssertionError('Expected one rising ramp enable at the output pad')
    enable, = enable_rises
    projected = enable + 1000 * (vin - RAMP_BASE_V) / SLOPE_V_NS
    crossings = trace.crossings('vramp', vin, True, edges[0], END_PS)
    if len(crossings) != 1:
        raise AssertionError('Expected one rising ramp crossing')
    equality, = crossings
    if abs(equality - projected) > EQUALITY_TOLERANCE_PS:
        raise AssertionError(f'Incorrect ramp crossing time: got {equality:.1f} ps, expected {projected:.1f} ps')
    trips = trace.crossings('cmp', .5, True, edges[0], END_PS)
    if len(trips) != 1 or trace.crossings('cmp', .5, False, edges[0], END_PS):
        raise AssertionError('Expected one rising comparator trip')
    trip, = trips
    allowed = expected(edges, projected, equality, trip)

    def read(t):
        code = sum(logic(trace.at(f'data{i}', t)) << i for i in range(4))
        return logic(trace.at('ramp_en', t)), logic(trace.at('done', t)), code

    if read(idle) != (0, 0, 0):
        raise AssertionError('Converter did not reset')
    samples = [read(edge + .75*PERIOD_PS) for edge in edges]
    for index, (enabled, done, code) in enumerate(samples):
        if done:
            break
        if (enabled, code) != (1, 0):
            raise AssertionError('Incorrect ramp enable or data while counting')
    else:
        raise AssertionError('Done pad never asserted')
    if allowed.get(code) != index:
        raise AssertionError(f'Wrong code or done cycle: observed {(code, index)}, expected {allowed}')
    if any(row != (0, 1, code) for row in samples[index:]):
        raise AssertionError('Completed pad outputs did not hold')
    return dict(input_v=vin, ramp_idle_v=ramp_idle, ramp_enable_ps=enable,
                projected_equality_ps=projected, equality_ps=equality, trip_ps=trip,
                delay_ps=trip-equality, expected_codes=sorted(allowed),
                clock_edges_during_delay_ps=[edge for edge in edges if equality <= edge <= trip],
                clock_edges_in_capture_window_ps=[edge for edge in edges
                                                  if trip-CAPTURE_HOLD_PS <= edge <= trip+CAPTURE_SETUP_PS],
                code=code, done_edge=index)
