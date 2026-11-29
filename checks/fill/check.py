#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Persisted metal fill, native DRC/LVS and deliberate geometry faults."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from collections import Counter
import hashlib
import json
import os
import subprocess
import time
from checks.common import main, ROOT, write_json
from checks.drc.runtime import invoke, items, identities
from checks.drc.density_oracle import expected_density, compare_density
from checks.fill import fixtures
from env.check_tools import NativeHang, guarded_run
from generators.klayout import generate, lvs
from generators.klayout.manifest import executable
from tools.zpdk45_lvs import prepare_reference


# The fill LVS CLI took up to 3.1615 s on a deliberate refusal, including
# the spawned KLayout work.
FILL_LVS_HANG_SECONDS = 60
# The direct KLayout touch and overlap controls took up to 2.3933 s.
FILL_MUTATION_HANG_SECONDS = 60


def command(source, destination, report, layers, keepouts=None):
    argv = [sys.executable, str(ROOT/'tools/zpdk45_fill.py'), '--layout', str(source),
            '--output', str(destination), '--report', str(report), '--layers', *layers]
    if keepouts:
        argv += ['--keepouts', str(keepouts)]
    start = time.monotonic()
    result = subprocess.run(argv, capture_output=True, text=True)
    report.with_suffix('.log').write_text(result.stdout+'\n'+result.stderr)
    return result, time.monotonic()-start


def read(path, doc):
    import klayout.db as db
    layout=db.Layout();layout.read(str(path));cell=layout.top_cell()
    definitions = {(l['gds_layer'],dt): (l['name'],p) for l in doc['layers.json']['layers'] for p,dt in l['purposes'].items()}
    original=Counter();shapes=[];fills=Counter()
    for index in layout.layer_indexes():
        info=layout.get_info(index);pair=(info.layer,info.datatype)
        name,purpose=definitions[pair]
        for shape in cell.shapes(index).each():
            if purpose!='fill':
                original[(pair,shape.to_s())]+=1
            else:
                fills[name]+=1
            if not shape.is_text() and purpose in ('drawing','fill'):
                b=shape.bbox()
                shapes.append([name,*[v*(layout.dbu*1000) for v in (b.left,b.bottom,b.right,b.top)]])
    return original,shapes,fills


def verify_report_geometry(path, report, phase, doc):
    """Compare JSON fractions to independently merged persisted native area."""
    import klayout.db as db
    ly=db.Layout();ly.read(str(path));cell=ly.top_cell();unit=ly.dbu*1000
    definitions={l['name']:l for l in doc['layers.json']['layers']}
    for entry in report['layers']:
        layer=definitions[entry['layer']]
        region=db.Region()
        for purpose in ('drawing','fill'):
            region+=db.Region(cell.begin_shapes_rec(ly.layer(layer['gds_layer'],layer['purposes'][purpose])))
        region.merge()
        for window in entry[phase]:
            box=db.Box(*(round(v/unit) for v in window['window_nm']))
            area=(region & db.Region(box)).area()
            assert window['fraction']==area/box.area(),(entry['layer'],phase,'fraction')
            assert window['metal_area_nm2']==area*unit*unit,(entry['layer'],phase,'area')


def verify_output_hash(path, report):
    with path.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    assert report['output_gds_sha256'] == digest, f'Stale fill report for {path.name}'


def verify_layout_pair(source, destination, report, doc):
    verify_output_hash(destination, report)
    verify_report_geometry(source, report, 'before', doc)
    verify_report_geometry(destination, report, 'after', doc)
    return destination


def nondensity(markers):
    return Counter((m['rule'],tuple(m['values'])) for m in markers if not m['rule'].startswith('PRJ.DENSITY.'))


def require_lvs_match(result, report, label):
    import klayout.db as db

    assert result.returncode == 0 and 'LVS: match' in result.stdout, label
    comparison = db.LayoutVsSchematic()
    try:
        comparison.read(str(report))
    except (OSError, RuntimeError):
        raise AssertionError(f'{label}: missing or unreadable LVS report') from None
    xref = comparison.xref()
    assert xref is not None and xref.circuit_count(), f'{label}: missing LVS comparison in the report'
    assert all(pair.status() == xref.Match for pair in xref.each_circuit_pair()), (
        f'{label}: LVS report contains a circuit that did not match')


def logged_lvs(command, log, *, validate, **options):
    def write_log(stdout, stderr):
        parts = [part.decode(errors='replace') if isinstance(part, bytes) else part or ''
                 for part in (stdout, stderr)]
        log.write_text('\n'.join(parts))

    def validate_logged(result):
        write_log(result.stdout, result.stderr)
        validate(result)

    try:
        guarded_run(command, capture_output=True, text=True, validate=validate_logged, **options)
    except NativeHang as error:
        write_log(error.stdout, error.stderr)
        raise


def lvs_match(path, report, netlist, cell):
    logged_lvs([sys.executable, ROOT/'tools/zpdk45_lvs.py', '--layout', path,
        '--report', report, '--netlist', netlist, '--cell', cell], report.with_suffix('.log'),
        operation=f'{path.stem} fill LVS', timeout=FILL_LVS_HANG_SECONDS, fresh=(report,),
        validate=lambda result: require_lvs_match(result, report, f'{cell}: filled LVS failed'))


def require_density_before(name, markers):
    if name in ('row', 'analog', 'wide'):
        assert any(m['rule']=='PRJ.DENSITY.1' for m in markers), name+': no pre-fill density deficit'


def wide_clearance(path, doc):
    """Require actual fill in the base-spacing band beside a wide wire."""
    import klayout.db as db
    layout=db.Layout();layout.read(str(path));cell=layout.top_cell()
    clearances={}
    for layer in doc['layers.json']['layers']:
        if 'fill' not in layer['purposes']:continue
        drawing=db.Region(cell.begin_shapes_rec(layout.layer(layer['gds_layer'],layer['purposes']['drawing'])))
        if drawing.is_empty():continue
        wire=drawing.bbox()
        fill=cell.shapes(layout.layer(layer['gds_layer'],layer['purposes']['fill']))
        gaps=[(shape.bbox().left-wire.right)*layout.dbu*1000 for shape in fill.each()
              if shape.bbox().left>=wire.right and shape.bbox().bottom<wire.top and shape.bbox().top>wire.bottom]
        base=next(r['value'] for r in doc['rules.json']['rules'] if r['id']==layer['name'].upper()+'.2')
        assert gaps and min(gaps)==base, layer['name']+': No fill at minimum spacing beside wide wire'
        clearances[layer['name']]=min(gaps)
    return clearances


def wide_control(out, doc, deck):
    """Long fill bars must trigger wide spacing, unlike separate short tiles."""
    import klayout.db as db
    ly=db.Layout();ly.read(str(out/'wide.gds'));cell=ly.top_cell()
    expected=set()
    for layer in doc['layers.json']['layers']:
        if 'fill' not in layer['purposes']:continue
        rule=next(r for r in doc['rules.json']['rules'] if r['kind']=='wide_space' and layer['name'] in r['layers'])
        base=next(r['value'] for r in doc['rules.json']['rules'] if r['id']==layer['name'].upper()+'.2')
        drawing=db.Region(cell.begin_shapes_rec(ly.layer(layer['gds_layer'],layer['purposes']['drawing']))).bbox()
        unit=ly.dbu*1000; x=drawing.right+round(base/unit)
        length=rule['conditions']['length_gt_nm']+base
        cell.shapes(ly.layer(layer['gds_layer'],layer['purposes']['fill'])).insert(
            db.Box(x,0,x+round(base/unit),round(length/unit)))
        expected.add(rule['id'])
    path=out/'wide-bar.gds';ly.write(str(path));report=out/'wide-bar.lyrdb';invoke(deck,path,report)
    observed=Counter(m['rule'] for m in items(report))
    assert expected<=observed.keys(), ('wide bar control', observed)
    return dict(observed)


def require_fill_refusal(result, report):
    assert result.returncode == 2 and result.stderr.strip() == 'Error: Fill touches drawn metal'
    assert not report.exists()


def verify_mutation(path, api, native, source, kind):
    out = path.parent
    native_report = out/(kind+'-native.lvsdb')
    report = out/(kind+'.lvsdb')

    def require_native_refusal(result):
        assert result.returncode > 0 and 'FILL_TOUCH_metal1' in result.stderr and not native_report.exists()

    logged_lvs([executable('klayout'), '-b', '-r', api, '-rd', 'input='+str(path),
        '-rd', 'reference_native='+str(native), '-rd', 'report='+str(native_report)],
        out/(kind+'-lvs.log'), operation=f'{kind} fill mutation KLayout LVS',
        env={**os.environ,'QT_QPA_PLATFORM':'offscreen'},
        timeout=FILL_MUTATION_HANG_SECONDS, fresh=(native_report,), expected_exit=None,
        require_outputs=False, validate=require_native_refusal)
    logged_lvs([sys.executable, ROOT/'tools/zpdk45_lvs.py', '--layout', path,
        '--reference', source, '--report', report], out/(kind+'-cli-lvs.log'),
        operation=f'{kind} fill mutation CLI LVS', timeout=FILL_LVS_HANG_SECONDS, fresh=(report,), expected_exit=2,
        require_outputs=False, validate=lambda result: require_fill_refusal(result, report))


def controls(out, doc, deck):
    import klayout.db as db
    rules={r['id']:r for r in doc['rules.json']['rules']}
    metals=[l for l in doc['layers.json']['layers'] if 'fill' in l['purposes']]
    dbu_nm=doc['layers.json']['database_unit_nm']['value'];grid=rules['GRID.1']['value']/1000
    results={}
    for fault in ('close','off_grid','touch','narrow','density'):
        layout=db.Layout();layout.dbu=dbu_nm/1000;cell=layout.create_cell('CONTROL')
        for layer in metals:
            name=layer['name'];width=rules[name.upper()+'.1']['value'];space=rules[name.upper()+'.2']['value']
            def insert(purpose, box):
                cell.shapes(layout.layer(layer['gds_layer'],layer['purposes'][purpose])).insert(db.Box(*(round(v/dbu_nm) for v in box)))
            insert('drawing',[0,0,width,width])
            x=width+space-grid if fault=='close' else width if fault=='touch' else width+space
            if fault=='off_grid': x+=dbu_nm
            if fault!='density': insert('fill',[x,0,x+(width-grid if fault=='narrow' else width),width])
        path=out/(fault+'.gds');layout.write(str(path));report=out/(fault+'.lyrdb')
        invoke(deck,path,report);markers=items(report);observed=Counter(m['rule'] for m in markers)
        expected = ({l['name'].upper()+'.2' for l in metals} if fault=='close' else
                    {l['name'].upper()+'.1' for l in metals} if fault=='narrow' else
                    {'GRID.1'} if fault=='off_grid' else {'FILL.TOUCH'} if fault=='touch' else {'PRJ.DENSITY.1'})
        # A metal-only bounding box can be dense; bound the empty-density
        # control by the same nonconducting generated region as the real case.
        if fault=='density':
            fixtures.empty(path)
            invoke(deck,path,report);observed=Counter(m['rule'] for m in items(report))
        assert expected<=observed.keys(), (fault,observed)
        if fault in ('touch','off_grid','density'):
            assert observed[next(iter(expected))]>=len(metals), (fault,observed)
        results[fault]=dict(observed)
    # Both edge touch and positive overlap must be refused before extraction.
    api=lvs.generate(out/'lvs-controls')
    source=out/'ports.json';write_json(source,dict(schema_version=1,circuit='CONTROL',expected_nets=[['P']]))
    native=out/'ports.native';prepare_reference(api.with_name('zpdk45_reference.py'),source,native,identities()['tools'])
    for kind in ('edge','overlap'):
        path=out/'touch.gds'
        if kind=='overlap':
            layout=db.Layout();layout.read(str(path));cell=layout.top_cell()
            for layer in metals:
                index=layout.layer(layer['gds_layer'],layer['purposes']['fill'])
                cell.shapes(index).transform(db.Trans(-round(grid/dbu_nm),0))
            path=out/'overlap.gds';layout.write(str(path))
            invoke(deck,path,out/'overlap.lyrdb')
            assert sum(m['rule']=='FILL.TOUCH' for m in items(out/'overlap.lyrdb'))==len(metals)
        verify_mutation(path, api, native, source, kind)

    return results


def verify_cut_lvs(path, reference, cut, phase):
    out = path.parent
    report = out/(cut+'-'+phase+'.lvsdb')
    baseline = phase == 'baseline'

    def validate(result):
        if baseline:
            require_lvs_match(result, report, f'{cut}: baseline LVS failed')
        else:
            require_fill_refusal(result, report)

    logged_lvs([sys.executable, ROOT/'tools/zpdk45_lvs.py', '--layout', path,
        '--reference', reference, '--report', report], out/(cut+'-'+phase+'-lvs.log'),
        operation=f'{cut} {phase} fill LVS', timeout=FILL_LVS_HANG_SECONDS, fresh=(report,),
        expected_exit=0 if baseline else 2, require_outputs=baseline, validate=validate)


def cut_controls(out, doc, deck):
    """Missing upper landings cannot turn fill into a conductor through cuts."""
    import klayout.db as db
    layers={l['name']:l for l in doc['layers.json']['layers']}
    results={}
    for cut,lower,upper in (('contact','poly','metal1'),('via1','metal1','metal2')):
        ly=db.Layout();ly.dbu=doc['layers.json']['database_unit_nm']['value']/1000
        cell=ly.create_cell('CUT_CONTROL');unit=ly.dbu*1000
        def box(name,purpose,coords):
            layer=layers[name]
            cell.shapes(ly.layer(layer['gds_layer'],layer['purposes'][purpose])).insert(
                db.Box(*(round(v/unit) for v in coords)))
        width=next(r['value'] for r in doc['rules.json']['rules'] if r['id']==cut.upper()+'.1')
        for x,label in ((0,'P'),(2000,'Q')):
            box(lower,'drawing',[x,0,x+1000,1000])
            box(cut,'drawing',[x+500,500,x+500+width,500+width])
            # Generic pin text connects to the lower drawn conductor only.
            text=layers['text']
            cell.shapes(ly.layer(text['gds_layer'],text['purposes']['drawing'])).insert(
                db.Text(label,round((x+500)/unit),round(500/unit)))
        path=out/(cut+'-baseline.gds');ly.write(str(path))
        reference=out/'cuts.json'
        write_json(reference,dict(schema_version=1,circuit='CUT_CONTROL',expected_nets=[['P'],['Q']]))
        for phase in ('baseline','fill'):
            if phase=='fill':
                box(upper,'fill',[500,500,2500+width,500+width])
                path=out/(cut+'-fill.gds');ly.write(str(path))
                drc_report=out/(cut+'-fill.lyrdb');invoke(deck,path,drc_report)
                observed=Counter(m['rule'] for m in items(drc_report))
                enclosure=next(r['id'] for r in doc['rules.json']['rules']
                               if r['kind'].startswith('enclosure') and cut in r.get('relative_to',[]) and upper in r['layers'])
                assert observed[enclosure]>0, (cut,'missing landing control',observed)
            verify_cut_lvs(path, reference, cut, phase)
            if phase=='fill':
                results[cut]=dict(enclosure_rule=enclosure,markers=observed[enclosure],lvs_refused=True)
    return results


def refusal_controls(out, doc):
    import klayout.db as db
    results=[]
    metal=next(l for l in doc['layers.json']['layers'] if l['name']=='metal1')
    tokens=dict(existing_fill='EXISTING_FILL',hierarchy='HIERARCHY',polygon='RECTANGLE',
                unknown_purpose='UNKNOWN_PURPOSE',off_grid='OFF_GRID')
    for kind,token in tokens.items():
        source=out/(kind+'-input.gds');fixtures.empty(source)
        ly=db.Layout();ly.read(str(source));cell=ly.top_cell()
        index=ly.layer(metal['gds_layer'],metal['purposes']['drawing'])
        if kind=='existing_fill':
            index=ly.layer(metal['gds_layer'],metal['purposes']['fill'])
            cell.shapes(index).insert(db.Box(0,0,200,200))
        elif kind=='hierarchy':
            child=ly.create_cell('CHILD')
            child.shapes(index).insert(db.Box(0,0,200,200))
            cell.insert(db.CellInstArray(child.cell_index(),db.Trans()))
        elif kind=='polygon':
            cell.shapes(index).insert(db.Polygon([db.Point(0,0),db.Point(200,0),db.Point(0,200)]))
        elif kind=='unknown_purpose':
            cell.shapes(ly.layer(metal['gds_layer'],99)).insert(db.Box(0,0,200,200))
        else:
            cell.shapes(index).insert(db.Box(1,0,201,200))
        ly.write(str(source))
        destination=out/(kind+'-output.gds');report=out/(kind+'-report.json')
        destination.unlink(missing_ok=True);report.unlink(missing_ok=True)
        result,_=command(source,destination,report,['metal1'])
        assert result.returncode==2 and len(result.stderr.splitlines())==1,kind
        assert result.stderr.startswith('Error: '+token+': '), (kind,result.stderr)
        assert not destination.exists() and not report.exists(),kind
        results.append(kind)
    return results


def run(out):
    doc=generate.load_tech();deck=generate.generate(out)/'drc/zpdk45.drc'
    layers=[l['name'] for l in doc['layers.json']['layers'] if 'fill' in l['purposes']]
    counts=dict(layouts=0,tiles=0,fill_shapes_per_layer={n:0 for n in layers},native_controls=0)
    details={}
    verified_layouts = set()
    for name,writer in (('row',fixtures.row),('analog',fixtures.analog_example),('wide',fixtures.wide),('keepout',fixtures.empty),('blocked',fixtures.empty)):
        source=out/(name+'.gds');writer(source)
        before_report=out/(name+'-before.lyrdb');invoke(deck,source,before_report)
        before_items=items(before_report);before,shapes,_=read(source,doc)
        require_density_before(name,before_items)
        compare_density(before_items,expected_density(shapes,doc),doc)
        keepouts=None
        if name in ('keepout','blocked'):
            keepouts=out/(name+'-keepouts.json')
            write_json(keepouts,[[0,0,10000,1000 if name=='keepout' else 10000]])
        destination=out/(name+'-filled.gds');report=out/(name+'-fill.json')
        result,seconds=command(source,destination,report,layers,keepouts)
        assert result.returncode==(1 if name=='blocked' else 0), name+': fill did not meet density'
        data=json.loads(report.read_text());after,shapes,fill_counts=read(destination,doc)
        verified_layouts.add(verify_layout_pair(source, destination, data, doc))
        assert before==after, name+': drawn shapes changed'
        assert fill_counts==Counter({l['layer']:l['fill_shapes'] for l in data['layers'] if l['fill_shapes']})
        after_report=out/(name+'-after.lyrdb');invoke(deck,destination,after_report)
        after_items=items(after_report)
        assert nondensity(before_items)==nondensity(after_items), name+': new non-density markers'
        compare_density(after_items,expected_density(shapes,doc),doc)
        if name!='blocked':
            assert not any(m['rule'].startswith('PRJ.DENSITY.') for m in after_items), name
        else:
            assert len(after_items)==len(layers)
            assert all(w['below_minimum'] and w['fraction']==0 and w['keepouts_nm']==[[0,0,10000,10000]]
                       for l in data['layers'] for w in l['after'])
        if name=='row':
            repeat=out/'row-repeat.gds'; repeat_report=out/'row-repeat.json'
            repeated,_=command(source,repeat,repeat_report,layers)
            assert repeated.returncode==0 and repeat.read_bytes()==destination.read_bytes()
            assert repeat_report.read_bytes()==report.read_bytes()
            lvs_match(source,out/'row-before.lvsdb',source.with_suffix('.cdl'),'FILL_ROW')
            lvs_match(destination,out/'row-after.lvsdb',source.with_suffix('.cdl'),'FILL_ROW')
        if name=='analog':
            assert fill_counts['metal1']>0, 'Analog LVS fixture has no metal1 fill'
            netlist=ROOT/'build/pdk/examples/analog/netlist/inv.spice'
            lvs_match(source,out/'analog-before.lvsdb',netlist,'INV')
            lvs_match(destination,out/'analog-after.lvsdb',netlist,'INV')
        if name=='wide':
            assert all(fill_counts[layer]>0 for layer in layers), 'Wide-wire fixture received no fill'
            counts['wide_wire_fill_clearance_nm']=wide_clearance(destination,doc)
        # No fill may intrude into an explicit keepout.
        if keepouts:
            import klayout.db as db
            ly=db.Layout();ly.read(str(destination));top=ly.top_cell()
            for layer in doc['layers.json']['layers']:
                if 'fill' not in layer['purposes']:continue
                region=db.Region(top.begin_shapes_rec(ly.layer(layer['gds_layer'],layer['purposes']['fill'])))
                for box in json.loads(keepouts.read_text()):
                    assert (region & db.Region(db.Box(*(round(v/(ly.dbu*1000)) for v in box)))).is_empty()
        counts['layouts']+=1;counts['tiles']+=sum(fill_counts.values())
        for layer in layers:counts['fill_shapes_per_layer'][layer]+=fill_counts[layer]
        details[name]=dict(seconds=seconds,**data)
    counts['verified_layouts'] = len(verified_layouts)
    assert counts['verified_layouts'] == counts['layouts'], (
        f"Verified {counts['verified_layouts']} of {counts['layouts']} written fill layouts")
    blocked = out/'blocked-filled.gds'
    try:
        verify_layout_pair(out/'blocked.gds', blocked, details['keepout'], doc)
    except AssertionError as exc:
        assert str(exc) == f'Stale fill report for {blocked.name}'
        details['stale_report_control'] = str(exc)
    else:
        raise AssertionError('Accepted the keepout report for the blocked GDS')
    counts['report_controls'] = 1
    details['controls']=controls(out,doc,deck);counts['native_controls']=10
    details['controls']['wide_bar']=wide_control(out,doc,deck)
    counts['native_controls']+=1
    details['cut_controls']=cut_controls(out,doc,deck)
    counts['native_controls']+=len(details['cut_controls'])
    details['refusals']=refusal_controls(out,doc)
    counts['command_refusals']=len(details['refusals'])
    write_json(out/'details.json',details)
    return dict(counts=counts,tool_versions={'klayout':identities()['tools']['klayout']['version']},
                limits=['Greedy geometric fill on metal1–metal10; explicit keepouts can leave deficient windows. Parasitic extraction ignores fill; no place-and-route integration.'])


if __name__=='__main__':raise SystemExit(main('fill',run))
