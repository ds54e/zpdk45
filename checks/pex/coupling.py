# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent solver comparisons for generated wire coefficients and geometry.

All dimensions come from technology. Numerical sampling and comparison budgets
are project choices. Mutual-bound exceptions are retained when totals pass.
"""
from concurrent.futures import ProcessPoolExecutor
from copy import deepcopy
from functools import partial
import json
import time
from unittest.mock import patch

from checks.common import job_budget
from checks.pex.stack_reference import conductor_rows, cutoff
from generators.pex.coefficients import Coefficients, Environment, section
from generators.pex.capacitance import Shape, extract
from generators.pex.rules import ROOT


def spacing_for(layer,a,b):
    rules=json.loads((ROOT/'tech/rules.json').read_text())['rules']
    return max(r['value'] for r in rules if layer in r.get('layers',[]) and
               (r['kind']=='space' or r['kind']=='wide_space' and
                max(a,b)>r['conditions']['width_gt_nm']))


def solved(env,widths,gaps,resolution=24,extent=32):
    solution=section(env,widths,gaps,resolution=resolution,extent=extent)
    c=solution.matrix_F_per_m; names=solution.terminals
    scale=float(abs(c).max())
    diagnostics=dict(reciprocity=float(abs(c-c.T).max()/scale),
                     row_sum=float(abs(c.sum(axis=1)).max()/scale),residual=solution.residual)
    if max(diagnostics.values())>1e-9: raise ArithmeticError('Cross-section matrix diagnostic exceeds the existing numerical limit')
    ix=[names.index(f'w{i}') if f'w{i}' in names else names.index(f'wire{i}') for i in range(len(widths))]
    return dict(diagnostics=diagnostics,total=[float(c[i,i]) for i in ix],
                mutual=[[-float(c[i,j]) if i!=j else 0. for j in ix] for i in ix],
                plane=[[-float(c[i,names.index(p)]) if p in names else 0. for p in ('lower','upper')] for i in ix])


def layout_case(provider,layer,lower,upper,widths,gaps):
    """Long-wire rectangle extraction; finite reference-plane edges are remote."""
    order=[r['name'] for r in json.loads((ROOT/'tech/stack.json').read_text())['rows'] if r['type']=='conductor']
    # Length and plane margin are numerical geometry choices, not process rules.
    span=sum(widths)+sum(gaps); length=1000*span; margin=100*span
    shapes=[];x=0
    for i,width in enumerate(widths):
        shapes.append(Shape(f'w{i}',layer,(x,0,x+width,length)))
        x+=width+(gaps[i] if i<len(gaps) else 0)
    if lower!='substrate': shapes.append(Shape('lower',lower,(-margin,-margin,span+margin,length+margin)))
    if upper!='open': shapes.append(Shape('upper',upper,(-margin,-margin,span+margin,length+margin)))
    caps,report=extract(shapes,provider,'substrate',order)
    total=[];mutual=[]
    for i in range(len(widths)):
        total.append(sum(r['farads'] for r in caps if f'w{i}' in (r['a'],r['b']))/(length*1e-9))
        mutual.append([sum(r['farads'] for r in caps if {r['a'],r['b']}=={f'w{i}',f'w{j}'})/(length*1e-9)
                       if i!=j else 0. for j in range(len(widths))])
    return dict(total=total,mutual=mutual,report=report)


def array_comparison(provider,layer,lower,upper,widths,gaps,total_bound,mutual_bound,layout=False,actual=None):
    if actual is None:
        _,_,env=provider.environment(layer,lower,upper)
        actual=solved(env,widths,gaps)
    if layout:
        predicted=layout_case(provider,layer,lower,upper,widths,gaps)
        pt=predicted['total']; pm=[predicted['mutual'][i][i+1] for i in range(len(widths)-1)]
        clamps=predicted['report']['clamped_intervals']
    else:
        predicted=[]
        for i,width in enumerate(widths):
            neighbors=[]
            if i: neighbors.append((widths[i-1],gaps[i-1]))
            if i+1<len(widths): neighbors.append((widths[i+1],gaps[i]))
            predicted.append(provider.wire(layer,width,neighbors,lower,upper))
        pt=[r['total'] for r in predicted]
        pm=[provider.pair(layer,widths[i],widths[i+1],gaps[i],lower,upper)['mutual'] for i in range(len(gaps))]
        clamps=sum(r['clamped'] for r in predicted)
    te=[p/a-1 for p,a in zip(pt,actual['total'])]
    me=[p/actual['mutual'][i][i+1]-1 for i,p in enumerate(pm)]
    return dict(layer=layer,lower=lower,upper=upper,widths_nm=widths,spacings_nm=gaps,
                solver=actual,predicted_totals=pt,predicted_adjacent=pm,total_errors=te,mutual_errors=me,
                clamped_intervals=clamps,total_pass=all(abs(v)<=total_bound for v in te),
                mutual_pass=all(abs(v)<=mutual_bound for v in me),
                omitted_outer_relative=actual['mutual'][0][-1]/actual['total'][0] if len(widths)>2 else 0.)



def wide_and_substrate(provider):
    """Direct continuation, substrate project-value sensitivity and tail."""
    wide=[]
    for upper in ('open','metal2'):
        item,entry,env=provider.environment('metal1','poly',upper)
        maximum=entry['widths'][-1];minimum=item['minimum_width'];gap=item['minimum_spacing']
        for multiple in (2,4,8):
            width=multiple*maximum
            for widths in ([width],[width,width],[minimum,width],[maximum,width]):
                actual=solved(env,widths,[] if len(widths)==1 else [gap],resolution=48,extent=64)
                isolated=[provider.isolated('metal1',w,'poly',upper) for w in widths]
                edges=[list(r['edge']) for r in isolated]; mutual=0.
                if len(widths)==2:
                    pair=provider.pair('metal1',*widths,gap,'poly',upper);mutual=pair['mutual']
                    edges=[[a+b for a,b in zip(e,d)] for e,d in zip(edges,pair['delta'])]
                expected_edges=[[a-b for a,b in zip(p,env.plates(w))] for p,w in zip(actual['plane'],widths)]
                edge_errors=[[p/a-1 if a else 0. for p,a in zip(pr,ar)] for pr,ar in zip(edges,expected_edges)]
                totals=[sum(env.plates(w))+sum(e)+mutual for w,e in zip(widths,edges)]
                errors=[p/a-1 for p,a in zip(totals,actual['total'])]
                wide.append(dict(upper=upper,multiple=multiple,widths_nm=widths,
                    solver=actual,solver_edges=expected_edges,predicted_edges=edges,
                    predicted_mutual=mutual,predicted_totals=totals,total_errors=errors,edge_errors=edge_errors,
                    edge_pass=all(abs(e)<=(.03 if multiple==8 else .02) for row in edge_errors for e in row),
                    total_pass=all(abs(e)<=.01 for e in errors)))
    sensitivity=[]
    stack=json.loads((ROOT/'tech/stack.json').read_text());oxide=stack['field_oxide_reference']
    depth=oxide['depth_nm']['value'];epsilon=oxide['eps_r']['value']
    for layer in ('poly','metal1'):
        item,_,env=provider.environment(layer,'substrate','open');observations=[]
        for name,d,e in (('nominal',depth,epsilon),('depth_low',depth*.5,epsilon),
                          ('depth_high',depth*1.5,epsilon),('epsilon_low',depth,epsilon*.5),
                          ('epsilon_high',depth,epsilon*1.5)):
            h=env.height+d-depth;t=env.thickness
            changed=Environment(t,h,None,((0,d,e),(d,h+t,env.bands[-1][2])))
            result=solved(changed,[item['minimum_width']],[],resolution=48,extent=64)
            observations.append(dict(name=name,depth_nm=d,eps_r=e,total_F_per_m=result['total'][0]))
        for row in observations: row['relative_change']=row['total_F_per_m']/observations[0]['total_F_per_m']-1
        sensitivity.append(dict(layer=layer,observations=observations))
    return dict(extrapolation=wide,substrate_sensitivity=sensitivity,
                passed=all(r['total_pass'] for r in wide))




def crossing_case(provider):
    order=[r['name'] for r in json.loads((ROOT/'tech/stack.json').read_text())['rows'] if r['type']=='conductor']
    mi,_,menv=provider.environment('metal1','poly','open')
    pi,_,_=provider.environment('poly','substrate','metal1')
    wm,wp=mi['minimum_width'],pi['minimum_width'];length=100*max(wm,wp)
    shapes=[Shape('lower','poly',(-length,0,length,wp)),
            Shape('upper','metal1',(0,-length,wm,length))]
    caps,report=extract(shapes,provider,'substrate',order)
    rows=[r for r in report['components'] if {r['a'],r['b']}=={'lower','upper'}]
    area=sum(r['farads'] for r in rows if r['kind']=='area')
    fringe=sum(r['farads'] for r in rows if r['kind']=='fringe')
    exact=menv.plates(wm)[0]*wp*1e-9
    return dict(area_F=area,analytic_plate_F=exact,fringe_F=fringe,
                passed=abs(area/exact-1)<1e-12 and fringe>0)


def stacked_area(provider, widths, *, farthest_lower=False):
    order=['poly','metal1','metal2']
    width=max(widths)
    shapes=[Shape(layer,layer,(0,0,width,100*width)) for layer in order]
    if farthest_lower:
        # Reverse the real downward search to choose the farthest lower layer.
        with patch('generators.pex.capacitance.reversed',iter,create=True):
            _,report=extract(shapes,provider,'substrate',order)
    else:
        _,report=extract(shapes,provider,'substrate',order)
    area={(row['a'],row['b']):row['farads'] for row in report['components'] if row['kind']=='area'}
    direct=area.get(('metal1','metal2'),0.)
    shielded=area.get(('metal2','poly'),0.)
    return dict(metal2_metal1_F=direct,metal2_poly_F=shielded,passed=direct>0 and shielded==0)


def isolated_comparison(provider, upper, multiple, actual):
    item,_,env=provider.environment('metal1','poly',upper)
    minimum=item['minimum_width']
    maximum=64*minimum
    width=multiple*maximum
    expected_edge=actual['plane'][0][0]-env.plates(width)[0]
    expected_total=actual['total'][0]
    bound=.03 if multiple==8 else .02

    def compare(edge,total):
        edge_error=edge/expected_edge-1
        total_error=total/expected_total-1
        return dict(edge_error=edge_error,total_error=total_error,edge_pass=abs(edge_error)<=bound,
                    total_pass=abs(total_error)<=.01)

    predicted=provider.isolated('metal1',width,'poly',upper)
    result=compare(predicted['edge'][0],predicted['total'])
    result.update(upper=upper,multiple=multiple,width_nm=width,edge_bound=bound,
                  passed=result['edge_pass'] and result['total_pass'])
    if upper=='open':
        last=provider.isolated('metal1',maximum,'poly',upper)['edge'][0]
        previous=provider.isolated('metal1',maximum/2,'poly',upper)['edge'][0]
        linear=last+(last-previous)*(width-maximum)/(maximum/2)
        plate=env.plates(width)[0]
        result['faults']=dict(constant_clamp=compare(last,plate+last),
                              linear_in_width=compare(linear,plate+linear))
    return result


def substrate_total(stack,layer,width):
    from checks.pex.field import metrics, substrate_section
    return metrics(substrate_section(stack,layer,width))['total_F_per_m']


def verify(jobs):
    """Small live extraction subset; long sweeps are identity-checked records."""
    if type(jobs) is not int or not 1<=jobs<=6 or jobs>job_budget():
        raise ValueError('Field comparisons require a process count within the allocated budget and at most six')
    start=time.monotonic()
    provider=Coefficients()
    stack=json.loads((ROOT/'tech/stack.json').read_text())
    rules=json.loads((ROOT/'tech/rules.json').read_text())['rules']
    grid=next(rule['value']/1000 for rule in rules if rule['id']=='GRID.1')
    minimum={layer:next(rule['value'] for rule in rules if rule['id']==layer.upper()+'.1')
             for layer in conductor_rows(stack)}
    coupons=json.loads((ROOT/'generators/pex/cap_coupons.json').read_text())
    # The existing field check refines all 30 independently. Here the actual
    # geometry path must also reproduce their infinite-plane setup.
    coupon_cases=[]
    for coupon in coupons['coupons']:
        g=coupon['geometry'];widths=[g['width_nm']]*(1 if g['spacing_nm'] is None else 2)
        gaps=[] if len(widths)==1 else [g['spacing_nm']]
        coupon_cases.append((g['layer'],g['plane'],'open',widths,gaps))
    item,_,array_env=provider.environment('metal7','poly','open')
    array_case=('metal7','poly','open',[item['minimum_width']]*5,[item['minimum_spacing']]*4)
    item,_,flanked_env=provider.environment('metal10','substrate','open')
    w=item['minimum_width']; widths=[64*w,w,64*w];gap=spacing_for('metal10',w,64*w)
    flanked_case=('metal10','substrate','open',widths,[gap]*2)
    wide_cases=[('open',2),('open',8),('metal2',2)]
    tail_case=('metal8','metal7','open')
    tail_item,_,tail_env=provider.environment(*tail_case)
    tail_width=minimum['metal8']
    tail_gap=cutoff(stack,*tail_case,grid)
    tail_widths=(tail_width,64*tail_width)
    probe_item,_,probe_env=provider.environment('metal1','poly','open')
    w=probe_item['minimum_width'];s=probe_item['minimum_spacing']
    three_case=('metal1','poly','open',[w]*3,[s]*2)
    removed_case=('metal1','poly','open',[w,w],[w+2*s])
    stack_widths=[minimum[layer] for layer in ('poly','metal1','metal2')]
    substrate_layers=('metal1','poly')

    def tail_pair(gap):
        return provider.pair(tail_case[0],*tail_widths,gap,*tail_case[1:])['mutual']

    provider.collect()
    for case in [*coupon_cases,array_case,flanked_case,three_case,removed_case]:
        layout_case(provider,*case)
    for upper,multiple in wide_cases:
        provider.isolated('metal1',64*minimum['metal1']*multiple,'poly',upper)
    for layer in substrate_layers:
        provider.isolated(layer,minimum[layer],'substrate','open')
    provider.isolated(tail_case[0],tail_width,*tail_case[1:])
    tail_pair(tail_gap)
    with patch.dict(tail_item,cutoff=2*tail_gap):
        tail_pair(tail_gap+grid)
    crossing_case(provider)
    stacked_area(provider,stack_widths)
    stacked_area(provider,stack_widths,farthest_lower=True)
    provider.finish(jobs)

    wrong_oxide=deepcopy(stack)
    wrong_oxide['field_oxide_reference']['eps_r']['value'] *= .5
    doubled_env=Environment(probe_env.thickness,probe_env.height,probe_env.upper,
                            tuple((a,b,2*e) for a,b,e in probe_env.bands))
    references={}
    def add(name, function, *args, **kwargs):
        references[name]=partial(function,*args,**kwargs)
    add('array',solved,array_env,*array_case[-2:])
    add('flanked',solved,flanked_env,*flanked_case[-2:])
    for upper,multiple in wide_cases:
        _,_,env=provider.environment('metal1','poly',upper)
        add((upper,multiple),solved,env,[64*minimum['metal1']*multiple],[],resolution=48,extent=64)
    add('tail',solved,tail_env,tail_widths,[tail_gap])
    add('pair',solved,probe_env,[w,w],[s])
    add('doubled',solved,doubled_env,[w,w],[s])
    add('half',solved,probe_env,[w,w],[s/2])
    for layer in substrate_layers:
        add((layer,'nominal'),substrate_total,stack,layer,minimum[layer])
        add((layer,'halved'),substrate_total,wrong_oxide,layer,minimum[layer])
    if jobs==1:
        actual={key:probe() for key,probe in references.items()}
    else:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            pending={key:pool.submit(probe) for key,probe in references.items()}
            actual={key:future.result() for key,future in pending.items()}

    rows=[]
    for coupon,case in zip(coupons['coupons'],coupon_cases,strict=True):
        layer,lower,_,widths,_=case
        _,_,env=provider.environment(layer,lower,'open')
        predicted=layout_case(provider,*case)
        values=dict(total_F_per_m=predicted['total'][0])
        if len(widths)==1:values['fringe_F_per_m']=predicted['total'][0]-sum(env.plates(widths[0]))
        else:values['lateral_F_per_m']=predicted['mutual'][0][1]
        ratios={k:v/coupon['expected'][k] for k,v in values.items()}
        rows.append(dict(id=coupon['id'],ratios=ratios,passed=all(abs(r-1)<=coupons['comparison_relative_tolerance'] for r in ratios.values())))
    array=array_comparison(provider,*array_case,.10,.15,layout=True,actual=actual['array'])
    flanked=array_comparison(provider,*flanked_case,.15,.20,layout=True,actual=actual['flanked'])
    wide=[isolated_comparison(provider,upper,multiple,actual[upper,multiple])
          for upper,multiple in wide_cases]
    substrate=[]
    for layer in substrate_layers:
        predicted=provider.isolated(layer,minimum[layer],'substrate','open')['total']
        reference=actual[layer,'nominal']
        halved=actual[layer,'halved']
        error=predicted/reference-1
        fault=predicted/halved-1
        substrate.append(dict(layer=layer,width_nm=minimum[layer],reference_F_per_m=reference,
                              predicted_F_per_m=predicted,error=error,passed=abs(error)<=.01,
                              halved_oxide_F_per_m=halved,halved_oxide_error=fault,
                              halved_oxide_pass=abs(fault)<=.01))

    isolated=provider.isolated(tail_case[0],tail_width,*tail_case[1:])['total']
    def cutoff_probe():
        at=tail_pair(tail_gap)
        beyond=tail_pair(tail_gap+grid)
        return dict(expected_nm=tail_gap,provider_nm=tail_item['cutoff'],
                    at_cutoff_F_per_m=at,beyond_cutoff_F_per_m=beyond,
                    passed=(tail_item['cutoff']==tail_gap and at>0 and beyond==0))
    tail=cutoff_probe()
    with patch.dict(tail_item,cutoff=2*tail_gap):
        tail['fault_64h']=cutoff_probe()
    tail['relative']=actual['tail']['mutual'][0][1]/isolated

    three=layout_case(provider,*three_case)
    removed=layout_case(provider,*removed_case)
    stacked=stacked_area(provider,stack_widths)
    stacked['farthest_lower']=stacked_area(provider,stack_widths,farthest_lower=True)
    controls=dict(doubled_permittivity=abs(actual['doubled']['total'][0]/actual['pair']['total'][0]-1)>.15,
        halved_spacing=abs(actual['half']['mutual'][0][1]/actual['pair']['mutual'][0][1]-1)>.15,
        missing_shield=three['mutual'][0][2]==0 and removed['mutual'][0][1]>0)
    for fault in ('constant_clamp','linear_in_width'):
        controls[fault]=all(not row['faults'][fault]['edge_pass'] for row in wide if row['upper']=='open')
    controls['cutoff_64h']=not tail['fault_64h']['passed'] and tail['fault_64h']['beyond_cutoff_F_per_m']>0
    controls['farthest_lower']=(not stacked['farthest_lower']['passed'] and
                                stacked['farthest_lower']['metal2_poly_F']>0)
    controls['halved_oxide_permittivity']=all(not row['halved_oxide_pass'] for row in substrate)
    crossing=crossing_case(provider)
    return dict(coupons=rows,array=array,flanked=flanked,extrapolation=wide,cutoff=tail,
        crossing=crossing,stacked_area=stacked,substrate=substrate,negative_controls=controls,
        provider=provider.report(),seconds=time.monotonic()-start,
        passed=all(r['passed'] for r in rows) and array['total_pass'] and array['mutual_pass']
            and flanked['total_pass'] and flanked['clamped_intervals']>0
            and all(r['passed'] for r in wide) and tail['passed'] and tail['relative']<.01
            and all(r['passed'] for r in substrate) and stacked['passed']
            and crossing['passed'] and all(controls.values()))
