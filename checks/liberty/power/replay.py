# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Separate waveform integration and off-grid checks for cell energy."""
from concurrent.futures import ThreadPoolExecutor
from itertools import product

from checks.liberty.oracle import Oracle, checked_netlist, integral, interpolate
from generators.digital.liberty.config import CORNERS, ROOT
from generators.digital.liberty.record import MODELS
from generators.digital.stdcells.generate import build, cdl
from generators.digital.power.inventory import Event, PILOT
from generators.digital.power.method import INTERPOLATION, REPLAY, agreement

WINDOW_NS = (6.5, 7., 7.5, 11., 11.5)


def signals(oracle, spec, event, slew):
    inputs = dict(event.before)
    changes = {pin: [] for pin in inputs}
    initial = dict(inputs)
    if 'sequential' in spec:
        clock = next(pin for pin in ('CLK', 'G') if pin in inputs)
        if spec.get('scan'):
            normal, scan, mode = spec['scan']
            data = scan if inputs[mode] else normal
        else:
            data = 'D'
        initial.update({clock: 0, data: event.q0})
        if 'RN' in initial:
            initial['RN'] = 1
        changes[clock].append((1100, 1, 30))
        if not inputs[clock]:
            changes[clock].append((2200, 0, 30))
        for pin in set(inputs)-{clock}:
            if inputs[pin] != initial[pin]:
                changes[pin].append((4000, inputs[pin], 30))
    changes[event.pin].append((7500, event.after()[event.pin], slew))
    result = {}
    for pin, value in initial.items():
        points = [(0, value)]
        for center, bit, ramp in changes[pin]:
            half = ramp/1.2
            points.extend(((center-half, value), (center+half, bit)))
            value = bit
        points.append((11500, value))
        result[pin] = oracle.pwl(points)
    return result


def observe(folder, binary, name, spec, corner, event, slew, load):
    folder.mkdir(parents=True, exist_ok=True)
    (folder/f'{name}.cdl').write_text(checked_netlist(cdl(build(name))))
    for model in MODELS:
        (folder/model).write_bytes((ROOT/'models/lib'/model).read_bytes())
    voltage, temp, _ = CORNERS[corner]
    oracle = Oracle(folder, binary, voltage, temp, MODELS[int(corner != 'tt')], corner)
    stimulus = signals(oracle, spec, event, slew)
    base_step = max(.05, min(.5, slew/20))
    steps = tuple(dict.fromkeys((base_step, base_step/2, min(base_step/2, .2),
                                 min(base_step/4, .1))))
    for step in steps:
        # A failed capture can leave waveform data behind.
        (folder/'replay.dat').unlink(missing_ok=True)
        try:
            samples = oracle.capture(name, spec['inputs'], spec['output'], stimulus,
                                     load, event.pin, 'replay', stop=11.6e-9, step_ps=step)
        except ValueError:
            if step == steps[-1]:
                raise
        else:
            break
    base, start, center, end, final = [ns*1e-9 for ns in WINDOW_NS]
    q0, q1 = (interpolate(samples, 2, t) for t in (start, end))
    rail = .02*voltage
    if abs(q0-voltage*event.q0) > rail or abs(q1-voltage*event.q1) > rail:
        raise ValueError('Independent replay output logic mismatch')
    if not event.switching and any((row[2] > voltage/2) != bool(event.q0)
                                    for row in samples if start <= row[0] <= end):
        raise ValueError('Independent replay observed a blocked output switching')
    energy = -voltage*integral(samples, 4, start, end)
    bias0 = -voltage*integral(samples, 4, base, start)/(start-base)
    bias1 = -voltage*integral(samples, 4, end, final)/(final-end)
    charging = load*1e-15*voltage*(q1-q0) if event.q1 > event.q0 else 0.
    leakage = bias0*(center-start)+bias1*(end-center)
    return dict(gross_j=energy, leakage_j=leakage, external_j=charging,
                internal_j=energy-leakage-charging, step_ps=step)


def selection(name, event):
    before = dict(event.before)
    if name in ('BUF_X1', 'NAND2_X1'):
        return event.pin == 'A'
    if event.pin != 'CLK' or event.q0 or before['D']:
        return False
    if name == 'SDFF_X1':
        # Exercise one functional and one scan state. The latter captures SI.
        return before['SI'] == before['SE'] and (not before['SE'] or event.edge == 'rise')
    return True


def predict(points, slew, load):
    # The held-out point is inside the predeclared 10/20 ps and 2/4 fF box.
    if (slew, load) in points:
        return points[slew, load]
    sx = (slew-10)/10
    llo, lhi = (2, 4) if (10, 2) in points else (4, 4)
    lx = (load-2)/2 if llo != lhi else 0.
    return sum(points[x, y]*sw*lw
               for x, sw in ((10, 1-sx), (20, sx))
               for y, lw in ((llo, 1-lx), (lhi, lx)))


def sample(folder, binary, specs, pieces, jobs):
    plan = []
    for name, corner in product(PILOT, CORNERS):
        events = {}
        for row in pieces[name, corner]['events']:
            event = Event(**{**row['event'], 'before': tuple(map(tuple, row['event']['before']))})
            if selection(name, event):
                events.setdefault(event, {})[row['slew_ps'], row['load_ff']] = row['internal_j']
        for event, points in events.items():
            for tag, slew, load in (('low', 2, .25), ('high', 160, 16), ('interior', 15, 3)):
                load = load if event.switching else 4
                plan.append((name, corner, event, tag, slew, load, predict(points, slew, load)))

    def one(item):
        index, (name, corner, event, tag, slew, load, prediction) = item
        actual = observe(folder/f'{index:03}', binary, name, specs[name], corner, event, slew, load)
        observed = actual['internal_j']
        return dict(name=name, corner=corner, event=event.__dict__, case=tag, slew_ps=slew,
                    load_ff=load, reference=actual, predicted_j=prediction,
                    absolute_j=abs(prediction-observed),
                    passed=agreement(prediction, observed, INTERPOLATION if tag == 'interior' else REPLAY))

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        return list(pool.map(one, enumerate(plan)))
