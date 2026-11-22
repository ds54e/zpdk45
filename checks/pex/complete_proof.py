# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Complete-section qualification measurements. Numerical sample choices are project values."""
import argparse
import json
import os
from pathlib import Path
import subprocess

from generators.klayout.manifest import executable
from generators.pex.rules import ROOT


def native(cases, folder, store=None, jobs=None, measure_resources=False, streams=1):
    folder.mkdir(parents=True,exist_ok=True)
    if store is not None:
        store = Path(os.environ.get('ZPDK45_CHECK_SECTION_STORE') or
                     os.environ.get('ZPDK45_PEX_SECTION_STORE') or store)
    from checks.common import job_budget
    if streams != 1 and (jobs != 1 or not 2 <= streams <= min(6,job_budget())-1):
        raise ValueError('Numerical streams exceed the allocation with the layout reader')
    job = folder/'request.json'
    job.write_text(json.dumps(dict(cases=cases,folder=str(folder.resolve()),streams=streams,
                                   store=str(store.resolve()) if store else None)))
    runner = folder/'coupon.py'
    runner.write_text('import sys\nfrom pathlib import Path\nimport json\n'
                      +'sys.path.insert(0,'+repr(str(ROOT))+')\n'
                      +'from checks.pex.complete_native import run\n'
                      +'run(json.loads(Path(request).read_text()))\n')
    environment = {**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}
    if jobs is not None:
        if not 1 <= jobs <= min(6, job_budget()):
            raise ValueError('Invalid coupon process allocation')
        environment['ZPDK45_JOBS'] = str(jobs)
    argv = [executable('klayout'),'-b','-r',str(runner.resolve()),'-rd','request='+str(job.resolve())]
    if measure_resources:
        from checks.pex.complete_cost import measure
        # The writer has its own named 64 MB margin. This outer guard catches
        # failures of that supervisor without racing its section diagnostic.
        measure(argv,folder,environment,headroom_bytes=32_000_000)
    else:
        with (folder/'native.log').open('w') as log:
            subprocess.run(argv,stdout=log,stderr=subprocess.STDOUT,env=environment,check=True)
    return [json.loads((folder/(c['name']+'.json')).read_text()) for c in cases]


def matrix(result, n, length=100000):
    import numpy as np
    mat = np.zeros((n,n))
    for c in result['caps']:
        for a,b in ((c['a'],c['b']),(c['b'],c['a'])):
            if a == 'substrate':
                continue
            i = int(a[1:])
            v = c['farads']/(length*1e-9)
            mat[i,i] += v
            if b != 'substrate':
                mat[i,int(b[1:])] -= v
    return mat


def boundary_cases():
    from generators.pex.coefficients import Coefficients
    p = Coefficients()
    patterns = [('shielded',[3]),('one-layer-five',[5]),('one-layer-wide',[3]),
                ('offset-triple',[2,1]),('upper-shield',[2,3]),('lower-shield',[3,2]),
                ('stack',[1,1,1]),('between-buses',[3,1,3]),('bus-over-bus',[3,3]),
                ('aligned-three-buses',[3,3,3]),('wide-below',[1,3,2]),('wide-above',[3,2,1])]
    cases = []
    for name,counts in patterns:
        wires = []
        for k,count in enumerate(counts):
            layer = f'metal{k+1}'
            item = p.environment(layer)[0]
            width = item['minimum_width']
            pitch = width+item['minimum_spacing']
            for i in range(count):
                x = (i-(count-1)/2)*pitch+(k%2)*pitch/2
                w = width
                if (name == 'wide-below' and k == 0 or name == 'wide-above' and k == 2
                        or name == 'one-layer-wide' and i == count-1):
                    w *= 6
                    if count > 1:
                        x += (w-width)/2
                wires.append([layer,x-w/2,x+w/2])
        cases.append(dict(name=name,wires=wires))
    return cases


def boundary(work):
    from checks.pex.boundary_reference import reference
    import numpy as np
    cases = boundary_cases()
    results = native(cases,work/'native',work/'store')
    stack = json.loads((ROOT/'tech/stack.json').read_text())
    rows = []
    for case,result in zip(cases,results,strict=True):
        if result['report']['fallback_count']:
            raise ValueError(f"{case['name']}: boundary coupon fell outside the product envelope")
        wires = case['wires']
        mats = [reference(wires,stack,divisions) for divisions in (12,24)]
        fine = mats[-1]
        extracted = matrix(result,len(wires))
        row = dict(case=case,complete_stretches=result['report']['complete_stretches'],
                   fallback_count=result['report']['fallback_count'],divisions=[12,24],boundary_F_per_m=[m.tolist() for m in mats],
                   extracted_F_per_m=extracted.tolist(),observations=[])
        for i in range(len(wires)):
            for j in range(i,len(wires)):
                row['observations'].append(dict(i=i,j=j,exempt=bool(i!=j and
                    abs(fine[i,j])<.01*min(fine[i,i],fine[j,j])),
                    refinement=float(mats[0][i,j]/fine[i,j]-1),
                    relative=float(extracted[i,j]/fine[i,j]-1)))
        rows.append(row)
        (work/'boundary.json').write_text(json.dumps(rows))
    for field in ('refinement','relative'):
        for diagonal in (True,False):
            peak = max(((abs(v[field]),r['case']['name'],v) for r in rows for v in r['observations']
                        if (v['i']==v['j'])==diagonal and not v['exempt']),key=lambda x:x[0])
            print(field,diagonal,peak,flush=True)
    failures = boundary_failures(rows)
    (work/'boundary-failures.json').write_text(json.dumps(failures))
    if failures:
        raise ValueError('Boundary reference or comparison exceeded an acceptance line')


def boundary_failures(rows):
    failures = []
    for row in rows:
        for obs in row['observations']:
            if (abs(obs['refinement']) >= .005 or
                not obs['exempt'] and abs(obs['relative']) > (.03 if obs['i']==obs['j'] else .05)):
                failures.append(dict(case=row['case']['name'],**obs))
    return failures


def main():
    from checks.common import job_budget
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage',choices=['boundary','mesh','truncation','controls','corpus-inputs','corpus','preservation','cost','all','regroupings'],required=True)
    parser.add_argument('--work',type=Path,required=True)
    parser.add_argument('--mesh-work',type=Path)
    parser.add_argument('--pilot', type=Path)
    args = parser.parse_args()
    # Concurrent native writers each retain the reader and one numerical process.
    budget = min(6, job_budget())
    writers = max(1, budget//2)
    if args.stage == 'corpus-inputs':
        from checks.pex.complete_corpus import preflight
        preflight(args.pilot,args.work)
    elif args.stage == 'all':
        from checks.pex.complete_record import generate
        generate(args.work,budget)
    elif args.stage == 'cost':
        from checks.pex.complete_cost import cost
        cost(args.work)
    elif args.stage == 'preservation':
        from checks.pex.complete_preservation import preservation
        preservation(args.work,max(1,budget-1))
    elif args.stage == 'regroupings':
        from checks.pex.complete_corpus import regroupings
        regroupings(args.pilot,args.work,writers)
    elif args.stage == 'corpus':
        from checks.pex.complete_corpus import replay
        replay(args.pilot, args.work, writers)
    elif args.stage == 'controls':
        from checks.pex.complete_controls import run
        run(args.work)
    elif args.stage == 'truncation':
        from checks.pex.complete_dense_proof import truncation
        truncation(args.work, args.mesh_work or args.work.parent/'b')
    elif args.stage == 'mesh':
        from checks.pex.complete_mesh_proof import mesh_proof
        mesh_proof(args.work,args.pilot,budget)
    else:
        boundary(args.work)

