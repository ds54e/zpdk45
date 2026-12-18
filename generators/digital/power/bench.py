# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Checked CDL, settled single-edge stimuli and signed VDD accounting."""
from dataclasses import asdict
from math import isfinite
import os
from pathlib import Path
import re
import subprocess
import time

from generators.digital.liberty.config import ROOT, corner_cdl, corner_conditions
from generators.digital.liberty.record import digest, MODELS
from generators.digital.stdcells.generate import build, cdl
from .inventory import selected_data
from .method import (
    BASELINE_PS, CENTER_PS, END_PS, SETTLE_DRIFT_V_FRACTION, SETTLE_V_FRACTION, START_PS,
    STOP_PS,
)

ENV = dict(os.environ, OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1')
MEASURES = ('gross', 'idle0', 'idle1', 'q_start', 'q_before', 'q_after', 'q_end',
            'in_before', 'in_after', 'output_min', 'output_max')
STATIC_DRIFT_FRACTION = .01
STATIC_RESET_DC_FRACTION = .02
STATIC_ROUNDOFF_W = 1e-15


def stages(spec, before, q0):
    """Establish storage through external pins, then apply its held input vector."""
    if 'sequential' not in spec:
        return [(0, before)]
    clock = spec['clock'].split()[1]
    initial = dict(before, **{clock: 0})
    if 'RN' in initial:
        initial['RN'] = 1
    if scan := spec.get('scan'):
        low, high, select = scan
        initial[high if before[select] else low] = q0
    else:
        initial['D'] = q0
    if selected_data(spec, initial) != q0:
        raise ValueError('Storage initialization does not select the intended value')
    captured = dict(initial, **{clock: 1})
    retained = dict(captured, **{clock: before[clock]})
    return [(0, initial), (800, captured), (1700, retained), (2600, before)]


def power_model(corner):
    return MODELS[0] if corner == 'tt' else MODELS[1]


def sources(spec, event, slew_ps, voltage):
    before = dict(event.before)
    vectors = stages(spec, before, event.q0) + [(CENTER_PS, event.after())]
    for pin in spec['inputs']:
        last = vectors[0][1][pin]
        points = [(0, last)]
        for center, state in vectors[1:]:
            bit = state[pin]
            if bit != last:
                half = (slew_ps if center == CENTER_PS else 40)/1.2
                points.extend(((center-half, last), (center+half, bit)))
                last = bit
        if len(points) == 1:
            form = f'{last*voltage:.16g}'
        else:
            form = 'PWL(' + ' '.join(f'{t:.16g}p {b*voltage:.16g}' for t, b in points) + ')'
        # Reserve VDD and VSS for the rails, even when the cell has an S pin.
        yield f'VIN_{pin} {pin} 0 {form}'


def deck(name, spec, corner, event, slew_ps, load_ff):
    voltage, temp, _ = corner_conditions(corner)
    output = spec['output']
    step = max(.05, min(1., slew_ps/20))
    return '\n'.join([
        'Standard-cell supply energy',
        '.include dut.cdl', f'.lib {power_model(corner)} {corner}',
        f'.temp {temp}', '.options tnom=27 reltol=1e-5', f'VDD VDD 0 {voltage:.16g}',
        'VSS VSS 0 0', *sources(spec, event, slew_ps, voltage),
        'Xdut ' + ' '.join([*spec['inputs'], output, 'VDD', 'VSS', name]),
        f'Cload {output} 0 {load_ff:g}f',
        '.control', 'set measdgt=15', f'tran {step:g}p {STOP_PS}p 0 {step:g}p',
        # A source supplying the circuit has negative i(VDD) in ngspice.
        f'let draw = {-voltage:.16g} * i(VDD)',
        f'meas tran gross integ draw from={START_PS}p to={END_PS}p',
        f'meas tran idle0 avg draw from={START_PS-BASELINE_PS}p to={START_PS}p',
        f'meas tran idle1 avg draw from={END_PS}p to={STOP_PS}p',
        f'meas tran q_start find v({output}) at={START_PS-BASELINE_PS}p',
        f'meas tran q_before find v({output}) at={START_PS}p',
        f'meas tran q_after find v({output}) at={END_PS}p',
        f'meas tran q_end find v({output}) at={STOP_PS}p',
        f'meas tran in_before find v({event.pin}) at={START_PS}p',
        f'meas tran in_after find v({event.pin}) at={END_PS}p',
        f'meas tran output_min min v({output}) from={START_PS}p to={END_PS}p',
        f'meas tran output_max max v({output}) from={START_PS}p to={END_PS}p',
        f'write waveform.raw v({event.pin}) v({output}) i(VDD)',
        'quit', '.endc', '.end', '',
    ])


def measure_log(log):
    pairs = re.findall(r'(?m)^\s*(' + '|'.join(MEASURES) + r')\s*=\s*(\S+)', log)
    values = {key: float(value) for key, value in pairs}
    if len(pairs) != len(MEASURES) or values.keys() != set(MEASURES) or not all(
            isfinite(value) for value in values.values()):
        raise ValueError('Missing, duplicate or nonfinite supply measurement')
    return values


def account(values, voltage, event, slew_ps, load_ff, *, extra_ps=0, idle0_w=None,
            idle1_w=None, max_idle_excess_w=None):
    bit = int(event.edge == 'fall')
    rail = SETTLE_V_FRACTION * voltage
    endpoints = {'q_start': event.q0, 'q_before': event.q0, 'q_after': event.q1, 'q_end': event.q1,
                 'in_before': bit, 'in_after': 1-bit}
    if any(abs(values[key] - v*voltage) > rail for key, v in endpoints.items()):
        raise ValueError(f'Incorrect or unsettled endpoint: {values}')
    drift = SETTLE_DRIFT_V_FRACTION * voltage
    if max(abs(values['q_start'] - values['q_before']),
           abs(values['q_after'] - values['q_end'])) > drift:
        raise ValueError(f'Output did not settle: {values}')
    if not event.switching and (values['output_min'] < voltage/2 if event.q0
                                else values['output_max'] > voltage/2):
        raise ValueError('Input-only event crossed the output threshold')
    for watts in (idle0_w, idle1_w):
        if watts is not None and (not isfinite(watts) or watts < 0):
            raise ValueError('Static leakage must be finite and non-negative')
    if idle1_w is not None and max_idle_excess_w is not None:
        if not isfinite(max_idle_excess_w) or max_idle_excess_w < 0:
            raise ValueError('Supply settling tolerance must be finite and non-negative')
        excess = abs(values['idle1'] - idle1_w)
        if not isfinite(excess) or excess > max_idle_excess_w:
            raise ValueError(f'After-edge supply draw did not settle to static leakage: '
                             f'idle1={values["idle1"]:.6g}W vs static={idle1_w:.6g}W')
    base0 = values['idle0'] if idle0_w is None else idle0_w
    base1 = values['idle1'] if idle1_w is None else idle1_w
    leakage = 1e-12*((CENTER_PS-START_PS)*base0 + (END_PS + extra_ps - CENTER_PS)*base1)
    external = load_ff*1e-15*voltage*(values['q_after'] - values['q_before']) if event.q1 > event.q0 else 0.
    return dict(event=asdict(event), slew_ps=slew_ps, load_ff=load_ff, gross_j=values['gross'],
                leakage_j=leakage, external_j=external,
                internal_j=values['gross']-leakage-external, observations=values)


def prepare(folder, name, corner):
    folder.mkdir(parents=True, exist_ok=True)
    (folder/'dut.cdl').write_text(corner_cdl(cdl(build(name)), corner))
    for model in MODELS:
        target = folder/model
        target.write_bytes((ROOT/'models/lib'/model).read_bytes())


def capture(folder, binary, stimulus):
    stimulus_path = folder/'event.cir'
    stimulus_path.write_text(stimulus)
    wave = folder/'waveform.raw'
    wave.unlink(missing_ok=True)
    start = time.monotonic()
    result = subprocess.run([str(binary), '-n', '-b', stimulus_path.name], cwd=folder,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            env=ENV, timeout=120)
    seconds = time.monotonic()-start
    (folder/'event.log').write_text(result.stdout)
    if result.returncode or not wave.is_file():
        raise ValueError('Native supply measurement failed')
    data = wave.read_bytes()
    # Drop ngspice's wall-clock Date field while retaining vector metadata.
    stable = re.sub(rb'(?m)^Date: [^\n]*\n', b'', data, count=1)
    return result.stdout, digest(stable), seconds


def simulate(folder, binary, name, spec, corner, event, slew_ps, load_ff):
    stimulus = deck(name, spec, corner, event, slew_ps, load_ff)
    log, waveform, seconds = capture(folder, binary, stimulus)
    row = account(measure_log(log), corner_conditions(corner)[0], event, slew_ps, load_ff)
    return dict(row, waveform_sha256=waveform, deck_sha256=digest(stimulus.encode())), seconds


def simulator():
    return Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).resolve()/'bin/ngspice'


def static_deck(name, spec, corner, before, q0, *, selected=None):
    from generators.klayout.release import kit_version

    voltage, temp, _ = corner_conditions(corner)
    output = spec['output']
    lines = [
        'Standard-cell settled leakage', '.include dut.cdl', f'.lib {power_model(corner)} {corner}',
        f'.temp {temp}', '.options tnom=27 reltol=1e-5', f'VDD VDD 0 {voltage:.16g}',
        'VSS VSS 0 0',
    ]
    vectors = stages(spec, before, q0)
    for pin in spec['inputs']:
        bit = vectors[0][1][pin]
        points = [(0, bit)]
        for center, state in vectors[1:]:
            new = state[pin]
            if new != bit:
                points.extend(((center-40/1.2, bit), (center+40/1.2, new)))
                bit = new
        signal = (f'{bit*voltage:.16g}' if len(points) == 1 else
                  'PWL(' + ' '.join(f'{t:.16g}p {b*voltage:.16g}' for t, b in points) + ')')
        lines.append(f'VIN_{pin} {pin} 0 {signal}')
    draw = f'let draw = {-voltage:.16g} * i(VDD)'
    write_wave = f'write waveform.raw v({output}) i(VDD)'
    lines += [
        'Xdut ' + ' '.join([*spec['inputs'], output, 'VDD', 'VSS', name]),
        f'Cload {output} 0 4f', '.control',
    ]
    if (kit_version() if selected is None else selected) < (6, 0):
        return '\n'.join([
            *lines, 'tran 1p 6n 0 1p', draw, 'meas tran bias avg draw from=5n to=6n',
            f'meas tran low min v({output}) from=5n to=6n',
            f'meas tran high max v({output}) from=5n to=6n',
            write_wave, 'quit', '.endc', '.end', '',
        ])

    error_ratio = (f'abs(candidate_bias - prior_bias) / '
                   f'({STATIC_DRIFT_FRACTION} * max(abs(prior_bias), {STATIC_ROUNDOFF_W}))')
    retry = [
        'tran 5p 256n 0 5p', draw,
        'meas tran prior_bias avg draw from=254n to=255n',
        'meas tran candidate_bias avg draw from=255n to=256n',
        'set bias_start = 255n', 'set bias_stop = 256n',
    ]
    if spec.get('sequential') == 'ff' and before.get('RN') == 0:
        # Asserted reset fixes the stored state for an independent operating
        # point. Restore the initialization vector before running transients.
        lines += [f'alter VIN_{pin} dc = {bit*voltage:.16g}' for pin, bit in before.items()]
        lines += ['op', f'let bias = {-voltage:.16g} * i(VDD)', 'set reset_bias = $&bias',
                  f'let low = v({output})', 'let high = low', 'set reset_plot = $curplot']
        lines += [f'alter VIN_{pin} dc = {bit*voltage:.16g}' for pin, bit in vectors[0][1].items()]
        dc_error = (f'abs(candidate_bias - $reset_bias) / '
                    f'({STATIC_RESET_DC_FRACTION} * max(abs($reset_bias), {STATIC_ROUNDOFF_W}))')
        error_ratio = f'max({error_ratio}, {dc_error})'
        # A forced reset permits a DC measurement when the transient
        # disagrees with that operating point.
        retry = ['setplot $reset_plot', 'print bias low high', write_wave, 'quit']
    lines += [
        'tran 1p 6n 0 1p',
        draw, 'meas tran prior_bias avg draw from=4n to=5n',
        'meas tran initial_bias avg draw from=5n to=6n',
        'let candidate_bias = initial_bias', 'set bias_start = 5n', 'set bias_stop = 6n',
        f'if {error_ratio} > 1', *(f'  {command}' for command in retry), 'end',
        # Only emit a transient bias after its windows agree.
        f'if {error_ratio} <= 1',
        '  meas tran bias avg draw from=$bias_start to=$bias_stop',
        f'  meas tran low min v({output}) from=$bias_start to=$bias_stop',
        f'  meas tran high max v({output}) from=$bias_start to=$bias_stop',
        'else', '  echo Static leakage did not converge', 'end',
        write_wave, 'quit', '.endc', '.end', '',
    ]
    return '\n'.join(lines)


def static(folder, binary, name, spec, corner, before, q0, *, selected=None):
    stimulus = static_deck(name, spec, corner, before, q0, selected=selected)
    log, waveform, seconds = capture(folder, binary, stimulus)
    if 'Static leakage did not converge' in log:
        raise ValueError('Static leakage did not converge')
    pairs = re.findall(r'(?m)^\s*(bias|low|high)\s*=\s*(\S+)', log)
    values = {key: float(value) for key, value in pairs}
    if len(pairs) != 3 or values.keys() != {'bias', 'low', 'high'} or not all(
            isfinite(value) for value in values.values()):
        raise ValueError('Missing, duplicate or nonfinite leakage measurement')
    voltage = corner_conditions(corner)[0]
    if any(abs(values[k]-q0*voltage) > SETTLE_V_FRACTION*voltage for k in ('low', 'high')):
        raise ValueError(f'Incorrect static output: {values}')
    return dict(state=list(before.items()), q=q0, leakage_w=values['bias'], observations=values,
                waveform_sha256=waveform, deck_sha256=digest(stimulus.encode())), seconds
