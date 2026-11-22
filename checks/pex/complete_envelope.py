# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Serial, cold measurements of the ordinary solve on real owner windows."""
import gzip
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

from generators.pex.coefficients import Coefficients
from generators.pex.complete_mesh import canonical, chosen_grid
from generators.pex.complete_sections import Run, windows
from generators.pex.rules import ROOT


def solve_probe(plan, result):
    from generators.pex.complete_order import obtain
    request = json.loads(Path(plan).read_bytes())
    wires = request["wires"]
    provider = Coefficients()
    env = {l:provider.environment(l)[2] for l, _, _ in wires}
    grid = chosen_grid([w for w, _ in canonical(wires)], env)
    row = dict(wires=wires, conductors=len(wires), unknowns=grid.unknowns,
               cells=grid.cells, divisions=grid.resolution, physical=grid.physical)
    Path(result).write_text(json.dumps(row))
    matrix, solved, _ = obtain(None, (None, grid.mesh))
    if solved != 1 or matrix.unknowns != grid.unknowns:
        raise ValueError('Cold probe did not solve the specified grid')
    status = Path('/proc/self/status').read_text().splitlines()
    row['solve_peak_bytes'] = next(int(v.split()[1])*1024 for v in status if v.startswith('VmHWM:'))
    row['completed'] = True
    Path(result).write_text(json.dumps(row))


def measure(wires, stem):
    plan = stem.with_suffix('.plan.json')
    result = stem.with_suffix('.json')
    plan.write_text(json.dumps(dict(wires=wires)))
    argv = [sys.executable, '-c',
            'import sys; from checks.pex.complete_envelope import solve_probe; '
            'solve_probe(*sys.argv[1:])', str(plan), str(result)]
    load = os.getloadavg()
    start = time.time_ns()
    high = 0
    with stem.with_suffix('.log').open('w') as log, subprocess.Popen(
            argv, stdout=log, stderr=subprocess.STDOUT) as child:
        status = Path('/proc') / str(child.pid) / 'status'
        while True:
            pid, code, usage = os.wait4(child.pid, os.WNOHANG)
            if pid:
                child.returncode = os.waitstatus_to_exitcode(code)
                break
            try:
                lines = status.read_text().splitlines()
            except (FileNotFoundError, ProcessLookupError):
                continue
            if not result.is_file():
                time.sleep(.01)
                continue
            high = max(high, next((int(v.split()[1])*1024 for v in lines
                                   if v.startswith('VmHWM:')), 0))
            if high >= 1_936_000_000:
                child.kill()
            time.sleep(.01)
    row = json.loads(result.read_bytes())
    row.update(exit=child.returncode,
               peak_bytes=max(high,row.get("solve_peak_bytes",0)), wait4_peak_bytes=usage.ru_maxrss*1024,
               start_load=load,
               start_unix_ns=start, seconds=(time.time_ns()-start)/1e9)
    result.write_text(json.dumps(row))
    if child.returncode and high < 1_936_000_000:
        raise ValueError(f'Envelope probe failed: {stem.name}')
    return row



def historical_trials():
    with gzip.open(ROOT/'checks/pex/complete_memory_trials.json.gz', 'rt') as source:
        return json.load(source)


def specimens(prior):
    """Draw smaller finite buses from the measured edge, interior and aligned families."""
    for row in prior:
        if row['source'] != 'review':
            continue
        wires = sorted(row['wires'], key=lambda wire: (wire[1], wire[0]))
        # Retain consecutive columns. Translation has no effect on the matrix.
        count = math.ceil(len(wires)*.60)
        start = (len(wires)-count)//2
        yield row['name'], wires[start:start+count]
    provider = Coefficients()
    for levels in range(1, 6):
        layers = [f'metal{i}' for i in range(2, 2+levels)]
        rules = {layer:provider.environment(layer)[0] for layer in layers}
        cutoffs = {layer:rule['cutoff'] for layer,rule in rules.items()}
        for variant in ('aligned-wide', 'offset', 'near-edge'):
            runs = []
            for i,layer in enumerate(layers):
                width = rules[layer]['minimum_width']
                pitch = (width+rules[layer]['minimum_spacing'])*(3 if variant=='aligned-wide' else 2)
                shift = 0 if variant=='aligned-wide' else (i % 2)*.5
                for k in range(max(8,40//levels)):
                    low = k*pitch + shift
                    high = low + width*(3 if variant=='aligned-wide' and k%4==0 else 1)
                    runs.append(Run(layer,low,high,f'n{len(runs)}'))
            owners = windows(runs,cutoffs)
            index = len(runs)//2 if variant=='offset' else int(variant=='near-edge')*2
            yield f'{levels}-levels-{variant}', [runs[j].wire for j in owners[index]]


def rates(trials):
    """Round the observed maximum RSS per unknown upwards in 256-byte increments."""
    worst = {}
    for row in trials:
        levels = len({w[0] for w in row['wires']})
        key = (levels, row['physical'])
        rate = math.ceil(row['peak_bytes']/row['unknowns'])
        if key not in worst or rate > worst[key]['bytes_per_unknown']:
            worst[key] = dict(name=row['name'], bytes_per_unknown=rate,
                              rounded_rate=256*math.ceil(rate/256), completed=row['completed'])
    return worst


def calibrate(folder):
    folder.mkdir(parents=True,exist_ok=True)
    historical = historical_trials()
    rows = []
    for index,(name,wires) in enumerate(specimens(historical)):
        row = measure(wires,folder/f'specimen-{index}')
        row.update(name=name, completed=bool(row.get('completed')))
        rows.append(row)
        (folder/'trials.json').write_text(json.dumps(rows))
        print(name,row['unknowns'],row['physical'],row['peak_bytes'],row['exit'],flush=True)
    return rows

def boundary_trials(folder):
    """Measure each reviewed family's largest finite prefix inside its estimated allowance."""
    from generators.pex.complete_sections import BYTES_PER_UNKNOWN, CONDUCTOR_LIMITS, unknown_limit
    folder.mkdir(parents=True,exist_ok=True)
    provider = Coefficients()
    results = []
    for index,trial in enumerate(historical_trials()):
        if trial['source'] != 'review':
            continue
        geometry = trial['wires']
        layers = {w[0] for w in geometry}
        levels = len(layers)
        env = {l:provider.environment(l)[2] for l in layers}
        cutoffs = {l:provider.environment(l)[0]['cutoff'] for l in layers}
        runs = [Run(*w,str(i)) for i,w in enumerate(geometry)]
        possible = [i for i,ids in enumerate(windows(runs,cutoffs)) if len(ids)==len(runs)]
        owner = min(possible,key=lambda i:abs(runs[i].low-(runs[0].low+runs[-1].low)/2))
        nested = sorted(geometry,key=lambda w:abs(w[1]-runs[owner].low))
        for count in range(min(len(nested),CONDUCTOR_LIMITS[levels]),0,-1):
            wires = nested[:count]
            if {w[0] for w in wires} != layers:
                continue
            g = chosen_grid([w for w,_ in canonical(wires)],env)
            if g.physical != trial['physical']:
                continue
            if g.unknowns <= unknown_limit(levels, g.physical):
                break
        else:
            raise ValueError(f"No near-limit specimen for {trial['name']}")
        row = measure(wires,folder/f'boundary-{index}')
        row.update(name='boundary-'+trial['name'],completed=bool(row.get('completed')),
                   estimated_bytes=g.unknowns*BYTES_PER_UNKNOWN)
        results.append(row)
        (folder/'boundary-trials.json').write_text(json.dumps(results))
        print(row['name'],row['unknowns'],row['peak_bytes'],row['exit'],flush=True)
    return results


def alternate_specimens():
    """Offset opposing edges across levels by one DBU while retaining the physical spacing."""
    from generators.pex.extract import technology
    provider = Coefficients()
    dbu = technology()['dbu_nm']
    for levels in range(2,6):
        layers = [f'metal{i}' for i in range(2,2+levels)]
        rules = {l:provider.environment(l)[0] for l in layers}
        cutoffs = {l:r['cutoff'] for l,r in rules.items()}
        for variant in ('edge','interior','near-edge'):
            pitch = max(r['minimum_width']+r['minimum_spacing'] for r in rules.values())
            pitch *= {'edge':6,'interior':2,'near-edge':4}[variant]
            columns = {'edge':36,'interior':48,'near-edge':24}[variant]//levels
            runs = []
            for i,l in enumerate(layers):
                shift = (i%2)*(rules[layers[0]]['minimum_width']+dbu)
                for k in range(columns):
                    a = k*pitch+shift
                    runs.append(Run(l,a,a+rules[l]['minimum_width'],f'n{len(runs)}'))
            idx = {'edge':0,'interior':columns//2,'near-edge':columns//4}[variant]
            ids = windows(runs,cutoffs)[idx]
            yield f'alternate-{levels}-{variant}', [runs[i].wire for i in ids]


def alternate_trials(folder):
    folder.mkdir(parents=True,exist_ok=True)
    rows = []
    for name,wires in alternate_specimens():
        row = measure(wires,folder/name)
        if not row['physical']:
            raise ValueError(f'{name}: alternate-grid calibration did not select the physical grid')
        row.update(name=name,completed=bool(row.get('completed')))
        rows.append(row)
        (folder/'alternate-trials.json').write_text(json.dumps(rows))
    return rows
