# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Dense cut-off coupons at the first admissible DBU pitch for each block."""
from pathlib import Path
import subprocess
import sys
import json
import math
import os
import time
import resource

from checks.pex.complete_mesh_proof import emitted, errors, field_reference
from checks.pex.complete_proof import native
from checks.pex.complete_truncation import block, reciprocity, verify_truncation
from generators.pex.coefficients import Coefficients
from generators.pex.complete_mesh import chosen_grid
from generators.pex.complete_sections import CONDUCTOR_LIMITS, unknown_limit
from generators.pex.extract import technology


def densest(provider, levels):
    max_conductors = CONDUCTOR_LIMITS[levels]
    dbu = technology()['dbu_nm']
    layers = [f'metal{i}' for i in range(4,4+levels)]
    env = {l:provider.environment(l)[2] for l in layers}
    item = {l:provider.environment(l)[0] for l in layers}
    w = item[layers[0]]['minimum_width']
    pitch_min = w+item[layers[0]]['minimum_spacing']
    offsets = {l:(i%2)*pitch_min/2 for i,l in enumerate(layers)}
    def members(owner, pitch):
        result = []
        for layer in layers:
            reach = min(item[layer]['cutoff'],item[owner]['cutoff'])+w
            delta = offsets[layer]-offsets[owner]
            result.extend((layer,k) for k in range(math.ceil((-reach-delta)/pitch),
                                                    math.floor((reach-delta)/pitch)+1))
        return tuple(result)
    def wires(indices, pitch):
        return [(l,k*pitch+offsets[l],k*pitch+offsets[l]+w) for l,k in indices]
    # Evaluate every DBU candidate. Once the count admits a candidate, reject
    # on actual grid sizes. No monotonicity of the selected mesh is assumed.
    previous = None
    for tick in range(round(pitch_min/dbu), math.ceil(2*max(v['cutoff'] for v in item.values())/dbu)+1):
        pitch = tick*dbu
        windows = [members(l,pitch) for l in layers]
        counts = list(map(len,windows))
        sizes = []
        if max(counts) <= max_conductors:
            for indices in reversed(windows):
                g = chosen_grid(wires(indices,pitch),env)
                sizes.append(g.unknowns)
                if g.unknowns > unknown_limit(levels,g.physical):
                    break
            else:
                # Keep a complete interior window on every level. The designated
                # central owner is on the first level. One more conductor than
                # twice its window is enough, rounded up to complete columns.
                radius = max(abs(k) for window in windows for _, k in window)
                n = max(2*radius+1, (2*counts[0])//levels + 1)
                columns = range(-(n//2), n-n//2)
                labels = [(layer,k) for layer in layers for k in columns]
                drawn = wires(labels,pitch)
                ids = {label:i for i,label in enumerate(labels)}
                return dict(name=f'densest-{levels}',wires=drawn,per_layer=n,central_index=n//2,
                            central_members=[ids[t] for t in windows[0]],pitch_nm=pitch,
                            interior_counts=counts,interior_unknowns=sizes[::-1],preceding=previous)
        previous = dict(pitch_nm=pitch,counts=counts,unknowns_tried=sizes)
    raise ValueError('No admissible regular block')


def guarded_reference(case, divisions, address_guard, limit_bytes):
    # References run serially in fresh processes. The address-space ceiling
    # also bounds resident storage, including library and factor workspace.
    if address_guard:
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        resource.setrlimit(resource.RLIMIT_AS,(limit_bytes,hard))
    try:
        return field_reference((dict(case,external_memory_guard=True),divisions))
    except (MemoryError, RuntimeError) as exc:
        if isinstance(exc, RuntimeError) and 'memory' not in str(exc).lower():
            raise
        return dict(memory_error=str(exc),divisions=divisions,
                    peak_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024)


def reference_process(plan, output, divisions, address_guard, limit_bytes):
    case = json.loads(Path(plan).read_text())
    start_load = os.getloadavg()
    start = time.monotonic()
    row = guarded_reference(case,divisions,address_guard,limit_bytes)
    status = Path('/proc/self/status').read_text().splitlines()
    hwm = next(int(s.split()[1])*1024 for s in status if s.startswith('VmHWM:'))
    row.update(rusage_peak_bytes=row['peak_bytes'],peak_bytes=hwm,
               seconds=time.monotonic()-start,start_load=start_load)
    row['address_guard'] = address_guard
    Path(output).write_text(json.dumps(row,allow_nan=False))


def reference_attempt(plan,output,divisions,address_guard,limit_bytes):
    argv = [sys.executable,'-c',
            'import sys; from checks.pex.complete_dense_proof import reference_process; '
            'reference_process(sys.argv[1],sys.argv[2],int(sys.argv[3]),sys.argv[4]=="address",int(sys.argv[5]))',
            str(plan),str(output),str(divisions),'address' if address_guard else 'resident',str(limit_bytes)]
    # Retry a virtual allocation failure without the address limit. Leave room
    # between resident samples and preserve subprocess failures separately from
    # memory refusals. SuperLU may terminate before Python can save a matrix.
    load = os.getloadavg()
    start_ns = time.time_ns()
    start = time.monotonic()
    observer = Path('/proc/self/status').read_text().splitlines()
    observer_peak = next(int(line.split()[1])*1024 for line in observer if line.startswith('VmHWM:'))
    resident_limit = min(limit_bytes,16_000_000_000-observer_peak)
    high = 0
    stopped = False
    log = output.with_suffix('.address.log' if address_guard else '.resident.log')
    with log.open('w') as messages, subprocess.Popen(argv,stdout=messages,stderr=subprocess.STDOUT) as process:
        status = Path('/proc')/str(process.pid)/'status'
        while process.poll() is None:
            try:
                lines = status.read_text().splitlines()
            except (FileNotFoundError, ProcessLookupError):
                continue
            high = max(high,next((int(s.split()[1])*1024 for s in lines if s.startswith('VmHWM:')),0))
            if not address_guard and high >= resident_limit-64_000_000:
                process.kill()
                process.wait()
                stopped = True
                break
            time.sleep(.01)
    if stopped or process.returncode:
        row = dict(divisions=divisions,peak_bytes=high,address_guard=address_guard)
        if stopped:
            row.update(memory_error='resident memory guard reached',headroom_bytes=64_000_000)
        else:
            row.update(process_failure=process.returncode)
    else:
        row = json.loads(output.read_bytes())
    row.update(single_process_limit_bytes=limit_bytes,observer_peak_bytes=observer_peak,
               serial_tree_upper_estimate_bytes=observer_peak+row['peak_bytes'],
               start_load=load,start_unix_ns=start_ns,end_unix_ns=time.time_ns(),
               seconds=time.monotonic()-start)
    output.write_text(json.dumps(row,allow_nan=False))
    return row


def compare_block(case,work):
    name = case['name']
    plan = work/(name+'-plan.json')
    dense = name.startswith('densest-')
    plan.write_text(json.dumps(dict(case, symmetric_reference=dense)))
    attempts = []
    row = dict(case=case,reference_attempts=attempts)
    truth = reference_attempt(plan,work/f'{name}-ref-24.json',24,False,8_000_000_000)
    attempts.append({k:v for k,v in truth.items() if k not in ('total','substrate','mutual')})
    if 'process_failure' in truth:
        return dict(row,unrun='whole-block reference process failed; see its log')
    if 'total' not in truth:
        return dict(row,unrun='24-division whole-block reference reached its memory limit')
    return compare_product(case,work,truth,row)


def compare_product(case,work,truth,row):
    name = case['name']
    row['whole_reference'] = truth
    try:
        got, = native([case],work/name,work/'store',measure_resources=True)
    except (ValueError,subprocess.CalledProcessError) as error:
        timing = work/name/'timing.json'
        resources = json.loads(timing.read_bytes()) if timing.exists() else {}
        reason = 'native writer reached the product memory guard' if resources.get('memory_stop') else str(error)
        messages = work/name/'command.log'
        if messages.is_file():
            reason = next((s for s in messages.read_text().splitlines() if 'admitted section reached' in s),reason)
        return dict(row,unrun=reason,product_resources=resources)
    actual = emitted(case,got)
    obs = errors(case['wires'],actual,truth)
    from collections import Counter
    row.update(exemptions=dict(Counter(e['kind'] for e in obs if e.get('exempt'))),actual=actual,errors=obs,report=got['report'],
               product_resources=json.loads((work/name/'timing.json').read_text()))
    if got['report']['fallback_count']:
        return dict(row,unrun='fallback prevented a directed complete-window comparison')
    row['reciprocity'] = reciprocity(got['report'],truth)
    return row


def verify_reference_order(provider, work):
    case = block(provider,1,128)
    plan = work/'ordering-plan.json'
    readings = []
    for reordered in (False,True):
        plan.write_text(json.dumps(dict(case,symmetric_reference=reordered)))
        result = reference_attempt(plan,work/f'ordering-{int(reordered)}.json',24,False,8_000_000_000)
        if 'total' not in result:
            raise ValueError('Whole-reference permutation control did not solve')
        readings.append(result)
    original, changed = readings
    differences = []
    def compare(field,terminals,before,after,scale):
        delta = abs(after-before)
        differences.append(dict(field=field,terminals=terminals,absolute_F_per_m=delta,
                                normalized=delta/scale,relative=delta/abs(before) if before else None))
    for i,total in enumerate(original['total']):
        for field in ('substrate','total'):
            compare(field,[i],original[field][i],changed[field][i],total)
        for j,other in enumerate(original['total'][:i]):
            for src,dst in ((i,j),(j,i)):
                compare('mutual',[src,dst],original['mutual'][src][dst],changed['mutual'][src][dst],
                        math.sqrt(total*other))
    measured = max(d['normalized'] for d in differences)
    (work/'ordering.json').write_text(json.dumps(dict(case=case['name'],max_normalized_difference=measured,
                                                    differences=differences)))
    if measured > 1e-10:
        raise ValueError('Whole-reference permutation changed the discrete solution')


def truncation(work,mesh_work=None):
    """Use the original 24-division whole reference for every block."""
    p = Coefficients()
    work.mkdir(parents=True,exist_ok=True)
    verify_reference_order(p, work)
    rows = []
    for levels in (1,2,3):
        for case in (densest(p,levels),block(p,levels,128)):
            row = compare_block(case,work)
            (work/(case['name']+'-comparison.json')).write_text(json.dumps(row,allow_nan=False))
            rows.append(row)
            print(case['name'],case.get('pitch_nm'),len(case['wires']),row['reference_attempts'],
                  row.get('unrun','compared'),flush=True)
    (work/'truncation.json').write_text(json.dumps(rows,allow_nan=False))
    verify_truncation(rows)

