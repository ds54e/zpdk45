# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reproduce the three nominal HVT pMOS starts and verify the selected point."""
import csv
from decimal import Decimal
import hashlib
import json
import math
import random
import sys
import time
from collections import Counter

import numpy as np
import scipy
from scipy.optimize import least_squares

from models.fit.config import BOUNDS, LENGTHS, flavour
from models.fit.hvt import nominal
from models.fit.measure import CURRENT_FLOOR_A, Measurements
from models.fit.physical_oxide import validate_card
from models.fit.scoring import MEASUREMENT_ERROR_RESIDUAL, physical_residual
from models.fit.spice import Deadline, ExtractionError, MeasurementError


CAP = 800
WALL_SECONDS = 150 * 60
SEED = 17003
DIFFERENCE_STEP = .002
TOLERANCES = dict(ftol=1e-5, xtol=1e-5, gtol=1e-5)
OBJECTIVE_MARGIN = .05
ACCEPTANCE_MARGIN = 0
STEPS_PER_VOLT = 200
NOMINAL_MESH_POINTS = 221
THERMAL_GM_LIMIT = 1.602176634e-19 / (1.380649e-23 * 300.15)
EXCLUSION = 'gm-over-Is at Vds = 0 only (W-141)'
PHYSICAL_NAMES = (
    'GATE-1', 'OFF-1-S', 'OFF-1-L', 'injection-velocity',
    *(f'{check}-{length:g}' for length in LENGTHS for check in
      ('monotonic', 'gm-over-Is', 'derivative-continuity', 'source-drain-zero')),
)
LICENSE = {'SPDX-FileCopyrightText': '2026 The ZPDK45 contributors',
           'SPDX-License-Identifier': 'Apache-2.0'}


def save(path, record):
    pending = path.with_suffix('.tmp')
    pending.write_text(json.dumps({**LICENSE, **record}, indent=2, allow_nan=False) + '\n')
    pending.replace(path)


def design(spec):
    rows = {r['id']: r['acceptance'] for r in spec['nominal']}
    oxide = rows['G-01']['value'] / 1e9
    short_length = next(r['condition']['L_um'] for r in spec['nominal'] if r['id'] == 'P-S-01')
    bounds = {k: BOUNDS[k] for k in ('vth0', 'u0', 'ua', 'rdsw', 'dvt0', 'dvt1',
                                     'eta0', 'nfactor', 'cdsc', 'voff', 'aigc', 'lint')}
    bounds.update(
        toxe=(oxide, rows['G-02']['max'] / 1e9, 'linear',
              'G-01 physical thickness through G-02 upper inversion thickness'),
        vsat=(2e4, 1e5, 'linear', 'hole thermal injection ceiling, as in config.bounds for pMOS'),
        xj=(BOUNDS['xj'][0], short_length * 1e-6, BOUNDS['xj'][2],
            'positive shallow junction, capped at the frozen short drawn gate length'),
    )
    bounds.update({key: BOUNDS[key] for key in ('ngate', 'pdiblc2', 'pclm', 'pdiblc1')})
    fixed = {
        'toxp': (oxide, 'G-01 exact physical-equivalent oxide'),
        'igcmod': (1, 'P-P-01 requires gate-to-channel tunnelling'),
        'igbmod': (1, 'P-P-01 includes gate-to-body tunnelling'),
        'cf': (0, 'P-P-02 measures total edge capacitance, included once in CGSO/CGDO'),
    }
    for keys, row, scale in [(('cgso', 'cgdo'), 'P-P-02', 1e-9),
                             (('cjs', 'cjd'), 'P-P-03', 1e-3),
                             (('cjsws', 'cjswd'), 'P-P-04', 1e-9),
                             (('cjswgs', 'cjswgd'), 'P-P-05', 1e-9)]:
        for key in keys:
            fixed[key] = (rows[row]['centre'] * scale, row + ' zero-bias differential, in SI units')
    return rows, bounds, fixed


def normalized(value, bound):
    lo, hi, transform, _ = bound
    value = np.clip(value, lo, hi)
    if transform == 'log':
        return math.log(value / lo) / math.log(hi / lo)
    return float((value - lo) / (hi - lo))


def decode(x, bounds, fixed, defaults):
    card = {key: value for key, (value, _) in fixed.items()}
    # Write the queried partition default explicitly with gate tunnelling enabled.
    card.update(epsrox=defaults['epsrox'], pigcd=defaults['pigcd'])
    for coordinate, (key, (lo, hi, transform, _)) in zip(x, bounds.items(), strict=True):
        value = lo * math.exp(coordinate * math.log(hi / lo)) if transform == 'log' else lo + coordinate * (hi - lo)
        card[key] = float(-value if key == 'vth0' else value)
    card['toxm'] = card['toxe']
    validate_card(card)
    return card


def starting_point(start, defaults, rows, bounds):
    values = {k: abs(defaults[k]) if k == 'vth0' else defaults[k] for k in bounds}
    values['ngate'] = flavour('p')['ngate'][0]
    if start in ('S1', 'S2'):
        values.update(vth0=rows['P-L-01']['centre'], u0=rows['P-L-07']['centre'] * 1e-4,
                      rdsw=rows['P-S-09']['centre'])
    x = np.array([normalized(values[k], bound) for k, bound in bounds.items()])
    if start == 'S2':
        rng = random.Random(SEED)
        x = np.clip(x + [rng.gauss(0, .08) for _ in bounds], .02, .98)
    return x


def evaluate(sim, card, defaults):
    values = nominal.measure(sim, 'p', card, defaults=defaults)
    score = nominal.score('p', values, margin=ACCEPTANCE_MARGIN)
    objective = nominal.score('p', values, margin=OBJECTIVE_MARGIN)
    checks = physical(sim, card, defaults)
    terms = physical_terms(checks)
    residuals = objective['residuals'] + list(terms.values())
    loss = float(np.dot(residuals, residuals))
    return dict(measurements=values, failed_rows=score['failed_rows'], row_residuals=score['residuals'],
                objective_row_residuals=objective['residuals'],
                physical=checks, physical_residuals=terms, residuals=residuals, loss=loss)


def physical_terms(checks):
    if checks.keys() != set(PHYSICAL_NAMES):
        raise MeasurementError('nominal physical check inventory differs')
    return {name: physical_residual(name, checks[name], 'p') for name in PHYSICAL_NAMES}


class BudgetReached(Exception):
    pass


def solve(sim, folder, start, defaults, x, bounds, fixed, residual_count):
    count = 0
    base_x = base_residual = endpoint = best_trial = None
    calls_by_role = Counter(objective=0, derivative=0)
    trace = folder / 'trace.jsonl'
    begin = time.monotonic()
    sim.deadline = begin + WALL_SECONDS

    def sample(point, role):
        nonlocal count, best_trial
        sim.remaining()
        if count >= CAP:
            raise BudgetReached()
        count += 1
        calls_by_role[role] += 1
        card = decode(point, bounds, fixed, defaults)
        try:
            result = evaluate(sim, card, defaults)
        except (MeasurementError, Deadline) as exc:
            # A counted call has a trace even when a simulator bench aborts.
            result = {'error': str(exc)}
            log_sample(trace, count, role, card, result)
            if not isinstance(exc, ExtractionError) or count == 1:
                raise
            return np.full(residual_count, MEASUREMENT_ERROR_RESIDUAL), None
        logged = dict(call=count, parameters=card, **result)
        log_sample(trace, count, role, card, result)
        if len(result['residuals']) != residual_count or not math.isfinite(result['loss']):
            raise MeasurementError('invalid objective residual vector')
        if role == 'objective' and (best_trial is None or logged['loss'] < best_trial['loss']):
            best_trial = logged
        return np.asarray(result['residuals']), logged

    def objective(point):
        nonlocal base_x, base_residual, endpoint
        base_residual, endpoint = sample(point, 'objective')
        base_x = point.copy()
        return base_residual

    def jacobian(point):
        if not np.array_equal(base_x, point):
            objective(point)
        columns = []
        for i in range(len(point)):
            delta = DIFFERENCE_STEP if point[i] + DIFFERENCE_STEP <= 1 else -DIFFERENCE_STEP
            trial = point.copy()
            trial[i] += delta
            residual, _ = sample(trial, 'derivative')
            columns.append((residual - base_residual) / delta)
        return np.column_stack(columns)

    def accepted(intermediate_result):
        loss = 2 * intermediate_result.cost
        print(f'{start}: {count} calls, solver loss {loss:.9g}', flush=True)

    result = dict(start=start, status='FAILED')
    try:
        solved = least_squares(objective, x, bounds=(0., 1.), jac=jacobian,
                               callback=accepted, x_scale=1., **TOLERANCES)
        sim.remaining()
        if solved.success and (endpoint is None or not np.array_equal(base_x, solved.x)):
            # SciPy can report the last accepted point after evaluating a
            # rejected trial. Recover that exact objective result from the trace.
            parameters = decode(solved.x, bounds, fixed, defaults)
            endpoint = next((entry for line in trace.read_text().splitlines()
                             if (entry := json.loads(line))['role'] == 'objective'
                             and entry['parameters'] == parameters and 'loss' in entry), None)
        if solved.success and endpoint is not None:
            result.update(endpoint, status='COMPLETED')
        result.update(reason=solved.message, solver_status=solved.status)
    except (BudgetReached, Deadline) as exc:
        result.update(status='TRUNCATED', reason='objective cap' if isinstance(exc, BudgetReached) else 'wall cap')
    except MeasurementError as exc:
        result['reason'] = str(exc)
    finally:
        sim.deadline = None
    if best_trial is not None:
        result['best_observed_objective'] = best_trial
    result.update(evaluations=count, calls_by_role=dict(calls_by_role),
                  trace_sha256=hashlib.sha256(trace.read_bytes()).hexdigest() if trace.exists() else None,
                  wall_seconds=round(time.monotonic() - begin, 3))
    save(folder / 'result.json', result)
    return result


def log_sample(trace, count, role, card, result):
    with trace.open('a') as stream:
        stream.write(json.dumps(dict(call=count, role=role, parameters=card, **result),
                                allow_nan=False) + '\n')


def gm_over_source(bench, mesh, index, length):
    # Vds is the outer sweep. Keep the same Vgs stencil and current floor
    # as Measurements.physical() on every positive drain line through 1 V.
    n = NOMINAL_MESH_POINTS
    extent = STEPS_PER_VOLT + 1
    current = np.abs(mesh[:, 2 + 5*index]).reshape(n, n)[1:extent, :extent]
    drain_magnitudes = np.abs(mesh[:, 1]).reshape(n, n)[1:extent, 0]
    centre = current[:, 1:-1]
    mask = centre > CURRENT_FLOOR_A
    if not np.any(mask):
        raise ExtractionError(f'gm-over-Is-{length:g}: no source current above floor at |Vds| > 0')
    gm = (current[:, 2:] - current[:, :-2]) / .01
    ratio = np.divide(gm, centre, out=np.full_like(centre, -np.inf), where=mask)
    drain_index, gate_index = np.unravel_index(int(np.argmax(ratio)), ratio.shape)
    peak = float(ratio[drain_index, gate_index])
    bench.check(f'gm-over-Is-{length:g}', peak <= THERMAL_GM_LIMIT,
                maximum_per_V=peak, current_floor_A=CURRENT_FLOOR_A,
                maximum_at_abs_Vds_V=float(drain_magnitudes[drain_index]),
                maximum_at_abs_Vgs_V=(int(gate_index) + 1) / STEPS_PER_VOLT,
                excluded_abs_Vds_V=0, included_abs_Vds_V=[.005, 1.])


def physical(sim, card, defaults):
    bench = Measurements(sim, 'p', card, defaults=defaults)
    bench.geometry()
    bench.iv(nominal_only=True)
    bench.resistance()
    # Use the nominal slice of Measurements.gate_check(): same extent,
    # terminal columns, ceiling and pMOS gate-edge allowance.
    mesh = sim.dc('p', card, bench.devices, temp=27, mesh=True, maximum=1.1, split=True)
    n = NOMINAL_MESH_POINTS
    magnitudes = np.arange(n) / STEPS_PER_VOLT
    if (len(mesh) != n*n
            or not np.allclose(np.abs(mesh[:, 0]).reshape(n, n), magnitudes[None, :])
            or not np.allclose(np.abs(mesh[:, 1]).reshape(n, n), magnitudes[:, None])):
        raise MeasurementError('GATE-1 nominal mesh extent/point count differs')
    bench.meshes[27] = mesh
    ratio = max(float(np.max(np.abs(mesh[:, 4 + 5*i]))) / (220 * (length * 1e-6 * 1e4) + .16e-9)
                for i, length in enumerate(LENGTHS))
    bench.check('GATE-1', ratio <= 1, maximum_ceiling_ratio=ratio, temperature_C=27,
                points=len(mesh) * len(LENGTHS))
    bench.physical()
    for i, length in enumerate(LENGTHS):
        gm_over_source(bench, mesh, i, length)
    return {k: {field: v for field, v in check.items() if field != 'gate'}
            for k, check in bench.checks.items() if not k.startswith('temperature-sign-')}


def write_rows(path, spec, result):
    values = result['measurements']
    with path.open('w', newline='') as stream:
        table = csv.writer(stream, delimiter='\t', lineterminator='\n')
        table.writerow(('row', 'component', 'unit', 'measurement', 'minimum',
                        'maximum', 'signed_excess', 'verdict'))
        for row in spec['nominal']:
            key, interval = row['id'], row['acceptance']
            value = values[key]
            lo, hi = interval.get('min'), interval.get('max')
            if interval['kind'] == 'exact':
                lo = hi = interval['value']
            if interval['kind'] == 'relative_min':
                lo = float(Decimal(str(values[interval['reference']])) + Decimal(str(interval['offset'])))
            if 'ceiling' in interval:
                hi = min(hi, interval['ceiling'])
            if key.endswith(nominal.EDGE_ROWS):
                components = value
            elif key.endswith(nominal.OFF_ROWS):
                leakage = max(abs(value['Is_A']), value['floor_A']) * 1e9 / row['condition']['W_um']
                components = {'source (floor applied)': leakage}
            elif key.endswith(('-S-05', '-L-05')):
                linear, sat = (Decimal(str(values[key[:-2] + number])) for number in ('01', '02'))
                span = row['condition']['abs_Vds_V']
                dibl = float((linear - sat) * 1000 / (Decimal(str(span[1])) - Decimal(str(span[0]))))
                components = {'reported': value, 'from thresholds': dibl}
            else:
                components = {'value': value}
            for label, number in components.items():
                excess = number - lo if lo is not None and number < lo else 0.
                if hi is not None and number > hi:
                    excess = number - hi
                table.writerow((key, label, row['unit'], number, lo, hi, excess,
                                'FAIL' if key in result['failed_rows'] else 'PASS'))


def fit(sim, output, version):
    spec = nominal.target('p')
    rows, bounds, fixed = design(spec)
    row_residual_count = len(rows) - 2 + sum(key.endswith(nominal.EDGE_ROWS) for key in rows)
    residual_count = row_residual_count + len(PHYSICAL_NAMES)
    if np.__version__ != '2.5.4' or scipy.__version__ != '1.18.1':
        raise MeasurementError('pinned NumPy 2.5.4 and SciPy 1.18.1 are required')
    plan = dict(cap=CAP, wall_seconds_per_start=WALL_SECONDS, bounds=bounds, fixed=fixed,
                solver='SciPy least_squares, bounded trust-region reflective, unit coordinate scaling',
                difference_step=DIFFERENCE_STEP,
                difference_reason='Round 1 one-sided normalized step, above the repeat noise of the measurement.',
                tolerances=TOLERANCES,
                tolerance_reason='Use the SVT method 1e-5 for cost, step and gradient convergence to polish '
                                 'the endpoint after passing a target band. Acceptance never stops a start.',
                objective_margin=OBJECTIVE_MARGIN, acceptance_margin=ACCEPTANCE_MARGIN,
                margin_reason='Move one-sided aims and edge-centred band aims inward to keep the optimum '
                              'clear of frozen acceptance edges. Preserve the residual scales and verdicts.',
                selection='Lowest finite solver-endpoint loss among completed starts. Ties use start order.',
                diagnostic='If every start is ineligible, measure the lowest finite observed objective iterate '
                           'for diagnosis only. Exclude numerical probes. Ties use start and call order.',
                physical_exclusion=EXCLUSION, physical_residual_order=PHYSICAL_NAMES,
                objective='Sum of squared margin-adjusted HVT row/component residuals and SVT nominal physical '
                          'violation residuals, each with unit weight. G-01 and G-03 are static verdicts.',
                row_residual_count=row_residual_count, residual_count=residual_count,
                tools=dict(ngspice=version.splitlines()[1].strip(), python=sys.version.split()[0],
                           numpy=np.__version__, scipy=scipy.__version__),
                relations={'toxm': 'tracks TOXE for the physical oxide mapping',
                           'epsrox': 'runtime default, must be exactly 3.9 for G-01',
                           'pigcd': 'write the fresh runtime default explicitly for finite gate-current partition'},
                bound_departures={'toxe': bounds['toxe'][-1], 'xj': bounds['xj'][-1],
                                  'vsat': bounds['vsat'][-1]},
                ngate_start=dict(zip(('value', 'reason'), flavour('p')['ngate'])),
                starts={})
    prepared = {}
    for start in ('S0', 'S1', 'S2'):
        folder = output / start
        folder.mkdir()
        defaults, raw = sim.defaults('p', deck_path=folder / 'default.cir')
        (folder / 'showmod.log').write_text(raw)
        x = starting_point(start, defaults, rows, bounds)
        card = decode(x, bounds, fixed, defaults)
        plan['starts'][start] = dict(seed=SEED if start == 'S2' else None, parameters=card,
                                     queried={k: defaults[k] for k in card}, default_count=len(defaults),
                                     reason='Project defaults and the SVT method NGATE baseline onto the search bounds.'
                                     + (' Use P-L-01 threshold, P-L-07 mobility and P-S-09 access centres.'
                                        if start != 'S0' else '')
                                     + (' Add seeded Gaussian offsets of sigma 0.08 in normalized coordinates, clipped to [0.02,0.98].'
                                        if start == 'S2' else ''),
                                     deck_sha256=hashlib.sha256((folder / 'default.cir').read_bytes()).hexdigest(),
                                     defaults_sha256=hashlib.sha256(json.dumps(defaults, sort_keys=True).encode()).hexdigest())
        prepared[start] = folder, defaults, x
    save(output / 'starts.json', plan)
    print('Three independent showmod queries and all start vectors recorded.', flush=True)
    results = []
    for start, (folder, defaults, x) in prepared.items():
        sim.scratch = folder
        sim.execution_log = folder / 'executions.jsonl'
        result = solve(sim, folder, start, defaults, x, bounds, fixed, residual_count)
        results.append(result)
        save(output / 'results.json', dict(results=results))
        print(start, result['status'], result['evaluations'], result.get('loss'), result['reason'], flush=True)
    verify(sim, output, plan, results, lambda start: prepared[start][1])


def verify(sim, output, plan, results, defaults_for):
    """Verify an eligible endpoint or remeasure the recorded diagnostic point."""
    from models.fit.log.hvt.p.guard import selected_result
    result, completed = selected_result(results)
    selected = result if completed else None
    winner = selected
    if result is not None and not completed:
        winner = dict(result['best_observed_objective'], start=result['start'])
    if winner is None:
        save(output / 'verification.json', {'selected': None, 'diagnostic_start': None, 'qualified': False,
                                            'physical_exclusion': EXCLUSION})
        return
    card = winner['parameters']
    defaults = defaults_for(winner['start'])
    digest = hashlib.sha256(json.dumps(defaults, sort_keys=True).encode()).hexdigest()
    if digest != plan['starts'][winner['start']]['defaults_sha256']:
        raise MeasurementError('verification defaults differ from the start query')
    folder = output / 'verification'
    folder.mkdir()
    sim.scratch = folder
    sim.execution_log = folder / 'executions.jsonl'
    first = evaluate(sim, card, defaults)
    repeat = evaluate(sim, card, defaults)
    changed = dict(card, vth0=card['vth0'] - .12)
    save(folder / 'perturbation.json', dict(parameters=changed))
    perturbed = evaluate(sim, changed, defaults)
    thresholds = {'P-S-01', 'P-S-02', 'P-L-01', 'P-L-02'}
    detected = bool(thresholds.intersection(perturbed['failed_rows']) - set(first['failed_rows']))
    identical = first == repeat and all(value == winner[key] for key, value in first.items())
    qualified = selected is not None and identical and detected and not first['failed_rows'] and all(
        check['verdict'] == 'PASS' for check in first['physical'].values())
    record = dict(selected=selected['start'] if selected else None,
                  diagnostic_start=winner['start'] if selected is None else None,
                  parameters=card, tools=plan['tools'], physical_exclusion=EXCLUSION,
                  acceptance_margin=ACCEPTANCE_MARGIN,
                  first=first, repeat=repeat, repeat_identical=identical,
                  perturbation=dict(delta_vth0=-.12, parameters=changed, measured=perturbed, detected=detected),
                  qualified=qualified)
    save(output / 'verification.json', record)
    write_rows(output / 'rows.tsv', nominal.target('p'), first)
    print('Verification:', first['failed_rows'], 'physical:', [
        key for key, check in first['physical'].items() if check['verdict'] != 'PASS'
    ], 'qualified:', qualified, flush=True)
