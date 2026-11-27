# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Default-derived nominal nMOS starts, bounded search and native verification."""
import json
import math
import random
import time

import numpy as np
from scipy.optimize import least_squares

from models.fit.config import BOUNDS
from models.fit.hvt import nominal
from models.fit.measure import Measurements
from models.fit.physical_oxide import CAP, TOXE_BOUNDS, validate_card
from models.fit.spice import Deadline, ExtractionError

WALL_SECONDS = 2700
SEEDS = (None, 16901, 16902)
KEYS = ('vth0', 'dvt0', 'eta0', 'nfactor', 'lnfactor', 'voff', 'u0', 'ua',
        'vsat', 'rdsw', 'prwg', 'toxe', 'ngate', 'aigc')
DOMAIN = {k: BOUNDS[k] for k in KEYS if k in BOUNDS}
DOMAIN.update(toxe=TOXE_BOUNDS, lnfactor=(0, 0.25, 'linear',
              'Allow up to five extra slope-factor units at 50 nm with BINUNIT=1.'))


def write(path, data):
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + '\n')


def coordinate(key, value):
    low, high, transform, _ = DOMAIN[key]
    value = min(max(value, low), high)
    if transform == 'log':
        return math.log(value / low) / math.log(high / low)
    return (value - low) / (high - low)


def parameters(x, fixed):
    card = dict(fixed)
    for key, v in zip(KEYS, x, strict=True):
        low, high, transform, _ = DOMAIN[key]
        value = low * (high / low)**v if transform == 'log' else low + v*(high - low)
        card[key] = float(min(max(value, low), high))
    card['toxm'] = card['toxe']
    validate_card(card)
    return card


def prepare(defaults):
    rows = {r['id']: r for r in nominal.target('n')['nominal']}

    def centre(key):
        return rows[key]['acceptance']['centre']

    # BSIM4 adds its outer fringe to each overlap. Assign the measured total
    # to the explicit symmetric edges so it is counted once.
    fixed = dict(cf=0., igcmod=1., igbmod=1.,
                 epsrox=defaults['epsrox'], toxp=rows['G-01']['acceptance']['value']/1e9)
    for key, names, scale in (
        ('N-P-02', ('cgdo', 'cgso'), 1e-9), ('N-P-03', ('cjd', 'cjs'), 1e-3),
        ('N-P-04', ('cjswd', 'cjsws'), 1e-9), ('N-P-05', ('cjswgd', 'cjswgs'), 1e-9)
    ):
        fixed.update(dict.fromkeys(names, centre(key)*scale))
    shortest = rows['N-S-01']['condition']['L_um'] * 1e-6
    for key in ('xj', 'lpe0'):
        fixed[key] = min(defaults[key], shortest)
    initial = {key: defaults[key] for key in KEYS}
    initial.update(vth0=centre('N-L-01'), rdsw=centre('N-S-09'),
                   u0=centre('N-L-07')/1e4)
    starts = []
    for index, seed in enumerate(SEEDS):
        rng = random.Random(seed) if seed is not None else None
        x = np.array([coordinate(k, initial[k]) for k in KEYS])
        if rng is not None:
            x = np.clip(x + [rng.uniform(-0.04, 0.04) for _ in x], .005, .995)
        starts.append(dict(id='S'+str(index), seed=seed, x=x.tolist(),
                           parameters=parameters(x, fixed)))
    return fixed, starts


class CapReached(Exception):
    pass


def fit(sim, defaults, fixed, start, output):
    began = time.monotonic()
    sim.deadline = began + WALL_SECONDS
    trace = []
    last = {}
    checkpoint = output / 'progress.json'
    tracefile = output / 'objective.jsonl'

    def measure(x):
        sim.remaining()
        if len(trace) >= CAP:
            raise CapReached
        trace.append({'error': 'incomplete evaluation'})
        card = parameters(x, fixed)
        try:
            values = nominal.measure(sim, 'n', card, defaults=defaults)
            score = nominal.score('n', values)
            residual = np.array(score['residuals'])
            status = dict(loss=float(residual @ residual), failed_rows=score['failed_rows'])
        except ExtractionError as exc:
            # An out-of-domain trial can be rejected by the trust region. It
            # has no measured loss and can never supply a completed result.
            residual = np.full(25, 1e4)
            values = {}
            status = dict(error=str(exc))
        trace[-1] = status
        with tracefile.open('a') as stream:
            print(json.dumps(dict(evaluation=len(trace), **status)), file=stream)
        last.update(x=np.copy(x), residual=residual, values=values, status=status)
        return residual

    accepted = {}
    linearization = {}
    n_jac = 0

    def jacobian(x):
        nonlocal n_jac
        if not np.array_equal(last.get('x'), x):
            measure(x)
        if not last['values']:
            raise ExtractionError(last['status']['error'])
        base = last['residual'].copy()
        accepted.update(parameters=parameters(x, fixed), values=last['values'],
                        evaluation=len(trace), **last['status'])
        write(checkpoint, accepted)
        # Refresh every fourth accepted point. Between refreshes use the
        # rank-one secant correction along the last accepted displacement.
        if n_jac % 4 == 0:
            columns = []
            for i in range(len(x)):
                trial = x.copy()
                step = .001 if x[i] + .001 <= 1 else -.001
                trial[i] += step
                columns.append((measure(trial) - base) / step)
            jac = np.column_stack(columns)
        else:
            delta = x - linearization['x']
            jac = linearization['jac'].copy()
            norm2 = float(delta @ delta)
            if norm2:
                jac += np.outer(base - linearization['base'] - jac @ delta, delta) / norm2
        linearization.update(jac=jac.copy(), x=x.copy(), base=base)
        n_jac += 1
        return jac

    def callback(intermediate_result):
        if accepted and not accepted['failed_rows'] and np.array_equal(
                linearization['x'], intermediate_result.x):
            raise StopIteration

    result = dict(id=start['id'])
    try:
        opt = least_squares(measure, start['x'], jac=jacobian, bounds=(0., 1.),
                            x_scale=1., ftol=.0005, xtol=.0005, gtol=.001, callback=callback)
        if not (opt.success or opt.status == -2) or not accepted:
            raise ValueError('no completed optimizer iterate')
        # A step-size exit may return without requesting a final Jacobian.
        if not np.array_equal(opt.x, linearization['x']):
            measure(opt.x)
            if not last['values']:
                raise ValueError('final iterate unavailable')
            accepted.update(parameters=parameters(opt.x, fixed), values=last['values'],
                            evaluation=len(trace), **last['status'])
        result.update(status='completed', cause=str(opt.message), **accepted)
    except (CapReached, Deadline) as exc:
        result.update(status='truncated', cause=type(exc).__name__)
    except Exception as exc:
        result.update(status='failed', cause=f'{type(exc).__name__}: {exc}')
    result.update(evaluations=len(trace), seconds=round(time.monotonic()-began, 3))
    if result['status'] != 'completed' and accepted:
        result['last_accepted_diagnostic'] = accepted
    write(output / 'result.json', result)
    return result


def physical(sim, defaults, card):
    bench = Measurements(sim, 'n', card, defaults=defaults)
    bench.geometry()
    bench.iv(nominal_only=True)
    bench.resistance()
    # GATE-1 also supplies the 27 C full mesh consumed by physical().
    bench.gate_check()
    bench.physical()
    return {k: v for k, v in bench.checks.items() if not k.startswith('temperature-sign-')}


def run(sim, defaults, output):
    fixed, starts = prepare(defaults)
    write(output / 'starts.json', dict(bounds=DOMAIN, starts=starts,
          defaults={k: defaults[k] for k in starts[0]['parameters']},
          wall_seconds=WALL_SECONDS, cap=CAP))
    results = []
    for start in starts:
        folder = output / start['id']
        folder.mkdir()
        sim.scratch = folder
        sim.execution_log = folder / 'executions.jsonl'
        result = fit(sim, defaults, fixed, start, folder)
        print(start['id'], result['status'], result['cause'], result['evaluations'],
              result.get('loss'), result.get('failed_rows'), flush=True)
        results.append(result)
    completed = [s for s in results if s['status'] == 'completed' and math.isfinite(s['loss'])]
    if not completed:
        return
    selected = min(completed, key=lambda s: s['loss'])
    folder = output / 'verification'
    folder.mkdir()
    sim.deadline = None
    sim.scratch = folder
    sim.execution_log = folder / 'executions.jsonl'
    card = selected['parameters']
    values = nominal.measure(sim, 'n', card, defaults=defaults)
    repeat = nominal.measure(sim, 'n', card, defaults=defaults)
    write(folder / 'nominal.json', dict(selected=selected['id'], values=values, repeat=repeat,
          score=nominal.score('n', values), matches_fit=values == selected['values']))
    perturbed = {**card, 'vth0': card['vth0'] + .12}
    control = nominal.measure(sim, 'n', perturbed, defaults=defaults)
    write(folder / 'control.json', dict(parameters=perturbed, values=control,
         score=nominal.score('n', control)))
    write(folder / 'physical.json', physical(sim, defaults, card))
