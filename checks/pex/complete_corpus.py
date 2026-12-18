# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the design study's frozen reference data without executing its programs."""
from hashlib import sha256
import json
import math


def dense_block():
    from generators.pex.coefficients import Coefficients
    provider = Coefficients()
    wires = []
    for j in range(4):
        layer = f'metal{j+1}'
        item = provider.environment(layer)[0]
        w = item['minimum_width']
        pitch = w+item['minimum_spacing']
        for i in range(32):
            a = i*pitch+(j%2)*pitch/2
            wires.append((layer,a,a+w))
    return wires


def checked_cases(cases):
    from collections import Counter
    groups = Counter(c['group'] for c in cases)
    if (groups != dict(two=272,three=412,vertical=16,dense=1,transition=3,sparse=3)
            or len({c['name'] for c in cases}) != len(cases)):
        raise ValueError('Incomplete saved reference inventory')
    for case in cases:
        n = len(case['wires'])
        ref = case['reference']
        if any(len(ref[k]) != n for k in ('total','substrate','mutual')) or any(len(v)!=n for v in ref['mutual']):
            raise ValueError(f'{case["name"]}: incomplete reference matrix')
    return cases


def saved_cases(pilot=None):
    if pilot is None:
        import gzip
        from pathlib import Path
        with gzip.open(Path(__file__).with_name('complete_reference.json.gz'),'rt') as stream:
            return checked_cases(json.load(stream))
    cases = []
    for name in ('measurements','additional'):
        for line in (pilot/'measurement-round'/(name+'.jsonl')).read_text().splitlines():
            row = json.loads(line)
            cases.append(dict(name='layout-'+str(row['id']),family=row['family'],
                              group=row['group'],wires=row['wires'],reference=row['reference']))
    extra = []
    for filename in ('vertical-cases','hybrid-transition-cases'):
        extra.extend(json.loads((pilot/(filename+'.json')).read_text()))
    extra.extend([dict(id='dense',group='dense',wires=dense_block()),
                  dict(id='single',group='sparse',wires=[('metal1',0.,70.)]),
                  dict(id='sparse-pair',group='sparse',wires=[('metal1',0.,70.),('metal2',2000.,2070.)]),
                  dict(id='empty-layers',group='sparse',
                       wires=[('metal1',0.,70.),('metal4',500.,640.),('metal8',1000.,1400.)])])
    for row in extra:
        wires = row['wires']
        centre = (min(a for _,a,b in wires)+max(b for _,a,b in wires))/2
        forward = [(l,a-centre,b-centre) for l,a,b in wires]
        reverse = [(l,centre-b,centre-a) for l,a,b in wires]
        # Preserve the pilot's forward orientation on reflected geometry ties.
        options = [sorted((w,i) for i,w in enumerate(direction)) for direction in (forward,reverse)]
        ordered = min(options,key=lambda pairs:[w for w,i in pairs])
        keydata = [[w for w,i in ordered],16 if row['id']=='dense' else 24,[]]
        key = sha256(json.dumps(keydata,separators=(',',':')).encode()).hexdigest()
        source = json.loads((pilot/'cache'/(key+'.json')).read_text())
        order = [i for w,i in ordered]
        indices = [order.index(i) for i in range(len(wires))]
        reference = {field:[source[field][j] for j in indices] for field in ('total','substrate')}
        reference['mutual'] = [[source['mutual'][i][j] for j in indices] for i in indices]
        cases.append(dict(name=str(row['id']),group=row['group'],family=row.get('family',row['group']),
                          wires=wires,reference=reference))
    return checked_cases(cases)

def preflight(pilot, work):
    """Check exact representability before sending the corpus to the native writer."""
    from generators.pex.extract import technology
    dbu = technology()['dbu_nm']
    cases = saved_cases(pilot)
    incompatible = []
    for case in cases:
        residues = sorted({v % dbu for layer,a,b in case['wires'] for v in (a,b)})
        if len(residues) > 1:
            incompatible.append(dict(name=case['name'],wires=case['wires'],residues=residues))
    work.mkdir(parents=True,exist_ok=True)
    (work/'corpus-dbu.json').write_text(json.dumps(dict(dbu_nm=dbu,layouts=len(cases),
                                                        incompatible=incompatible),indent=2))
    if len(incompatible) != 36:
        raise ValueError('The request-only layout inventory changed')


def input_case(case, dbu):
    """Translate all transverse vertices together if one DBU residue is shared."""
    wires = case['wires']
    residues = {edge % dbu for _, a, b in wires for edge in (a, b)}
    path = 'GDS' if len(residues) == 1 else 'request path only'
    offset = next(iter(residues)) if path == 'GDS' else 0
    # The reference is a 2-D section: keep the coupon at least 1000 widths long
    # (as the preservation coupons do) so end faces do not bias a wide plane.
    widest = max(b-a for _, a, b in wires)
    return dict(name=case['name'], path=path, translation_nm=-offset,
                length_nm=max(100000, math.ceil(1000*widest/dbu)*dbu),
                wires=[(layer, a-offset, b-offset) for layer, a, b in wires])


def stacked_reference(reference, i, j):
    substrate = reference['substrate'][i] + reference['substrate'][j]
    total = (reference['total'][i] + reference['total'][j]
             - reference['mutual'][i][j] - reference['mutual'][j][i])
    return substrate, total


def substrate_exempt(substrate, total):
    """A 15% error below 1% changes total by less than 0.15%. A fixed grid
    cannot resolve arbitrarily small, exponentially screened substrate flux."""
    return substrate < .01 * total


def assess(case, actual):
    from checks.pex.complete_mesh_proof import errors
    rows = errors(case['wires'], actual, case['reference'])
    near, missed = [], []
    for row in rows:
        if row.get('exempt') or row['kind'] == 'other':
            continue
        limit = .15 if row['kind'] in ('total', 'stacked') else .20
        delta = abs(row['relative']) - limit
        obs = dict(case=case['name'], limit=limit, **row)
        if abs(delta) <= .02:
            near.append(obs)
        if delta > 0:
            missed.append(obs)
    return rows, near, missed


def replay(pilot, work, jobs):
    from concurrent.futures import ThreadPoolExecutor
    from checks.common import job_budget
    from checks.pex.complete_mesh_proof import emitted
    from checks.pex.complete_proof import native
    from generators.pex.extract import technology
    if not 1 <= jobs <= min(6, job_budget()):
        raise ValueError('Invalid corpus process allocation')
    cases = saved_cases(pilot)
    dbu = technology()['dbu_nm']
    work.mkdir(parents=True, exist_ok=True)
    # Bounded batches amortize native startup and release native and solver allocations.
    def batch(start):
        group = cases[start:start+16]
        inputs = [input_case(c, dbu) for c in group]
        results = native(inputs, work/f'batch-{start}', work/'store', jobs=1)
        observations = []
        for case, layout, result in zip(group, inputs, results, strict=True):
            actual = emitted(layout, result)
            rows, near, missed = assess(case, actual)
            row = dict(name=case['name'], family=case['family'], path=layout['path'],
                       translation_nm=layout['translation_nm'], wires=case['wires'],
                       reference=case['reference'], actual=actual, errors=rows,
                       complete=result['report']['complete_stretches'],
                       fallback=result['report']['fallback_sections'])
            (work/(case['name']+'.json')).write_text(json.dumps(row, allow_nan=False))
            observations.append((row, near, missed))
        print('completed', start, len(group), flush=True)
        return observations

    status = dict(layouts=0, gds=0, request_path_only=[], stacked_groups=0,
                  near_line=[], failures=[], worst={}, exemptions={}, fallback=[], fallback_sections=0,
                  complete_layouts=0, complete_sections=0, fallback_stacked_groups=0)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for group in pool.map(batch, range(0, len(cases), 16)):
            for row, near, missed in group:
                status['layouts'] += 1
                status['complete_sections'] += row['complete']
                if row['path'] == 'GDS':
                    status['gds'] += 1
                else:
                    status['request_path_only'].append(row['name'])
                if row['fallback']:
                    status['fallback'].append(row['name'])
                    status['fallback_sections'] += len(row['fallback'])
                    status['fallback_stacked_groups'] += sum(v['kind']=='stacked' for v in row['errors'])
                    continue
                status['complete_layouts'] += 1
                status['near_line'].extend(near)
                status['failures'].extend(missed)
                for obs in row['errors']:
                    kind = obs['kind']
                    if kind == 'stacked':
                        status['stacked_groups'] += 1
                    if obs.get('exempt'):
                        status['exemptions'][kind] = status['exemptions'].get(kind, 0)+1
                    elif kind != 'other':
                        worst = status['worst'].get(kind)
                        if worst is None or abs(obs['relative']) > abs(worst['relative']):
                            status['worst'][kind] = dict(case=row['name'], **obs)
    (work/'corpus.json').write_text(json.dumps(status, indent=2))
    if (status['layouts'], status['gds'], len(status['request_path_only'])) != (707, 671, 36):
        raise ValueError('Incomplete corpus path inventory')
    if status['failures']:
        raise ValueError('Corpus acceptance failed; see corpus.json')


def shorted_observation(case,entry,result):
    i,j = entry['short']
    ref = case['reference']
    scale = entry.get('length_nm',100000)*1e-9
    substrate, total = stacked_reference(ref, i, j)
    substrate *= scale
    total *= scale
    return dict(case=case['name'],ports=[i,j],path=entry['path'],**result,
                reference_substrate_F=substrate,reference_total_F=total,
                substrate_exempt=substrate_exempt(substrate,total),
                substrate_error=result['substrate_F']/substrate-1 if substrate else None,total_error=result['total_F']/total-1)


def regroupings(pilot, work, jobs):
    """Apply every two-wire short before solving and read its emitted SPICE term."""
    from concurrent.futures import ThreadPoolExecutor
    from checks.common import job_budget
    from checks.pex.complete_proof import native
    from generators.pex.extract import technology
    if not 1 <= jobs <= min(6,job_budget()):
        raise ValueError('Invalid stacked comparison process allocation')
    work.mkdir(parents=True,exist_ok=True)
    dbu = technology()['dbu_nm']
    cases = saved_cases(pilot)
    def batches():
        batch = []
        weight = 0
        for case in cases:
            layout = input_case(case,dbu)
            wires = case['wires']
            for i,(layer,_,_) in enumerate(wires):
                for j in range(i):
                    if wires[j][0] == layer:
                        continue
                    # Bound the number of physical pairs returned in each IPC response.
                    if batch and (weight+len(wires)**2 > 240_000 or len(batch) >= 128):
                        yield batch
                        batch,weight = [],0
                    batch.append((case,dict(layout,name=f'{case["name"]}-{j}-{i}',short=[j,i])))
                    weight += len(wires)**2
        if batch:
            yield batch

    def compare(item):
        index,group = item
        folder = work/f'batch-{index}'
        layouts = [entry for _,entry in group]
        results = native(layouts,folder,work.parent/'corpus/store',jobs=1)
        rows = [shorted_observation(case,entry,result)
                for (case,entry),result in zip(group,results,strict=True)]
        (folder/'groupings.json').write_text(json.dumps(rows,allow_nan=False))
        print('shorted batch',index,len(rows),flush=True)
        return rows

    status = dict(count=0,exempt_substrates=0,paths={},worst={},near_line=[],missed=[],fallback_groupings=0,
                  fallback_sections=0,complete_sections=0)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for rows in pool.map(compare,enumerate(batches())):
            for row in rows:
                status['count'] += 1
                status['complete_sections'] += row['complete']
                path = row['path']
                status['paths'][path] = status['paths'].get(path,0)+1
                if row['outside']:
                    status['fallback_groupings'] += 1
                    status['fallback_sections'] += row['outside']
                    continue
                for key in ('substrate_error','total_error'):
                    if key=='substrate_error' and row['substrate_exempt']:
                        status['exempt_substrates'] += 1
                        continue
                    error = row[key]
                    observation = dict(case=row['case'],ports=row['ports'],relative=error,quantity=key)
                    if key not in status['worst'] or abs(error) > abs(status['worst'][key]['relative']):
                        status['worst'][key] = observation
                    if abs(abs(error)-.15) <= .02:
                        status['near_line'].append(observation)
                    if abs(error) > .15:
                        status['missed'].append(observation)
    (work/'groupings.json').write_text(json.dumps(status,indent=2))
    if status['count'] != 20879 or status['missed']:
        raise ValueError('Shorted native corpus comparison incomplete or outside its lines')
