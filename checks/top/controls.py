# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent cuts, bridges, substitutions and text movement in physical inputs."""
from copy import deepcopy

from generators.io.frame import Frame, PAD_METAL


def ota_body_nets(physical):
    return sorted((d.device_class().name, d.net_for_terminal('B').name)
                  for d in physical.each_device() if d.device_class().name in ('pfet_core', 'nfet_core'))


def check_core_supplies(report):
    physical = report.netlist().top_circuit()
    clusters = set()
    for name in ('VDD', 'VSS', 'CVDD', 'CVSS'):
        net, = physical.nets_by_name(name)
        matched = report.xref().other_net_for(report.reference.top_circuit().net_by_name(name))
        assert matched is not None and matched.cluster_id == net.cluster_id, name
        clusters.add(net.cluster_id)
    return dict(supply_conductors=len(clusters), ota_bodies=ota_body_nets(physical),
                power_terminals=sum(1 for _ in report.reference.top_circuit().net_by_name('CVDD').each_terminal()))


def check_core_results(counts, measurements, evidence):
    assert {'core_drc', 'core_generated_lvs'} <= measurements.keys(), 'Missing core die measurement'
    assert counts['core_devices'] > 0 and counts['core_drc_violations'] == 0, counts
    assert 'clean' in evidence, 'Missing core supply comparison'
    clean = evidence['clean']
    assert clean['supply_conductors'] == 4 and clean['power_terminals'] > 0, clean
    assert clean['ota_bodies'] == [('nfet_core', 'CVSS')]*4 + [('pfet_core', 'CVDD')]*2, clean
    expected = {
        'core-supply-cut': [0, clean['power_terminals']],
        'unjoined-core-plates': 2,
        'core-ring-bridge': [['CVSS', 'VSS']],
        'exchanged-core-supplies': [('nfet_core', 'CVDD')]*4 + [('pfet_core', 'CVSS')]*2,
    }
    for fault, observation in expected.items():
        assert evidence.get(fault) == observation, f'{fault}: expected {observation}, got {evidence.get(fault)}'


def check_lvs_fault(kind, report, pads=()):
    physical = report.netlist().top_circuit()
    reference = report.reference.top_circuit()
    xref = report.xref()
    if kind == 'open':
        terminals = sorted(sum(1 for _ in net.each_terminal()) for net in physical.nets_by_name('drive'))
        original = sum(1 for _ in reference.net_by_name('drive').each_terminal())
        assert terminals == [1, original-1], f'Open wire did not split drive: {terminals}'
    elif kind == 'core-supply-cut':
        # The pads stay joined. All the OTA power terminals move to the isolated landing.
        return sorted(sum(1 for _ in net.each_terminal()) for net in physical.nets_by_name('CVDD'))
    elif kind == 'unjoined-core-plates':
        import klayout.db as db
        layer = report.layer_by_name(PAD_METAL)
        plates = [report.probe_net(layer, db.Point(*pad['plate_center_dbu']))
                  for pad in pads if pad['port'] == 'CVDD']
        assert len(plates) == 2 and all(net is not None and net.name == 'CVDD' for net in plates)
        return len({net.cluster_id for net in plates})
    elif kind == 'core-ring-bridge':
        return [sorted(net.name.split(',')) for net in physical.each_net() if ',' in net.name]
    elif kind == 'exchanged-core-supplies':
        return ota_body_nets(physical)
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
        # Compare actual connections even when LVS pairs the two devices by gate name.
        def inputs(circuit):
            branches, loads = [], set()
            for device in circuit.each_device():
                kind = device.device_class().name
                if kind in ('nfet_core', 'pfet_core'):
                    gate, drain, source = (device.net_for_terminal(pin).expanded_name() for pin in ('G', 'D', 'S'))
                    if kind == 'nfet_core' and gate in ('drive', 'sense'):
                        branches.append((gate, {drain, source}))
                    elif kind == 'pfet_core' and 'VDD' in (drain, source):
                        loads.add((gate, drain if source == 'VDD' else source))
            return [(diode_gate, output_gate) for diode_gate, diode in branches for output_gate, output in branches
                    if 'ota_OUT' in output - diode and (diode & output) - {'VDD', 'VSS'}
                    and any((net, net) in loads and (net, 'ota_OUT') in loads for net in diode - output)]

        assert inputs(reference) == [('drive', 'sense')]
        actual = inputs(physical)
        assert actual == [('sense', 'drive')], f'Expected exchanged OTA input branches, got {actual}'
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
    elif kind == 'core-supply-cut':
        ota, = (p for p in record['placements'] if p['cell'] == 'OTA5T')
        (_, x, y), = ota['pins']['VDD']
        via, = (s for s in drawing('via1').each()
                if s.is_box() and s.box.contains(db.Point(x, y)))
        via.delete()
    elif kind == 'core-ring-bridge':
        coreg, = (p for p in record['placements'] if p['instance'] == 'coreg')
        (metal, x, y), = coreg['pins']['VSS']
        wire, = (db.Box(*b) for m, b in record['routes']['CVSS']
                 if m == metal and b[0] < x < b[2] and b[2]-b[0] > frame.pitch//2)
        drawing(metal).insert(db.Box(x, wire.center().y, x + wire.height(), y))
    elif kind in ('open', 'unjoined-core-plates'):
        if kind == 'open':
            metal, coords = next((m, b) for m, b in record['routes']['drive']
                                 if m == 'metal3' and b[2]-b[0] > frame.pitch//2)
        else:
            east, = (p for p in record['placements'] if p['instance'] == 'east')
            (metal, x, y), = east['pins']['CVDD']
            coords, = (b for m, b in record['routes']['CVDD'] if m == metal
                       and b[2]-b[0] > frame.pitch//2 and db.Box(*b).contains(db.Point(x, y)))
        # Break the horizontal wire while keeping both ends and their labels.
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


def move_label(source, target, pin='OUT', *, shift=0):
    """Shift a counter label or move the OTA output label to its tail conductor."""
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(source))
    row = Frame().inputs.layers['metal2']
    layer = layout.layer(row['gds_layer'], row['purposes']['label'])
    labels = {s.text.string: s for s in layout.top_cell().shapes(layer).each() if s.is_text()}
    text = labels[pin].text
    text.trans = db.Trans(shift, 0) * text.trans if shift else labels['TAIL'].text.trans
    labels[pin].text = text
    layout.write(str(target))


def invalid_descriptions(description):
    # The OTA extends below its origin. Put that geometry inside the counter.
    x, y = description['blocks'][0]['origin']
    endpoint = description['nets'][0]['paths'][0]['points'][-1][0]
    pads = description['pads']
    top = description['name']
    for fault, path, value, diagnostic in (
            ('overlap', ('blocks', 1, 'origin'), [x, y+20000], 'Overlapping blocks ota and counter'),
            ('ring-overlap', ('blocks', 0, 'origin'), [0, 0], 'Block counter overlaps'),
            ('slot', ('pads',), [*pads, dict(pads[0], instance='extra')], 'Duplicate pad slot west 0: power, extra'),
            ('pin', ('nets', 0, 'pins', 0), 'counter.absent', 'drive: unknown pin counter.absent'),
            ('endpoint', ('nets', 0, 'paths', 0, 'points', -1, 0), endpoint+int(Frame().inputs.grid),
             'drive: segment does not reach ota.INP'),
            ('crossing', ('nets', 2, 'layers', 1), 'metal3', 'Two nets sense and drive on one point'),
            ('unconnected', ('open_pins', 'ota.IBIAS'), None, 'Unconnected pin ota.IBIAS'),
            ('missing-port', ('pads', 1, 'port'), None, 'analog.ANA: missing external port name'),
            ('duplicate-port', ('pads', 3, 'port'), 'SENSE', 'Duplicate pad port SENSE on analog.ANA and input.PAD'),
            ('open-port-collision', ('pads', 3, 'port'), 'ota_IBIAS', 'Net name collision at ota.IBIAS: ota_IBIAS'),
            ('routed-port-collision', ('pads', 3, 'port'), 'drive', 'drive: net name is reserved for pad port input.PAD'),
            ('top-port-collision', ('pads', 3, 'port'), top.lower(), f'Port {top.lower()} conflicts with top cell name {top}'),
            ('wrong-pad-net', ('nets', 2, 'name'), 'wrong', 'wrong: route to analog.ANA must use pad port sense')):
        bad = target = deepcopy(description)
        for key in path[:-1]:
            target = target[key]
        if value is None:
            del target[path[-1]]
        else:
            target[path[-1]] = deepcopy(value)
        yield fault, bad, diagnostic


def exchanged_ota_routes(description, names=('drive', 'sense')):
    changed = deepcopy(description)
    nets = {net['name']: net for net in changed['nets']}
    left, right = (nets[name] for name in names)
    first, = (p for p in left['paths'] if p['to'].startswith('ota.'))
    second, = (p for p in right['paths'] if p['to'].startswith('ota.'))
    # Both final approaches are horizontal from the left of the OTA.
    first['to'], second['to'] = second['to'], first['to']
    first['points'][-1], second['points'][-1] = second['points'][-1], first['points'][-1]
    for net, path in ((left, first), (right, second)):
        index, = (i for i, pin in enumerate(net['pins']) if pin.startswith('ota.'))
        net['pins'][index] = path['to']
        path['points'][-2][1] = path['points'][-1][1]
    return changed
