#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native PCell variants, full-range samples, DRC and supported LVS comparisons."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import itertools
import json
import subprocess
from checks.common import job_budget, ROOT, main, write_json, CheckFailure
from generators.klayout import release
from checks.drc.runtime import identities
from checks.pcells import common as c
from checks.pcells.sampling import samples, invalids
from generators.pcells import zpdk45_pcells as api
from generators.pcells.tapvia import Inputs
from generators.klayout.generate import generate, load_tech


def add_context(ly, top, row, rectangles):
    import klayout.db as db
    i = Inputs()
    body_access = None
    def insert(r):
        top.shapes(ly.layer(r.layer,r.datatype)).insert(db.Box(r.x1,r.y1,r.x2,r.y2))
    if row['device'] in ('nfet_core','pfet_core'):
        bounds = top.bbox()
        gap = int(max(i.rule(k) for k in ('ACTIVE.2','IMPLANT.4','WELL.2','WELL.3','POLY.5')))
        kind = 'ptap' if row['device']=='nfet_core' else 'ntap'
        tap = api.create(ly,'tap',dict(kind=kind,W=200,L=200))
        tb = tap.bbox()
        for y in (bounds.bottom-gap-tb.top,bounds.top+gap-tb.bottom):
            for x in range(bounds.left,bounds.right+1,int(10000/i.dbu_nm)):
                top.insert(db.CellInstArray(tap.cell_index(),db.Trans(x,y)))
                pad=next(r for r in api.geometry(ROOT,'tap',dict(kind=kind,W=200,L=200)) if r.layer==i.layers['metal1']['gds_layer'])
                body_access=('metal1',(pad.x1+pad.x2)//2+x,(pad.y1+pad.y2)//2+y)
        b=top.bbox(); m=int(i.rule('ACTIVE.3'))
        insert(i.rectangle(i.tap_layers(kind)['well'],(b.left-m,b.bottom-m,b.right+m,b.top+m)))
    if row['device']=='via_stack' and row['parameters']['bottom']=='active':
        variant=i.tap_layers(api.contracts(ROOT)['tap']['parameters']['kind']['values'][0])
        active=next(r for r in rectangles if r.layer==i.layers['active']['gds_layer'])
        for role, margin in (('well',i.rule('ACTIVE.3')),('implant',max(i.rule('PRJ.IMPLANT.1'),i.rule('IMPLANT.2')))):
            layer=variant[role]; width=i.value('width',layer)
            insert(i.rectangle(layer,(active.x1-margin,active.y1-margin,
                    max(active.x2+margin,active.x1-margin+width),max(active.y2+margin,active.y1-margin+width))))

    return body_access


def sampled_rows():
    rows=samples()
    # Add explicit grid midpoints without replacing any reference sample.
    from checks.pcells.sampling import categories, axes, number, documents
    for name in documents():
        for n,cat in enumerate(categories(name)):
            params=dict(cat,**{k:number((lo+hi)//(2*g)*g) for k,(lo,hi,g) in axes(name,cat).items()})
            rows.append(dict(id=f'{name}_grid_{n}',device=name,parameters=params,category='grid'))
    for name in ('nfet_core','pfet_core'):
        bounds=axes(name,{})
        w,l=(number(bounds[k][0]) for k in ('W','L'))
        mlo,mhi,mg=bounds['M']; nflo,nfhi,_=bounds['NF']
        for n,(m,nf,dummy) in enumerate(itertools.product((number(mlo+mg),number(mhi)),(number(nflo),number(nfhi)),('off','on'))):
            rows.append(dict(id=f'{name}_drawn_{n}',device=name,category='drawn',
                parameters=dict(W=w,L=l,M=m,NF=nf,drawn_m='on',dummies=dummy)))
    return rows


def cli_lvs(row, path, reference, out, expected=0):
    source=out/(row['id']+'.json');write_json(source,reference)
    report=out/(row['id']+'.lvsdb');report.unlink(missing_ok=True)
    result=subprocess.run([sys.executable,str(ROOT/'tools/zpdk45_lvs.py'),'--layout',str(path),
                           '--reference',str(source),'--report',str(report)],capture_output=True,text=True)
    (out/(row['id']+'.lvs.log')).write_text(result.stdout+'\n'+result.stderr)
    assert result.returncode==expected and report.is_file() and report.stat().st_size, row['id']+': LVS '+str(result.returncode)
    return row['device']


def inspect_installed_hvt(out):
    # Load the kit's PCells in a separate interpreter from the source library.
    script = """\
import json
from pathlib import Path
import sys
pdk, root, out = map(Path, sys.argv[1:])
sys.path[:0] = [str(pdk), str(root)]
from checks.pcells.hvt import run
out.mkdir(parents=True, exist_ok=True)
print(json.dumps(run(out, pdk)))
"""
    result = subprocess.run([sys.executable, '-I', '-B', '-c', script,
                             str(ROOT/'build/pdk'), str(ROOT), str(out/'hvt')],
                            capture_output=True, text=True)
    (out/'hvt.log').write_text(result.stdout + '\n' + result.stderr)
    assert result.returncode == 0, 'Installed HVT GDS inspection failed; see hvt.log'
    return json.loads(result.stdout)


def xor_layer_mismatch(ly, top, expected):
    """Return nonzero XOR areas in square DBUs, keyed by layer and datatype."""
    import klayout.db as db

    actual_by_layer = {
        (info.layer, info.datatype): db.Region(top.begin_shapes_rec(idx))
        for idx in ly.layer_indexes() for info in (ly.get_info(idx),)
    }
    empty = db.Region()
    mismatches = {}
    for key in sorted(set(actual_by_layer) | set(expected)):
        area = (actual_by_layer.get(key, empty) ^ expected.get(key, empty)).area()
        if area:
            mismatches[key] = area
    return mismatches


def run(out):
    import klayout.db as db
    hvt_counts = inspect_installed_hvt(out)
    c.OUT=out
    api.register(db,ROOT)
    i=Inputs()
    doc=load_tech()
    deck=generate(out)/'drc/zpdk45.drc'
    rows=sampled_rows(); drc=[]; lvs=[]
    for sample_index, row in enumerate(rows):
        ly=db.Layout();ly.dbu=float(i.dbu_nm/1000)
        cell=api.create(ly,row['device'],row['parameters'])
        top=ly.create_cell(row['id']);top.insert(db.CellInstArray(cell.cell_index(),db.Trans()))
        rectangles=api.geometry(ROOT,row['device'],row['parameters'])
        expected={}
        for r in rectangles:
            expected.setdefault((r.layer,r.datatype),db.Region()).insert(db.Box(r.x1,r.y1,r.x2,r.y2))
        mismatches = xor_layer_mismatch(ly, top, expected)
        assert not mismatches, f"{row['id']}: layer XOR areas {mismatches}"
        if sample_index == 0:
            key, region = next((key, region) for key, region in expected.items() if region.area() > 0)
            altered = ly.dup()
            altered.delete_layer(altered.find_layer(*key))
            mismatches = xor_layer_mismatch(altered, altered.cell(top.cell_index()), expected)
            assert mismatches == {key: region.area()}, 'Removed-layer XOR control not detected'
        body_access=add_context(ly,top,row,rectangles)
        path=out/(row['id']+'.gds');ly.write(str(path));drc.append((row,path,[]))
        if row['parameters'].get('M',1)==1 and 'drawn_m' not in row['parameters']:
            path,reference=c.write_lvs(row);lvs.append((row,path,reference,0))
        if row['parameters'].get('drawn_m')=='on':
            from generators.pcells.mos import mos
            g=mos(row['device'],**row['parameters'])
            labels={t:('metal1',(g.terminals[t][0].x1+g.terminals[t][0].x2)//2,
                       (g.terminals[t][0].y1+g.terminals[t][0].y2)//2) for t in ('D','G','S')}
            labels['B']=body_access
            for terminal,(layer,x,y) in labels.items():
                spec=i.layers[layer]
                top.shapes(ly.layer(spec['gds_layer'],spec['purposes']['label'])).insert(db.Text(terminal,db.Trans(x,y)))
            path=out/(row['id']+'_lvs.gds');top.flatten(True);ly.write(str(path))
            reference=dict(schema_version=2,circuit=row['id'],expected_nets=[[t] for t in ('D','G','S','B')],
                devices=[dict(name='M0',device=row['device'],terminals={t:t for t in ('D','G','S','B')},
                              parameters={k:row['parameters'][k] for k in ('W','L','NF','M')})])
            lvs.append((row,path,reference,0))
    refusals=0
    for row in invalids():
        ly=db.Layout();ly.dbu=float(i.dbu_nm/1000)
        try:api.create(ly,row['device'],row['parameters'])
        except ValueError:refusals+=1
        else:raise AssertionError('Invalid parameter accepted: '+row['id'])
    for record,path in c.drc_controls():
        expected=record['rules']
        if record['id']=='broken_mos':expected=['PRJ.WELL.TAP.1','PRJ.WELL.TAP.2']
        drc.append((record,path,expected))
    for record,path,reference in c.lvs_controls():
        lvs.append((record,path,reference,record['exit']))
    from checks.pcells.batches import partition, prepare_batch, check_batch
    batches=[prepare_batch(n,entries,out,doc) for n,entries in enumerate(partition(drc))]
    processes=job_budget()
    errors=[]; completed_drc=Counter(); completed_lvs=Counter()
    with ThreadPoolExecutor(max_workers=processes) as pool:
        drc_futures=[(stem.name,pool.submit(check_batch,stem,locations,deck,doc))
                     for stem,locations in batches]
        # Queue LVS immediately so a long DRC batch cannot leave other CPU
        # processes idle. Its input files and reports are independent of DRC.
        lvs_futures=[(r['id'],e,pool.submit(cli_lvs,r,p,ref,out,e)) for r,p,ref,e in lvs]
        for identity,f in drc_futures:
            try:completed_drc.update(f.result())
            except Exception as exc:errors.append(identity+': '+str(exc))
        for identity,expected,f in lvs_futures:
            try:
                f.result(); completed_lvs['negative' if expected else 'match']+=1
            except Exception as exc:errors.append(str(exc))
    counts=dict(completed_drc=dict(completed_drc),completed_lvs=dict(completed_lvs),samples=len(rows),drc_positives=len(rows),drc_negatives=sum(bool(e) for r,p,e in drc),lvs_positives=sum(e==0 for r,p,ref,e in lvs),
                lvs_negatives=sum(e==1 for r,p,ref,e in lvs),refusals=refusals,
                lvs_families=dict(Counter(r['device'] for r,p,ref,e in lvs if e==0)), families=dict(Counter(r['device'] for r in rows)),
                hvt=hvt_counts)
    if release.includes('checks/pcells/inductor.py'):
        from checks.pcells.inductor import check as check_inductor
        try:
            counts['inductor'] = check_inductor(out, deck, doc)
        except Exception as exc:
            errors.append('ind_spiral: ' + str(exc))
    if release.includes('checks/pcells/thkox.py'):
        from checks.pcells.thkox import check as check_thkox
        try:
            counts['thkox'] = check_thkox(out)
        except Exception as exc:
            errors.append('Thick-oxide PCells: ' + str(exc))
    write_json(out/'details.json',dict(counts=counts,errors=errors))
    if errors: raise CheckFailure(errors,counts,{'klayout':identities()['tools']['klayout']['version']})
    return dict(counts=counts, tool_versions={'klayout':identities()['tools']['klayout']['version']},
                limits=['Metal density warnings are counted separately for isolated device samples.',
                        'Undrawn MOS M is a netlist parameter; varactor LVS compares G, NW, W, L and NF.',
                        'Drawn M and dummy SVT layouts include LVS W, L, NF and M comparisons.',
                        'The HVT samples use GDS geometry and external tap connectivity checks.'])


if __name__=='__main__':raise SystemExit(main('pcells',run))
