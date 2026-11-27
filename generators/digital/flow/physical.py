# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Merge exact installed cell geometry and write routed hierarchical MOS CDL."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import json
import re
from collections import Counter
from generators.digital.platform.choices import ROUTE_VIA_PREFIX


def inventory(path):
    cells, pins, ports, counts = {}, {}, [], {}
    for line in path.read_text().splitlines():
        kind,*values = line.split('\t')
        if kind == 'CELL':
            name,master = values
            if name in cells:
                raise ValueError('Duplicate physical instance')
            cells[name] = master
            pins[name] = {}
        elif kind == 'PIN':
            name,pin,net = values
            if pin in pins[name]:
                raise ValueError('Duplicate physical pin')
            pins[name][pin] = net
        elif kind == 'PORT':
            name,layer,*box = values
            if len(box)!=4:
                raise ValueError('Invalid port box')
            ports.append((name,layer,tuple(map(int,box))))
        elif kind in ('UNITS','NETS','UNWIRED'):
            if kind in counts:
                raise ValueError('Duplicate physical count')
            if len(values)!=1:
                raise ValueError('Invalid physical count')
            counts[kind] = int(values[0])
        else:
            raise ValueError('Unknown inventory row')
    if not cells or not ports or counts.keys() != {'UNITS','NETS','UNWIRED'}:
        raise ValueError('Incomplete physical inventory')
    if counts['UNITS']<=0 or counts['NETS']<=0 or counts['UNWIRED']!=0:
        raise ValueError('Invalid physical units, nets or unwired signal nets')
    return cells,pins,ports,counts


def write_cdl(top, cells, pins, ports, library, target):
    text = (library/'cdl/zpdk45_std.cdl').read_text()
    definitions = dict((m[1],m[2].split()) for m in re.finditer(r'(?im)^\.subckt (\S+) (.+)$',text))
    # Encode tool-generated names; preserve public scalar bus ports for LVS.
    public = sorted({p[0] for p in ports})
    nets = {n for ps in pins.values() for n in ps.values()} | set(public)
    mapping = {n:n if n in public else 'N'+n.encode().hex() for n in nets}
    if len({n.lower() for n in mapping.values()}) != len(mapping):
        raise ValueError('CDL net-name collision')
    lines = [text, '.subckt '+top+' '+' '.join(public)]
    for name, master in sorted(cells.items()):
        order = definitions[master]
        if set(pins[name]) != set(order):
            raise ValueError('Physical pins differ from installed CDL: '+master)
        lines.append('X'+name.encode().hex()+' '+' '.join(mapping[pins[name][p]] for p in order)+' '+master)
    target.write_text('\n'.join(lines+['.ends '+top,'']))


def read_def(source, pdk, top_name, expected, mapfile):
    """Merge DEF with exact installed masters; shared by flows and checks."""
    import klayout.db as db
    library = pdk/'libs.ref/zpdk45_std'
    tech = json.loads((pdk/'tech/layers.json').read_text())
    dbu = tech['database_unit_nm']['value']/1000
    mapping = json.loads((pdk/'libs.tech/openroad/def-gds-map.json').read_text())
    mapfile.write_text(''.join(f'{n} PIN,NET,SPNET,VIA {v["layer"]} {v["datatype"]}\n'
                              for n,v in mapping.items()))
    macros = db.Layout()
    for name in sorted(expected):
        macros.read(str(library/'gds'/(name+'.gds')))
    options = db.LoadLayoutOptions()
    conf = options.lefdef_config
    conf.dbu = dbu
    conf.lef_files = [str(pdk/'libs.tech/lef/zpdk45.tech.lef'),str(library/'lef/zpdk45_std.lef')]
    conf.map_file = str(mapfile)
    conf.macro_layouts = [macros]
    conf.macro_resolution_mode = 2
    for flag in ('obstructions','lef_pins','labels','lef_labels','cell_outlines','placement_blockages','regions','blockages','fills'):
        setattr(conf,'produce_'+flag,False)
    for flag in ('pins','routing','special_routing','via_geometry'):
        setattr(conf,'produce_'+flag,True)
    conf.via_cellname_prefix = ROUTE_VIA_PREFIX
    options.lefdef_config = conf
    layout = db.Layout()
    layout.read(str(source),options)
    top = layout.cell(top_name)
    if top is None or layout.dbu != dbu:
        raise ValueError('Unexpected merge top or database unit')
    actual = Counter(layout.cell(i.cell_index).name for i in top.each_inst()
                     if not layout.cell(i.cell_index).name.startswith(ROUTE_VIA_PREFIX))
    if actual != expected or not actual:
        raise ValueError('Merged cell inventory differs from routed inventory')
    for name in expected:
        if layout.cell(name).is_empty():
            raise ValueError('Empty GDS master')
    return layout, top, actual


def merge(pdk,out,top_name):
    import klayout.db as db
    cells,pins,ports,counts = inventory(out/'inventory.tsv')
    sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
    from generators.digital.flow.validate import connectivity
    from generators.digital.flow.scripts import tap_master
    repairs = [path.read_text().splitlines() if path.exists() else ()
               for path in (out/'design-buffers.txt', out/'clock-repair-buffers.txt')]
    verified = connectivity(json.loads((out/'synth.json').read_text()),top_name,cells,pins,ports,
                            tap_master(pdk/'libs.tech/openroad'), *repairs)
    library = pdk/'libs.ref/zpdk45_std'
    tech = json.loads((pdk/'tech/layers.json').read_text())
    dbu = tech['database_unit_nm']['value']/1000
    layers = {r['name']:r for r in tech['layers']}
    layout, top, actual = read_def(out/'routed.def', pdk, top_name,
                                   Counter(cells.values()), out/'def.map')
    for name,layer,box in ports:
        definition = layers[layer]
        label = layout.layer(definition['gds_layer'],definition['purposes']['label'])
        x0,y0,x1,y1 = box
        scale = counts['UNITS']*dbu
        x,y = round((x0+x1)/2/scale), round((y0+y1)/2/scale)
        top.shapes(label).insert(db.Text(name,x,y))
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(out/'merged.gds'),options)
    write_cdl(top_name,cells,pins,ports,library,out/'routed.cdl')
    (out/'physical.json').write_text(json.dumps(dict(cells_by_type=dict(actual),
        **verified,nets=counts['NETS'],unwired_nets=counts['UNWIRED'],ports=sorted({p[0] for p in ports})),indent=2)+'\n')


if __name__ == '__main__':
    job = json.loads(Path(sys.argv[1]).read_text())
    merge(Path(job['pdk']),Path(job['out']),job['top'])
