# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native poly connectivity, device masks and analog extraction controls."""
from dataclasses import replace
import json
from pathlib import Path

from checks.common import job_budget
from examples.analog.layout import build as layouts
from generators.pcells.tapvia import Inputs
from generators.pex import extract, spice_writer as writer
from generators.pex.capacitance import Shape, extract as extract_field
from generators.pex.coefficients import Coefficients


def mask_checks(tiles, edges, expected_pairs, active_boxes):
    poly_pairs={(tile['b'],tile['a']) for tile in tiles
                if (tile['lower'],tile['upper'])==('poly','metal1')}
    area_overlaps=[tile['rect'] for tile in tiles if tile['lower']=='substrate' and
                   any(all(max(tile['rect'][axis],box[axis]) < min(tile['rect'][axis+2],box[axis+2])
                           for axis in (0,1)) for box in active_boxes)]
    edge_overlaps=[]
    for edge in edges:
        axis=edge['axis']
        across=1-axis
        coordinate=edge['coordinate']
        for box in active_boxes:
            low=max(edge['low'],box[axis])
            high=min(edge['high'],box[axis+2])
            # Count a boundary edge only when looking from inside the wire
            # approaches the active box from its interior.
            if edge['normal']<0:
                inside=box[across]<=coordinate<box[across+2]
            else:
                inside=box[across]<coordinate<=box[across+2]
            if low<high and inside:
                edge_overlaps.append(dict(edge, overlap=(low,high)))
    return dict(poly_metal1_pass=poly_pairs==expected_pairs,
                poly_metal1_pairs=sorted(poly_pairs),expected_poly_metal1_pairs=sorted(expected_pairs),
                substrate_active_pass=not area_overlaps,substrate_area_over_active=area_overlaps,
                substrate_edge_active_pass=not edge_overlaps,substrate_edge_over_active=edge_overlaps)


def inspect_terms(request):
    """Trace which area and edge terms are selected without solving coefficients."""
    provider=Coefficients()
    provider.collect()
    tiles,edges=[],[]
    extract_field([Shape(**shape) for shape in request['shapes']],provider,
                  request['substrate'],request['order'],request['device_regions'],
                  area_tiles=tiles,substrate_edges=edges)
    return tiles,edges


def poly_area_case(folder, inputs):
    """Native fixture with a cross-net overlap absent from the analog layouts."""
    pya=extract._pya()
    tech=writer.metal_technology()
    width=int(tech['layers']['metal1']['min_width_nm']/tech['dbu_nm'])
    gate=pya.Box(0,0,2*width,2*width)
    route=pya.Box(8*width,-width,12*width,3*width)
    layout=pya.Layout()
    layout.dbu=tech['dbu_nm']/1000
    cell=layout.create_cell('POLY_AREA')
    for name,boxes in (('poly',[pya.Box(0,0,16*width,2*width)]),
                       ('contact',[pya.Box(0,0,width,width)]),('metal1',[gate,route])):
        layer=inputs.layers[name]
        drawing=cell.shapes(layout.layer(layer['gds_layer'],layer['purposes']['drawing']))
        for box in boxes:
            drawing.insert(box)
    path=folder/'poly-area.gds'
    layout.write(str(path))
    geo,_,_,rectangles=writer.read_layout(path,tech)
    nets={name:{'metal1':geo['metal1'] & pya.Region(box)}
          for name,box in (('gate',gate),('route',route))}
    request=writer.field_request(nets,tech,'substrate',rectangles=rectangles)
    request['audit_area']=True
    layout_result,=writer.solve_field_requests([request],extract.ROOT)
    report=layout_result['report']
    expected={('gate','route')}
    measured=mask_checks(report['area_tiles'],report['substrate_edges'],expected,[])
    measured['mutual_area_F']=sum(row['farads'] for row in report['components']
                                 if row['kind']=='area' and (row['a'],row['b'])==('gate','route'))
    assert measured['poly_metal1_pass'] and measured['mutual_area_F']>0, 'Missing cross-net poly-metal1 area'
    without_poly={**request,'shapes':[s for s in request['shapes'] if s['layer']!='poly']}
    measured['poly_dropped']=mask_checks(*inspect_terms(without_poly),expected,[])
    return measured


def run(folder, section_store=None):
    folder=Path(folder);rows=[];controls={}
    inputs=Inputs()
    batch=[]
    for name in ('inv','mirror','ota5t'):
        design=layouts.load(name);layout=layouts.build(design)
        gds=folder/(name+'.gds');layouts.write_gds(layout,gds)
        batch.append((design,gds,folder/(name+'.spice')))
    for (design,gds,_),audit in zip(batch,writer.write_many(batch,audit_area=True,section_store=section_store)):
        name=gds.stem
        report=audit['capacitance_report']
        assert report['refusals']==0 and report['connected_poly_components']>0
        area=writer.capacitances(audit['nets'],extract.load_stack(),audit['tech'])
        text,_=writer.render(design,audit['networks'],area)
        (folder/(name+'.area-only.spice')).write_text(text)
        tech=audit['tech']
        _,_,_,rectangles=writer.read_layout(gds,tech)
        connected,active,count=writer.field_geometry(audit['nets'],rectangles,tech)
        expected_pairs={(a,b) for a,geo in connected.items() if 'poly' in geo
                        for b,m in audit['nets'].items() if a!=b and 'metal1' in m
                        and (geo['poly'] & m['metal1']).area()>0}
        active_layer=inputs.layers['active']
        active_boxes=[tuple(v*tech['dbu_nm'] for v in (r.x1,r.y1,r.x2,r.y2))
                      for r in rectangles if (r.layer,r.datatype)==
                      (active_layer['gds_layer'],active_layer['purposes']['drawing'])]
        measured=mask_checks(report.pop('area_tiles'),report.pop('substrate_edges'),
                             expected_pairs,active_boxes)
        assert measured['poly_metal1_pass'], name+': poly-metal1 area is missing from connected nets'
        assert measured['substrate_active_pass'], name+': substrate area overlaps drawn active'
        assert measured['substrate_edge_active_pass'], name+': substrate edge overlaps drawn active'
        rows.append(dict(name=name,report=report,area=measured))
        if name=='inv':
            poly=inputs.layers['poly']['gds_layer'];contact=inputs.layers['contact']['gds_layer']
            def refuses(rects):
                try:writer.field_geometry(audit['nets'],rects,tech)
                except ValueError:return True
                return False
            controls['missing_poly_contact']=refuses([r for r in rectangles if r.layer!=contact])
            # A detached legal poly rectangle is an unconnected conductor.
            first=next(r for r in rectangles if r.layer==poly)
            shift=10*(max(r.x2 for r in rectangles)-min(r.x1 for r in rectangles))
            controls['floating_poly']=refuses([*rectangles,replace(first,x1=first.x1+shift,x2=first.x2+shift)])
            # Contacts to two labelled metal nets must never silently pick one.
            owner=next(n for n,g in connected.items() if 'poly' in g)
            other=next(n for n in audit['nets'] if n!=owner)
            wrong={n:dict(g) for n,g in audit['nets'].items()}
            wrong[other]['metal1']=wrong[other]['metal1']|wrong[owner]['metal1']
            try:writer.field_geometry(wrong,rectangles,tech)
            except ValueError:controls['poly_short']=True
            else:controls['poly_short']=False
            assert not active.is_empty() and count>0
            request=writer.field_request(audit['nets'],tech,writer.substrate_net(design),
                                         rectangles=rectangles)
            unmasked=mask_checks(*inspect_terms({**request,'device_regions':[]}),expected_pairs,active_boxes)
            controls['active_mask_dropped']=not unmasked['substrate_active_pass'] and unmasked['poly_metal1_pass']
            controls['active_edge_mask_dropped']=not unmasked['substrate_edge_active_pass']
            rows[-1]['active_mask_dropped']=unmasked
    poly_case=poly_area_case(folder,inputs)
    dropped=poly_case['poly_dropped']
    controls['poly_dropped']=not dropped['poly_metal1_pass'] and not dropped['poly_metal1_pairs']
    assert all(controls.values()),'Native field control escaped detection'
    result=dict(jobs=min(6, job_budget()), circuits=rows,
                poly_area_case=poly_case,negative_controls=controls)
    (folder/'analog.json').write_text(json.dumps(result,indent=2))
    return result
