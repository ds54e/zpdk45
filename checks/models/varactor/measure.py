# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native terminal-admittance and charge-cycle measurements; raw data in build."""
from itertools import pairwise
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import mkdtemp

from checks.common import ROOT, single_thread_env
from checks.mixed.execution import timed_run
from generators.pcells.passive import var_nmos
from generators.pcells.tapvia import Inputs
from generators.pex.rules import number
from models.passive.varactor import FREQUENCY, validate_geometry

DECK_HANG_GUARD_S = 90

def simulator():
    return str(Path(os.environ['TOOLS_PREFIX'])/'bin/ngspice')


def invoke(out, text, *, refusal=False):
    return _invoke(out, text, refusal=refusal)[1]


def _invoke(out, text, *, refusal=False):
    out.mkdir(parents=True, exist_ok=True)
    work = Path(mkdtemp(prefix='attempt-', dir=out))
    (work/'bench.cir').write_text(text)
    result = timed_run([simulator(), '-n', '-b', 'bench.cir'], work/'ngspice.log',
                       case=out.name, mode='varactor-refusal' if refusal else 'varactor',
                       cwd=work, capture_output=True, text=True, timeout=DECK_HANG_GUARD_S, env=single_thread_env())
    log = result.stdout+'\n'+result.stderr
    (work/'ngspice.log').write_text(log)
    if result.returncode < 0:
        raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
    failed = result.returncode != 0 or bool(re.search(
        r'(?im)^\s*(?:error|fatal)|no such|unknown parameter|not converg|timestep too small|out of range|\bnan\b', log))
    if refusal:
        assert failed, 'invalid instance was accepted'
    else:
        assert not failed, 'native varactor simulation failed: '+out.name
    return work, log


def table(path, expected_vectors, count=None):
    with path.open() as handle:
        observed_vectors = tuple(handle.readline().split())
        if observed_vectors != expected_vectors:
            location = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
            raise AssertionError(
                f'vector mismatch in {location} (expected {" ".join(expected_vectors)!r}, '
                f'observed {" ".join(observed_vectors)!r})'
            )
        values = [list(map(float, line.split())) for line in handle]
    assert values and (count is None or len(values) == count), 'missing measurement rows'
    assert all(len(row) == len(expected_vectors) and all(map(math.isfinite, row))
               for row in values), 'invalid measurement'
    return values


def header(library, corner, temperature, params, well=.2, *, multiplier=None, parallel=1):
    instance = ' '.join(f'{k}={float(value):.17g}' for k,value in params.items())
    if multiplier is not None:
        instance += f' M={multiplier}'
    return ['* Project-authored two-terminal varactor measurement',
            f'.lib "{Path(library).resolve()}" {corner}', f'.temp {temperature}',
            '.options reltol=1e-9 abstol=1e-18 vntol=1e-12',
            *[f'Xv{index if parallel > 1 else ""} g nw var_nmos '+instance for index in range(parallel)],
            f'Vw nw 0 {well:.17g}', f'Vg g 0 {well:.17g} ac 1']


def ac(out, library, corner, temperature, params, biases, **instances):
    lines = header(library,corner,temperature,params,**instances)
    lines += ['.control', 'set noaskquit', 'set numdgt=17', 'set wr_singlescale', 'set wr_vecnames']
    for n, voltage in enumerate(biases):
        lines += [f'alter Vg dc = {voltage+.2:.17g}', f'ac lin 1 {FREQUENCY:g} {FREQUENCY:g}',
                  f'wrdata sample-{n}.dat imag(i(Vg)) imag(i(Vw))']
    work, _ = _invoke(out, '\n'.join(lines+['quit', '.endc', '.end', '']))
    rows = []
    for n, voltage in enumerate(biases):
        frequency, gate, well = table(
            work/f'sample-{n}.dat', ('frequency', 'imag(i(Vg))', 'imag(i(Vw))'), count=1
        )[0]
        assert frequency == FREQUENCY, 'wrong probe frequency'
        cap = -gate/(2*math.pi*frequency)
        assert cap > 0, 'wrong capacitance sign'
        assert abs(gate+well) < 1e-9*abs(gate), 'terminal charge is not conserved'
        rows.append(dict(voltage_v=voltage, capacitance_f=cap))
    return rows


def distributed_bridge_ac(out, library, corner, temperature, params, *,
                          frequency_hz=FREQUENCY, voltage_v=0., well_v=.2):
    """Compare a first-finger drive through the drawn poly bridges with lumped C(V).

    W and L are per-finger dimensions in nm, as in the shipped subcircuit.
    """
    validate_geometry(params)
    if not math.isfinite(frequency_hz) or frequency_hz <= 0:
        raise ValueError('frequency must be finite and positive')
    gate_v = well_v + voltage_v
    if not math.isfinite(gate_v):
        raise ValueError('gate and well biases must be finite')

    width, length, fingers = float(params['W']), float(params['L']), int(params['NF'])
    inputs = Inputs()
    poly = inputs.layers['poly']
    # The repeated bridge is the gap between the two fingers under the strap.
    layout = var_nmos(W=width, L=length, NF=2)
    left, right, strap = sorted(
        (r for r in layout.rectangles
         if (r.layer, r.datatype) == (poly['gds_layer'], poly['purposes']['drawing'])),
        key=lambda r: (r.y1, r.x1),
    )
    assert left.y1 == right.y1 < strap.y1 and left.x2 < right.x1, 'unexpected poly strap geometry'
    bridge_length = float((right.x1 - left.x2) * inputs.dbu_nm)
    bridge_width = float((strap.y2 - strap.y1) * inputs.dbu_nm)
    stack_poly = next(row for row in inputs.stack if row['name'] == 'poly')
    sheet_resistance = number(stack_poly['sheet_res_ohm_sq'], 'poly.sheet_res_ohm_sq')
    bridge_ohms = sheet_resistance * bridge_length / bridge_width

    lines = header(library, corner, temperature, dict(W=width, L=length, NF=1), well=well_v)
    lines[-1] = f'Vg g 0 {gate_v:.17g} ac 1'
    size = f'W={width:.17g} L={length:.17g}'
    lines += [f'Xintrinsic gi nw var_nmos {size} NF={fingers}',
              f'Vintrinsic gi 0 {gate_v:.17g} ac 1']
    previous_gate = 'g'
    for finger in range(1, fingers):
        gate = f'g{finger}'
        lines += [f'Rbridge{finger} {previous_gate} {gate} {bridge_ohms:.17g}',
                  f'Xfinger{finger} {gate} nw var_nmos {size} NF=1']
        previous_gate = gate
    vectors = ('frequency', 'imag(i(Vg))', 'imag(i(Vintrinsic))')
    lines += ['.control', 'set numdgt=17', 'set wr_singlescale', 'set wr_vecnames',
              f'ac lin 1 {frequency_hz:.17g} {frequency_hz:.17g}',
              'wrdata bridge.dat ' + ' '.join(vectors[1:]), 'quit', '.endc', '.end', '']
    work, _ = _invoke(out, '\n'.join(lines))
    frequency, gate_current, intrinsic_current = table(work/'bridge.dat', vectors, count=1)[0]
    assert math.isclose(frequency, frequency_hz, rel_tol=1e-12), 'wrong probe frequency'
    effective = -gate_current/(2*math.pi*frequency)
    intrinsic = -intrinsic_current/(2*math.pi*frequency)
    assert effective > 0 and intrinsic > 0, 'wrong capacitance sign'
    return dict(geometry=dict(w_nm=width, l_nm=length, nf=fingers),
                corner=corner, temperature_c=temperature, frequency_hz=frequency,
                gate_v=gate_v, well_v=well_v, voltage_v=voltage_v,
                bridge_length_nm=bridge_length, bridge_width_nm=bridge_width,
                bridge_resistance_ohm=bridge_ohms, intrinsic_capacitance_f=intrinsic,
                effective_capacitance_f=effective, effective_ratio=effective/intrinsic)


def transient(out, library, corner, temperature, params, **instances):
    lines = header(library,corner,temperature,params,**instances)
    # A project probe cycle spans the entire validated voltage interval. Four
    # cycles expose initialization and permit checking three complete cycles.
    lines[-1] = 'Vg g 0 sin(-.3 1.5 1e6)'
    lines += ['.options method=gear maxord=2']
    lines += ['.control','set numdgt=17','set wr_singlescale','set wr_vecnames',
              'tran 0.5n 4u 0 0.5n', 'wrdata transient.dat i(Vg) i(Vw) v(g,nw)',
              'quit','.endc','.end','']
    work, _ = _invoke(out,'\n'.join(lines))
    rows = table(work/'transient.dat', ('time', 'i(Vg)', 'i(Vw)', 'v(g,nw)'))
    for sample, (previous, current) in enumerate(pairwise(rows), start=2):
        if current[0] <= previous[0]:
            raise AssertionError(
                f'transient time must be strictly increasing at samples {sample - 1} and {sample} '
                f'({previous[0]} s, {current[0]} s)'
            )

    def current_at(t):
        for a,b in zip(rows,rows[1:]):
            if a[0] <= t <= b[0]:
                w=(t-a[0])/(b[0]-a[0])
                return a[1]*(1-w)+b[1]*w
        raise AssertionError('missing cycle boundary')
    cycles=[]
    for cycle in range(1,4):
        lo,hi=cycle/1e6,(cycle+1)/1e6
        cycle_rows = [row for row in rows if lo < row[0] < hi]
        assert any(row[3] < 0 for row in cycle_rows), f'cycle {cycle} missing negative swing in v(g,nw)'
        assert any(row[3] > 0 for row in cycle_rows), f'cycle {cycle} missing positive swing in v(g,nw)'
        samples = (
            [(lo, current_at(lo))]
            + [(row[0], row[1]) for row in cycle_rows]
            + [(hi, current_at(hi))]
        )
        signed=sum((b[0]-a[0])*(a[1]+b[1])/2 for a,b in zip(samples,samples[1:]))
        absolute=sum((b[0]-a[0])*(abs(a[1])+abs(b[1]))/2 for a,b in zip(samples,samples[1:]))
        assert absolute > 0, 'no transient charge delivered'
        cycles.append(dict(cycle=cycle, returned_charge_error_c=signed,
                           absolute_transferred_charge_c=absolute, relative_error=abs(signed)/absolute))
    peak=max(abs(r[1]) for r in rows)
    assert max(abs(r[1]+r[2]) for r in rows) < 1e-9*peak, 'unequal transient terminal currents'
    return cycles
