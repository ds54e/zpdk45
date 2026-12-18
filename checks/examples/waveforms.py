# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Project bench criteria and descriptive measurements."""
import cmath
import math
import re

from examples.analog.sim.benches import BENCH_SAMPLING

PATH_RELATIVE_TOLERANCE = 1e-9

# All sampling and acceptance numbers here are retained project values.
def parse(text, meta):
    lines = [line.split() for line in text.splitlines() if line.strip()]
    if not lines or [s.lower() for s in lines[0]] != meta['columns']:
        raise ValueError('waveform_header')
    rows = []
    for line in lines[1:]:
        if len(line) != len(meta['columns']):
            raise ValueError('waveform_columns')
        row = list(map(float, line))
        if not all(math.isfinite(x) for x in row):
            raise ValueError('nonfinite')
        rows.append(row)
    if not rows or (meta['points'] is not None and len(rows) != meta['points']):
        raise ValueError('point_count')
    bench = meta['bench']
    if bench.endswith('_dc'):
        if any(not math.isclose(r[0], i*.005, abs_tol=1e-10, rel_tol=1e-8)
               or not math.isclose(r[1], r[0], abs_tol=1e-10, rel_tol=1e-8)
               for i, r in enumerate(rows)):
            raise ValueError('dc_grid')
    elif bench == 'ota5t_ac':
        if any(not math.isclose(r[0], 10**(i/20), rel_tol=1e-7) for i, r in enumerate(rows)):
            raise ValueError('ac_grid')
    elif bench == 'inv_tran':
        if (rows[0][0] != 0 or not math.isclose(rows[-1][0], 8e-9, abs_tol=1e-18)
                or any(b[0] <= a[0] or b[0]-a[0] > 5e-12*(1+1e-7)
                       for a, b in zip(rows, rows[1:]))):
            raise ValueError('transient_grid')
    elif 'dc_step_v' in meta:
        if any(not math.isclose(sweep, i*meta['dc_step_v'], abs_tol=1e-10)
               or not math.isclose(ramp, sweep, abs_tol=1e-10)
               or not math.isclose(vin, meta['vin_v'], abs_tol=1e-10)
               for i, (sweep, ramp, vin, _) in enumerate(rows)):
            raise ValueError('comparator_dc_grid')
    elif bench.startswith('comparator_'):
        start, end = meta['ramp_start_s'], meta['ramp_end_s']
        if (rows[0][0] != 0 or not math.isclose(rows[-1][0], meta['stop_s'], abs_tol=1e-18)
                or any(not 0 < b[0]-a[0] <= meta['max_step_s']*(1+1e-7)
                       for a, b in zip(rows, rows[1:]))):
            raise ValueError('transient_grid')
        if any(not math.isclose(vin, meta['vin_v'], abs_tol=1e-10)
               or not math.isclose(ramp, meta['vdd_v']*min(1, max(0, (t-start)/(end-start))),
                                   abs_tol=1e-9)
               for t, ramp, vin, _, _ in rows):
            raise ValueError('comparator_stimulus')
    elif rows[0][0] != 0:
        raise ValueError('op_scale')
    return rows


def crossing(x0, x1, y0, y1, level):
    return x0+(level-y0)*(x1-x0)/(y1-y0)


def edges(rows, column, rising, level=.5):
    times = []
    previous = first_at_level = None
    for row in rows:
        if row[column] == level:
            if first_at_level is None:
                first_at_level = row[0]
            continue
        if previous is not None and (previous[column] < level < row[column] if rising
                                     else row[column] < level < previous[column]):
            times.append(first_at_level if first_at_level is not None else
                         crossing(previous[0], row[0], previous[column], row[column], level))
        previous, first_at_level = row, None
    return times


def _check_inverter_stimulus(rows):
    stop = BENCH_SAMPLING['tran_stop_s']
    period = BENCH_SAMPLING['pulse_period_s']
    first_rise = BENCH_SAMPLING['pulse_delay_s'] + BENCH_SAMPLING['pulse_edges_s']/2
    # The deck sets the high time to half a period minus the rise time.
    first_fall = first_rise + period/2
    expected_rises = max(0, math.floor((stop-first_rise)/period)+1)
    expected_falls = max(0, math.floor((stop-first_fall)/period)+1)
    rises, falls = edges(rows, 1, True), edges(rows, 1, False)
    if (len(rises) != expected_rises or len(falls) != expected_falls
            or any(rise >= fall for rise, fall in zip(rises, falls))
            or any(fall >= rise for fall, rise in zip(falls, rises[1:]))):
        raise ValueError('inverter_stimulus')


def comparator_rails(low, high, meta):
    vdd = meta['vdd_v']
    margin = vdd*meta['rail_fraction']
    failed = []
    if max(abs(v) for v in low) > margin:
        failed.append('comparator_low_rail')
    if max(abs(vdd-v) for v in high) > margin:
        failed.append('comparator_high_rail')
    return failed


def compare_static(rows, meta):
    """Interpolate the DC input voltage at the sole rising output midpoint."""
    threshold = meta['vdd_v']/2
    rising = edges(rows, 3, True, threshold)
    falling = edges(rows, 3, False, threshold)
    vin, low, high = meta['vin_v'], rows[0][3], rows[-1][3]
    failed = comparator_rails([low], [high], meta)
    trip_v = None
    if len(rising) == 1 and not falling:
        trip_v = rising[0]
    else:
        failed.append('comparator_transition')
    return dict(vin_v=vin, static_trip_v=trip_v,
                static_offset_v=trip_v-vin if trip_v is not None else None,
                rising_edges=len(rising), falling_edges=len(falling),
                low_v=low, high_v=high), failed


def compare_ramp(rows, meta):
    """Measure the 50% trip, settled output and current on a single ramp."""
    vdd = meta['vdd_v']
    threshold = vdd/2
    rising, falling = [], []
    input_crossing = trip_diff = None
    touched_from_high = False
    for a, b in zip(rows, rows[1:]):
        diff_a, diff_b = a[1]-a[2], b[1]-b[2]
        if diff_a < 0 <= diff_b:
            input_crossing = crossing(a[0], b[0], diff_a, diff_b, 0)
        if a[3] < threshold <= b[3]:
            t = crossing(a[0], b[0], a[3], b[3], threshold)
            rising.append(t)
            trip_diff = crossing(diff_a, diff_b, a[3], b[3], threshold)
        elif b[3] < threshold <= a[3]:
            falling.append(crossing(a[0], b[0], a[3], b[3], threshold))
        elif a[3] > threshold == b[3]:
            touched_from_high = True
    if input_crossing is None:
        raise ValueError('comparator_inputs_did_not_cross')
    low = [r[3] for r in rows if r[0] <= meta['ramp_start_s']]
    settled_high_s = (meta['ramp_end_s'] + meta['stop_s'])/2
    high = [r[3] for r in rows if r[0] >= settled_high_s]
    failed = comparator_rails(low, high, meta)
    clean = len(rising) == 1 and not falling and not touched_from_high
    if not clean or not meta['ramp_start_s'] < rising[0] < meta['ramp_end_s']:
        failed.append('comparator_transition')
    if clean and abs(trip_diff) > meta['offset_limit_v']:
        failed.append('comparator_offset')
    supply_charge = math.fsum((b[0]-a[0])*(a[4]+b[4])/2 for a, b in zip(rows, rows[1:]))
    return dict(vin_v=meta['vin_v'], rising_edges=len(rising), falling_edges=len(falling),
                offset_v=trip_diff if clean else None,
                delay_s=rising[0]-input_crossing if clean else None,
                low_v=rows[0][3], high_v=rows[-1][3],
                mean_supply_a=supply_charge/rows[-1][0],
                peak_supply_a=max(r[4] for r in rows)), failed


def comparator_offset_spread(rows, limit_v):
    offsets = [r['measured'].get('offset_v') for r in rows]
    if not offsets or None in offsets:
        return None, ['comparator_offset_spread_unavailable']
    spread = max(offsets)-min(offsets)
    return spread, ['comparator_offset_spread'] if spread > limit_v else []


def measure(rows, bench):
    if bench == 'inv_dc':
        vm = None
        for a, b in zip(rows, rows[1:]):
            lo, hi = a[2]-a[1], b[2]-b[1]
            if lo == 0:
                vm = a[1]; break
            if lo*hi <= 0 and lo != hi:
                vm = crossing(a[1], b[1], lo, hi, 0); break
        upturn = max(b[2]-a[2] for a, b in zip(rows, rows[1:]))
        return dict(vm_v=vm, maximum_upturn_v=upturn,
                    low_input_output_v=rows[0][2], high_input_output_v=rows[-1][2])
    if bench == 'inv_tran':
        values = {}
        for name, rising in [('tphl_s', True), ('tplh_s', False)]:
            inputs, outputs = edges(rows, 1, rising), edges(rows, 2, not rising)
            delays = [next((o-t for o in outputs if t <= o < t+1e-9), None) for t in inputs]
            values[name] = delays
            values[name+'_mean'] = sum(delays)/len(delays) if delays and None not in delays else None
        return values
    if bench == 'mirror_dc':
        return dict(iout_at_0p5_a=rows[100][2], ratio_at_0p5_v=rows[100][2]/10e-6)
    if bench == 'ota5t_op':
        names = ['VDD', 'VSS', 'INP', 'INN', 'OUT', 'IBIAS', 'LOAD', 'TAIL', 'CM']
        return dict(node_voltages_v=dict(zip(names, rows[0][1:])))
    if bench == 'ota5t_ac':
        gain = [complex(r[1], r[2]) for r in rows]
        phase = []
        for g in gain:
            angle = math.degrees(cmath.phase(g))
            if phase:
                while angle-phase[-1] > 180: angle -= 360
                while angle-phase[-1] < -180: angle += 360
            phase.append(angle)
        ugf = pm = None
        for i, (a, b) in enumerate(zip(gain, gain[1:])):
            if abs(a) >= 1 > abs(b):
                f = (-math.log(abs(a))/(math.log(abs(b))-math.log(abs(a)))
                     if abs(b) else (abs(a)-1)/abs(a))
                ugf = math.exp(math.log(rows[i][0])+f*math.log(rows[i+1][0]/rows[i][0]))
                pm = 180+phase[i]+f*(phase[i+1]-phase[i]); break
        return dict(low_frequency_gain_v_v=abs(gain[0]),
                    low_frequency_gain_db=20*math.log10(abs(gain[0])) if abs(gain[0]) else None,
                    unity_gain_hz=ugf, phase_margin_deg=pm)
    return {}


def assess(status, output, text, meta, minimum_current_a=0):
    errors = []
    if status: errors.append('exit_status')
    patterns = {'native_error': r'\berror\b|\bfatal\b|no such vector|timestep too small|simulation interrupted|singular matrix',
                'unknown_model': r'unknown model|can.t find.*model|could not find.*model|no matching.*bin',
                'unknown_parameter': r'unknown\s+param|unrecogni[sz]ed\s+param|invalid\s+param',
                'selector_conflict': r'redefinition of .subckt'}
    errors += [name for name, pattern in patterns.items() if re.search(pattern, output, re.I)]
    rows, measured, failed = [], {}, []
    bench = meta['bench']
    try:
        rows = parse(text, meta)
        if bench == 'inv_tran':
            _check_inverter_stimulus(rows)
        measured = measure(rows, bench)
        if 'dc_step_v' in meta:
            measured, failed = compare_static(rows, meta)
        elif bench.startswith('comparator_'):
            measured, failed = compare_ramp(rows, meta)
        if bench == 'inv_dc':
            if rows[0][2] < .9: failed.append('inv_low_input_rail')
            if rows[-1][2] > .1: failed.append('inv_high_input_rail')
            if measured['maximum_upturn_v'] > 0: failed.append('inv_not_nonincreasing')
        if bench == 'mirror_dc' and rows[100][2] <= minimum_current_a:
            failed.append('mirror_nonpositive_current')
        if bench == 'ota5t_op' and any(v < -.001 or v > 1.001 for v in rows[0][1:]):
            failed.append('ota_node_outside_rails')
        def finite(value):
            if isinstance(value, dict): return all(finite(v) for v in value.values())
            if isinstance(value, list): return all(finite(v) for v in value)
            return not isinstance(value, (int, float)) or math.isfinite(value)
        if not finite(measured): raise ValueError('nonfinite_measurement')
    except (ValueError, OverflowError, ZeroDivisionError) as exc:
        errors.append(str(exc) if isinstance(exc, ValueError) else 'measurement_arithmetic')
    return dict(bench=bench, corner=meta['section'], temperature_c=meta['temperature_c'],
                points=len(rows), errors=sorted(set(errors)), failed_checks=sorted(failed), measured=measured)


def compare(actual, expected):
    """Compare every recorded outcome class in both directions."""
    names = [r['bench'] for r in actual]
    if len(names) != len(set(names)) or set(names) != set(expected['outcomes']):
        return ['bench_inventory']
    differences = []
    for row in actual:
        name = row['bench']
        wanted = expected['outcomes'][name]
        if row['failed_checks'] != wanted or row['errors']:
            differences.append(f"{name}: expected class {wanted}, found class {row['failed_checks']}; errors {row['errors']}")
        if (row['corner'] != expected['conditions']['corner'] or
                row['temperature_c'] != expected['conditions']['temperature_c']):
            differences.append(f"{name}: expected conditions {expected['conditions']}, "
                               f"found {row['corner']}/{row['temperature_c']}")
    return differences


def _compare_relative(actual, reference, path):
    delta = abs(actual-reference)/abs(reference) if reference else (0 if actual == 0 else math.inf)
    if delta > PATH_RELATIVE_TOLERANCE:
        raise AssertionError(f'installed measurement differs: {path}, relative difference {delta:.12g}')
    return delta


def compare_ota_dc(installed, native, meta):
    """Compare the installed OTA outputs against the Xschem outputs on the DC grid."""
    bench = meta['bench']
    tables = []
    for source, text in (('installed', installed), ('Xschem', native)):
        try:
            tables.append(parse(text, meta))
        except ValueError as exc:
            raise AssertionError(f'{bench}: invalid {source} waveform ({exc})') from exc
    return max(_compare_relative(actual, reference, f'{bench}/output_v at input {vin:.3f} V')
               for (_, _, actual), (_, vin, reference) in zip(*tables, strict=True))


def compare_paths(installed, native):
    """All measured scalars must agree within 1e-9 relative, with exact zeros."""
    def inventory(rows):
        names = [r['bench'] for r in rows]
        if len(names) != len(set(names)):
            raise AssertionError('duplicate bench in path comparison')
        return {r['bench']: r for r in rows}

    left, right = inventory(installed), inventory(native)
    if left.keys() != right.keys():
        raise AssertionError('installed bench inventory differs')

    def difference(a, b, path):
        if isinstance(b, dict):
            if not isinstance(a, dict) or a.keys() != b.keys():
                raise AssertionError('installed measurement keys differ: '+path)
            return max((difference(a[k], b[k], path+'/'+k) for k in b), default=0)
        if isinstance(b, list):
            if not isinstance(a, list) or len(a) != len(b):
                raise AssertionError('installed measurement count differs: '+path)
            return max((difference(x, y, path+f'/{i}') for i, (x, y) in enumerate(zip(a, b))), default=0)
        if b is None and a is None:
            return 0
        if (type(a) not in (int, float) or type(b) not in (int, float)
                or not math.isfinite(a) or not math.isfinite(b)):
            raise AssertionError('invalid installed measurement: '+path)
        return _compare_relative(a, b, path)

    largest = 0
    for name, row in left.items():
        other = right[name]
        if row['errors'] or other['errors'] or any(row[k] != other[k] for k in
                ('corner', 'temperature_c', 'points', 'failed_checks')):
            raise AssertionError('installed simulation outcome differs: '+name)
        largest = max(largest, difference(row['measured'], other['measured'], name))
    return largest
