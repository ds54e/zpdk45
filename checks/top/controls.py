# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent cuts, bridges, substitutions and text movement in physical inputs."""
from copy import deepcopy

from generators.io.frame import Frame, PAD_METAL


def check_lvs_fault(kind, report):
    physical = report.netlist().top_circuit()
    reference = report.reference.top_circuit()
    xref = report.xref()
    if kind == 'open':
        terminals = sorted(sum(1 for _ in net.each_terminal()) for net in physical.nets_by_name('drive'))
        original = sum(1 for _ in reference.net_by_name('drive').each_terminal())
        assert terminals == [1, original-1], f'Open wire did not split drive: {terminals}'
    elif kind == 'short':
        assert any(set(net.name.split(',')) == {'drive', 'sense'} for net in physical.each_net()), (
            'Short did not merge drive and sense')
    elif kind == 'orientation':
        mismatched = {pair.second().name for pair in xref.each_net_pair(physical)
                      if pair.status() == xref.Mismatch and pair.second() is not None}
        assert {'clock', 'drive'} <= mismatched, 'Rotated counter did not disrupt clock and drive'
    elif kind == 'pad':
        missing = {pair.second().name for pair in xref.each_net_pair(physical)
                   if pair.first() is None and pair.second() is not None}
        assert {'output_A', 'DATA_OUT'} <= missing, 'Exchanged pad did not lose the output pad nets'
    elif kind == 'label':
        matched_output = xref.other_net_for(reference.net_by_name('ota_OUT'))
        labeled_output = physical.net_by_name('ota_OUT')
        assert (matched_output is not None and labeled_output is not None
                and matched_output.cluster_id != labeled_output.cluster_id), (
            'Expected ota_OUT label on a different conductor from the matched OTA output')
    elif kind == 'exchanged-inputs':
        gates = []
        for pair in xref.each_device_pair(physical):
            device = pair.second()
            if (pair.status() == xref.Mismatch and device is not None
                    and device.device_class().name == 'nfet_core'):
                gates.append(device.net_for_terminal('G').name)
        assert sorted(gates) == ['drive', 'sense'], (
            f'Expected both OTA input devices to mismatch, got gate nets {gates}')
    elif kind == 'exchanged-pad-routes':
        paired_ports = {(pair.first().name(), pair.second().name())
                        for pair in xref.each_pin_pair(physical)
                        if pair.first() is not None and pair.second() is not None}
        exchanged = {(left, right) for left, right in paired_ports if left != right}
        assert exchanged == {('VIN', 'VRAMP'), ('VRAMP', 'VIN')}, (
            f'Expected port mismatches for VIN and VRAMP, got {sorted(exchanged)}')
        assert all(pair.status() == xref.Match for pair in xref.each_device_pair(physical)), (
            'Exchanging identical pad routes should preserve the device matches')
    else:
        raise ValueError(f'Unknown LVS control {kind}')


def layout_fault(source, target, kind, record):
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(source))
    top = layout.top_cell()
    frame = Frame()

    def drawing(metal):
        row = frame.inputs.layers[metal]
        return top.shapes(layout.layer(row['gds_layer'], row['purposes']['drawing']))

    if kind in ('antenna-attached', 'antenna-cut'):
        # Add a gate-connected metal4 plate in the gap between the two blocks.
        sense = record['routes']['sense']
        bus, = (db.Box(*b) for m, b in sense if m == 'metal4' and b[3]-b[1] > frame.pitch//2)
        drawing('metal4').insert(db.Box(245000, 232000, bus.right, 290000))
        if kind == 'antenna-cut':
            # Disconnect the diode at the analog pad, leaving the gate and plate intact.
            wire, = (db.Box(*b) for m, b in sense if m == 'metal1' and b[2]-b[0] > frame.pitch)
            shapes = drawing('metal1')
            original, = (s for s in shapes.each() if s.is_box() and s.box == wire)
            original.delete()
            shapes.insert(db.Box(wire.left + 20000, wire.bottom, wire.right, wire.top))
    elif kind == 'open':
        # Break the long horizontal drive wire while keeping both end vias.
        metal, coords = next((m, b) for m, b in record['routes']['drive']
                             if m == 'metal3' and b[2]-b[0] > frame.pitch//2)
        shapes = drawing(metal)
        box = db.Box(*coords)
        wire, = (s for s in shapes.each() if s.is_box() and s.box == box)
        wire.delete()
        x = box.center().x // int(frame.inputs.grid) * int(frame.inputs.grid)
        gap = int(frame.inputs.value('space', metal))
        shapes.insert(db.Box(box.left, box.bottom, x, box.top))
        shapes.insert(db.Box(x+gap, box.bottom, box.right, box.top))
    elif kind == 'short':
        # Insert the missing cut at the crossing of drive and sense.
        horizontal, = [db.Box(*b) for m, b in record['routes']['drive']
                       if m == 'metal3' and b[2]-b[0] > frame.pitch//2]
        vertical, = [db.Box(*b) for m, b in record['routes']['sense']
                     if m == 'metal4' and b[3]-b[1] > frame.pitch//2]
        crossing = horizontal & vertical
        assert crossing.area() > 0
        cut = next(row['via_layer'] for i, row in enumerate(frame.inputs.stack)
                   if row.get('via_layer') and frame.inputs.stack[i-1]['layer'] == 'metal3')
        drawing(cut).insert(crossing)
    elif kind == 'orientation':
        inst, = (i for i in top.each_inst() if i.cell.name == 'counter4')
        box = inst.bbox()
        turn = db.Trans(2, False, box.left+box.right, box.bottom+box.top)
        inst.trans = turn * inst.trans
    elif kind == 'pad':
        inst, = (i for i in top.each_inst() if i.cell.name == 'IO_OUT')
        inst.cell_index = layout.cell('IO_IN').cell_index()
        # Drop the now-unreferenced master from the written hierarchy.
    elif kind == 'exchanged-plate-labels':
        metal = frame.inputs.layers[PAD_METAL]
        layer = layout.layer(metal['gds_layer'], metal['purposes']['label'])
        exchanged = {'VIN': 'VRAMP', 'VRAMP': 'VIN'}
        for pad in record['pads']:
            port = pad['port']
            if port in exchanged:
                point = db.Point(*pad['plate_center_dbu'])
                label, = (s for s in top.shapes(layer).each()
                          if s.is_text() and s.text.trans.disp == point and s.text.string == port)
                label.text = db.Text(exchanged[port], label.text.trans)
    else:
        raise ValueError(f'Unknown layout control {kind}')
    options = db.SaveLayoutOptions()
    options.select_cell(top.cell_index())
    top.write(str(target), options)


def move_label(source, target):
    """Put an unconnected OTA port label on a private conductor before assembly."""
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(source))
    row = Frame().inputs.layers['metal2']
    layer = layout.layer(row['gds_layer'], row['purposes']['label'])
    labels = {s.text.string: s for s in layout.top_cell().shapes(layer).each() if s.is_text()}
    text = labels['OUT'].text
    text.trans = labels['TAIL'].text.trans
    labels['OUT'].text = text
    layout.write(str(target))


def invalid_descriptions(description):
    bad = deepcopy(description)
    # The OTA extends below its origin. Put that geometry inside the counter.
    x, y = bad['blocks'][0]['origin']
    bad['blocks'][1]['origin'] = [x, y + 20000]
    yield 'overlap', bad, 'Overlapping blocks ota and counter'
    bad = deepcopy(description)
    bad['blocks'][0]['origin'] = [0, 0]
    yield 'ring-overlap', bad, 'Block counter overlaps'
    bad = deepcopy(description)
    bad['pads'].append(dict(bad['pads'][0], instance='extra'))
    yield 'slot', bad, 'Duplicate pad slot west 0: power, extra'
    bad = deepcopy(description)
    bad['nets'][0]['pins'][0] = 'counter.absent'
    yield 'pin', bad, 'drive: unknown pin counter.absent'
    bad = deepcopy(description)
    bad['nets'][0]['paths'][0]['points'][-1][0] += int(Frame().inputs.grid)
    yield 'endpoint', bad, 'drive: segment does not reach ota.INP'
    bad = deepcopy(description)
    bad['nets'][2]['layers'][1] = 'metal3'
    yield 'crossing', bad, 'Two nets sense and drive on one point'
    bad = deepcopy(description)
    del bad['open_pins']['ota.IBIAS']
    yield 'unconnected', bad, 'Unconnected pin ota.IBIAS'
    bad = deepcopy(description)
    del bad['pads'][1]['port']
    yield 'missing-port', bad, 'analog.ANA: missing external port name'
    bad = deepcopy(description)
    bad['pads'][3]['port'] = 'SENSE'
    yield 'duplicate-port', bad, 'Duplicate pad port SENSE on analog.ANA and input.PAD'
    bad = deepcopy(description)
    bad['pads'][3]['port'] = 'ota_IBIAS'
    yield 'open-port-collision', bad, 'Net name collision at ota.IBIAS: ota_IBIAS'
    bad = deepcopy(description)
    bad['pads'][3]['port'] = 'drive'
    yield 'routed-port-collision', bad, 'drive: net name is reserved for pad port input.PAD'
    bad = deepcopy(description)
    top = bad['name']
    bad['pads'][3]['port'] = top.lower()
    yield 'top-port-collision', bad, f'Port {top.lower()} conflicts with top cell name {top}'
    bad = deepcopy(description)
    bad['nets'][2]['name'] = 'wrong'
    yield 'wrong-pad-net', bad, 'wrong: route to analog.ANA must use pad port sense'


def exchanged_inputs(description, names=('drive', 'sense')):
    changed = deepcopy(description)
    nets = {net['name']: net for net in changed['nets']}
    left, right = (nets[name] for name in names)
    first, = left['paths']
    second, = right['paths']
    # Both final approaches are horizontal from the left of the OTA.
    first['to'], second['to'] = second['to'], first['to']
    first['points'][-1], second['points'][-1] = second['points'][-1], first['points'][-1]
    for net, path in ((left, first), (right, second)):
        net['pins'][-1] = path['to']
        path['points'][-2][1] = path['points'][-1][1]
    return changed
