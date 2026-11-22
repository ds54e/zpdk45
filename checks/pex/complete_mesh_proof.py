# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the emitted capacitors with explicit full-domain mesh refinements."""
from concurrent.futures import ThreadPoolExecutor
import json
import resource

from checks.common import job_budget
from checks.pex.complete_corpus import saved_cases, stacked_reference, substrate_exempt
from checks.pex.complete_proof import native
from generators.pex.coefficients import Coefficients
from generators.pex.complete_mesh import canonical, chosen_grid, grid
from generators.pex.section_store import obtain


def field_reference(args):
    case, divisions = args
    wires = case['wires']
    ordered = canonical(wires)
    provider = Coefficients()
    envs = {layer:provider.environment(layer)[2] for layer,_,_ in wires}
    wires = [w for w,i in ordered]
    g = grid(wires,envs,divisions,physical=case.get("physical_reference",False))
    row = dict(divisions=divisions, physical=g.physical, cells=g.cells, unknowns=g.unknowns)
    if case.get('symmetric_reference'):
        from checks.pex.complete_reference_order import reference_order
        with reference_order(g.mesh):
            m,_,_ = obtain(None,(None,g.mesh))
        row['ordering'] = 'recursive grid separators'
    else:
        m,_,_ = obtain(None,(None,g.mesh))
    port = [None]*len(wires)
    for i,(_,physical) in enumerate(ordered):
        port[physical] = m.terminals.index(f'w{i}')
    sub = m.terminals.index('substrate')
    mat = m.matrix_F_per_m
    row.update(total=[float(mat[i,i]) for i in port],
               substrate=[float(-mat[sub,i]) for i in port],
               mutual=[[float(-mat[j,i]) if i!=j else 0. for j in port] for i in port],
               peak_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024)
    return row


def emitted(case,result):
    n = len(case['wires'])
    scale = case.get('length_nm',100000)*1e-9
    caps = {tuple(sorted((c['a'],c['b']))):c['farads']/scale for c in result['caps']}
    def value(a,b):
        return caps.get(tuple(sorted((a,b))),0.)
    return dict(total=[result['report']['net_totals_F'][f'n{i}']/scale for i in range(n)],
                substrate=[value(f'n{i}','substrate') for i in range(n)],
                mutual=[[value(f'n{i}',f'n{j}') for j in range(n)] for i in range(n)])


def errors(wires,actual,truth):
    layers = sorted({l for l,a,b in wires},key=lambda l:0 if l=='poly' else int(l[5:]))
    same = set()
    nearest = set()
    for layer in layers:
        indices = sorted((i for i,w in enumerate(wires) if w[0]==layer),key=lambda i:wires[i][1])
        same.update(tuple(sorted(pair)) for pair in zip(indices,indices[1:]))
    for low,high in zip(layers,layers[1:]):
        for src,dst in ((low,high),(high,low)):
            for i,(l,a,b) in enumerate(wires):
                if l!=src:
                    continue
                gaps = [(max(0,a-y,x-b),j) for j,(k,x,y) in enumerate(wires) if k==dst]
                best = min(g for g,j in gaps)
                nearest.update(tuple(sorted((i,j))) for g,j in gaps if g==best)
    rows = []
    for i in range(len(wires)):
        rows.append(dict(kind='total',ports=[i],relative=actual['total'][i]/truth['total'][i]-1))
        for j in range(i):
            if wires[i][0]!=wires[j][0]:
                substrate, total = stacked_reference(truth, i, j)
                rows.append(dict(kind='stacked', ports=[j,i],
                                 relative=(actual['substrate'][i]+actual['substrate'][j])/substrate-1
                                 if substrate else None, exempt=substrate_exempt(substrate,total)))
            ref = truth['mutual'][j][i]
            kind = 'adjacent' if (j,i) in same else 'nearest' if (j,i) in nearest else 'other'
            rows.append(dict(kind=kind,ports=[j,i],relative=actual['mutual'][j][i]/ref-1 if ref else None,
                             exempt=ref < .01*min(truth['total'][i],truth['total'][j])))
    return rows


def mesh_proof(work,pilot,jobs):
    if not 1 <= jobs <= min(6,job_budget()):
        raise ValueError('Mesh refinement requires one to six allocated processes')
    work.mkdir(parents=True,exist_ok=True)
    corpus = saved_cases(pilot)
    # One drawn window from each named family and each transition geometry.
    cases = {}
    for c in corpus:
        if c['group']=='dense':
            # Use a four-level slice with the pitches and shifts of the full dense block.
            c = dict(c,name='dense-sample',wires=[w for i,w in enumerate(c['wires']) if i%32<2])
        key = c['name'] if c['group'] in ('transition','sparse') else c['family']
        if key not in cases:
            cases[key] = {k:c[k] for k in ('name','family','wires')}
    # Short periodic buses use the same pitch, stack and widths as the new
    # truncation blocks, including a 16-division reading of the same bus.
    from checks.pex.complete_dense_proof import densest
    provider = Coefficients()
    for levels in (1,2,3):
        layout = densest(provider,levels)
        n = layout['per_layer']
        wires = [w for i,w in enumerate(layout['wires']) if abs(i%n - n//2) <= 2]
        name = f'periodic-{levels}'
        cases[name] = dict(name=name,family=name,wires=wires,truncation_levels=levels)
    # A full vertical bus can exceed memory admission.
    # Keep that drawing (including a fallback result) and retain a centered
    # wire from each occupied level as an additional draw of the same family.
    for family,case in list(cases.items()):
        if not family.startswith('vertical-'):
            continue
        layers = dict.fromkeys(w[0] for w in case['wires'])
        middle = [min((w for w in case['wires'] if w[0]==l),key=lambda w:abs(w[1]+w[2]))
                  for l in layers]
        name = case['name']+'-center'
        cases[name] = dict(case,name=name,wires=middle)
    for c in corpus:
        if c['name'] in ('v4-5-both_planes','v5-5-both_planes'):
            cases[c['name']] = {key:c[key] for key in ('name','family','wires')}
    # Increase the depth of the screened channel and also split the lower
    # shield between two layers. Each drawing retains its original terminals.
    base = next(c for c in cases.values() if c['name']=='v4-3-both_planes')
    for half in (4500,6000):
        wires = [(l,-half,half) if l=='metal1' else (l,35-half,35+half) if l=='metal4'
                 else (l,a,b) for l,a,b in base['wires']]
        name = f'both-{half}'
        cases[name] = dict(name=name,family=base['family'],wires=wires)
    for name,half,left_end,right_start,width in (
            ('composite',3000,300,-50,70),('composite-wide',6000,570,-310,400)):
        wires = [('metal1',-half,left_end),('metal2',right_start,half),
                 ('metal3',-width/2,width/2),('metal4',35-half,35+half)]
        cases[name] = dict(name=name,family=base['family'],wires=wires)
    selected = list(cases.values())
    assert len(selected)>=40 and any(c['name']=='v4-3-both_planes' for c in selected)
    results = native(selected,work/'native',work/'store')
    tables = {}
    small, large = [], []
    for case,result in zip(selected,results,strict=True):
        report = result['report']
        envs = {l:provider.environment(l)[2] for l,_,_ in case['wires']}
        wires = [w for w,_ in canonical(case['wires'])]
        g = chosen_grid(wires,envs)
        table = dict(case=case,extracted=emitted(case,result),refinements=[],
                     whole_drawing_grid=dict(divisions=g.resolution,physical=g.physical,unknowns=g.unknowns),
                     owner_grids=[dict(section=r['section'],net=r['net'],mesh=r['mesh'],
                                       neighbors=[n for n,_ in r['mutual']]) for r in report['directed']],
                     complete_stretches=report['complete_stretches'],
                     fallback_count=report['fallback_count'],fallback_sections=report['fallback_sections'])
        tables[case['name']] = table
        folder = work/'references'/case['name']
        folder.mkdir(parents=True,exist_ok=True)
        plan = folder/'case.json'
        plan.write_text(json.dumps(dict(case,symmetric_reference=True)))
        divisions = [24,32,48]
        if case.get('truncation_levels'):
            divisions.insert(0,16)
        if case['name'] in ('v4-3-both_planes','both-6000','composite','composite-wide'):
            divisions.append(64)
        for d in divisions:
            unknowns = grid(wires,envs,d).unknowns
            # Keep the large references strictly serial. The small references
            # below one million unknowns each have a separate 2.5 GB guard.
            queue = small if unknowns <= 1_000_000 else large
            queue.append((case['name'], plan, folder/f'ref-{d}.json', d, unknowns))

    from checks.pex.complete_dense_proof import reference_attempt
    def compare(item):
        name, plan, output, d, unknowns = item
        limit = 2_500_000_000 if unknowns <= 1_000_000 else 8_000_000_000
        row = reference_attempt(plan,output,d,False,limit)
        row.update(unknowns=unknowns,physical=False)
        return name, row

    def collect(pairs):
        for name,row in pairs:
            table = tables[name]
            table['refinements'].append(row)
            print(name,row['divisions'],row['peak_bytes'],row.get('memory_error','solved'),flush=True)
            (work/(name+'.json')).write_text(json.dumps(table))

    def small_references(jobs):
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            collect(pool.map(compare,small))
    small_references(max(1,jobs-1))
    collect(map(compare,large))
    # Retry any small reference that reached the concurrent ceiling with the
    # full serial ceiling before marking a refinement unavailable.
    for name,plan,output,d,unknowns in small:
        table = tables[name]
        index = next(i for i,r in enumerate(table['refinements']) if r['divisions']==d)
        if 'memory_error' in table['refinements'][index]:
            table['refinements'][index] = reference_attempt(plan,output,d,False,8_000_000_000)
    for name,table in tables.items():
        table['refinements'].sort(key=lambda r:r['divisions'])
        for row in table['refinements']:
            if 'total' not in row:
                row.update(physical=False,skipped='single-process refinement memory budget'
                           if 'memory_error' in row else 'reference process failed')
        table['alternate_refinements'] = []
        for original in table['refinements']:
            if original.get('memory_error') != 'resident memory guard reached':
                continue
            folder = work/'references'/name
            plan = folder/'alternate-plan.json'
            plan.write_text(json.dumps(dict(table['case'],symmetric_reference=True,physical_reference=True)))
            d = original['divisions']
            extra = reference_attempt(plan,folder/f'alternate-{d}.json',d,False,8_000_000_000)
            extra.update(physical=True,reason='original refinement reached its resident ceiling')
            table['alternate_refinements'].append(extra)
        finest = next(r for r in reversed(table['refinements']) if 'total' in r)
        table['finest'] = dict(divisions=finest['divisions'],physical=finest['physical'])
        table['errors'] = errors(table['case']['wires'],table['extracted'],finest)
    admitted = {t['case']['family'] for t in tables.values() if not t['fallback_count']}
    missing = {t['case']['family'] for t in tables.values()} - admitted
    if missing or tables['v4-3-both_planes']['fallback_count']:
        raise ValueError(f'Missing admitted mesh samples: {sorted(missing)}')
    verify_mesh(work,tables)


def verify_mesh(work,tables):
    from collections import Counter
    for name,table in tables.items():
        for row in table['refinements'] + table.get('alternate_refinements',[]):
            if 'total' in row:
                row['errors'] = errors(table['case']['wires'],table['extracted'],row)
                row['exemptions'] = dict(Counter(e['kind'] for e in row['errors'] if e.get('exempt')))
                row['wire_substrate_errors'] = [dict(port=i,actual=actual,reference=ref,
                    relative=actual/ref-1 if ref else None,share_of_wire_total=ref/row['total'][i],
                    exempt=substrate_exempt(ref,row['total'][i]))
                    for i,(actual,ref) in enumerate(zip(table['extracted']['substrate'],row['substrate'],strict=True))]
        (work/(name+'.json')).write_text(json.dumps(table))
    failures = [(name,ref['divisions'],r) for name,table in tables.items()
                for ref in table['refinements']+table.get('alternate_refinements',[]) for r in ref.get('errors',[])
                if not table.get('fallback_count') and r['kind'] != 'other' and not r.get('exempt')
                and abs(r['relative']) > (.15 if r['kind'] in ('total','stacked') else .20)]
    missing = [name for name,table in tables.items()
               if any('skipped' in r and (r['divisions']<=32 or r.get('physical') is not False
                      or r.get('single_process_limit_bytes')!=8_000_000_000
                      or r.get('memory_error')!='resident memory guard reached'
                      or r['peak_bytes'] < r['single_process_limit_bytes']-r['headroom_bytes'])
                      for r in table['refinements'])]
    (work/'mesh-status.json').write_text(json.dumps(dict(failures=failures,missing=missing)))
    if failures or missing:
        raise ValueError('Mesh refinement qualification incomplete or outside its error limits')
