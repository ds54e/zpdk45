# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the inverter benches and apply the four independent repeat margins."""
import math

from checks.examples import waveforms
from examples.analog.hvt_inverter import bench

VOL_MAX_V = 0.1
VOH_MIN_V = 0.9
# Acceptance requires these readings even if a bench is missing from the schedule.
LEAKAGE_QUANTITIES = ('leakage_in_0', 'leakage_in_1')
UNITS = {**dict.fromkeys(LEAKAGE_QUANTITIES, 'A'), 'tPHL': 's', 'tPLH': 's'}


def assess(text, meta):
    rows = waveforms.parse(text, meta)
    analysis = meta['analysis']
    if analysis in bench.LEAKAGE:
        _, vin, vout, current = rows[-1]
        expected = bench.LEAKAGE[analysis]
        if vin != expected:
            raise ValueError(f'{analysis} did not settle at the requested input')
        if 'sweep_step_v' in meta:
            start = bench.SUPPLY_V - expected
            step = meta['sweep_step_v']
            if any(offset != i*step or sample != start+i*step
                   for i, (offset, sample, _, _) in enumerate(rows)):
                raise ValueError(f'{analysis} did not follow the opposite-rail DC sweep grid')
        if current <= 0:
            raise ValueError(f'{analysis} needs positive inward supply current')
        if expected == 0:
            if vout < VOH_MIN_V:
                raise ValueError('VOH below the limit')
            return {analysis: current, 'voh_v': vout}
        if vout > VOL_MAX_V:
            raise ValueError('VOL above the limit')
        return {analysis: current, 'vol_v': vout}

    if (not math.isclose(rows[-1][0], bench.STOP_S, rel_tol=0, abs_tol=1e-18)
            or any(not 0 < b[0]-a[0] <= meta['max_step_s']*(1+1e-7)
                   for a, b in zip(rows, rows[1:]))):
        raise ValueError('Transient does not span the requested time grid')
    for time, vin, _ in rows:
        rise = min(1, max(0, (time-bench.START_S)/bench.RAMP_S))
        fall = min(1, max(0, (time-bench.FALL_START_S)/bench.RAMP_S))
        if not math.isclose(vin, bench.SUPPLY_V*(rise-fall), rel_tol=0, abs_tol=1e-9):
            raise ValueError('Transient input differs from the requested rail-to-rail pulse')
    half = bench.SUPPLY_V/2
    crossings = [waveforms.edges(rows, column, rising, half)
                 for column in (1, 2) for rising in (True, False)]
    if any(len(times) != 1 for times in crossings):
        raise ValueError('Expected one half-supply crossing per node and direction')
    (in_rise,), (in_fall,), (out_rise,), (out_fall,) = crossings
    if not 0 < in_rise < out_fall < in_fall < out_rise < bench.STOP_S:
        raise ValueError('Inverter delays must be finite, positive and on their corresponding edges')
    mid_high = (bench.START_S+bench.RAMP_S+bench.FALL_START_S)/2
    if (rows[0][2] < VOH_MIN_V or rows[-1][2] < VOH_MIN_V
            or any(vout > VOL_MAX_V for time, _, vout in rows if mid_high <= time <= bench.FALL_START_S)):
        raise ValueError('Transient outputs did not settle within the rail limits')
    return {'tPHL': out_fall-in_rise, 'tPLH': out_rise-in_fall}


def compare(original, repeat):
    """Report measurements and name every quantity that misses its margin."""
    for label, readings in (('original', original), ('repeat', repeat)):
        for family in ('svt', 'hvt'):
            missing = UNITS.keys() - readings.get(family, {}).keys()
            if missing:
                raise ValueError(f'{family.upper()} {label} is missing readings for '+', '.join(sorted(missing)))
    results, rejected = {}, []
    for quantity, units in UNITS.items():
        svt, hvt = (original[family][quantity] for family in ('svt', 'hvt'))
        svt_repeat, hvt_repeat = (repeat[family][quantity] for family in ('svt', 'hvt'))
        if any(not math.isfinite(value) or value <= 0 for value in
               (svt, hvt, svt_repeat, hvt_repeat)):
            raise ValueError(f'{quantity} needs finite positive measurements')
        margin = 2*max(abs(svt-svt_repeat), abs(hvt-hvt_repeat))
        improvement = svt-hvt if quantity in LEAKAGE_QUANTITIES else hvt-svt
        ratio = hvt/svt
        if not math.isfinite(margin) or not math.isfinite(ratio):
            raise ValueError(f'{quantity} needs a finite ratio and repeat margin')
        results[quantity] = dict(svt=svt, hvt=hvt, hvt_over_svt=ratio, units=units, improvement=improvement,
                                 margin=margin, svt_repeat=svt_repeat, hvt_repeat=hvt_repeat)
        if improvement <= margin:
            rejected.append(quantity)
    return results, rejected
