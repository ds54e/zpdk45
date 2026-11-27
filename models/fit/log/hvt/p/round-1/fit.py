# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reproduce the three nominal HVT pMOS starts and verify the selected point."""
import hashlib
import json
import math
import random
import time

import numpy as np
from scipy.optimize import least_squares

from models.fit.config import BOUNDS, LENGTHS
from models.fit.hvt import nominal
from models.fit.measure import Measurements
from models.fit.physical_oxide import validate_card
from models.fit.spice import Deadline, ExtractionError, MeasurementError


CAP = 400
WALL_SECONDS = 55 * 60
SEED = 17003
LICENSE = {'SPDX-FileCopyrightText': '2026 The ZPDK45 contributors',
           'SPDX-License-Identifier': 'Apache-2.0'}


def save(path, record):
    path.write_text(json.dumps({**LICENSE, **record}, indent=2, allow_nan=False) + '\n')


def design(spec):
    rows = {r['id']: r['acceptance'] for r in spec['nominal']}
    oxide = rows['G-01']['value'] / 1e9
    bounds = {k: BOUNDS[k] for k in ('vth0', 'u0', 'ua', 'rdsw', 'dvt0', 'dvt1',
                                     'eta0', 'nfactor', 'cdsc', 'voff', 'aigc', 'lint')}
    bounds.update(
        toxe=(oxide, rows['G-02']['max'] / 1e9, 'linear',
              'G-01 physical thickness through G-02 upper inversion thickness'),
        vsat=(2e4, 1e5, 'linear', 'positive hole velocity through the nominal physical ceiling'),
        xj=(5e-9, spec['nominal'][4]['condition']['L_um'] * 1e-6, 'log',
            'positive shallow junction up to the short drawn gate length'),
    )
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


def decode(x, bounds, fixed, epsrox):
    card = {key: value for key, (value, _) in fixed.items()}
    card['epsrox'] = epsrox
    for coordinate, (key, (lo, hi, transform, _)) in zip(x, bounds.items(), strict=True):
        value = lo * math.exp(coordinate * math.log(hi / lo)) if transform == 'log' else lo + coordinate * (hi - lo)
        card[key] = float(-value if key == 'vth0' else value)
    card['toxm'] = card['toxe']
    validate_card(card)
    return card


def starting_point(start, defaults, rows, bounds):
    values = {k: abs(defaults[k]) if k == 'vth0' else defaults[k] for k in bounds}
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
    score = nominal.score('p', values)
    loss = float(np.dot(score['residuals'], score['residuals']))
    return dict(measurements=values, loss=loss, **score)


class BudgetReached(Exception):
    pass


def solve(sim, folder, start, defaults, x, bounds, fixed):
    count = 0
    base_x = base_residual = last = None
    valid = {}
    begin = time.monotonic()
    sim.deadline = begin + WALL_SECONDS

    def sample(point, role):
        nonlocal count
        sim.remaining()
        if count >= CAP:
            raise BudgetReached()
        count += 1
        card = decode(point, bounds, fixed, defaults['epsrox'])
        try:
            result = evaluate(sim, card, defaults)
        except ExtractionError as exc:
            result = {'extraction_error': str(exc)}
        with (folder / 'trace.jsonl').open('a') as stream:
            stream.write(json.dumps(dict(call=count, role=role, parameters=card, **result),
                                    allow_nan=False) + '\n')
        if 'loss' not in result:
            if count == 1:
                raise ExtractionError(result['extraction_error'])
            return np.full(25, 1e4), result
        valid[tuple(point)] = result
        return np.asarray(result['residuals']), result

    def objective(point):
        nonlocal base_x, base_residual, last
        base_residual, last = sample(point, 'objective')
        base_x = point.copy()
        return base_residual

    def jacobian(point):
        if not np.array_equal(base_x, point):
            objective(point)
        columns = []
        for i in range(len(point)):
            delta = .002 if point[i] + .002 <= 1 else -.002
            trial = point.copy()
            trial[i] += delta
            residual, _ = sample(trial, 'derivative')
            columns.append((residual - base_residual) / delta)
        return np.column_stack(columns)

    result = dict(start=start, status='FAILED')
    try:
        solved = least_squares(objective, x, bounds=(0., 1.), jac=jacobian,
                               ftol=.002, xtol=.001, gtol=1e-5, x_scale=1.)
        sim.remaining()
        best = valid.get(tuple(solved.x))
        if solved.success and best and math.isfinite(best['loss']):
            result.update(status='COMPLETED', parameters=decode(solved.x, bounds, fixed, defaults['epsrox']),
                          loss=best['loss'], failed_rows=best['failed_rows'], measurements=best['measurements'],
                          residuals=best['residuals'])
        result.update(reason=solved.message, solver_status=solved.status)
    except (BudgetReached, Deadline) as exc:
        result.update(status='TRUNCATED', reason='objective cap' if isinstance(exc, BudgetReached) else 'wall cap')
    except MeasurementError as exc:
        result['reason'] = str(exc)
    finally:
        sim.deadline = None
    if valid:
        best_trial = min(valid.values(), key=lambda r: r['loss'])
        result['lowest_observed_loss_including_probes'] = best_trial['loss']
        result['lowest_observed_failed_rows'] = best_trial['failed_rows']
    result.update(evaluations=count, wall_seconds=round(time.monotonic() - begin, 3))
    save(folder / 'result.json', result)
    return result


def physical(sim, card, defaults):
    bench = Measurements(sim, 'p', card, defaults=defaults)
    bench.geometry()
    bench.iv(nominal_only=True)
    bench.resistance()
    bench.gate_check()
    # Gate check also samples two temperatures outside this nominal fit. Use
    # exactly its nominal mesh, ceiling and pMOS gate-edge allowance here.
    mesh = bench.meshes[27]
    ratio = max(float(np.max(np.abs(mesh[:, 4 + 5*i]))) / (220 * length * 1e-2 + .16e-9)
                for i, length in enumerate(LENGTHS))
    bench.check('GATE-1', ratio <= 1, maximum_ceiling_ratio=ratio, temperature_C=27,
                points=len(mesh) * len(LENGTHS))
    bench.physical()
    return {k: {field: v for field, v in check.items() if field != 'gate'}
            for k, check in bench.checks.items() if not k.startswith('temperature-sign-')}


def fit(sim, output, version):
    spec = nominal.target('p')
    rows, bounds, fixed = design(spec)
    plan = dict(cap=CAP, wall_seconds_per_start=WALL_SECONDS, bounds=bounds, fixed=fixed,
                solver='bounded scipy least_squares, trust-region reflective, one-sided normalized step 0.002',
                tolerances=dict(ftol=.002, xtol=.001, gtol=1e-5),
                selection='Lowest finite solver-endpoint loss among completed starts. Ties use start order.',
                relations={'toxm': 'tracks TOXE for the physical oxide mapping',
                           'epsrox': 'runtime default, must be exactly 3.9 for G-01'},
                starts={})
    prepared = {}
    for start in ('S0', 'S1', 'S2'):
        folder = output / start
        folder.mkdir()
        defaults, raw = sim.defaults('p', deck_path=folder / 'default.cir')
        (folder / 'showmod.log').write_text(raw)
        x = starting_point(start, defaults, rows, bounds)
        card = decode(x, bounds, fixed, defaults['epsrox'])
        plan['starts'][start] = dict(seed=SEED if start == 'S2' else None, parameters=card,
                                     queried={k: defaults[k] for k in card}, default_count=len(defaults),
                                     reason='Project defaults onto the search bounds.' if start == 'S0' else
                                     'Project defaults with P-L-01 threshold, P-L-07 mobility and P-S-09 access centres.'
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
        result = solve(sim, folder, start, defaults, x, bounds, fixed)
        results.append(result)
        save(output / 'results.json', dict(results=results))
        print(start, result['status'], result['evaluations'], result.get('loss'), result['reason'], flush=True)
    candidates = [r for r in results if r['status'] == 'COMPLETED' and math.isfinite(r['loss'])]
    if not candidates:
        save(output / 'verification.json', {'selected': None, 'qualified': False})
        return
    winner = min(candidates, key=lambda r: r['loss'])
    card = winner['parameters']
    defaults = prepared[winner['start']][1]
    folder = output / 'verification'
    folder.mkdir()
    sim.scratch = folder
    sim.execution_log = folder / 'executions.jsonl'
    first = evaluate(sim, card, defaults)
    repeat = evaluate(sim, card, defaults)
    checks = physical(sim, card, defaults)
    changed = dict(card, vth0=card['vth0'] - .12)
    save(folder / 'perturbation.json', dict(parameters=changed))
    perturbed = evaluate(sim, changed, defaults)
    thresholds = {'P-S-01', 'P-S-02', 'P-L-01', 'P-L-02'}
    detected = bool(thresholds.intersection(perturbed['failed_rows']) - set(first['failed_rows']))
    identical = first == repeat and first['measurements'] == winner['measurements']
    qualified = identical and detected and not first['failed_rows'] and all(
        check['verdict'] == 'PASS' for check in checks.values())
    record = dict(selected=winner['start'], parameters=card, ngspice=version.splitlines()[1].strip(),
                  first=first, repeat=repeat, repeat_identical=identical, physical=checks,
                  perturbation=dict(delta_vth0=-.12, parameters=changed, measured=perturbed, detected=detected),
                  qualified=qualified)
    save(output / 'verification.json', record)
    print('Verification:', first['failed_rows'], 'qualified:', qualified, flush=True)
