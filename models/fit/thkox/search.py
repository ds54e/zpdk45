# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bounded least squares on the four normalized nominal DC residuals."""
import math
import time

from . import nominal
from .spice import MeasurementError

# Coordinates are VTH0/default, delta LVTH0/(default VTH0 * short L in µm),
# log2(U0/default), log2(VSAT/default). These are numerical search limits.
BOUNDS = ((0.2, 2.5), (-1., 1.), (-5., 3.), (-5., 3.))
STARTS = ((1., 0., 0., 0.), (0.9, 0., -0.5, 0.5), (1.1, 0., 0.5, -0.5))
LIMIT = 400
DIFFERENCE = 0.001
LOSS_GOAL = 1e-6
MIN_RADIUS = 1e-5
MAX_RADIUS = 0.5
LINEAR_SWEEPS = 40


def parameters(x, defaults, length_um):
    vt = defaults['vth0']
    if (defaults['binunit'] != 1 or vt == 0 or
            defaults['u0'] <= 0 or defaults['vsat'] <= 0):
        raise ValueError('unexpected BSIM4 units or defaults for the search')
    return dict(vth0=vt * x[0], lvth0=defaults['lvth0'] + vt * length_um * x[1],
                u0=defaults['u0'] * 2**x[2], vsat=defaults['vsat'] * 2**x[3])


def settings(defaults, length_um):
    low, high = [parameters(x, defaults, length_um) for x in zip(*BOUNDS)]
    return dict(method='bounded Gauss-Newton with coordinate minimization of the linear subproblem',
                coordinates=['VTH0 / default', 'delta LVTH0 / (default VTH0 * short L in um)',
                             'log2(U0 / default)', 'log2(VSAT / default)'],
                bounds={k: sorted((low[k], high[k])) for k in nominal.FREE},
                reasons=dict(vth0='vary turn-on while retaining the default threshold sign',
                             lvth0='allow a short-length threshold shift up to one default VTH0 either way',
                             u0='scale long-channel drive over a positive range around the default mobility',
                             vsat='scale high-field short-channel drive over a positive range around the default speed'),
                starts=STARTS, coordinate_bounds=BOUNDS, seed=None, evaluation_limit=LIMIT,
                loss='sum of squares of the four signed half-band residuals',
                loss_goal=LOSS_GOAL, initial_and_max_radius=MAX_RADIUS, minimum_radius=MIN_RADIUS,
                difference_step=DIFFERENCE, linear_sweeps=LINEAR_SWEEPS,
                selection='lowest finite loss among completed starts, first index breaks ties')


def linear_step(x, residuals, columns, radius):
    """Minimize the linearized loss within the box by scalar least squares."""
    step = [0.] * len(x)
    predicted = list(residuals)
    for _ in range(LINEAR_SWEEPS):
        for j, column in enumerate(columns):
            norm = sum(v*v for v in column)
            if not norm:
                continue
            lo, hi = BOUNDS[j]
            best = step[j] - sum(r*v for r, v in zip(predicted, column)) / norm
            bounded = max(lo-x[j], -radius, min(hi-x[j], radius, best))
            change = bounded - step[j]
            predicted = [r + change*v for r, v in zip(predicted, column)]
            step[j] = bounded
    return [a + b for a, b in zip(x, step)]


class BudgetReached(Exception):
    pass


def optimize(start, evaluate, *, budget=LIMIT):
    count = 0

    def sample(x):
        nonlocal count
        if count >= budget:
            raise BudgetReached
        count += 1  # Every attempted objective, including each numerical derivative.
        residuals = evaluate(x)
        loss = sum(r*r for r in residuals)
        if len(residuals) != 4 or not math.isfinite(loss):
            raise MeasurementError('invalid four-row objective')
        return residuals, loss

    x = list(start)
    radius = MAX_RADIUS
    try:
        residuals, loss = sample(x)
        while loss > LOSS_GOAL and radius >= MIN_RADIUS:
            columns = []
            for j, (_, high) in enumerate(BOUNDS):
                probe = x.copy()
                h = DIFFERENCE if x[j] + DIFFERENCE <= high else -DIFFERENCE
                probe[j] += h
                observed, _ = sample(probe)
                columns.append([(s-r)/h for s, r in zip(observed, residuals)])
            trial = linear_step(x, residuals, columns, radius)
            observed, trial_loss = sample(trial)
            if trial_loss < loss:
                x, residuals, loss = trial, observed, trial_loss
                radius = min(2*radius, MAX_RADIUS)
            else:
                radius /= 2
        return dict(status='completed', reason='loss goal' if loss <= LOSS_GOAL else 'minimum radius',
                    coordinates=x, loss=loss, residuals=residuals, evaluations=count)
    except BudgetReached:
        return dict(status='truncated', reason='objective budget', evaluations=count)
    except (MeasurementError, ValueError) as exc:
        return dict(status='failed', reason=str(exc), evaluations=count)


def select(starts):
    completed = [i for i, s in enumerate(starts) if s['status'] == 'completed' and math.isfinite(s['loss'])]
    return min(completed, key=lambda i: starts[i]['loss']) if completed else None


def fit(sim, polarity, defaults):
    _, _, length = nominal.row_key(nominal.target(polarity)[1])
    length_um = length / 1000

    def evaluate(x):
        vector = parameters(x, defaults, length_um)
        resolved, measured = nominal.measure(sim, polarity, vector)
        return nominal.score(polarity, resolved, measured)['residuals']

    runs = []
    for start in STARTS:
        clock = time.monotonic()
        result = optimize(start, evaluate)
        result.update(start_vector=parameters(start, defaults, length_um),
                      wall_seconds=round(time.monotonic()-clock, 6))
        runs.append(result)
    index = select(runs)
    vector = None if index is None else parameters(runs[index]['coordinates'], defaults, length_um)
    return dict(search=settings(defaults, length_um), starts=runs, selected_start=index,
                selected_vector=vector)
