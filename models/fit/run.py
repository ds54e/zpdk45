#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""recorded method: independent default-derived fixed-input fits and evaluation."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
from io import StringIO
import json
import math
import os
from platform import python_version
import random
import resource
import time

from env.lock import DEFAULT_LOCK, load_lock
from models.fit.config import (ROOT,RANGE,EPS0,FIXED_INPUTS,DETERMINED_ROWS,
    FIX_OXIDE_RELATION,OWNER_OXIDE_DECISION,OXIDE_MAPPING_LIMITATION,OXIDE_MAPPING_REASON,G02_FREE_CONTROLS,
    bounds,flavour,library,validate_fixed,input_audit)
from models.fit.measure import Measurements
from models.fit.scoring import (RESIDUAL_DEFINITION,MEASUREMENT_ERROR_RESIDUAL,
    assess_all,target_blob,targets,objective_residuals,physical_residual,residual_audit)
from models.fit.spice import Deadline,MeasurementError,Simulator

FINAL=ROOT/'build/model-fit'
EVIDENCE=ROOT/'build/model-fit'
LIBRARY=ROOT/'build/model-fit/generated.lib'
REPORT=ROOT/'build/model-fit/report.md'
START_IDS=('S0','S1','S2')
SELECTION_RULE='lowest finite final loss among completed starts; ties lower start index; all failed uses unfitted S0'
START_SEMANTICS='Runtime defaults plus individually reasoned departures; every free coordinate explicit; independent starts share no fit state.'
OBJECTIVE='Unit weight per tolerance-normalized row/component and physical check; G-01/G-03 verdict-only.'

def utc():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def clean(value):
    if isinstance(value,float) and not math.isfinite(value):
        return None
    if isinstance(value,dict):
        return {k:clean(v) for k,v in value.items()}
    if isinstance(value,(tuple,list)):
        return [clean(v) for v in value]
    return value


def write_json(path, data, *, compact=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp=path.with_suffix(path.suffix+'.tmp')
    temp.write_text(json.dumps(clean(data),indent=None if compact else 2,sort_keys=True,allow_nan=False,separators=(',',':') if compact else None)+'\n')
    temp.replace(path)


def versions(sim):
    # The tool checker imports its helpers as scripts from env/.
    sys.path.insert(0, str(DEFAULT_LOCK.parent))
    try:
        from check_tools import compare
    finally:
        sys.path.pop(0)

    import numpy as np
    import scipy

    pins = {pin['name']: pin for pin in load_lock()}
    observed = {'python': python_version(), 'numpy': np.__version__, 'scipy': scipy.__version__}
    # Keep the fit's stdout quiet while using the tool checker's comparison.
    with redirect_stdout(StringIO()):
        for name, actual in observed.items():
            pin = pins[name]
            if not compare(name, actual, pin):
                label = 'Python' if name == 'python' else name
                raise MeasurementError(f"pinned {label} {pin['version']} required (found {actual})")
    return {'ngspice': sim.version(), **observed}


def measure(sim, polarity, parameters, analog=True, defaults=None):
    result=Measurements(sim,polarity,parameters,defaults=defaults).run(include_analog=analog)
    result['rows']=assess_all(polarity,result['measurements'],result['errors'],result.pop('gate_points',{}))
    return result


def compact(result):
    result=dict(result)
    result['details']=dict(result.get('details',{}))
    # Full extraction Ig records are kept for final evaluation; smoke/fit
    # checkpoints retain the flag summary only. Raw grids remain untracked.
    result['details'].pop('extraction_points',None)
    return result


def physical_names():
    names=['GATE-1','temperature-sign-S','temperature-sign-L','OFF-1-S','OFF-1-L','injection-velocity']
    for length in (0.05e-6,1e-6,2e-6,10e-6):
        names += [f'{check}-{length:g}' for check in ('monotonic','gm-over-Is','derivative-continuity','source-drain-zero')]
    return names


def parse_library(text):
    import re
    result={}
    for p,name in (('n','nfet_core'),('p','pfet_core')):
        match=re.search(r'(?is)\.model\s+'+name+r'\.1\s+[np]mos\s*\((.*?)\)',text)
        if not match:raise ValueError('missing model '+name)
        result[p]={key.lower():float(value) for key,value in re.findall(
            r'(\w+)\s*=\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)',match[1])}
    return result


def negative_controls(sim, vectors):
    from models.fit.config import model
    output={};excerpts=[]
    for p in ('n','p'):
        for tag,length,width,expected in [('in-range',RANGE['lmin'],RANGE['wmin'],False),
                ('in-range-upper',RANGE['lmax'],RANGE['wmax'],False),
                ('in-range-Lmin-Wmax',RANGE['lmin'],RANGE['wmax'],False),
                ('in-range-Lmax-Wmin',RANGE['lmax'],RANGE['wmin'],False),
                ('L40nm',40e-9,1e-6,True),('W80nm',1e-6,80e-9,True),('L25um',25e-6,1e-6,True)]:
            lines=sim.circuit(p,vectors[p],[{'l':length,'w':width}],vg=1,vd=1)
            failed,excerpt=sim.execute(sim.finish(lines+['op']),allow_error=True)
            # The rejection must identify model/geometry selection, not any error.
            import re
            range_error=bool(re.search(r'(?i)(could not find a valid model|no model|unable to find.*model|no matching model|model.*not found)',excerpt))
            passed=(failed and range_error) if expected else not failed
            key=p+'-'+tag;output[key]={'verdict':'PASS' if passed else 'FAIL','ngspice_error':failed,'range_error':range_error}
            excerpts += ['## '+key,excerpt,'']
    mutated={p:{**parameters,'toxe':parameters['toxe']*1.2} for p,parameters in vectors.items()}
    # Full evaluation, using the same path as final scoring (including the AC
    # and DC benches), rather than testing a special mutation-only comparator.
    changes={}
    for p in ('n','p'):
        measured=measure(sim,p,mutated[p],analog=False)
        row=next(row for row in measured['rows'] if row['id']=='G-01')
        changes[p]={'value':row['value'],'verdict':row['verdict'],'cause':row['cause']}
    output['TOXE-plus-20-percent']={'verdict':'PASS' if all(v['verdict']=='FAIL' for v in changes.values()) else 'FAIL','G-01':changes}
    eps_changes={}
    for p in ('n','p'):
        measured=measure(sim,p,{**vectors[p],'epsrox':4.2},analog=False)
        row=next(r for r in measured['rows'] if r['id']=='G-01')
        eps_changes[p]={'value':row['value'],'verdict':row['verdict'],'cause':row['cause']}
    output['EPSROX-4.2']={'verdict':'PASS' if all(v['verdict']=='FAIL' for v in eps_changes.values()) else 'FAIL','G-01':eps_changes}
    (EVIDENCE/'negative-controls.txt').write_text('\n'.join(excerpts)+'\n'+json.dumps({'TOXE':changes,'EPSROX':eps_changes},indent=2)+'\n')
    return output


def provenance():
    return {'source_commit':os.environ.get('SOURCE_COMMIT','NOT_RECORDED'),
            'target_revision_commit':os.environ.get('TARGET_REVISION_COMMIT','NOT_RECORDED'),
            'target_git_blobs':{p:target_blob(p) for p in ('n','p')},
            'residual_definition':RESIDUAL_DEFINITION,'objective':OBJECTIVE,
            'selection_rule':SELECTION_RULE,'fixed_inputs':FIXED_INPUTS,
            'oxide_relation_mapping':FIX_OXIDE_RELATION,
            'owner_oxide_decision':OWNER_OXIDE_DECISION,
            'oxide_mapping_reason':OXIDE_MAPPING_REASON,'oxide_mapping_limitation':OXIDE_MAPPING_LIMITATION,
            'G02_free_controls':G02_FREE_CONTROLS,
            'bounds':{p:bounds(p) for p in ('n','p')}}


def encode(parameters, polarity):
    coordinates=[]
    for key,(lo,hi,transform,_) in bounds(polarity).items():
        value=abs(parameters[key]) if key=='vth0' else parameters[key]
        if transform=='log':lo,hi,value=map(math.log,(lo,hi,value))
        coordinates.append((value-lo)/(hi-lo))
    return coordinates


def decode(coordinates, polarity):
    parameters={k:v for k,(v,_) in flavour(polarity).items()}
    parameters.update(FIXED_INPUTS[polarity])
    for (key,(lo,hi,transform,_)),coordinate in zip(bounds(polarity).items(),coordinates):
        value=math.exp(math.log(lo)+coordinate*math.log(hi/lo)) if transform=='log' else lo+coordinate*(hi-lo)
        parameters[key]=-value if polarity=='p' and key=='vth0' else value
    validate_fixed(polarity,parameters,bounds(polarity))
    return parameters


def validate_start(record, defaults, polarity):
    parameters=record['parameters'];reasons=record['reasons']
    validate_fixed(polarity,parameters,bounds(polarity))
    for key,value in parameters.items():
        if key not in defaults or defaults[key]!=value:
            if not reasons.get(key):raise ValueError('departure without reason: '+key)
    for key,coordinate in zip(bounds(polarity),encode(parameters,polarity)):
        if not math.isfinite(coordinate) or not -1e-12<=coordinate<=1+1e-12:raise ValueError('start outside bound: '+key)
        if (coordinate<0.02 or coordinate>0.98) and not reasons.get(key):raise ValueError('near-bound coordinate without reason: '+key)
    return record


def build_starts(defaults, polarity):
    spec=bounds(polarity)
    missing=set(spec)-set(defaults)
    if missing:raise MeasurementError('runtime default table lacks '+','.join(sorted(missing)))
    parameters={key:defaults[key] for key in spec}
    reasons={}
    for key,(value,reason) in flavour(polarity).items():parameters[key]=value;reasons[key]=reason
    for key,value in FIXED_INPUTS[polarity].items():parameters[key]=value;reasons[key]='G-01/G-03 target-derived fixed input; '+OXIDE_MAPPING_REASON
    reasons['moin']='G-02: retain runtime default for the newly explicit free inversion charge/centroid surface-potential coefficient; author knowledge, no process-derived seed'
    # Author knowledge: showmod zero K1 denotes not-given derived body coefficient.
    if parameters['k1']==0:
        parameters['k1']=math.sqrt(2*1.602176634e-19*(11.7*EPS0)*parameters['ndep']*1e6)/(parameters['epsrox']*EPS0/parameters['toxe'])
        reasons['k1']='author knowledge: sqrt(2*q*epsilonSi*NDEP*1e6)/Coxe; epsilonSi=11.7*epsilon0; derived not-given K1'
    for key,(lo,hi,transform,reason) in spec.items():
        value=abs(parameters[key]) if key=='vth0' else parameters[key]
        if not math.isfinite(value):raise MeasurementError('nonfinite runtime default '+key)
        bounded=min(hi,max(lo,value))
        actual=-bounded if polarity=='p' and key=='vth0' else bounded
        if actual!=parameters[key]:reasons[key]=reasons.get(key,'runtime default')+'; projected to declared bound: '+reason
        parameters[key]=actual
        coordinate=(math.log(bounded/lo)/math.log(hi/lo)) if transform=='log' else (bounded-lo)/(hi-lo)
        if coordinate<0.02 or coordinate>0.98:reasons[key]=reasons.get(key,'runtime default retained')+'; within 2% of bound, retain default-derived value rather than invent interior physical value; '+reason
    base={'id':'S0','name':'default-flavour','seed':None,'parameters':parameters,'reasons':reasons}
    result=[validate_start(base,defaults,polarity)]
    rows={r['id']:r for r in targets(polarity)};prefix=polarity.upper()
    elementary=dict(parameters);why=dict(reasons)
    departures={
        'vth0':((-1 if polarity=='p' else 1)*rows[prefix+'-L-01']['value']['centre'],prefix+'-L-01: signed threshold centre as zero-bias first estimate'),
        'u0':(rows[prefix+'-L-07']['value']['centre']*1e-4,prefix+'-L-07: mobility centre cm2/Vs * 1e-4 to m2/Vs; low-field first estimate'),
        'rdsw':(rows[prefix+'-S-09']['value']['centre'],prefix+'-S-09: Rsd centre * W_um=1 as first estimate of width-normalized resistance'),
        'vsat':(8e4 if polarity=='n' else 6e4,'U2 2.6 [R9]: inversion-layer saturation velocity 8e6/6e6 cm/s divided by 100; below injection ceiling')}
    for key,(value,reason) in departures.items():elementary[key]=value;why[key]=reason
    result.append(validate_start({'id':'S1','name':'elementary-relation','seed':None,'parameters':elementary,'reasons':why},defaults,polarity))
    seed=451221 if polarity=='n' else 451222
    rng=random.Random(seed);draw=[rng.gauss(0,0.10) for _ in spec]
    perturbed=decode([min(0.98,max(0.02,x+d)) for x,d in zip(encode(parameters,polarity),draw)],polarity)
    why=dict(reasons)
    for key,delta in zip(spec,draw):why[key]=f'S2 single Gaussian normalized perturbation sigma=0.10, seed={seed}, delta={delta!r}; clipped [0.02,0.98] from S0'
    result.append(validate_start({'id':'S2','name':'perturbed-default','seed':seed,'draw':draw,'parameters':perturbed,'reasons':why},defaults,polarity))
    return result


def residual_vector(result, polarity):
    return objective_residuals(result)+[physical_residual(name,result['physical'].get(name,{}),polarity) for name in physical_names()]


def error_rows(result):
    return [r['id'] for r in result['rows'] if r['cause'].startswith('measurement error:')]


def centroid_witness(sim, polarity, parameters, baseline, repeated):
    """One isolated MOIN geometry readout; never a start or selection input."""
    lo,hi,_,_=bounds(polarity)['moin'];before=parameters['moin']
    delta=(hi-lo)*0.10
    after=before+delta if before+delta<=hi else before-delta
    record={'coordinate':'moin','before':before,'after':after,'purpose':'coordinate-use witness only; not a fourth start, seed or selection input'}
    if sim.remaining()<10:return {**record,'status':'NOT_RUN','cause':'K0 remaining wall budget below 10 s'}
    probe=Measurements(sim,polarity,{**parameters,'moin':after})
    probe.safe(['G-02','G-04'],probe.geometry)
    def read(result,key):return next((r['value'] for r in result['rows'] if r['id']==key),None)
    readouts={}
    for key in ('G-02','G-04'):
        base=read(baseline,key);repeat=read(repeated,key);changed=probe.values.get(key)
        finite=all(isinstance(v,(int,float)) and math.isfinite(v) for v in (base,repeat,changed))
        readouts[key]={'S0':base,'repeat':repeat,'perturbed':changed,
                      'repeat_noise':abs(repeat-base) if finite else None,
                      'change':changed-base if finite else None,
                      'observable':bool(finite and abs(changed-base)>abs(repeat-base))}
    ok=all(v['change'] is not None for v in readouts.values())
    observed=any(v['observable'] for v in readouts.values())
    return {**record,'status':'MEASURED' if ok and observed else 'NO_OBSERVABLE_EFFECT' if ok else 'MEASUREMENT_ERROR',
            'readouts':readouts,'errors':probe.errors,
            'limitation':'' if ok and observed else 'No native coordinate sensitivity established; retain G-02/G-04 verdicts and report this limitation.'}


def starts(args):
    started=time.monotonic();sim=Simulator(started+min(args.wall_minutes,15)*60-5)
    tool_versions=versions(sim)
    records={};status='complete'
    try:
        # Publish all six declared vectors before any full objective evaluation.
        for p in ('n','p'):
            default,_=sim.defaults(p)
            records[p]={'values':{k:v for k,v in default.items() if k in set(bounds(p))|set(flavour(p))|set(FIXED_INPUTS[p])},'starts':build_starts(default,p),'tool_versions':tool_versions,'provenance':provenance()}
            write_json(FINAL/f'defaults-{p}.json',records[p])
        for p in ('n','p'):
            record=records[p];evaluations={}
            record['evaluations']=evaluations
            for start in record['starts']:
                before=time.monotonic();result=measure(sim,p,start['parameters'],analog=False)
                residual=residual_vector(result,p)
                evaluations[start['id']]={'seconds':time.monotonic()-before,'loss':sum(r*r for r in residual),
                    'measurement_error_rows':error_rows(result),'fixed_rows':{r['id']:r['verdict'] for r in result['rows'] if r['id'] in DETERMINED_ROWS}}
                if not all(v=='PASS' for v in evaluations[start['id']]['fixed_rows'].values()):raise MeasurementError('fixed input rows failed in K0')
                if start['id']=='S0':
                    repeated=measure(sim,p,start['parameters'],analog=False)
                    again=residual_vector(repeated,p)
                    record['repeat_noise_floor']=max(abs(a-b) for a,b in zip(residual,again))
                    # FD displacement is dimensionless, above residual relative repeat noise.
                    relative=record['repeat_noise_floor']/max(1,max(abs(r) for r in residual))
                    record['finite_difference_step']=max(0.005,10*relative)
                    if record['finite_difference_step']>0.05:raise MeasurementError('repeat noise too large for bounded finite differences')
                    record['centroid_witness']=centroid_witness(sim,p,start['parameters'],result,repeated)
                write_json(FINAL/f'defaults-{p}.json',record)
    except (Deadline,MeasurementError) as exc:status=type(exc).__name__+': '+str(exc)
    finally:
        for p,record in records.items():
            record['status']=status
            write_json(FINAL/f'defaults-{p}.json',record)
        write_json(FINAL/'starts.json',{'status':status,'elapsed_seconds':time.monotonic()-started,'selection_rule':SELECTION_RULE,'provenance':provenance()})
    return 0 if status=='complete' else 2


def load_start(polarity, start):
    data=json.loads((FINAL/f'defaults-{polarity}.json').read_text())
    if data['provenance']['target_git_blobs']!=provenance()['target_git_blobs']:raise MeasurementError('K0 target identities differ')
    record=next(r for r in data['starts'] if r['id']==start)
    validate_start(record,data['values'],polarity)
    return data,record


def failed_start(polarity, identifier, cause, status='FAILED'):
    return {'polarity':polarity,'start':identifier,'status':status,'cause':cause,
            'final_loss':None,'start_loss':None,'start_vector':None,'start_reasons':{},
            'seed':451221 if polarity=='n' and identifier=='S2' else 451222 if identifier=='S2' else None,
            'accepted_solver_steps':0,'evaluations':0,'stop_reason':cause,'measurement_error_counts':{},'trace':[],
            'provenance':provenance()}


def select_start(records, s0):
    candidates=[r for r in records if r.get('status')=='COMPLETED' and isinstance(r.get('final_loss'),(int,float)) and math.isfinite(r['final_loss'])]
    if not candidates:return {'id':'S0','unfitted':True,'parameters':s0,'cause':'all starts FAILED or NOT_RUN'}
    chosen=min(candidates,key=lambda r:(r['final_loss'],START_IDS.index(r['start'])))
    return {'id':chosen['start'],'unfitted':False,'parameters':chosen['parameters'],'final_loss':chosen['final_loss']}


def fit(args):
    import numpy as np
    from scipy.optimize import least_squares
    started=time.monotonic();started_utc=utc();p=args.polarity
    sim=Simulator(started+min(args.wall_minutes,40)*60-10);tool_versions=versions(sim)
    data,start=load_start(p,args.start)
    step=data.get('finite_difference_step')
    if step is None:raise MeasurementError('K0 repeat noise and finite-difference step missing')
    checkpoint=FINAL/f'fit-{p}-{args.start}.json'
    best={'final_loss':math.inf,'parameters':start['parameters']};evaluations=0;accepted=0
    trace=[];counts={};start_loss=None;last_solver_loss=None;stop_reason='solver complete';initial_failure=None
    def save(status,cause=''):
        write_json(checkpoint,{**best,'polarity':p,'start':args.start,'status':status,'cause':cause,
            'start_vector':start['parameters'],'start_reasons':start['reasons'],'seed':start['seed'],
            'start_loss':start_loss,'evaluations':evaluations,'accepted_solver_steps':accepted,
            'stop_reason':stop_reason,'measurement_error_counts':counts,'trace':trace[-50:],
            'initial_measurement_failure':initial_failure,
            'start_utc':started_utc,'end_utc':utc(),'tool_versions':tool_versions,'provenance':provenance(),
            'finite_difference_step':step,'x_scale':1.0,'coordinate_roundoff':'normalized endpoint roundoff clipped to [0,1] only after start bound validation','elapsed_seconds':time.monotonic()-started})
    def objective(x):
        nonlocal evaluations,start_loss,best,initial_failure
        sim.remaining();parameters=decode(x,p)
        result=measure(sim,p,parameters,analog=False)
        residual=np.asarray(residual_vector(result,p),dtype=float)
        if not np.all(np.isfinite(residual)):raise MeasurementError('nonfinite residual')
        loss=float(residual@residual);evaluations+=1
        errors=error_rows(result)
        for row in errors:counts[row]=counts.get(row,0)+1
        if start_loss is None:start_loss=loss
        trace.append({'evaluation':evaluations,'loss':loss,'measurement_error_count':len(errors),'measurement_error_rows':errors})
        if len(trace)>50:trace.pop(0)
        measured_rows=[r for r in result['rows'] if r['id'] not in DETERMINED_ROWS]
        if evaluations==1 and measured_rows and all(r['id'] in errors for r in measured_rows):
            # Retain bounded structured causes, not backend text that can contain paths.
            kinds=result.get('error_kinds',{})
            initial_failure={'cause':'all measured objective rows failed before solver setup',
                'rows':[r['id'] for r in measured_rows],
                'categories':{r['id']:kinds.get(r['id'],'MEASUREMENT_ERROR') if kinds.get(r['id']) in
                    ('EXECUTION_ERROR','EXTRACTION_FAIL','DEPENDENCY_FAIL') else 'MEASUREMENT_ERROR' for r in measured_rows},
                'execution_error_count':len(result.get('execution_errors',[]))}
            raise MeasurementError('initial evaluation: all measured objective rows failed; refusing flat fallback fit')
        if loss<best['final_loss']:
            best={'final_loss':loss,'parameters':parameters,'best_evaluation':evaluations}
            save('RUNNING')
        return residual
    def jacobian(x):
        base=objective(x);columns=[]
        for i in range(len(x)):
            delta=step if x[i]+step<=1 else -step
            trial=x.copy();trial[i]+=delta
            columns.append((objective(trial)-base)/delta)
        return np.column_stack(columns)
    def callback(intermediate_result):
        nonlocal accepted,last_solver_loss
        loss=float(2*intermediate_result.cost)
        if last_solver_loss is None:last_solver_loss=start_loss
        if loss<last_solver_loss:accepted+=1
        last_solver_loss=loss
        save('RUNNING')
    save('RUNNING')
    try:
        x=np.asarray([min(1.0,max(0.0,v)) for v in encode(start['parameters'],p)])
        objective(x)
        solved=least_squares(objective,x,bounds=(np.zeros(len(x)),np.ones(len(x))),
            jac=jacobian,x_scale=1.0,callback=callback,ftol=1e-5,xtol=1e-5,gtol=1e-5)
        stop_reason=str(solved.message)
    except Deadline:stop_reason='wall cap; retained best completed evaluation'
    except Exception as exc:
        stop_reason=type(exc).__name__+': '+str(exc)[-400:]
        save('FAILED',stop_reason)
        return 2
    save('COMPLETED' if math.isfinite(best['final_loss']) else 'FAILED')
    return 0 if math.isfinite(best['final_loss']) else 2

def pending_result():
    rows={r['id']:{'id':r['id'],'target':r['value']['text'],'tolerance':r['tolerance']['text'],
                  'unit':r['unit'],'value':None,'verdict':'NOT_TESTED','cause':'native worker jobs not run'}
          for p in ('n','p') for r in targets(p)}
    return {'execution':'NOT_RUN','verdict':'NOT_TESTED','evidence':'NATIVE_TOOL',
            'coverage':'56 normative rows; native evaluation pending','rows':[rows[k] for k in sorted(rows)],
            'polarities':{},'negative_controls':{},'provenance':provenance()}


def combine_rows(polarities):
    rows={}
    for p,data in polarities.items():
        for row in data['rows']:
            key=row['id']
            if key.startswith('G-'):
                combined=rows.setdefault(key,{**row,'value':{},'verdict':'PASS','cause':'','gate':{}})
                combined['value'][p]=row['value'];combined['gate'][p]=row.get('gate',{})
                if row.get('cause'):combined['cause']+=p+': '+row['cause']+'; '
                if row['verdict']!='PASS':combined['verdict']='FAIL'
            else:rows[key]=row
    return [rows[k] for k in sorted(rows)]


def report_tables(result):
    """Deterministic auditable tables, copied into reproduction without fit logs."""
    return {'residual_audit':{p:residual_audit(p) for p in ('n','p')},
            'input_audit':{p:input_audit(p) for p in ('n','p')},
            'starts':result.get('starts',{}),'selection':result.get('selection',{}),
            'spread':result.get('spread',{}),'transitions':result.get('transitions',[])}


def markdown(result):
    def cell(value):
        if isinstance(value,float):return format(value,'.9g')
        if isinstance(value,(dict,list)):return json.dumps(clean(value),ensure_ascii=False,sort_keys=True)
        return str(value).replace('|','/').replace('\n',' ')
    lines=['# R1 fixed inputs — recorded method','',
        'Predictive project-authored models; no silicon or sign-off claim.','',
        f"Execution: **{result['execution']}**. Verdict: **{result['verdict']}**.",'',result['coverage'],'',
        OBJECTIVE,SELECTION_RULE,START_SEMANTICS,'',
        'TOXE and EPSROX derive from G-01/G-03. The project set TOXP=TOXM=TOXE (DTOX=0). Tolerance-bearing P-02…05 remain free. NGATE remains free for poly depletion. MOIN is added as a free inversion charge/centroid surface-potential coordinate; S0/S1 retain its runtime default. Its 5–25 dimensionless linear search bracket is an author-selected positive order-ten electrostatic convention, not a sourced process value or a proven physical limit. Native K0 must expose its runtime default; native results alone establish the achievable G-02/G-04 behavior.',
        OXIDE_MAPPING_REASON,OXIDE_MAPPING_LIMITATION,'',
        'Recorded project decision','> '+OWNER_OXIDE_DECISION.replace('\n','\n> '),'',
        '| Row | Measured | Unit | Target | Tolerance | Verdict | Cause |',
        '|---|---|---|---|---|---|---|']
    for row in result['rows']:lines.append('| '+' | '.join(cell(row.get(k)) for k in ('id','value','unit','target','tolerance','verdict','cause'))+' |')
    failed_transport=[r['id'] for r in result['rows'] if r['verdict']=='FAIL' and r['id'].endswith(('-S-03','-L-03','-P-01'))]
    if failed_transport:
        lines+=['','Oxide mapping is a candidate cause for these failed Ion/gate-current rows: '+', '.join(failed_transport)+'. This is a limitation, not an established diagnosis.']
    tables=result.get('report_tables',report_tables(result))
    lines+=['','## Exact and tolerance-bearing input audit','','| Card | Row | Exact | Mapping | Fixed |','|---|---|---|---|---|']
    for p,rows in tables['input_audit'].items():
        for row in rows:lines.append('| '+' | '.join(cell(x) for x in (p,row['id'],row['exact'],row['mapping'],row['fixed']))+' |')
    lines+=['','## Optimization residual audit','',
        'Acceptance intervals and PASS comparisons are unchanged. Each flicker component has unit weight. Bound conventions use the own bound (one unit per decade for L-04). Measurement errors use one common magnitude 100 and are counted by row/evaluation. Physical penalties are continuous normalized violation margins, zero at PASS; failed extraction uses the same fallback. Temperature sign has zero limit, so its own thermal-row tolerance supplies the scale.','',
        '| Card | Row/component | Kind | Interval | Form | Scale | Scale origin | Edge residuals | Weight | In objective |',
        '|---|---|---|---|---|---|---|---|---|---|']
    for p,rows in tables['residual_audit'].items():
        for row in rows:lines.append('| '+' | '.join(cell(x) for x in (p,row['id']+('/'+row['component'] if row['component'] else ''),row['kind'],row['interval'],row['form'],row['scale'],row['origin'],row['edges'],row['weight'],row['objective']))+' |')
    lines+=['','## Independent starts','','| Card | Start | Status | Start loss | Final loss | Evaluations | Accepted improving steps | PASS rows | Cause |','|---|---|---|---|---|---|---|---|---|']
    for p,records in tables['starts'].items():
        for record in records:lines.append('| '+' | '.join(cell(x) for x in (p,record['start'],record['status'],record.get('start_loss'),record.get('final_loss'),record.get('evaluations'),record.get('accepted_solver_steps'),record.get('pass_count'),record.get('cause',record.get('stop_reason',''))))+' |')
        selected=tables['selection'][p]
        lines+=['',p+' selection: '+cell(selected)+'.']
        if not any(r.get('accepted_solver_steps',0)>0 for r in records):lines+=['No accepted improving solver step established for '+p+'; this is not described as a successful fit.']
    lines+=['','## Per-start fitting provenance','',
        'Evaluation source: '+cell(result.get('provenance',{}).get('source_commit','NOT_RECORDED'))+'. This identifies this evaluation only; each fit source below comes from its checkpoint. Missing historical fields remain NOT_RECORDED.',
        'Retained best is the lowest completed objective evaluation, which may be a finite-difference probe. It is distinct from the accepted improving solver-step count. No phase-specific claim is made when its phase is NOT_RECORDED.',
        'Stderr availability and raw audit counts belong to the linked records for each fit; missing/null fields do not imply either not-captured or zero errors.',
        'J8 preserves these historical source/identity columns as table-only data; it does not refit or reconstruct historical checkpoints.','',
        '| Card | Start | Fit source | Target revision | Residual scheme | Checkpoint SHA-256 | Best evaluation | Best phase | Fit start UTC | Fit end UTC | Stderr/evidence |',
        '|---|---|---|---|---|---|---|---|---|---|---|']
    for p,records in tables['starts'].items():
        for record in records:
            lines.append('| '+' | '.join(cell(x) for x in (p,record['start'],
                record.get('fit_source_commit','NOT_RECORDED'),record.get('fit_target_revision','NOT_RECORDED'),
                record.get('fit_residual_scheme','NOT_RECORDED'),record.get('checkpoint_sha256','NOT_RECORDED'),
                record.get('best_evaluation','NOT_RECORDED'),record.get('retained_evaluation_phase','NOT_RECORDED'),
                record.get('fit_start_utc','NOT_RECORDED'),record.get('fit_end_utc','NOT_RECORDED'),
                record.get('stderr_availability','NOT_RECORDED')+'; '+record.get('fit_evidence','NOT_RECORDED')))+' |')
    lines+=['','## Per-row spread in tolerance units','','| Card | Row/component | Residual min | Residual max | Spread | Verdicts differ |','|---|---|---|---|---|---|']
    for p,records in tables['spread'].items():
        for row in records:lines.append('| '+' | '.join(cell(x) for x in (p,row['id'],row.get('minimum'),row.get('maximum'),row.get('spread'),row['verdicts_differ']))+' |')
    lines+=['','## R1 transition','','| Row | R1 | recorded method |','|---|---|---|']
    for row in tables['transitions']:lines.append('| '+row['id']+' | '+row['before']+' | '+row['after']+' |')
    for p in ('n','p'):
        before=sum(r['before']=='PASS' for r in tables['transitions'] if r['id'].startswith((p.upper()+'-','G-')))
        after=sum(r['after']=='PASS' for r in tables['transitions'] if r['id'].startswith((p.upper()+'-','G-')))
        if after<before:lines+=['',p+' has fewer PASS rows than R1: '+str(before)+' → '+str(after)+'.']
    lines+=['','## Physical checks','','| Card | Check | Verdict | Details |','|---|---|---|---|']
    for p,data in result['polarities'].items():
        for name,check in sorted(data['physical'].items()):lines.append('| '+p+' | '+name+' | '+check['verdict']+' | '+cell(check)+' |')
    lines+=['','## REPORTED analog rows','', 'These 24 rows remain unscored, class/source MISSING.','']
    for p in ('n','p'):
        for i in range(1,13):
            key=f'{p.upper()}-A-{i:02d}'
            lines.append(key+': '+cell(result['polarities'].get(p,{}).get('reported',{}).get(key,'NOT_RUN')))
    lines+=['','## Native negative controls','',cell(result['negative_controls']),'',
        '## Project decision on oxide mapping','',
        'The project confirmed the oxide mapping. No pending mapping decision. Tolerance-bearing capacitance inputs remain free. No target, tolerance or measurement-definition change requested. Ion and gate-current failures retain the oxide mapping as a candidate cause; no cause is claimed without native evidence.','',
        '## Provenance','',cell(result['provenance']), '']
    return '\n'.join(lines)


def checkpoint_metadata(record, raw_bytes, polarity, identifier):
    """Historical fields come only from the exact checkpoint, never J7 defaults."""
    origin=record.get('provenance',{})
    job=1+START_IDS.index(identifier)*2+(1 if polarity=='p' else 0)
    return {'fit_source_commit':origin.get('source_commit','NOT_RECORDED'),
        'fit_target_revision':origin.get('target_revision_commit','NOT_RECORDED'),
        'fit_residual_scheme':(origin.get('residual_definition') or {}).get('id','NOT_RECORDED'),
        'checkpoint_sha256':hashlib.sha256(raw_bytes).hexdigest(),
        'best_evaluation':record.get('best_evaluation','NOT_RECORDED'),
        'fit_start_utc':record.get('start_utc','NOT_RECORDED'),
        'fit_end_utc':record.get('end_utc','NOT_RECORDED'),
        'retained_evaluation_phase':record.get('best_evaluation_phase','NOT_RECORDED'),
        'stderr_availability':'see per-fit evidence; not recorded in checkpoint',
        'fit_evidence':f'build/model-fit/j{job}-{polarity}-{identifier}.json'}


def start_summary(record):
    summary={k:v for k,v in record.items() if k in ('start','status','cause','start_loss','final_loss','evaluations','accepted_solver_steps','stop_reason','measurement_error_counts')}
    # A missing checkpoint's synthetic NOT_RUN record has controller provenance,
    # which is not fitting provenance and must never be attributed to a fit.
    summary.update(record.get('_checkpoint_metadata',{
        key:'NOT_RECORDED' for key in ('fit_source_commit','fit_target_revision','fit_residual_scheme',
        'checkpoint_sha256','best_evaluation','fit_start_utc','fit_end_utc','retained_evaluation_phase',
        'stderr_availability','fit_evidence')}))
    return summary


def collect_candidates(polarity):
    data,s0=load_start(polarity,'S0');records=[]
    for identifier in START_IDS:
        path=FINAL/f'fit-{polarity}-{identifier}.json'
        if not path.exists():records.append(failed_start(polarity,identifier,'checkpoint absent; job not run or no receipt supplied','NOT_RUN'));continue
        raw_checkpoint=path.read_bytes()
        record=json.loads(raw_checkpoint)
        record['_checkpoint_metadata']=checkpoint_metadata(record,raw_checkpoint,polarity,identifier)
        if record.get('status') not in ('COMPLETED','FAILED','NOT_RUN'):
            record={**record,'status':'FAILED','cause':'job ended without completed checkpoint'}
        if record.get('provenance',{}).get('target_git_blobs')!=provenance()['target_git_blobs']:
            raise MeasurementError('checkpoint target identities differ: '+identifier)
        if record.get('parameters'):validate_fixed(polarity,record['parameters'],bounds(polarity))
        records.append(record)
    selection=select_start(records,s0['parameters'])
    selection['centroid_witness']=data.get('centroid_witness',{'status':'NOT_RUN','cause':'K0 witness absent'})
    return records,selection


def evaluate(args):
    sim=Simulator(time.monotonic()+min(args.wall_minutes,20)*60-5)
    tool_versions=versions(sim);started=utc();records={};selected={};spreads={}
    if args.committed:
        vectors=parse_library(LIBRARY.read_text())
    else:
        vectors={}
        for p in ('n','p'):
            candidates,selection=collect_candidates(p)
            vectors[p]=selection['parameters'];selected[p]={k:v for k,v in selection.items() if k!='parameters'}
            measured_starts=[];summaries=[]
            for record in candidates:
                summary=start_summary(record)
                if record.get('parameters') and record.get('final_loss') is not None:
                    measured=measure(sim,p,record['parameters'],analog=False)
                    summary['pass_count']=sum(r['verdict']=='PASS' for r in measured['rows'])
                    measured_starts.append({r['id']:r for r in measured['rows']})
                summaries.append(summary)
            records[p]=summaries
            finite_pass=[r['pass_count'] for r in summaries if 'pass_count' in r]
            chosen=next((r for r in summaries if r['start']==selection['id']),{})
            selected[p]['most_pass_rows']=bool(finite_pass and chosen.get('pass_count')==max(finite_pass))
            spreads[p]=[]
            for row in targets(p):
                identifier=row['id'];available=[m[identifier] for m in measured_starts]
                for i in range(2 if row['tolerance'].get('components') else 1):
                    values=[r['residuals'][i] for r in available if not r['cause'].startswith('measurement error:')]
                    spreads[p].append({'id':identifier+('/'+('S_fb' if i==0 else 'omega') if row['tolerance'].get('components') else ''),
                        'minimum':min(values) if values else None,'maximum':max(values) if values else None,
                        'spread':max(values)-min(values) if values else None,
                        'verdicts_differ':len({r['verdict'] for r in available})>1})
        LIBRARY.parent.mkdir(parents=True,exist_ok=True);LIBRARY.write_text(library(vectors))
    for p in ('n','p'):validate_fixed(p,vectors[p],bounds(p))
    polarities={p:measure(sim,p,vectors[p]) for p in ('n','p')}
    rows=combine_rows(polarities)
    controls=negative_controls(sim,vectors)
    if args.committed and args.tables:
        selected=json.loads(Path(args.tables).read_text()).get('selection',{})
    passed=not any(s.get('unfitted') for s in selected.values()) and all(r['verdict']=='PASS' for r in rows) and all(
        c['verdict']=='PASS' for d in polarities.values() for c in d['physical'].values()) and all(c['verdict']=='PASS' for c in controls.values())
    for data in polarities.values():data.pop('rows',None)
    result={'execution':'RUN','verdict':'PASS' if passed else 'FAIL','evidence':'NATIVE_TOOL',
        'coverage':'56 normative rows, tt, U2 temperature points; fixed inputs; 3 independent starts/polarity; physical checks and 16 controls',
        'rows':rows,'polarities':polarities,'negative_controls':controls,'provenance':provenance(),
        'tool_versions':tool_versions,'start_utc':started,'end_utc':utc(),
        'starts':records,'selection':selected,'spread':spreads,
        'card_sha256':hashlib.sha256(LIBRARY.read_bytes()).hexdigest()}
    if args.committed:
        # Reproduction may receive table-only data, never checkpoints or historical evidence.
        if args.tables:
            result['report_tables']=json.loads(Path(args.tables).read_text())
            expected=result['report_tables']
            for p in ('n','p'):
                if clean(expected['residual_audit'][p])!=clean(residual_audit(p)):raise MeasurementError('residual audit differs on reproduction')
                if expected['input_audit'][p]!=input_audit(p):raise MeasurementError('input audit differs on reproduction')
            if any(r['after']!=next(row['verdict'] for row in rows if row['id']==r['id']) for r in expected['transitions']):raise MeasurementError('transition verdict differs')
        else:result['report_tables']=report_tables(result)
    else:
        result['report_tables']=report_tables(result)
    if args.output:write_json(Path(args.output),result,compact=True)
    else:
        write_json(FINAL/'evaluation.json',result,compact=True)
        write_json(FINAL/'report-tables.json',result['report_tables'],compact=True)
        write_json(EVIDENCE/'result.json',{k:v for k,v in result.items() if k not in ('polarities','report_tables')},compact=True)
        REPORT.parent.mkdir(parents=True,exist_ok=True);REPORT.write_text(markdown(result))
    return 0


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=('starts','fit','evaluate'))
    parser.add_argument('--polarity',choices=('n','p'))
    parser.add_argument('--start',choices=START_IDS,default='S0')
    parser.add_argument('--wall-minutes',type=float)
    parser.add_argument('--committed',action='store_true')
    parser.add_argument('--output')
    parser.add_argument('--tables',help='table-only JSON for committed reproduction')
    args=parser.parse_args()
    if args.command=='fit' and not args.polarity:parser.error('fit requires --polarity')
    if args.wall_minutes is None:args.wall_minutes={'starts':15,'fit':40,'evaluate':20}[args.command]
    if args.wall_minutes<=0:parser.error('wall-minutes must be positive')
    FINAL.mkdir(parents=True,exist_ok=True);EVIDENCE.mkdir(parents=True,exist_ok=True)
    try:return {'starts':starts,'fit':fit,'evaluate':evaluate}[args.command](args)
    except Exception as exc:
        if args.command=='fit':
            write_json(FINAL/f'fit-{args.polarity}-{args.start}.json',failed_start(args.polarity,args.start,type(exc).__name__+': '+str(exc)[-400:]))
        print(type(exc).__name__+': '+str(exc)[-400:],file=sys.stderr)
        return 2


if __name__=='__main__':sys.exit(main())
