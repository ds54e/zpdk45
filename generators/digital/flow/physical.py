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
from collections import Counter, defaultdict
from hashlib import sha256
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


def namespaced_cdl(path):
    """Keep a macro's own child cell definitions independent of the row library."""
    from generators.klayout.netlist_ref import subcircuits

    definitions, _ = subcircuits(path.read_text())
    if path.stem.lower() not in definitions:
        raise ValueError(f'Missing CDL master {path.stem}')
    names = {key: name if key == path.stem.lower() else f'{path.stem}__{name}'
             for key, (name, _, _) in definitions.items()}
    lines = []
    for key, (_, ports, body) in definitions.items():
        lines.append(' '.join(['.subckt', names[key], *ports]))
        for words in body:
            words = list(words)
            if words[0][0].lower() == 'x':
                end = next((i for i, word in enumerate(words) if '=' in word), len(words))
                if words[end-1].lower() in names:
                    words[end-1] = names[words[end-1].lower()]
            lines.append(' '.join(words))
        lines.append('.ends '+names[key])
    return '\n'.join(lines)+'\n'


def write_cdl(top, cells, pins, ports, library, target, extra=()):
    text = '\n'.join([(library/'cdl/zpdk45_std.cdl').read_text(),
                      *(namespaced_cdl(path) for path in extra)])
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
    return mapping


def load_master(path, master, expected_digest=None):
    import klayout.db as db
    layout = db.Layout()
    if not path.is_file():
        raise ValueError(f'Missing GDS master {master}')
    layout.read(str(path))
    top = layout.top_cells()
    if len(top) != 1 or top[0].name != master:
        raise ValueError(f'Substituted GDS master {master}')
    if top[0].bbox().empty() or top[0].is_empty():
        raise ValueError(f'Empty GDS master {master}')
    if expected_digest and sha256(path.read_bytes()).hexdigest() != expected_digest:
        raise ValueError(f'Substituted GDS master {master}: drawing digest differs')
    return layout, top[0]


def read_def(source, pdk, top_name, expected, mapfile, macro=None):
    """Merge DEF with exact installed masters; shared by flows and checks."""
    import klayout.db as db
    library = pdk/'libs.ref/zpdk45_std'
    tech = json.loads((pdk/'tech/layers.json').read_text())
    dbu = tech['database_unit_nm']['value']/1000
    mapping = json.loads((pdk/'libs.tech/openroad/def-gds-map.json').read_text())
    mapfile.write_text(''.join(f'{n} PIN,NET,SPNET,VIA {v["layer"]} {v["datatype"]}\n'
                              for n,v in mapping.items()))
    macros = db.Layout()
    extra = dict(zip((macro['master'], macro['driver']), macro['gds'])) if macro else {}
    for name in sorted(expected):
        path = extra.get(name, library/'gds'/(name+'.gds'))
        if name in extra:
            drawing, leaf = load_master(path, name, macro['gds_sha256'][name])
            # A macro can contain its own views of cells also placed by the
            # controller. Keep the installed descendants with their own root.
            for descendant in drawing.each_cell():
                if descendant.cell_index() != leaf.cell_index():
                    descendant.name = f'{name}__{descendant.name}'
            macros.dbu = drawing.dbu
            macros.create_cell(name).copy_tree(leaf)
        else:
            macros.read(str(path))
    options = db.LoadLayoutOptions()
    conf = options.lefdef_config
    conf.dbu = dbu
    conf.lef_files = [str(pdk/'libs.tech/lef/zpdk45.tech.lef'),str(library/'lef/zpdk45_std.lef')]
    if macro:
        conf.lef_files += [str(path) for path in macro['lef']]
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


def terminal_boxes(path):
    boxes = defaultdict(list)
    for line in path.read_text().splitlines():
        instance, pin, layer, *box = line.split('\t')
        boxes[instance, pin].append((layer, tuple(map(int, box))))
    return boxes


def placement_rows(path):
    rows = {}
    for line in path.read_text().splitlines():
        name, orient, status, *coords = line.split('\t')
        if name in rows or len(coords) != 6:
            raise ValueError('Invalid placement row')
        rows[name] = (orient, status, *map(int, coords))
    return rows


def same_master(a, b):
    import klayout.db as db

    def drawing(cell, pair):
        layout = cell.layout()
        index = layout.find_layer(*pair)
        if index is None:
            return db.Region(), Counter()
        shapes = cell.begin_shapes_rec(index)
        region = db.Region(shapes).merged()
        labels = Counter(item.shape().text.transformed(item.trans()).to_s()
                         for item in cell.begin_shapes_rec(index).each() if item.shape().is_text())
        return region, labels

    if a.layout().dbu != b.layout().dbu or a.bbox() != b.bbox():
        return False
    layers = {(info.layer, info.datatype) for cell in (a, b)
              for info in cell.layout().layer_infos() if info.layer >= 0 and info.datatype >= 0}
    for pair in layers:
        left, labels_left = drawing(a, pair)
        right, labels_right = drawing(b, pair)
        if labels_left != labels_right or not (left ^ right).is_empty():
            return False
    return True


def orientation_transform(orientation):
    """Convert an OpenDB orientation to quarter turns and an x-axis mirror."""
    rotations = {f'R{angle}': (angle//90, False) for angle in range(0, 360, 90)}
    mirrors = dict(MX=(0, True), MXR90=(1, True), MY=(2, True), MYR90=(3, True))
    return (rotations | mirrors)[orientation]


def check_placements(layout, top, cells, placements, source_layouts, scale):
    actual = Counter()
    for inst in top.each_inst():
        master = inst.cell.name
        if master.startswith(ROUTE_VIA_PREFIX):
            continue
        for transform in inst.cell_inst.each_cplx_trans():
            displacement = transform.disp
            actual[master, transform.mag, transform.angle, transform.is_mirror(),
                   displacement.x, displacement.y] += 1
    if cells.keys() != placements.keys():
        raise ValueError('Persisted placement and instance inventories differ')
    expected = Counter()
    for name, master in cells.items():
        orientation, _, x, y, *_ = placements[name]
        if x % scale or y % scale:
            raise ValueError(f'Off-grid placement: {name}')
        angle, mirror = orientation_transform(orientation)
        expected[master, 1.0, angle*90, mirror, round(x/scale), round(y/scale)] += 1
    if actual != expected:
        raise ValueError(f'Merged placement differs: {list((expected - actual).items())[:4]} missing, '
                         f'{list((actual - expected).items())[:4]} unexpected '
                         '(master, magnification, angle, mirror, x, y)')
    for master, path in source_layouts.items():
        _, leaf = load_master(path, master)
        if not same_master(leaf, layout.cell(master)):
            raise ValueError(f'Merged GDS geometry differs for {master}')


def add_net_labels(layout, top, ports, pins, boxes, mapping, layers, scale, macro):
    import klayout.db as db

    def label(name, layer, box):
        definition = layers[layer]
        index = layout.layer(definition['gds_layer'], definition['purposes']['label'])
        x0, y0, x1, y1 = box
        x, y = round((x0+x1)/2/scale), round((y0+y1)/2/scale)
        top.shapes(index).insert(db.Text(name, x, y))

    labelled = set()
    for name, layer, box in ports:
        label(name, layer, box)
        labelled.add(name)
    if not macro:
        return
    # Only one label per internal net. Add it on a controller terminal when
    # available, so an open at the SRAM edge cannot be masked by a second label.
    for instance in sorted(pins, key=lambda name: (name == macro['instance'], name)):
        for pin, net in sorted(pins[instance].items()):
            if net not in labelled:
                layer, box = boxes[instance, pin][0]
                label(mapping[net], layer, box)
                labelled.add(net)
    if labelled != mapping.keys():
        raise ValueError('Missing mixed-LVS labels')


def merge(pdk,out,top_name,macro_manifest=None):
    import klayout.db as db
    cells,pins,ports,counts = inventory(out/'inventory.tsv')
    sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
    from generators.digital.flow.validate import (cell_contracts, connectivity, installed_libraries,
                                                   macro_plan)
    from generators.digital.flow.scripts import tap_master
    repairs = [path.read_text().splitlines() if path.exists() else ()
               for path in (out/'design-buffers.txt', out/'clock-repair-buffers.txt')]
    macro = macro_plan(macro_manifest, pdk) if macro_manifest else None
    intended = {} if macro else None
    verified = connectivity(json.loads((out/'synth.json').read_text()),top_name,cells,pins,ports,
                            tap_master(pdk/'libs.tech/openroad'), *repairs, macro=macro, intended=intended,
                            contracts=cell_contracts(installed_libraries(pdk)))
    library = pdk/'libs.ref/zpdk45_std'
    tech = json.loads((pdk/'tech/layers.json').read_text())
    dbu = tech['database_unit_nm']['value']/1000
    layers = {r['name']:r for r in tech['layers']}
    merge_options = {'macro': macro} if macro else {}
    layout, top, actual = read_def(out/'routed.def', pdk, top_name,
                                   Counter(cells.values()), out/'def.map', **merge_options)
    extra = macro['cdl'] if macro else ()
    mapping = write_cdl(top_name,cells,pins,ports,library,out/'routed.cdl',extra)
    scale = counts['UNITS'] * dbu
    boxes = terminal_boxes(out/'terminal-boxes.tsv') if macro else {}
    if macro:
        placements = placement_rows(out/'placements.tsv')
        source_layouts = {master: library/'gds'/f'{master}.gds' for master in set(cells.values())}
        source_layouts.update(zip((macro['master'], macro['driver']), macro['gds']))
        check_placements(layout, top, cells, placements, source_layouts, scale)
        fixed = {}
        for line in (out/'fixed-placement.tsv').read_text().splitlines():
            name, orientation, status, x, y = line.split('\t')
            if name in fixed:
                raise ValueError('Duplicate fixed placement')
            fixed[name] = (orientation, status, int(x), int(y))
        if (fixed.keys() != {macro['instance'], macro['driver_instance']}
                or any(fixed[name] != placements[name][:4] for name in fixed)):
            raise ValueError('SRAM or qualified clock-driver placement changed after floorplanning')
        instance = macro['instance']
        if any(status != 'FIRM' or orientation_transform(orientation) != (0, False)
               for orientation, status, _, _ in fixed.values()):
            raise ValueError('SRAM and qualified clock driver must remain fixed without rotation or mirroring')
        if set(pins[instance]) != set(macro['pins']):
            raise ValueError('Physical SRAM terminals differ from the declared pin map')
        write_cdl(top_name, cells, intended, ports, library, out/'intended.cdl', extra)
        (out/'pin-map.json').write_text(json.dumps({
            pin: dict(logical=net, routed=pins[instance][pin], cdl=mapping[pins[instance][pin]],
                      geometry=boxes[instance, pin])
            for pin, net in macro['pins'].items()}, indent=2)+'\n')
        synthesized = json.loads((out/'synth.json').read_text())['modules'][top_name]['cells']
        verified['fixed_placements_dbu'] = {name: placements[name] for name in fixed}
        verified['inserted_cells'] = {
            name: dict(master=master, connections=pins[name]) for name, master in sorted(cells.items())
            if name not in synthesized and master != tap_master(pdk/'libs.tech/openroad')}
    add_net_labels(layout, top, ports, pins, boxes, mapping, layers, scale, macro)
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(out/'merged.gds'),options)
    (out/'physical.json').write_text(json.dumps(dict(cells_by_type=dict(actual),
        **verified,nets=counts['NETS'],unwired_nets=counts['UNWIRED'],ports=sorted({p[0] for p in ports})),indent=2)+'\n')


if __name__ == '__main__':
    job = json.loads(Path(sys.argv[1]).read_text())
    merge(Path(job['pdk']),Path(job['out']),job['top'],job.get('macro_manifest'))
