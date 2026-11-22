# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Regular blocks, directed-pair comparisons and acceptance gates."""

def block(provider,levels,spacing_multiple):
    layers = [f'metal{n}' for n in range(4,4+levels)]
    items = [provider.environment(l)[0] for l in layers]
    width = items[0]['minimum_width']
    pitch = width+spacing_multiple*items[0]['minimum_spacing']
    # M4 through M6 have equal minimum width and spacing. Align the middle
    # owner with the origin and offset alternate layers by one half minimum pitch.
    assert all(p['minimum_width']==width and p['minimum_spacing']==items[0]['minimum_spacing']
               for p in items)
    radius = int((items[0]['cutoff']+width)//pitch)
    n = 2*radius+1
    while True:
        wires = []
        for k,layer in enumerate(layers):
            for i in range(n):
                a = (i-n//2)*pitch+k%2*(width+items[0]['minimum_spacing'])/2
                wires.append((layer,a,a+width))
        central = [j for j,(layer,a,b) in enumerate(wires)
                   if max(0,-b,a-width)<=min(items[layers.index(layer)]['cutoff'],items[0]['cutoff'])]
        if 2*len(central)<len(wires):
            return dict(name=f'block-{levels}-{spacing_multiple}',wires=wires,
                        central_index=n//2,central_members=central,per_layer=n)
        n+=2


def reciprocity(report, reference):
    directed = {r['net']:dict(r['mutual']) for r in report['directed']}
    rows = []
    for i,left in enumerate(reference['total']):
        a = f'n{i}'
        for j,right in enumerate(reference['total'][:i]):
            b = f'n{j}'
            exempt = reference['mutual'][i][j] < .01*min(left,right)
            ab,ba = directed[a].get(b,0.),directed[b].get(a,0.)
            windows_differ = (set(directed[a])|{a}) != (set(directed[b])|{b})
            rows.append(dict(ports=[i,j],ab=ab,ba=ba,exempt=exempt,windows_differ=windows_differ,
                             relative=2*abs(ab-ba)/(ab+ba) if ab+ba else 0.))
    return rows


def verify_truncation(rows):
    failed = []
    for row in rows:
        if 'unrun' in row:
            failed.append(row['case']['name'])
            continue
        incorrect = any(obs['kind'] != 'other' and not obs.get('exempt') and
                        obs.get('combined_error',abs(obs['relative'])) >
                        (.15 if obs['kind'] in ('total','stacked') else .20)
                        for obs in row['errors'])
        asymmetric = any(not pair['exempt'] and (not pair['windows_differ'] or pair['relative'] > .10)
                         for pair in row['reciprocity'])
        memory = row.get('product_resources',{})
        over_budget = (max(memory.get('per_process_hwm_bytes',{}).values(),default=0) > 2_000_000_000
                       or memory.get('peak_sampled_total_bytes',0) >= 16_000_000_000
                       or row.get('whole_reference',{}).get('peak_bytes',0) > 16_000_000_000)
        case = row['case']
        wires, members = case.get('wires',[]), case.get('central_members',[])
        central = 'n'+str(case.get('central_index'))
        directed = [r for r in row.get('report',{}).get('directed',[]) if r['net']==central]
        membership_ok = (0 < 2*len(members) < len(wires) and len(directed)==1 and
                         {net for net,_ in directed[0]['mutual']} | {central} == {f'n{i}' for i in members})
        if (row.get('whole_reference',{}).get('divisions') != 24
                or incorrect or asymmetric or over_budget or not membership_ok
                or not memory.get('per_process_hwm_bytes') or row.get('report',{}).get('fallback_count')):
            failed.append(row['case']['name'])
    if failed:
        raise ValueError('Truncation or reciprocity qualification incomplete: '+', '.join(failed))
    expected = {f'densest-{n}' for n in (1,2,3)} | {f'block-{n}-128' for n in (1,2,3)}
    if len(rows) != 6 or {r['case']['name'] for r in rows} != expected:
        raise ValueError('Missing dense or sparse truncation layout')
