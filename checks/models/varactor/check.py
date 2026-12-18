#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""MOS varactor versus the independent one-dimensional solution, with controls."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

import csv
import json
import math
import re
import time

from checks.common import ROOT, main, write_json
from checks.models.varactor.samples import samples
from checks.models.varactor.measure import ac, distributed_bridge_ac, header, invoke, transient
from models.passive import varactor as v
from models.passive.varactor_generate import read_cf, render

# Project numerical acceptance, declared before native execution. This tests
# implementation against the stated solution, not accuracy against silicon.
CV_TOLERANCE = 1e-5
CHARGE_TOLERANCE = 4e-6
# Project numerical allowance for regenerating the observation, not a model
# accuracy bound. See README.md; identities and discrete fields remain exact.
OBSERVATION_RELATIVE_ALLOWANCE = 1e-8


def require_observation(actual, expected):
    """Compare numeric leaves relatively and all structure/metadata exactly."""
    if isinstance(expected, dict):
        assert isinstance(actual, dict) and actual.keys() == expected.keys(), 'stale pMOS observation'
        for key in expected:
            require_observation(actual[key], expected[key])
    elif type(expected) is float:
        assert type(actual) in (int, float) and math.isfinite(actual) and math.isclose(
            actual, expected, rel_tol=OBSERVATION_RELATIVE_ALLOWANCE, abs_tol=0), 'stale pMOS observation'
    else:
        assert type(actual) is type(expected) and actual == expected, 'stale pMOS observation'


def compare(rows, cap, params, edge):
    area=params['W']*params['L']*params['NF']*1e-18
    constant=edge*params['W']*params['NF']*1e-9
    result=[]
    for row in rows:
        expected=cap.point(row['voltage_v'])['capacitance_f_m2']*area+constant
        result.append({**row,'solution_f':expected,'relative_error':abs(row['capacitance_f']/expected-1)})
    return result


def multiplier_check(out, library):
    """Compare native M with separate devices, including delivered cycle charge."""
    params=dict(W=1000,L=1000,NF=1)
    biases=[-2,-1,0,.3,1]
    result=[]
    for count in (2,3):
        multiplied=ac(out/f'm{count}',library,'tt',27,params,biases,multiplier=count)
        parallel=ac(out/f'parallel{count}',library,'tt',27,params,biases,parallel=count)
        cv_error=max(abs(a['capacitance_f']/b['capacitance_f']-1)
                     for a,b in zip(multiplied,parallel))
        assert cv_error <= CV_TOLERANCE, 'instance multiplier C(V) differs from parallel devices'
        mcycles=transient(out/f'm{count}-cycle',library,'tt',27,params,multiplier=count)
        pcycles=transient(out/f'parallel{count}-cycle',library,'tt',27,params,parallel=count)
        # Compare the amount of charge transferred, not only its net return:
        # an M-squared capacitor also returns all its charge over a cycle.
        charge_error=max(abs(a['absolute_transferred_charge_c']/b['absolute_transferred_charge_c']-1)
                         for a,b in zip(mcycles,pcycles))
        assert charge_error <= CV_TOLERANCE, 'instance multiplier cycle charge differs from parallel devices'
        assert max(r['relative_error'] for r in mcycles+pcycles) <= CHARGE_TOLERANCE, 'multiplier sine cycle did not return charge'
        result.append(dict(multiplier=count,cv_relative_error=cv_error,
                           cycle_charge_relative_error=charge_error,
                           multiplied_cv=multiplied,parallel_cv=parallel,
                           multiplied_cycles=mcycles,parallel_cycles=pcycles))
    return result


def layout_check(out):
    from checks.lvs.devices import var_fixtures
    from checks.pcells.check import cli_lvs
    from checks.drc.runtime import invoke as drc, items, identities
    from generators.klayout.generate import generate
    from checks.pcells.passive.cases import DENSITY
    out.mkdir(parents=True,exist_ok=True)
    case=var_fixtures.single()
    layout=out/'varactor.gds'
    var_fixtures.write_layout(case,layout)
    deck=generate(out)/'drc/zpdk45.drc'
    drc(deck,layout,out/'varactor.lyrdb')
    markers=items(out/'varactor.lyrdb')
    assert not [row for row in markers if row['rule'] not in DENSITY], 'varactor layout DRC failed'
    cli_lvs(dict(id='varactor',device='var_nmos'),layout,case['reference'],out)
    return dict(klayout_version=identities()['tools']['klayout']['version'],lvs_matches=1,density_warnings=len(markers),parameters=case['reference']['devices'][0]['parameters'])


def run(out):
    start=time.monotonic()
    library=ROOT/'models/lib/zpdk45_varactor.lib'
    assert library.read_text() == render(), 'varactor library is stale'
    record=read_cf(out/'cf')
    assert record == v.cf_record(), 'resolved CF no longer reproduces its input record'
    from models.passive.varactor_observation import observe
    observation=observe(out/'observation')
    stored_observation=json.loads((ROOT/'models/passive/varactor_observation.json').read_text())
    require_observation(observation, stored_observation)
    changed_observation=json.loads(json.dumps(observation))
    changed_observation['corners']['tt']['worst']['pmos_cgg_f_m2'] *= 1.01
    try:
        require_observation(changed_observation, stored_observation)
    except AssertionError as error:
        assert str(error) == 'stale pMOS observation'
    else:
        raise AssertionError('undetected changed pMOS observation')
    edge=v.edge_coefficient()
    bounds=v.geometry_bounds()
    params={key:float(bounds[key]['min' if key=='NF' else 'max']) for key in bounds}
    all_rows=[]; summaries=[]; cycles=[]
    for corner in v.corner_shifts():
        for temperature in v.TEMPERATURES:
            cap=v.capacitor(temperature,corner)
            onset=cap.at_surface(cap.inversion_psi)['voltage_v']
            biases=sorted(set([-2+n*.01 for n in range(301)]+[cap.flatband_v,onset]))
            rows=compare(ac(out/f'{corner}-{temperature}',library,corner,temperature,params,biases),cap,params,edge)
            assert max(r['relative_error'] for r in rows) <= CV_TOLERANCE, 'C(V) differs from Poisson solution'
            all_rows += [dict(corner=corner,temperature_c=temperature,**r) for r in rows]
            values=[cap.point(bias)['capacitance_f_m2'] for bias in biases]
            summaries.append(dict(corner=corner,temperature_c=temperature,flatband_v=cap.flatband_v,
                inversion_onset_v=onset,cmin_f_m2=min(values),cmax_f_m2=max(values),
                tuning_ratio=max(values)/min(values),
                peak_bias_v=biases[values.index(max(values))],
                measured_cmin_f_m2=(min(r['capacitance_f'] for r in rows)-edge*params['W']*params['NF']*1e-9)/(params['W']*params['L']*params['NF']*1e-18),
                measured_cmax_f_m2=(max(r['capacitance_f'] for r in rows)-edge*params['W']*params['NF']*1e-9)/(params['W']*params['L']*params['NF']*1e-18),
                max_cv_relative_error=max(r['relative_error'] for r in rows)))
            result=transient(out/f'transient-{corner}-{temperature}',library,corner,temperature,params)
            assert max(r['relative_error'] for r in result) <= CHARGE_TOLERANCE, 'sine cycle did not return charge'
            cycles += [dict(corner=corner,temperature_c=temperature,**r) for r in result]
    geometry_rows=[]
    for index,p in enumerate(samples()):
        rows=compare(ac(out/f'geometry-{index}',library,'tt',27,p,[-2,-1,0,1]),v.capacitor(),p,edge)
        assert max(r['relative_error'] for r in rows) <= CV_TOLERANCE, 'geometry scaling differs'
        geometry_rows += [dict(geometry=index,**r) for r in rows]
    refused=[]
    for key,b in v.geometry_bounds().items():
        for label,value in [('low',b['min']-b['grid']),('high',b['max']+b['grid']),('grid',b['min']+b['grid']/2),('missing',None)]:
            p=dict(params)
            if value is None:p.pop(key)
            else:p[key]=value
            lines=header(library,'tt',27,p)+['.control','op','quit','.endc','.end','']
            log=invoke(out/f'refused-{key}-{label}','\n'.join(lines),refusal=True)
            assert 'sqrt' in log.lower() or 'parameter' in log.lower(), 'wrong refusal reason'
            refused.append(key+'-'+label)
    for temperature in (-40.01,125.01):
        lines=header(library,'tt',temperature,params)+['.control','op','quit','.endc','.end','']
        log=invoke(out/f'refused-temperature-{temperature}','\n'.join(lines),refusal=True)
        assert 'nan' in log.lower() or 'sqrt' in log.lower(), 'wrong temperature refusal reason'
        refused.append('temperature-'+str(temperature))
    multipliers=multiplier_check(out/'multipliers',library)
    controls={'pmos_observation':'stale pMOS observation for a 1% capacitance change'}
    for fault in ('voltage_sign','oxide_doubled'):
        text=library.read_text()
        if fault=='voltage_sign':
            # Mirror C(V) while retaining positive port capacitance. Reversing
            # the current copy cancels the derivative sign of Q(-V); reverse
            # the edge terminals as well (a linear capacitor is symmetric).
            text=text.replace('v(G,NW)','v(NW,G)').replace(
                'Bcopy G NW i={i(Vsense)}','Bcopy NW G i={i(Vsense)}').replace(
                'Cedge G NW','Cedge NW G')
        else:
            text=re.sub(r'_cox=([^\s]+)', lambda m:'_cox='+format(float(m[1])/2,'.17g'),text)
        changed=out/(fault+'.lib');changed.write_text(text)
        rows=compare(ac(out/fault,changed,'tt',27,params,[-2,-1,0,1]),v.capacitor(),params,edge)
        detected=max(r['relative_error'] for r in rows)>CV_TOLERANCE
        reason='C(V) differs from unchanged Poisson reference'
        assert detected, 'undetected '+fault
        controls[fault]=reason
    old_copy=out/'multiplier_squared.lib'
    old_copy.write_text(library.read_text().replace('Bcopy G NW i={i(Vsense)}','Fcharge G NW Vsense 1'))
    try:
        multiplier_check(out/'multiplier_squared',old_copy)
    except AssertionError as error:
        assert str(error)=='instance multiplier C(V) differs from parallel devices', str(error)
        controls['multiplier_squared']=str(error)
    else:
        raise AssertionError('undetected squared instance multiplier')
    lines=header(library,'tt',27,params)
    lines=[line.replace('Xv g nw var_nmos','Xv g var_nmos') for line in lines]
    log=invoke(out/'missing_well','\n'.join(lines+['.control','op','quit','.endc','.end','']),refusal=True)
    assert 'Too few parameters for subcircuit type "var_nmos"' in log, 'missing well failed for unrelated reason'
    controls['missing_well']='wrong subcircuit node count'
    leaking=out/'charge_leak.lib'
    leaking.write_text(library.read_text().replace('.ends var_nmos','Ileak G NW 1u\n.ends var_nmos'))
    leaked=transient(out/'charge_leak',leaking,'tt',27,params)
    assert max(r['relative_error'] for r in leaked)>CHARGE_TOLERANCE, 'undetected net delivered charge'
    controls['charge_leak']='sine cycle fails to return charge with a deliberate DC current'
    # Data suitable for plotting; no image or fitted curve is needed.
    for filename,rows in [('curves.csv',all_rows),('summary.csv',summaries),('cycles.csv',cycles),('geometry.csv',geometry_rows)]:
        with (out/filename).open('w',newline='') as handle:
            writer=csv.DictWriter(handle,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    layout_result = layout_check(out/'layout')
    largest = {key: float(bounds[key]['max']) for key in bounds}
    bridge_observation = distributed_bridge_ac(out/'gate-bridge', library, 'tt', 27, largest)
    multiplier_cycles=[cycle for row in multipliers for key in ('multiplied_cycles','parallel_cycles') for cycle in row[key]]
    facts=dict(layout=layout_result,pmos_observation=observation,summaries=summaries,multipliers=multipliers,cv_tolerance=CV_TOLERANCE,charge_tolerance=CHARGE_TOLERANCE,
        worst_cv_relative_error=max(r['relative_error'] for r in all_rows+geometry_rows),
        worst_charge_relative_error=max(r['relative_error'] for r in cycles+multiplier_cycles),
        input_sha256=v.identities(),cf_record=record,controls=controls,
        geometry_samples=len(samples()),refused=refused,wall_seconds=time.monotonic()-start,
        distributed_gate_bridge=bridge_observation)
    write_json(out/'details.json',facts)
    return dict(counts=dict(cv_samples=len(all_rows),geometry_samples=len(samples()),
        charge_cycles=len(cycles)+len(multiplier_cycles),multiplier_cases=len(multipliers),refusals=len(refused),negative_controls=len(controls),
        layout_matches=layout_result['lvs_matches']),
        tool_versions={'ngspice':'44.2','klayout':layout_result['klayout_version']},limits=['Predictive MOS varactor follows uniform n-well doping, not the transistor depletion capacitance.'],
        measurements=dict(distributed_gate_bridge=bridge_observation))


if __name__=='__main__':raise SystemExit(main('models/varactor',run))
