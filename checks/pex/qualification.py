# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Explicit, infrequent full-solver qualification; never a routine check sweep.

Regenerate with the pinned Python:
python -m generators.pex.qualify --work build/pex-qualification --jobs 6
The output record contains reference solutions, not extraction coefficients.
"""
from concurrent.futures import ProcessPoolExecutor
import gzip
import hashlib
import itertools
import json
from pathlib import Path
import sys
import time

from checks.common import job_budget
from checks.pex.coupling import array_comparison, solved, spacing_for, wide_and_substrate
from generators.pex.coefficients import Coefficients, identities, inventory
from generators.pex.rules import ROOT

RECORD=ROOT/'generators/pex/qualification.json.gz'
REGENERATE='python -m generators.pex.qualify --work build/pex-qualification --jobs 6'


def canonical(document):
    return json.dumps(document,sort_keys=True,separators=(',',':'),allow_nan=False).encode()


def analog_observations(work, jobs):
    """Measure one batch and separate cold CLI extractions at its process budget."""
    import tempfile
    from checks.common import command
    from generators.klayout.manifest import executable
    folder=Path(tempfile.mkdtemp(prefix='analog-',dir=work)).resolve()
    runner=folder/'run.py'
    runner.write_text('import sys\nsys.path.insert(0,'+repr(str(ROOT))+')\n'
        'from checks.pex.field_native import run\nrun('+repr(str(folder))+')\n')
    env = ['env', '-u', 'ZPDK45_PEX_SECTION_STORE', f'ZPDK45_JOBS={jobs}']
    command([*env, executable('klayout'), '-b', '-r', runner], folder/'native.log')
    analog = json.loads((folder/'analog.json').read_text())
    assert analog['jobs'] == jobs, 'Analog extraction did not use the allocated process budget'
    cli = []
    for row in analog['circuits']:
        name = row['name']
        output = folder/(name+'.cli.spice')
        start = time.monotonic()
        extracted = command([*env, sys.executable, ROOT/'tools/zpdk45_pex.py',
                             '--layout', folder/(name+'.gds'),
                             '--design', ROOT/'examples/analog/design'/(name+'.json'),
                             '--output', output], folder/(name+'.cli.log'))
        wall = time.monotonic()-start
        report = json.loads(extracted.stderr)
        assert 'section_store' not in report and report['section_solves'] > 0, f'{name}: expected a cold extraction'
        assert output.read_bytes() == (folder/(name+'.spice')).read_bytes(), f'{name}: cold CLI netlist differs'
        cli.append(dict(name=name, section_solves=report['section_solves'],
                        solve_seconds=report['solve_seconds'], wall_seconds=wall))
    analog['cli'] = cli
    return analog


def load_record(path=RECORD,root=ROOT):
    try:
        document=json.loads(gzip.decompress(Path(path).read_bytes()))
        digest=document.pop('content_sha256')
        if hashlib.sha256(canonical(document)).hexdigest()!=digest:
            raise ValueError('content identity mismatch')
        if document['input_sha256']!=identities(root):
            raise ValueError('input identity is stale')
        if document['schema_version']!=1 or not document['passed']:
            raise ValueError('qualification is incomplete or failed')
    except (OSError,ValueError,KeyError,EOFError) as error:
        raise ValueError('Wire qualification record unavailable or stale; regenerate with '+REGENERATE) from error
    return document


def _class(job):
    name=job
    layer,lower,upper=name.split('/')
    provider=Coefficients(section_limit=100000)
    item,entry,env=provider.environment(layer,lower,upper)
    w=item['minimum_width'];flanked=[]
    for centre in (1,4,16):
        for a,b in itertools.combinations_with_replacement((1,8,64),2):
            widths=[a*w,centre*w,b*w]
            spaces=[spacing_for(layer,x,y) for x,y in zip(widths,widths[1:])]
            for factor in (1,4):
                row=array_comparison(provider,layer,lower,upper,widths,[s*factor for s in spaces],.15,.20)
                flanked.append(row)
    tail=[]
    for a,b in itertools.combinations_with_replacement(entry['widths'],2):
        isolated=[provider.isolated(layer,width,lower,upper)['total'] for width in (a,b)]
        actual=solved(env,[a,b],[item['cutoff']])
        tail.append(dict(widths_nm=[a,b],spacing_nm=item['cutoff'],solver=actual,
                         isolated_F_per_m=isolated,relative=actual['mutual'][0][1]/min(isolated)))
    return dict(environment=name,flanked=flanked,tail=tail,provider=provider.report())


def uniform_arrays():
    provider=Coefficients();rows=[]
    order=[r['name'] for r in json.loads((ROOT/'tech/stack.json').read_text())['rows'] if r['type']=='conductor']
    for layer in ('metal1','metal4','metal7'):
        i=order.index(layer)
        for lower in sorted({'poly',order[i-1]}):
            for upper in ('open',order[i+1]):
                item,_,_=provider.environment(layer,lower,upper)
                for count in (3,5):
                    rows.append(array_comparison(provider,layer,lower,upper,
                        [item['minimum_width']]*count,[item['minimum_spacing']]*(count-1),.10,.15))
    return rows


def summary(classes,arrays,wide):
    flanked=[r for c in classes for r in c['flanked']]
    def worst(rows,indices,field):
        choices=[(abs(error),r,i,error) for r in rows for i,error in enumerate(r[field]) if indices(i)]
        _,row,index,error=max(choices,key=lambda v:v[0])
        return dict(case=row,wire_index=index,error=error)
    tail_class,tail=max(((c,t) for c in classes for t in c['tail']),key=lambda ct:ct[1]['relative'])
    return dict(flanked_cases=len(flanked),clamped_cases=sum(r['clamped_intervals']>0 for r in flanked),
        flanked_total_failures=sum(not r['total_pass'] for r in flanked),
        flanked_mutual_exceptions=sum(not r['mutual_pass'] for r in flanked),
        flanked_centre=worst(flanked,lambda i:i==1,'total_errors'),
        flanked_outer=worst(flanked,lambda i:i!=1,'total_errors'),
        flanked_mutual=worst([r for r in flanked if all(v!=0 for v in r['predicted_adjacent'])],lambda i:True,'mutual_errors'),
        flanked_omitted=max(flanked,key=lambda r:r['omitted_outer_relative']),
        array_total=worst(arrays,lambda i:True,'total_errors'),
        array_mutual=worst(arrays,lambda i:True,'mutual_errors'),
        array_omitted=max(arrays,key=lambda r:r['omitted_outer_relative']),
        tail=dict(environment=tail_class['environment'],**tail),
        extrapolation_worst_edges={str(m):max(abs(e) for r in wide['extrapolation'] if r['multiple']==m
                                             for row in r['edge_errors'] for e in row) for m in (2,4,8)})


def generate(work,jobs):
    if type(jobs) is not int or not 1<=jobs<=6 or jobs>job_budget():
        raise ValueError('Qualification requires a process count within the allocated budget and at most six')
    work=Path(work);work.mkdir(parents=True,exist_ok=True)
    start=time.monotonic();before=identities();mapping,_=inventory();seen=set();names=[]
    for name,item in mapping.items():
        layer=name.split('/')[0];w=item['minimum_width']
        signature=(item['key'],w,tuple(spacing_for(layer,a*w,b*w) for a,b in itertools.product((1,4,8,16,64),repeat=2)))
        if signature not in seen:names.append(name);seen.add(signature)
    classes=[]
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        for result in pool.map(_class,names):
            classes.append(result)
            # Audit only; generation has no resume or partial-install path.
            (work/(result['environment'].replace('/','-')+'.json')).write_bytes(canonical(result))
            print(len(classes),len(names),result['environment'],flush=True)
    arrays=uniform_arrays()
    wide=wide_and_substrate(Coefficients())
    metrics=summary(classes,arrays,wide)
    # Refine the largest tail independently at the accepted fine settings.
    t=metrics['tail'];layer,lower,upper=t['environment'].split('/')
    _,_,env=Coefficients().environment(layer,lower,upper)
    actual=solved(env,t['widths_nm'],[t['spacing_nm']],resolution=48,extent=64)
    isolated=[solved(env,[w],[],resolution=48,extent=64)['total'][0] for w in t['widths_nm']]
    t['fine']=dict(solver=actual,isolated_F_per_m=isolated,relative=actual['mutual'][0][1]/min(isolated))
    passed=(metrics['flanked_total_failures']==0 and all(r['total_pass'] and r['mutual_pass'] for r in arrays)
            and wide['passed'])
    analog=analog_observations(work,jobs)
    from checks.pex.field import verify as verify_solver
    solver_verification=verify_solver(technology_sha256={
        path: before[path] for path in ('tech/stack.json', 'tech/rules.json')})
    # The registered check driver can change independently of this saved sweep.
    solver_verification['input_sha256'].pop('checks/pex/field.py', None)
    passed=passed and solver_verification['status']=='pass'
    document=dict(schema_version=1,input_sha256=before,regenerate=REGENERATE,analog=analog,
        solver_verification=solver_verification,
        classes=classes,arrays=arrays,extrapolation=wide['extrapolation'],
        substrate_sensitivity=wide['substrate_sensitivity'],summary=metrics,passed=passed,
        seconds=time.monotonic()-start,jobs=jobs)
    if before!=identities():raise ValueError('Qualification inputs changed during generation')
    document['content_sha256']=hashlib.sha256(canonical(document)).hexdigest()
    packed=gzip.compress(canonical(document),mtime=0)
    (work/'qualification.json.gz').write_bytes(packed)
    if not passed:raise ValueError('Qualification wire-total or uniform-array bound failed; see generated record')
    RECORD.write_bytes(packed)
    print('record bytes',len(packed),'seconds',document['seconds'],flush=True)
