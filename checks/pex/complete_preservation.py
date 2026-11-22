# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the currently qualified geometry and compare with its frozen references."""
import json

from checks.common import job_budget
from checks.pex.complete_proof import native
from checks.pex.qualification import load_record
from generators.pex.coefficients import Coefficients
from generators.pex.rules import ROOT


def plane_coupon(name, layer, lower, upper, widths, gaps):
    # Match layout_case's finite realization of the reference boundary planes.
    span = sum(widths) + sum(gaps)
    length, margin = 1000*span, 100*span
    shapes = []
    start = 0
    for i, width in enumerate(widths):
        shapes.append(dict(net=f'w{i}', layer=layer, rect=[start, 0, start+width, length]))
        if i < len(gaps):
            start += width + gaps[i]
    for side, level in (('lower', lower), ('upper', upper)):
        if level not in ('substrate', 'open'):
            shapes.append(dict(net=side, layer=level,
                               rect=[-margin, -margin, span+margin, length+margin]))
    return dict(name=name, shapes=shapes, length_nm=length)


def inventory(record):
    cases = []
    for index, group in enumerate(record['classes']):
        for number, row in enumerate(group['flanked']):
            cases.append(('flanked', plane_coupon(f'flanked-{index}-{number}', row['layer'],
                         row['lower'], row['upper'], row['widths_nm'], row['spacings_nm']), row))
    for i, row in enumerate(record['arrays']):
        cases.append(('array', plane_coupon(f'array-{i}', row['layer'], row['lower'], row['upper'],
                                             row['widths_nm'], row['spacings_nm']), row))
    provider = Coefficients()
    for i, row in enumerate(record['extrapolation']):
        widths = row['widths_nm']
        gap = provider.environment('metal1', 'poly', row['upper'])[0]['minimum_spacing']
        cases.append(('wide', plane_coupon(f'wide-{i}', 'metal1', 'poly', row['upper'], widths,
                                           [gap]*(len(widths)-1)), row))
    coupons = json.loads((ROOT/'generators/pex/cap_coupons.json').read_text())
    for row in coupons['coupons']:
        g = row['geometry']
        gaps = [] if g['spacing_nm'] is None else [g['spacing_nm']]
        cases.append(('formula', plane_coupon(row['id'], g['layer'], g['plane'], 'open',
                                              [g['width_nm']]*(1+len(gaps)), gaps), row))
    for s in record['substrate_sensitivity']:
        item = provider.environment(s['layer'])[0]
        cases.append(('isolated', plane_coupon(s['layer']+'-isolated-substrate', s['layer'],
                                               'substrate', 'open', [item['minimum_width']], []), s))
    for index, group in enumerate(record['classes']):
        layer,lower,upper = group['environment'].split('/')
        isolated = {}
        for pair in group['tail']:
            for width,value in zip(pair['widths_nm'],pair['isolated_F_per_m'],strict=True):
                if isolated.setdefault(width,value) != value:
                    raise ValueError(f'{group["environment"]}: inconsistent isolated reference')
        for width,value in sorted(isolated.items()):
            name = f'isolated-{index}-{width}'
            cases.append(('isolated class',plane_coupon(name,layer,lower,upper,[width],[]),value))
    return cases


def compare(kind, case, row, result, provider):
    scale = case['length_nm']*1e-9
    caps = {tuple(sorted((c['a'], c['b']))): c['farads']/scale for c in result['caps']}
    def mutual(a,b):
        return caps.get(tuple(sorted((a,b))), 0.)
    wires = [s for s in case['shapes'] if s['net'].startswith('w')]
    actual = [result['report']['net_totals_F'][s['net']]/scale for s in wires]
    readings = []
    def add(quantity, port, value, reference, limit):
        readings.append(dict(quantity=quantity, port=port, actual=value, reference=reference,
                             limit=limit, relative=value/reference-1))
    if kind == 'formula':
        g = row['geometry']
        reference = row['expected']
        add('total',0,actual[0],reference['total_F_per_m'],.15)
        if len(wires) == 1:
            plate = sum(provider.environment(g['layer'],g['plane'],'open')[2].plates(g['width_nm']))
            add('fringe',0,actual[0]-plate,reference['fringe_F_per_m'],.15)
        else:
            add('lateral',0,mutual('w0','w1'),reference['lateral_F_per_m'],.15)
    elif kind == 'isolated class':
        add('total',0,actual[0],row,.15)
    elif kind == 'isolated':
        add('total',0,actual[0],row['observations'][0]['total_F_per_m'],.01)
    else:
        totals = row['solver']['total']
        for i,v in enumerate(actual):
            add('total',i,v,totals[i],{'array':.10,'flanked':.15,'wide':.01}[kind])
        if kind == 'wide':
            env = provider.environment('metal1','poly',row['upper'])[2]
            for i,w in enumerate(row['widths_nm']):
                for side,(plane,plate,ref) in enumerate(zip(('lower','upper'),env.plates(w),
                                                            row['solver_edges'][i],strict=True)):
                    if ref:
                        add(plane+' edge',i,mutual(f'w{i}',plane)-plate,ref,
                            .03 if row['multiple']==8 else .02)
        else:
            for i in range(len(wires)-1):
                add('adjacent',i,mutual(f'w{i}',f'w{i+1}'),row['solver']['mutual'][i][i+1],
                    .15 if kind=='array' else .20)
    return dict(case=case['name'],kind=kind,shapes=case['shapes'],length_nm=case['length_nm'],readings=readings,
                complete=result['report']['complete_stretches'],fallback=result['report']['fallback_count'])


def preservation(work, jobs):
    if not 1 <= jobs <= max(1,min(6, job_budget())-1):
        raise ValueError('Invalid preservation process allocation')
    record = load_record()
    cases = inventory(record)
    work.mkdir(parents=True,exist_ok=True)
    batch_size = 36*jobs
    for start in range(0,len(cases),batch_size):
        group = cases[start:start+batch_size]
        folder = work/f'batch-{start}'
        results = native([case for _,case,_ in group],folder,work/'store',jobs=1,streams=jobs)
        provider = Coefficients()
        rows = [compare(kind,case,ref,result,provider)
                for (kind,case,ref),result in zip(group,results,strict=True)]
        (folder/'comparisons.json').write_text(json.dumps(rows,allow_nan=False))
        print('completed',start,len(rows),flush=True)
    summarize(work,record)


def summarize(work,record):
    status = dict(cases={}, missed_cases={}, worst={}, worst_nonexempt={}, fallback_cases=0, fallback_sections=0,complete_sections=0,
                  exempt_adjacent_pairs=0, flanked_exceptions=[], nonexempt_flanked_exceptions=[],
                  previous_flanked_mutual_exceptions=record['summary']['flanked_mutual_exceptions'],
                  previous_flanked_total_failures=record['summary']['flanked_total_failures'],
                  previous_array_total_failures=sum(not r['total_pass'] for r in record['arrays']),
                  previous_array_mutual_exceptions=sum(not r['mutual_pass'] for r in record['arrays']),
                  previous_wide_total_failures=sum(not r['total_pass'] for r in record['extrapolation']),
                  previous_wide_edge_exceptions=sum(not r['edge_pass'] for r in record['extrapolation']))
    names = set()
    for path in sorted(work.glob('batch-*/comparisons.json')):
        for row in json.loads(path.read_bytes()):
            kind,name = row['kind'],row['case']
            if name in names:
                raise ValueError(f'Duplicate preservation comparison {name}')
            names.add(name)
            status['cases'][kind] = status['cases'].get(kind,0)+1
            status['complete_sections'] += row['complete']
            if row['fallback']:
                status['fallback_cases'] += 1
                status['fallback_sections'] += row['fallback']
                continue
            misses = set()
            if kind == 'flanked':
                _,group,number = name.split('-')
                old = record['classes'][int(group)]['flanked'][int(number)]
            for obs in row['readings']:
                key = kind+'/'+obs['quantity']
                exempt = False
                if key == 'flanked/adjacent':
                    i = obs['port']
                    exempt = obs['reference'] < .01*min(old['solver']['total'][i:i+2])
                    status['exempt_adjacent_pairs'] += int(exempt)
                for category in (('worst',) if exempt else ('worst','worst_nonexempt')):
                    worst = status[category].get(key)
                    if worst is None or abs(obs['relative']) > abs(worst['relative']):
                        status[category][key] = dict(case=name,**obs)
                if abs(obs['relative']) > obs['limit']:
                    misses.add(key)
                    if key == 'flanked/adjacent':
                        receipt = dict(case=name,exempt=exempt,previous_error=old['mutual_errors'][i],**obs)
                        status['flanked_exceptions'].append(receipt)
                        if not exempt:
                            status['nonexempt_flanked_exceptions'].append(receipt)
            for key in misses:
                status['missed_cases'][key] = status['missed_cases'].get(key,0)+1
    (work/'preservation.json').write_text(json.dumps(status,indent=2))
    if (names != {case['name'] for _,case,_ in inventory(record)}
            or set(status['missed_cases']) - {'flanked/adjacent'} or status['nonexempt_flanked_exceptions']):
        raise ValueError('Existing qualification lines missed; see preservation.json')
