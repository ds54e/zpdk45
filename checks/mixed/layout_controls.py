# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Physical fault injections and the corresponding observations in mixed LVS."""
from collections import Counter
from copy import deepcopy

from generators.io.frame import Frame


WRONG_SUPPLY_PAD_COUNTS = {'IO_VDD': [1, 2], 'IO_VSS': [1, 0]}


def replaced_ground_pad(spec):
    """Use a second power pad in the ground slot, keeping both ring nets."""
    changed = deepcopy(spec)
    ground, = (p for p in changed['pads'] if p['cell'] == 'IO_VSS')
    ground['cell'] = 'IO_VDD'
    return changed


def supply_pad_count_evidence(nominal, faulty, log):
    supply_cells = WRONG_SUPPLY_PAD_COUNTS.keys()
    counts = [Counter(p['cell'] for p in record['pads'] if p['cell'] in supply_cells)
              for record in (nominal, faulty)]
    changes = {cell: [record[cell] for record in counts] for cell in supply_cells}
    assert changes == WRONG_SUPPLY_PAD_COUNTS, f'Unexpected supply pad lists: {changes}'
    expected = {f'Supply pad count mismatch for {cell}: reference {reference}, placement {placed}'
                for cell, (reference, placed) in changes.items()}
    actual = {line for line in log.splitlines() if line.startswith('Supply pad count mismatch')}
    assert actual == expected, f'Expected both supply pad count diagnostics, got {actual}'
    return changes


def exchanged_pad_routes(spec):
    """Swap the pad ends on the two trunks, retaining their comparator ends."""
    changed = deepcopy(spec)
    nets = {n['name']: n for n in changed['nets']}
    held, ramp = nets['vin'], nets['vramp']
    to_vin, = held['paths']
    to_ramp, = ramp['paths']
    to_vin['from'], to_ramp['from'] = to_ramp['from'], to_vin['from']
    to_vin['points'][0], to_ramp['points'][0] = to_ramp['points'][0], to_vin['points'][0]
    for net, path in ((held, to_vin), (ramp, to_ramp)):
        net['pins'][0] = path['from']
        path['points'][1][1] = path['points'][0][1]
    # The held pad cannot reach the original M6 trunk directly on M1:
    # the bias conductor crosses that launch. Rise on M6 just outside
    # the ring and cross on M1 above the bias wire before rejoining it.
    start, bend = to_ramp['points'][:2]
    to_ramp['points'][1:2] = [[120500, start[1]], [120500, 240000], [bend[0], 240000]]
    # Each routed analog conductor must carry its own plate's external name.
    held['name'], ramp['name'] = ramp['name'], held['name']
    return changed


def damage_layout(source, destination, fault, spec, record):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(source))
    top = layout.top_cell()
    if fault == 'open-vdd':
        # Break the M7 trunk at its last bend before the comparator. Remove
        # one complete via level, leaving the metal and the other cuts intact.
        net, = (n for n in spec['nets'] if n['name'] == 'VDD')
        path, = (p for p in net['paths'] if p['to'] == 'comparator.VDD')
        x, y = path['points'][-2]
        boxes = [db.Box(*b) for layer, b in record['routes']['VDD']
                 if layer == 'via6' and b[1] <= y <= b[3]]
        assert len(boxes) == net['via_cuts'] and min(b.left for b in boxes) < x < max(
            b.right for b in boxes), 'Missing comparator supply via array'
        layer = Frame().inputs.layers['via6']
        shapes = top.shapes(layout.layer(layer['gds_layer'], layer['purposes']['drawing']))
        for box in boxes:
            cut, = (s for s in shapes.each() if s.is_box() and s.box == box)
            cut.delete()
    elif fault == 'rotated-controller':
        controller, = (b for b in spec['blocks'] if b['instance'] == 'controller')
        inst, = (i for i in top.each_inst() if i.cell.name == controller['cell'])
        box = inst.bbox()
        inst.trans = db.Trans(2, False, box.left+box.right, box.bottom+box.top) * inst.trans
        assert inst.bbox() == box
    else:
        raise ValueError(f'Unknown layout fault {fault}')
    layout.write(str(destination))


def fault_evidence(fault, report):
    physical = report.netlist().top_circuit()
    reference = report.reference.top_circuit()
    if fault == 'open-vdd':
        split = sorted((list(n.each_terminal()) for n in physical.nets_by_name('VDD')), key=len)
        original = len(list(reference.net_by_name('VDD').each_terminal()))
        counts = [len(terminals) for terminals in split]
        assert counts == [8, original-8], f'Expected the comparator VDD island, got {counts}'
        # Four comparator pMOS devices each have a diffusion and body on VDD.
        assert {t.device().device_class().name for t in split[0]} == {'pfet_core'}
        assert sorted(Counter(t.device().id() for t in split[0]).values()) == [2]*4
        return dict(vdd_terminal_counts=counts, reference_terminals=original)
    if fault == 'rotated-controller':
        counts = {}
        for pin in ('core_clk', 'cmp'):
            actual = list(physical.net_by_name(pin).each_terminal())
            expected = list(reference.net_by_name(pin).each_terminal())
            counts[pin] = [len(actual), len(expected)]
            assert counts[pin] == [2, 4], f'Rotated controller still connected at {pin}'
        return dict(physical_and_reference_terminals=counts)
    if fault == 'exchanged-inputs':
        xref = report.xref()
        paired = {n: xref.other_net_for(reference.net_by_name(n)).name for n in ('vin', 'vramp')}
        assert paired == {'vin': 'vramp', 'vramp': 'vin'}, f'Unexpected input pairing {paired}'
        return dict(reference_to_physical=paired)
    if fault == 'exchanged-pad-routes':
        xref = report.xref()
        pairs = list(xref.each_pin_pair(physical))
        assert pairs and all(p.first() and p.second() for p in pairs), 'Missing converter port'
        crossed = {p.first().name(): p.second().name() for p in pairs
                   if p.first().name() != p.second().name()}
        assert crossed == {'vin': 'vramp', 'vramp': 'vin'}, f'Unexpected crossed ports {crossed}'
        assert all(p.status() == xref.Match for p in xref.each_device_pair(physical))
        return dict(crossed_ports=crossed)
    raise ValueError(f'Unknown layout fault {fault}')
