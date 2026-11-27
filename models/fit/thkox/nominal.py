# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The fixed electrical oxide and four nominal DC rows of one frozen target."""
import json
import math
import re

from . import inputs
from .spice import MeasurementError, showmod_values

FREE = ('vth0', 'lvth0', 'u0', 'vsat')


def target(polarity):
    path, _, _ = inputs.frozen(polarity)
    table = json.loads(inputs.verified(polarity)[path])
    if table['polarity'] != polarity + 'mos':
        raise ValueError('foreign thick-oxide target')
    from checks.models.thkox.criteria import fit_rows
    return fit_rows(table)


def fixed_inputs(polarity):
    oxide, *_ = target(polarity)
    return {'toxe': oxide['value'] / 1e9, 'epsrox': oxide['condition']['EPSROX']}


def row_key(row):
    condition = row['condition']
    length, = condition['L_nm']
    return row['id'], condition['W_nm'], length


def score(polarity, resolved, measurements):
    """Require resolved oxide and exactly the scored (row, drawn W, drawn L) keys."""
    oxide, *rows = target(polarity)
    for name, expected in fixed_inputs(polarity).items():
        if resolved.get(name) != expected:
            raise ValueError(f"{oxide['id']}: resolved {name} differs from fixed input")
    keys = [row_key(row) for row in rows]
    if measurements.keys() != set(keys):
        raise ValueError(f'missing or foreign measured rows: {measurements.keys() ^ set(keys)}')
    failed, residuals = [], []
    for row, key in zip(rows, keys):
        value = measurements[key]
        lo, hi = (row['tolerance'][bound] for bound in ('min', 'max'))
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f'{key}: nonfinite measurement')
        # All four frozen DC bands use the linear midpoint/half-width residual.
        residual = (value - (lo + hi) / 2) / ((hi - lo) / 2)
        if not math.isfinite(residual):
            raise ValueError(f'{key}: nonfinite residual')
        residuals.append(residual)
        if not lo <= value <= hi:
            failed.append(row['id'])
    return dict(failed_rows=failed, residuals=residuals)


def _circuit(polarity, parameters, geometries, drain):
    contract = inputs.contract(polarity)
    bench = contract['bench']
    rail = '0' if contract['layout']['source_and_body_net'] == 'ground' else 'VDDIO'
    if parameters:
        fixed = fixed_inputs(polarity)
        if any(parameters.get(key) != value for key, value in fixed.items()):
            raise ValueError('model requires the frozen oxide inputs')
        extra = parameters.keys() - fixed.keys()
        if extra and (extra != set(FREE) or not all(math.isfinite(parameters[k]) for k in extra)):
            raise ValueError('invalid thick-oxide fit vector')
    lines = ['Thick-oxide nominal DC', f".model {contract['spice_model']} {contract['polarity']} (",
             '+ level=54', '+ version=4.8',
             *(f'+ {key}={value:.17g}' for key, value in parameters.items()), '+ )', '',
             f".temp {bench['temperature_C']}", '.options reltol=1e-7 abstol=1e-18 vntol=1e-9']
    if rail != '0':
        lines.append(f"vrail {rail} 0 {bench['source_and_body_V']}")
    lines.extend([f'vg g {rail} 0', f'vd d {rail} {drain}'])
    for i, (width, length) in enumerate(geometries):
        if (length not in contract['parameters']['L']['values'] or
                not contract['parameters']['W']['min'] <= width <= contract['parameters']['W']['max']):
            raise ValueError('target geometry outside thick-oxide contract')
        # Positive branch current flows from the driven node into the drain.
        lines.extend([f'vsense{i} d d{i} 0',
                      f"m{i} d{i} g {rail} {rail} {contract['spice_model']} "
                      f'w={width}n l={length}n nf=1 m=1 ad=0 as=0 pd=0 ps=0'])
    return lines + ['.control', 'set noaskquit', 'set numdgt=17', 'set wr_singlescale']


def default_deck(polarity):
    row = target(polarity)[1]
    _, width, length = row_key(row)
    lines = _circuit(polarity, {}, [(width, length)], row['condition']['VDS_V'])
    return _finish(lines + ['op', 'showmod'])


def _finish(lines):
    return '\n'.join(lines + ['quit', '.endc', '.end', ''])


def _nominal_deck(polarity, vector=None):
    _, short_vt, long_vt, short_id, long_id = target(polarity)
    geometries = [row_key(row)[1:] for row in (short_vt, long_vt)]
    if geometries != [row_key(row)[1:] for row in (short_id, long_id)]:
        raise ValueError('threshold and drive geometries differ')
    sweep, point = short_vt['condition'], short_id['condition']
    start, stop = sweep['VGS_sweep_V']
    step = math.copysign(sweep['gate_step_magnitude_V'], stop)
    parameters = fixed_inputs(polarity)
    if vector is not None:
        if vector.keys() != set(FREE):
            raise ValueError('expected exactly the four free parameters')
        parameters.update(vector)
    lines = _circuit(polarity, parameters, geometries, sweep['VDS_V'])
    rail = inputs.contract(polarity)['bench']['source_and_body_V']
    # Write measured terminal voltages as well as ID. The reader checks that
    # each sample landed on its requested signed bias before assigning it.
    vectors = f'v(g)-({rail}) v(d)-({rail}) i(vsense0) i(vsense1)'
    return _finish(lines + [
        f'dc vg {start} {stop} {step}', 'wrdata transfer.dat ' + vectors,
        f"alter vg dc={point['VGS_V']}", f"alter vd dc={point['VDS_V']}",
        'op', 'wrdata drive.dat ' + vectors, 'showmod',
    ])


def check_model(trace, polarity):
    name = inputs.contract(polarity)['spice_model']
    if not re.search(r'^\s*model\s+' + re.escape(name) + r'\s*$', trace, re.MULTILINE):
        raise MeasurementError(f'expected resolved model {name}')


def _observations(path, gates, drain):
    lines = path.read_text().splitlines()
    if len(lines) != len(gates):
        raise MeasurementError(f'{path.name}: missing or extra bias points')
    samples = []
    for line, expected in zip(lines, gates):
        scale, gate, vd, short, long = map(float, line.split())
        if (not all(map(math.isfinite, (scale, gate, vd, short, long))) or
                not math.isclose(gate, expected, rel_tol=0, abs_tol=1e-12) or
                not math.isclose(vd, drain, rel_tol=0, abs_tol=1e-12)):
            raise MeasurementError(f'{path.name}: nonfinite reading or incorrect DC bias')
        samples.append((short, long))
    return samples


def measure(simulator, polarity, vector=None):
    work, trace = simulator.nominal(polarity, vector)
    check_model(trace, polarity)
    resolved = showmod_values(trace)
    if vector is not None:
        for name, value in vector.items():
            if not math.isclose(resolved.get(name, math.nan), value, rel_tol=1e-5):
                raise MeasurementError(f'{name}: resolved model differs from requested vector')
    _, *rows = target(polarity)
    from checks.models.thkox import criteria
    sweep = rows[0]['condition']
    end = criteria.number(sweep['VGS_sweep_V'][1])
    step = criteria.number(sweep['gate_step_magnitude_V']).copy_sign(end)
    gates = [float(i * step) for i in range(int(end / step) + 1)]
    drain = sweep['VDS_V']
    transfer = _observations(work / 'transfer.dat', gates, drain)
    point = rows[2]['condition']
    drive, = _observations(work / 'drive.dat', [point['VGS_V']], point['VDS_V'])

    measurements = {}
    for i, row in enumerate(rows[:2]):
        key = row_key(row)
        currents = {(gate, drain): pair[i] for gate, pair in zip(gates, transfer)}
        measurements[key] = float(criteria.threshold(currents, row['condition'], *key[1:]))
    for current, row in zip(drive, rows[2:]):
        key = row_key(row)
        measurements[key] = current * 1e9 / key[1]  # A/nm to µA/µm
    return resolved, measurements
