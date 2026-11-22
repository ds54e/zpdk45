# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Physical-oxide fitting method used to produce the shipped transistor vectors.

Starts are runtime BSIM4 defaults, never parameters from a fitted library.
Search bounds, solver settings and scoring are preserved from the recorded fit.
"""
from copy import deepcopy
import math
import random

CAP = 400
TOXP = 1.5e-9
TOXE_BOUNDS = (1.5e-9, 2.25e-9, 'linear',
    'G-02 nonnegative additive electrical thickness; upper target band edge')

def validate_card(parameters):
    for key, value in parameters.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError('nonfinite card parameter: ' + key)
    if parameters.get('toxp') != TOXP or parameters.get('epsrox') != 3.9:
        raise ValueError('TOXP/EPSROX must be exact')
    if not TOXE_BOUNDS[0] <= parameters.get('toxe', math.nan) <= TOXE_BOUNDS[1]:
        raise ValueError('TOXE outside frozen interval')
    if parameters.get('toxm') != parameters['toxe']:
        raise ValueError('TOXM must equal TOXE')
    if 'dtox' in parameters:
        raise ValueError('DTOX must be implicit')

def oxide_values(parameters):
    """Static harness override only; TOXE remains in every simulator deck."""
    from models.fit.config import EPS0
    eps, toxp = parameters.get('epsrox', math.nan), parameters.get('toxp', math.nan)
    return {'G-01': toxp * 1e9 * 3.9 / eps,
            'G-03': eps * EPS0 / toxp * 1e3}

def measure(sim, polarity, parameters, *, strict=True):
    if strict:
        validate_card(parameters)
    from models.fit import run, scoring
    result = run.measure(sim, polarity, parameters, analog=False)
    result['measurements'].update(oxide_values(parameters))
    errors = dict(result['errors'])
    for key in ('G-01', 'G-03'):
        errors.pop(key, None)
    if parameters.get('epsrox') != 3.9:
        result['measurements'].pop('G-01', None)
        errors['G-01'] = 'EPSROX differs from exact 3.9'
    # Preserve the native annotations, including the diagnostic gate flags.
    gates = {row['id']: row.get('gate', {}) for row in result['rows']}
    gates = {key: value if value.get('status') == 'NOT_APPLICABLE' else value.get('points', [])
             for key, value in gates.items()}
    result['rows'] = scoring.assess_all(polarity, result['measurements'], errors, gates)
    return result

def bounds(polarity, control=False):
    from models.fit.config import bounds as original
    values = original(polarity)
    if not control:
        values['toxe'] = TOXE_BOUNDS
    return values

def encode(parameters, polarity, control=False):
    result = []
    for key, (lo, hi, transform, _) in bounds(polarity, control).items():
        value = abs(parameters[key]) if key == 'vth0' else parameters[key]
        result.append(math.log(value/lo)/math.log(hi/lo) if transform == 'log' else (value-lo)/(hi-lo))
    return result

def decode(coordinates, polarity, control=False):
    from models.fit.config import flavour
    values = {key: value for key, (value, _) in flavour(polarity).items()}
    values.update(toxp=TOXP, epsrox=3.9, toxe=TOXP)
    if len(coordinates) != len(bounds(polarity, control)):
        raise ValueError('coordinate count mismatch')
    for (key, (lo, hi, transform, _)), x in zip(bounds(polarity, control).items(), coordinates):
        value = math.exp(math.log(lo)+x*math.log(hi/lo)) if transform == 'log' else lo+x*(hi-lo)
        values[key] = -value if polarity == 'p' and key == 'vth0' else value
    values['toxm'] = values['toxe']
    validate_card(values)
    return values

def build_starts(defaults, polarity):
    """Keep every original S0-S2 coordinate/draw; append the TOXE coordinate."""
    from models.fit import run
    result = deepcopy(run.build_starts(defaults, polarity))
    lo, hi = TOXE_BOUNDS[:2]
    initial = min(hi, max(lo, defaults['toxe']))
    rng = random.Random(451221 if polarity == 'n' else 451222)
    for _ in run.bounds(polarity):
        rng.gauss(0, 0.10)
    delta = rng.gauss(0, 0.10)
    for record in result:
        toxe = initial
        reason = 'Runtime TOXE default projected to frozen [1.5,2.25] nm interval'
        if record['id'] == 'S2':
            toxe = lo+min(0.98, max(0.02, (initial-lo)/(hi-lo)+delta))*(hi-lo)
            record['draw'].append(delta)
            reason += '; appended S2 Gaussian normalized draw sigma=0.10, same seed; clipped [0.02,0.98]'
        record['parameters'].update(toxe=toxe, toxm=toxe, toxp=TOXP, epsrox=3.9)
        record['reasons'].update(toxe=reason, toxm='R1 relation TOXM = TOXE',
                                 toxp='G-01 exact physical oxide', epsrox='G-03 exact 3.9')
        validate_card(record['parameters'])
    return result

class EvaluationCap(Exception):
    """The fixed budget includes every finite-difference evaluation."""

def fit_one(sim, polarity, start, control=False):
    import numpy as np
    from scipy.optimize import least_squares
    from models.fit import run
    from models.fit.spice import Deadline
    best, evaluations, trace = None, 0, []
    initial_failure = False
    def objective(x):
        nonlocal best, evaluations, initial_failure
        sim.remaining()
        if evaluations >= CAP:
            raise EvaluationCap()
        parameters = decode(x, polarity, control)
        result = measure(sim, polarity, parameters)
        residual = np.asarray(run.residual_vector(result, polarity), dtype=float)
        evaluations += 1
        if not np.all(np.isfinite(residual)):
            raise ValueError('nonfinite residual')
        errors = run.error_rows(result)
        if evaluations == 1 and len(errors) >= 28:
            initial_failure = True
            raise ValueError('initial objective has no usable measured rows')
        loss = float(residual@residual)
        trace.append({'evaluation':evaluations,'loss':loss,'error_rows':errors})
        if best is None or loss < best['final_loss']:
            best = {'parameters':parameters,'final_loss':loss,'best_evaluation':evaluations}
        return residual
    def jacobian(x):
        base = objective(x)
        columns = []
        for i in range(len(x)):
            delta = 0.005 if x[i]+0.005 <= 1 else -0.005
            trial = x.copy()
            trial[i] += delta
            columns.append((objective(trial)-base)/delta)
        return np.column_stack(columns)
    status, reason = 'COMPLETED', ''
    try:
        x = np.clip(encode(start['parameters'], polarity, control), 0, 1)
        objective(x)
        solved = least_squares(objective, x, bounds=(np.zeros(len(x)),np.ones(len(x))),
            jac=jacobian, x_scale=1.0, ftol=1e-5, xtol=1e-5, gtol=1e-5)
        reason = str(solved.message)
    except EvaluationCap:
        reason = '400 total evaluations including Jacobian'
    except Deadline:
        status, reason = 'FAILED', 'wall stop; best discarded from selection'
    except Exception as exc:
        status, reason = 'FAILED', type(exc).__name__
    return {**(best or {}), 'polarity':polarity,'start':start['id'],'status':status,
            'cause':reason,'evaluations':evaluations,'trace':trace[-50:],
            'initial_measurement_failure':initial_failure,'start_vector':start['parameters'],
            'start_reasons':start['reasons'],'seed':start['seed'],'cap':CAP,'control':control}

