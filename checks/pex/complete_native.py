# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run passive coupons with KLayout and the writer's connected-region interface.

Each physical terminal has its own GDS cell. Its name supplies the coupon port,
including externally shorted equipotential ports. Geometry is read back from
the GDS, in the technology DBU, before the numerical process is called.
"""
import json
import os
from pathlib import Path

from generators.klayout import release
from generators.pex import extract, spice_writer as writer
from generators.pex.rules import ROOT


def prepare(case, folder, tech, *, kit_version):
    import pya
    name = case['name']
    layout = pya.Layout()
    layout.dbu = tech['dbu_nm']/1000
    top = layout.create_cell('COUPON')
    length = case.get('length_nm',100000)
    shapes = case.get('shapes')
    if shapes is None:
        shapes = [dict(layer=layer,net=f'n{i}',rect=[a,0,b,length])
                  for i,(layer,a,b) in enumerate(case['wires'])]
    for i, shape in enumerate(shapes):
        cell = layout.create_cell(f'T{i}')
        layer = layout.layer(*tech['layers'][shape['layer']]['gds'])
        coords = [v/tech['dbu_nm'] for v in shape['rect']]
        if any(v != int(v) for v in coords):
            raise ValueError(f'{name}: coupon vertex outside database grid')
        cell.shapes(layer).insert(pya.Box(*map(int,coords)))
        top.insert(pya.CellInstArray(cell.cell_index(),pya.Trans()))
    mapping = writer.layer_mapping(ROOT)
    active_layer = next(k for k,v in mapping.items() if v==('active','drawing'))
    for rect in case.get('device_regions',()):
        top.shapes(layout.layer(*active_layer)).insert(pya.Box(*(int(v/tech['dbu_nm']) for v in rect)))
    file = folder/(name+'.gds')
    layout.write(str(file))
    loaded = pya.Layout()
    loaded.read(str(file))
    nets = {}
    for inst in loaded.top_cell().each_inst():
        cell = loaded.cell(inst.cell_index)
        i = int(cell.name[1:])
        net = shapes[i]['net']
        if case.get('short') and i in case['short']:
            net = 'joined'
        for index in loaded.layer_indexes():
            region = pya.Region(cell.begin_shapes_rec(index)).transformed(inst.trans)
            if region.is_empty():
                continue
            info = loaded.get_info(index)
            layer, purpose = mapping[(info.layer,info.datatype)]
            assert purpose == 'drawing'
            geo = nets.setdefault(net,{})
            geo[layer] = geo.get(layer,pya.Region()) | region
    active = pya.Region()
    index = loaded.find_layer(*active_layer)
    if index is not None:
        active = pya.Region(loaded.top_cell().begin_shapes_rec(index)).merged()
    poly_count = sum(geo['poly'].count() for geo in nets.values() if 'poly' in geo)
    request = writer.region_request(nets,active,poly_count,tech,'substrate',ROOT,
                                    wire_model=case.get('wire_model','complete'), kit_version=kit_version)
    request['audit_sections'] = not case.get('short')
    request['audit_area'] = bool(case.get('audit_area'))
    if case.get('resistance'):
        # Two real end ports per passive wire. The conductor cells carry the
        # coupon net names since this geometry has no transistor body or M2 labels.
        resistors = []
        for i, shape in enumerate(shapes):
            net, layer = shape['net'], shape['layer']
            box = nets[net][layer].bbox()
            w = box.width()
            ports = [writer.Port(label,net,layer,rect) for label,rect in (
                (net,(box.left,box.bottom,box.right,box.bottom+w)),
                (net+'_far',(box.left,box.top-w,box.right,box.top)))]
            edges, nodes = writer.native_network(nets[net],ports,writer.metal_technology(tech),
                                                 kit_version=kit_version)
            names = {v:k for k,v in nodes.items()}
            if len(names) != 2 or not edges:
                raise ValueError(f'{net}: missing end-to-end native resistance')
            for a,b,resistance in edges:
                resistors.append([names.get(a,f'wire{i}_{a}'),names.get(b,f'wire{i}_{b}'),resistance])
        (folder/(name+'.resistors.json')).write_text(json.dumps(resistors))
    return request


def solve_batches(requests, directory, jobs, *, work=None):
    from functools import partial

    solve = partial(writer.solve_field_requests, root=ROOT, section_store=directory, work=work)
    if jobs == 1:
        return solve(requests)
    # Only plain geometry requests enter these threads. All KLayout I/O
    # stays on the main thread. Each numerical process has a private
    # supervisor directory and a serial allocation from the caller.
    from concurrent.futures import ThreadPoolExecutor
    from checks.common import job_budget
    if job_budget() != 1 or type(jobs) is not int or not 2 <= jobs <= 5:
        raise ValueError('Invalid numerical process allocation for the layout reader')
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        chunks = list(pool.map(solve,[requests[i::jobs] for i in range(min(jobs,len(requests)))]))
    return [chunks[i%jobs][i//jobs] for i in range(len(requests))]


def run(job):
    folder = Path(job['folder'])
    folder.mkdir(parents=True,exist_ok=True)
    # Boundary and control subprocesses create their own nested coupon jobs.
    stage = os.environ.get('ZPDK45_LIVE_PEX_STAGE')
    if 'kit_version' in job:
        kit_version = tuple(job['kit_version'])
    elif stage and Path(stage) in folder.resolve().parents:
        kit_version = release.version(os.environ['ZPDK45_LIVE_PEX_VERSION'])
        if kit_version is None:
            raise ValueError('Invalid live PEX kit version')
    else:
        kit_version = release.kit_version(ROOT/'tech')
    tech = extract.technology(kit_version=kit_version)
    requests = []
    for case in job['cases']:
        if case.get('path') == 'request path only':
            order = [r['name'] for r in extract.load_stack(ROOT/'tech/stack.json')['rows']
                     if r['type'] == 'conductor']
            shapes = [dict(layer=layer, net=f'n{i}', rect=[a, 0, b, case.get('length_nm', 100000)])
                      for i, (layer, a, b) in enumerate(case['wires'])]
            for i in case.get('short', ()):
                shapes[i]['net'] = 'joined'
            request = dict(shapes=shapes, order=order, substrate='substrate', wire_model='complete',
                           section_limit=5000, poly_count=sum(s['layer']=='poly' for s in shapes),
                           device_regions=[], device_poly=[], audit_sections=not case.get('short'))
            if kit_version >= (6, 0):
                request['kit_version'] = kit_version
        else:
            request = prepare(case, folder, tech, kit_version=kit_version)
        requests.append(request)
    for case,request_data in zip(job['cases'],requests):
        request_data['audit_keys'] = bool(job.get('store'))
        if case.get('save_request'):
            (folder/(case['name']+'.request.json')).write_text(json.dumps(request_data))
    results = solve_batches(requests,job.get('store'),job.get('streams',1),work=folder)
    # Each serial numerical stream retries its own batch. Count a stopped
    # mesh once per stream even if multiple drawings reuse that geometry.
    events = {}
    for i, result in enumerate(results):
        for event in result['report'].get('memory_guard_windows', ()):
            events[i % job.get('streams',1), event['key']] = event
    if events:
        (folder/'guard-events.json').write_text(json.dumps(list(events.values())))
    if job.get('store'):
        keys = {k for result in results for k in result['report']['section_keys']}
        (folder/'used-keys.json').write_text(json.dumps(sorted(keys)))
    for case,result in zip(job['cases'],results):
        name = case['name']
        pins = sorted({n for s in result['caps'] for n in (s['a'],s['b'])})
        resistors = []
        if case.get('resistance'):
            resistors = json.loads((folder/(name+'.resistors.json')).read_text())
            pins += [f'n{i}_far' for i in range(len(case['wires']))]
        lines = ['.subckt COUPON '+' '.join(pins),
                 *(f'R{i} {a} {b} {value:.17g}' for i,(a,b,value) in enumerate(resistors)),
                 *writer.capacitor_lines(result['caps']), '.ends COUPON','']
        file = folder/(name+'.spice')
        writer.write_text(file,'\n'.join(lines),result['report'])
        parsed = []
        for line in file.read_text().splitlines():
            if line.startswith('C'):
                _,a,b,v = line.split()
                parsed.append(dict(a=a,b=b,farads=float(v)))
        if parsed != result['caps']:
            raise ValueError(f'{name}: emitted capacitor round trip failed')
        if case.get('short'):
            from hashlib import sha256
            pairs = {tuple(sorted((c['a'],c['b']))) for c in parsed}
            if len(pairs) != len(parsed) or any(a == b for a,b in pairs):
                raise ValueError(f'{name}: duplicate pair or self capacitor')
            joined_sub = sum(c['farads'] for c in parsed if {c['a'],c['b']} == {'joined','substrate'})
            joined_total = sum(c['farads'] for c in parsed if 'joined' in (c['a'],c['b']))
            result = dict(substrate_F=joined_sub,total_F=joined_total,capacitors=len(parsed),
                          complete=result['report']['complete_stretches'],
                          outside=result['report']['fallback_count'],
                          guard=result['report']['memory_guard_count'],
                          netlist_sha256=sha256(file.read_bytes()).hexdigest())
        (folder/(name+'.json')).write_text(json.dumps(result,allow_nan=False))

