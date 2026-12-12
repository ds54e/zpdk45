# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read routed DEF with exact kit GDS masters and run the complete kit DRC deck."""
from collections import Counter
import re
from env.check_tools import guarded_command
from generators.pcells.tapvia import Inputs
from generators.klayout import generate
from generators.klayout.manifest import executable
from generators.digital.flow.physical import read_def
from tools.zpdk45_drc import report_counts, report_complete


def merge(source, target, pdk):
    import klayout.db as db
    components = source.read_text().split('COMPONENTS ', 1)[1].split('END COMPONENTS', 1)[0]
    expected = Counter(re.findall(r'^\s*-\s+\S+\s+(\S+)', components, re.M))
    try:
        layout, _, actual = read_def(source, pdk, 'route_fixture', expected, target.with_suffix('.map'))
    except ValueError as error:
        raise AssertionError(str(error)) from error
    save = db.SaveLayoutOptions()
    save.gds2_write_timestamps = False
    layout.write(str(target), save)
    return dict(actual)


# KLayout took up to 2.164 s to run the platform DRC fixtures.
PLATFORM_DRC_HANG_SECONDS = 60


def drc(layout, report, pdk):
    deck = pdk/'libs.tech/klayout/drc/zpdk45.drc'
    guarded_command([executable('klayout'), '-b', '-r', deck, '-rd', 'input='+str(layout),
                     '-rd', 'report='+str(report)], report.with_suffix('.log'),
                    timeout=PLATFORM_DRC_HANG_SECONDS, fresh=(report,))
    doc = generate.load_tech()
    report_complete(report, deck, doc)
    counts, warnings = report_counts(report, doc)
    return dict(counts), {k:v for k,v in counts.items() if k not in warnings}


def used_routing_layers(gds):
    """Inventory drawn metals and routing cuts, including the merged masters."""
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(gds))
    inputs = Inputs()
    used = []
    for row in inputs.stack:
        name = row.get('layer', row.get('via_layer'))
        if not name.startswith(('metal', 'via')):
            continue
        layer = inputs.layers[name]
        index = layout.find_layer(layer['gds_layer'], layer['purposes']['drawing'])
        if index is not None and not layout.top_cell().begin_shapes_rec(index).at_end():
            used.append(name)
    return dict(routing_metals_used=[n for n in used if n.startswith('metal')],
                routing_cuts_used=[n for n in used if n.startswith('via')])


def power_connectivity(gds, source, omit_vias=False):
    """Extract only metal/cut connectivity; verify every rail and supply pin.

    This is geometric continuity, not routed LVS or power-grid analysis.
    The omission control proves that via-free overlapping rails do not pass.
    """
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(gds))
    top = layout.top_cell()
    inputs = Inputs()
    extraction = db.LayoutToNetlist('power', layout.dbu)
    regions = {}
    stack = [r.get('layer', r.get('via_layer')) for r in inputs.stack][2:]
    for name in stack:
        layer = inputs.layers[name]
        shapes = db.Region(top.begin_shapes_rec(layout.layer(layer['gds_layer'], layer['purposes']['drawing'])))
        if omit_vias and name == 'via1':
            shapes = db.Region()
        regions[name] = shapes
        extraction.register(shapes, name)
        extraction.connect(shapes)
    for index in range(1, len(stack)-1, 2):
        extraction.connect(regions[stack[index-1]], regions[stack[index]])
        extraction.connect(regions[stack[index]], regions[stack[index+1]])
    extraction.extract_netlist()
    nets = {name: set() for name in ('VDD','VSS')}
    checked = Counter()
    def probe(net, layer, x, y):
        found = extraction.probe_net(regions[layer], db.Point(x,y))
        assert found is not None, 'Supply point has no extracted metal net'
        nets[net].add(found.cluster_id)
        checked[net] += 1
    text = source.read_text()
    # DEF is written by the pinned tool; fail closed on unrecognized supplies.
    special = text.split('SPECIALNETS ',1)[1].split('END SPECIALNETS',1)[0]
    for net in nets:
        body = re.search(r'\n\s*- '+net+r'\s(.*?);', special, re.S)
        assert body, 'Missing written supply'
        wires = re.findall(r'(?:ROUTED|NEW) (\w+) ([1-9]\d*) \+ SHAPE (?:STRIPE|FOLLOWPIN) '
                           r'\( (-?\d+) (-?\d+) \) \( (-?\d+) (-?\d+) \)', body[1])
        assert wires, 'Missing written supply rails'
        for layer,width,x1,y1,x2,y2 in wires:
            probe(net,layer,(int(x1)+int(x2))//2,(int(y1)+int(y2))//2)
    rails = dict(checked)
    components = text.split('COMPONENTS ',1)[1].split('END COMPONENTS',1)[0]
    entries = re.findall(r'- (\S+) (\S+) \+ (?:PLACED|FIXED|COVER) \( (\d+) (\d+) \) (\w+) ;',components)
    assert len(entries) == int(components.split(';',1)[0]), 'Unrecognized component placement'
    # Supply points are the labels of the installed masters merged into this layout.
    label = layout.layer(inputs.layers['metal1']['gds_layer'], inputs.layers['metal1']['purposes']['label'])
    for instance,master,x,y,orientation in entries:
        assert orientation == 'N', 'Unsupported supply probe orientation'
        pins = [(s.text.string, s.text.x, s.text.y) for s in layout.cell(master).shapes(label).each()
                if s.is_text() and s.text.string in nets]
        assert {name for name,_,_ in pins} == set(nets), 'Missing supply label in a placed master'
        for name,px,py in pins:
            probe(name,'metal1',int(x)+px,int(y)+py)
    assert all(len(found) == 1 for found in nets.values()), 'Disconnected supply rails or cell pins'
    assert nets['VDD'] != nets['VSS'], 'Supplies shorted'
    return dict(power_rails_connected=rails,
                power_cell_pins_connected={net:count-rails[net] for net,count in checked.items()})
