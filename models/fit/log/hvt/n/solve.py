# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Default-derived nominal nMOS starts, bounded search and native verification."""
import json
import hashlib
import math
import random
import time

import numpy as np
from scipy.optimize import least_squares

from models.fit.config import BOUNDS, LENGTHS
from models.fit.hvt import nominal
from models.fit.measure import Measurements
from models.fit.physical_oxide import CAP, TOXE_BOUNDS, validate_card
from models.fit.scoring import physical_residual
from models.fit.spice import Deadline, ExtractionError, MeasurementError

WALL_SECONDS = 2700
SEEDS = (None, 16901, 16902)
KEYS = ('vth0', 'dvt0', 'eta0', 'nfactor', 'lnfactor', 'voff', 'u0', 'ua',
        'vsat', 'rdsw', 'prwg', 'toxe', 'ngate', 'aigc', 'pdiblc1', 'pdiblc2', 'pigcd')
DOMAIN = {k: BOUNDS[k] for k in KEYS if k in BOUNDS}
DOMAIN.update(toxe=TOXE_BOUNDS, lnfactor=(0, 0.25, 'linear',
              'Allow up to five extra slope-factor units at 50 nm with BINUNIT=1.'))
TOLERANCES = dict(ftol=.0005, xtol=.0005, gtol=.001)
DIFFERENCE_STEP = .001
OBJECTIVE_MARGIN = .05
OBJECTIVE_MARGIN_REASON = (
    'Aim inside one-sided limits and edge-centred bands so optimizer steps have '
    'room before crossing an acceptance bound.'
)
SELECTION = 'lowest finite final loss among completed starts; exact ties use start order'
EXCLUDED_CHECK = 'gm-over-Is on Vds = 0 (W-141)'
THERMAL_LIMIT = 1.602176634e-19 / (1.380649e-23 * 300.15)
PHYSICAL_CHECKS = ('GATE-1', 'OFF-1-S', 'OFF-1-L', 'injection-velocity',
                   *(f'{name}-{length:g}' for length in LENGTHS for name in
                     ('monotonic', 'gm-over-Is', 'derivative-continuity', 'source-drain-zero')))
ROW_RESIDUALS = 25
THRESHOLD_SHIFT = .12
THRESHOLD_ROWS = {f'N-{geometry}-{bias}' for geometry in ('S', 'L') for bias in ('01', '02')}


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
            measured = evaluate(sim, defaults, card, margin=OBJECTIVE_MARGIN)
            residual = np.array(measured['residuals'])
            status = {key: measured[key] for key in ('loss', 'failed_rows', 'failed_physical')}
        except ExtractionError as exc:
            # An out-of-domain trial can be rejected by the trust region. It
            # has no measured loss and can never supply a completed result.
            residual = np.full(ROW_RESIDUALS + len(PHYSICAL_CHECKS), 1e4)
            measured = {}
            status = dict(error=str(exc))
        trace[-1] = status
        with tracefile.open('a') as stream:
            print(json.dumps(dict(evaluation=len(trace), **status)), file=stream)
        last.update(x=np.copy(x), residual=residual, measured=measured, status=status,
                    evaluation=len(trace))
        return residual

    accepted = {}
    linearization = {}
    n_jac = 0

    def jacobian(x):
        nonlocal n_jac
        if not np.array_equal(last.get('x'), x):
            measure(x)
        if not last['measured']:
            raise ExtractionError(last['status']['error'])
        base = last['residual'].copy()
        accepted.update(parameters=parameters(x, fixed), evaluation=last['evaluation'],
                        **last['measured'])
        write(checkpoint, accepted)
        # Refresh every fourth accepted point. Between refreshes use the
        # rank-one secant correction along the last accepted displacement.
        if n_jac % 4 == 0:
            columns = []
            for i in range(len(x)):
                trial = x.copy()
                step = DIFFERENCE_STEP if x[i] + DIFFERENCE_STEP <= 1 else -DIFFERENCE_STEP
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

    result = dict(id=start['id'])
    try:
        opt = least_squares(measure, start['x'], jac=jacobian, bounds=(0., 1.),
                            x_scale=1., max_nfev=CAP + 1, **TOLERANCES)
        if not opt.success or not accepted:
            raise ValueError('no completed optimizer iterate')
        # A step-size exit may return without requesting a final Jacobian.
        if not np.array_equal(opt.x, linearization['x']):
            if not np.array_equal(last['x'], opt.x):
                measure(opt.x)
            if not last['measured']:
                raise ValueError('final iterate unavailable')
            accepted.update(parameters=parameters(opt.x, fixed), evaluation=last['evaluation'],
                            **last['measured'])
        sim.remaining()
        result.update(status='completed', cause=str(opt.message), solver_status=int(opt.status),
                      **accepted)
    except (CapReached, Deadline) as exc:
        result.update(status='truncated', cause=type(exc).__name__)
    except Exception as exc:
        result.update(status='failed', cause=f'{type(exc).__name__}: {exc}')
    result.update(evaluations=len(trace), seconds=round(time.monotonic()-began, 3))
    if result['status'] != 'completed' and accepted:
        result['last_accepted_diagnostic'] = accepted
    write(output / 'result.json', result)
    return result


class NominalPhysical(Measurements):
    """Apply the shared physical benches with W-141's drain-bias restriction."""

    def check(self, identifier, passed, gate_points=None, **details):
        if identifier.startswith('gm-over-Is-'):
            i = next(i for i, length in enumerate(LENGTHS)
                     if identifier == f'gm-over-Is-{length:g}')
            mesh = self.meshes[27]
            # Outer sweep is Vds, inner sweep is Vgs. Exclude only Vds = 0.
            current = np.abs(mesh[:, 2 + 5*i]).reshape(221, 221)[1:201, :201]
            gm = (current[:, 2:] - current[:, :-2]) / .01
            interior = current[:, 1:-1]
            ratio = np.where(interior > details['current_floor_A'],
                             gm / np.maximum(interior, 1e-300), -math.inf)
            row, col = np.unravel_index(int(np.argmax(ratio)), ratio.shape)
            peak = float(ratio[row, col])
            if not math.isfinite(peak):
                raise ExtractionError(f'{identifier}: no source current above the floor at positive Vds')
            gate_points = [
                self.record_gate([], LENGTHS[i], vgs*.005, (row+1)*.005,
                                 mesh[(row+1)*221 + vgs, 2+5*i:5+5*i])
                for vgs in (col, col+1, col+2)
            ]
            details.update(maximum_per_V=peak, peak_Vds_V=(row+1)*.005,
                           minimum_Vds_V=.005, maximum_Vds_V=1.0)
            passed = peak <= THERMAL_LIMIT
        elif identifier in ('temperature-sign-S', 'temperature-sign-L'):
            return
        super().check(identifier, passed, gate_points=gate_points, **details)


def physical(sim, defaults, card):
    bench = NominalPhysical(sim, 'n', card, defaults=defaults)
    bench.geometry()
    bench.iv(nominal_only=True)
    bench.resistance()
    # GATE-1 also supplies the 27 C full mesh consumed by physical().
    bench.gate_check()
    bench.physical()
    return bench.checks


def score(values, checks, *, margin=0):
    if checks.keys() != set(PHYSICAL_CHECKS):
        raise MeasurementError('incomplete nominal physical check inventory')
    result = nominal.score('n', values, margin=margin)
    if len(result['residuals']) != ROW_RESIDUALS:
        raise MeasurementError('unexpected nominal row residual count')
    margins = {name: physical_residual(name, checks[name], 'n') for name in PHYSICAL_CHECKS}
    residuals = result['residuals'] + list(margins.values())
    return dict(**{**result, 'residuals': residuals}, physical_residuals=margins,
                failed_physical=[name for name in PHYSICAL_CHECKS
                                 if checks[name]['verdict'] != 'PASS'],
                loss=math.fsum(r*r for r in residuals))


def evaluate(sim, defaults, card, *, margin=0):
    values = nominal.measure(sim, 'n', card, defaults=defaults)
    checks = physical(sim, defaults, card)
    return dict(values=values, physical=checks, **score(values, checks, margin=margin))


def select(results):
    completed = [s for s in results if s['status'] == 'completed' and math.isfinite(s['loss'])]
    return min(completed, key=lambda s: s['loss'], default=None)


def run(sim, defaults, output):
    fixed, starts = prepare(defaults)
    plan = dict(bounds=DOMAIN, starts=starts, polarity='n',
                defaults={k: defaults[k] for k in starts[0]['parameters']},
                default_count=len(defaults),
                default_deck_sha256=hashlib.sha256(sim.default_deck('n').encode()).hexdigest(),
                wall_seconds=WALL_SECONDS, cap=CAP, tolerances=TOLERANCES,
                difference_step=DIFFERENCE_STEP, objective_margin=OBJECTIVE_MARGIN,
                objective_margin_reason=OBJECTIVE_MARGIN_REASON, acceptance_margin=0,
                selection=SELECTION, excluded_check=EXCLUDED_CHECK)
    write(output / 'starts.json', plan)
    print('Frozen starts recorded. Running three bounded starts.', flush=True)
    results = []
    for start in starts:
        folder = output / start['id']
        folder.mkdir()
        sim.scratch = folder
        sim.execution_log = folder / 'executions.jsonl'
        result = fit(sim, defaults, fixed, start, folder)
        print(start['id'], result['status'], result['cause'], result['evaluations'],
              result.get('loss'), result.get('failed_rows'), result.get('failed_physical'), flush=True)
        results.append(result)
    selected = select(results)
    write(output / 'results.json', dict(plan=plan, results=results,
          selected=selected['id'] if selected else None))
    if selected is None:
        return False
    folder = output / 'verification'
    folder.mkdir()
    sim.deadline = None
    sim.scratch = folder
    sim.execution_log = folder / 'executions.jsonl'
    card = selected['parameters']
    measured = evaluate(sim, defaults, card)
    repeat = evaluate(sim, defaults, card)
    objective_score = score(measured['values'], measured['physical'], margin=OBJECTIVE_MARGIN)
    fit_replay = {**measured, **objective_score}
    matches_fit = all(selected[key] == value for key, value in fit_replay.items())
    matches_repeat = measured == repeat
    perturbed = {**card, 'vth0': card['vth0'] + THRESHOLD_SHIFT}
    control = nominal.measure(sim, 'n', perturbed, defaults=defaults)
    control_score = nominal.score('n', control)
    threshold_failures = sorted(THRESHOLD_ROWS & (set(control_score['failed_rows'])
                                - set(measured['failed_rows'])))
    qualified = bool(matches_fit and matches_repeat and threshold_failures
                     and not (measured['failed_rows'] or measured['failed_physical']))
    write(folder / 'nominal.json', dict(selected=selected['id'], qualified=qualified,
          measured=measured, repeat=repeat, matches_fit=matches_fit, matches_repeat=matches_repeat,
          objective_score=objective_score,
          excluded_check=EXCLUDED_CHECK, control=dict(shift_V=THRESHOLD_SHIFT, parameters=perturbed,
          values=control, score=control_score, new_threshold_failures=threshold_failures)))
    return qualified
