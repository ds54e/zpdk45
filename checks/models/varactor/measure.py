# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native terminal-admittance and charge-cycle measurements; raw data in build."""
import math
import os
from pathlib import Path
import re
import subprocess

from models.passive.varactor import FREQUENCY


def simulator():
    return str(Path(os.environ['TOOLS_PREFIX'])/'bin/ngspice')


def invoke(out, text, *, refusal=False):
    out.mkdir(parents=True, exist_ok=True)
    (out/'bench.cir').write_text(text)
    result = subprocess.run([simulator(), '-n', '-b', 'bench.cir'], cwd=out,
                            capture_output=True, text=True, timeout=90)
    log = result.stdout+'\n'+result.stderr
    (out/'ngspice.log').write_text(log)
    failed = result.returncode != 0 or bool(re.search(
        r'(?im)^\s*(?:error|fatal)|no such|unknown parameter|not converg|timestep too small|out of range|\bnan\b', log))
    if refusal:
        assert failed, 'invalid instance was accepted'
        return log
    assert not failed, 'native varactor simulation failed: '+out.name
    return log


def table(path, columns, count=None):
    lines = path.read_text().splitlines()
    values = [list(map(float, line.split())) for line in lines[1:]]
    assert values and (count is None or len(values) == count), 'missing measurement rows'
    assert all(len(row) == columns and all(map(math.isfinite,row)) for row in values), 'invalid measurement'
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
    invoke(out, '\n'.join(lines+['quit', '.endc', '.end', '']))
    rows = []
    for n, voltage in enumerate(biases):
        frequency, gate, well = table(out/f'sample-{n}.dat',3,1)[0]
        assert frequency == FREQUENCY, 'wrong probe frequency'
        cap = -gate/(2*math.pi*frequency)
        assert cap > 0, 'wrong capacitance sign'
        assert abs(gate+well) < 1e-9*abs(gate), 'terminal charge is not conserved'
        rows.append(dict(voltage_v=voltage, capacitance_f=cap))
    return rows


def transient(out, library, corner, temperature, params, **instances):
    lines = header(library,corner,temperature,params,**instances)
    # A project probe cycle spans the entire validated voltage interval. Four
    # cycles expose initialization and permit checking three complete cycles.
    lines[-1] = 'Vg g 0 sin(-.3 1.5 1e6)'
    lines += ['.options method=gear maxord=2']
    lines += ['.control','set numdgt=17','set wr_singlescale','set wr_vecnames',
              'tran 0.5n 4u 0 0.5n', 'wrdata transient.dat i(Vg) i(Vw) v(g,nw)',
              'quit','.endc','.end','']
    invoke(out,'\n'.join(lines))
    rows = table(out/'transient.dat',4)
    def current_at(t):
        for a,b in zip(rows,rows[1:]):
            if a[0] <= t <= b[0]:
                w=(t-a[0])/(b[0]-a[0])
                return a[1]*(1-w)+b[1]*w
        raise AssertionError('missing cycle boundary')
    cycles=[]
    for cycle in range(1,4):
        lo,hi=cycle/1e6,(cycle+1)/1e6
        samples=[(lo,current_at(lo))]+[(r[0],r[1]) for r in rows if lo<r[0]<hi]+[(hi,current_at(hi))]
        signed=sum((b[0]-a[0])*(a[1]+b[1])/2 for a,b in zip(samples,samples[1:]))
        absolute=sum((b[0]-a[0])*(abs(a[1])+abs(b[1]))/2 for a,b in zip(samples,samples[1:]))
        assert absolute > 0, 'no transient charge delivered'
        cycles.append(dict(cycle=cycle, returned_charge_error_c=signed,
                           absolute_transferred_charge_c=absolute, relative_error=abs(signed)/absolute))
    peak=max(abs(r[1]) for r in rows)
    assert max(abs(r[1]+r[2]) for r in rows) < 1e-9*peak, 'unequal transient terminal currents'
    return cycles
