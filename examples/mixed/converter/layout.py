# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Physical pin plan and absolute route waypoints, in layout database units."""
from collections import defaultdict

from generators.digital.flow.kit_select import uses_euler
from generators.klayout.release import kit_version
from generators.top.assemble import routed_ports

DIE = (960000, 600000)
CONTROLLER = dict(cell='ramp_ctrl', gds='flow/merged.gds', netlist='flow/routed.cdl',
                  origin=(134000, 336000), orientation='R0')
SLOTS = {
    'west': ('vin', 'vramp', 'vdd'),
    'north': ('vss', 'clk', 'data0', 'data1', 'data2', 'data3'),
    'south': ('done', 'rst_n', 'start', 'ramp_en', None, 'ibias'),
    'east': (None, None, None),
}

# One selected core contact per pad and one access per block port.
PAD_ACCESS = {
    'vin': (119000, 180065), 'vramp': (119000, 300065), 'vdd': (119000, 432065),
    'vss': (168065, 481000), 'clk': (306000, 481000), 'data0': (414000, 481000),
    'data1': (534000, 481000), 'data2': (654000, 481000), 'data3': (774000, 481000),
    'rst_n': (654000, 119000), 'start': (534000, 119000), 'ramp_en': (426000, 119000),
    'done': (786000, 119000), 'ibias': (179935, 119000),
}
COMPARATOR_Y = dict(VDD=233005, VSS=239005, VIN=235005, VRAMP=243005, IBIAS=231005, CMP=227005)
CONTROLLER_Y = {'clk': 397325, 'cmp': 396765, 'data[0]': 396205, 'data[1]': 395085,
                'data[2]': 393405, 'data[3]': 394525, 'done': 393965, 'ramp_en': 395645,
                'rst_n': 392845, 'start': 392285}


def waypoints(pin, start, end, block):
    ax, ay = start
    bx, by = end
    if pin in ('vin', 'vramp'):
        x, vertical = (122000, 5) if pin == 'vin' else (128000, 6)
        return (1, vertical), [(x, ay), (x, by)]
    if pin == 'ibias':
        return (5, 1), [(ax, 146000), (124000, 146000), (124000, by)]
    if pin == 'vdd':
        if block == 'comparator':
            return (1, 7), [(109200, ay), (109200, by)]
        # Jog above the controller before the wide M1 run crosses its edge.
        # The jog stays west of the comparator's VSS trunk.
        return (1, 7), [(124000, ay), (124000, 448000), (bx, 448000)]
    if pin == 'vss':
        if block == 'comparator':
            return (1, 7), [(bx, ay)]
        return (1, 7), [(ax, 470000), (bx, 470000)]
    if pin == 'CMP':
        return (3, 4), [(126000, ay), (126000, 320000), (255000, 320000), (255000, by)]
    # All digital IO signals leave a north or south pad on M1 and meet
    # the right edge of the controller on its native M3 pin.
    return (3, 1), [(ax, by)]


def compact_waypoints(pin, start, end, metal, lane):
    """Route to the compact controller's south and west edges."""
    ax, ay = start
    bx, by = end
    split_bus = kit_version() >= (6, 0)
    if pin == 'CMP':
        y = 326000 if split_bus else 320000
        return (4, 2), [(126000, ay), (126000, y), (bx, y)]
    if metal == 'metal3':
        x = 128500 + 500 * lane
        y = 315000 - 1000 * lane if ay < by else 420000
        return (3, 1), [(ax, y), (x, y), (x, by)]
    if metal != 'metal2':
        raise ValueError(f'Unexpected controller pin layer for {pin}: {metal}')
    y = 330000 - 1000 * lane
    # Keep the longest bus wire off the pad's M3 antenna, south of the CMP turn.
    return (2 if split_bus and pin == 'data3' else 3, 1), [(ax, y), (bx, y)]


def controller_access(work, pdk):
    if uses_euler(kit_version(pdk/'tech')):
        return routed_ports(work, CONTROLLER)
    return None


def description(design, *, controller_ports=None):
    """Bind physical contacts by the logical nets in connections.toml."""
    planned = [pin for slots in SLOTS.values() for pin in slots if pin is not None]
    if sorted(planned) != sorted(design['pins']):
        raise ValueError('Pin plan must assign every external pin exactly once')
    pads = []
    endpoints = defaultdict(list)
    for side, slots in SLOTS.items():
        for slot, pin in enumerate(slots):
            if pin is None:
                continue
            pad = design['pins'][pin]
            placement = dict(instance=pad['instance'], cell=pad['cell'], side=side, slot=slot)
            if pad['plate'] not in ('VDD', 'VSS'):
                placement['port'] = pin
            pads.append(placement)
            for port, net in pad['nets'].items():
                # The assembler connects ring pins and labels each plate independently.
                if port in ('VDD', 'VSS'):
                    if net != port.lower():
                        raise ValueError(f"{pad['instance']}.{port} disagrees with the IO ring")
                    if port != pad['plate']:
                        continue
                if port == 'PAD':
                    if net != pad['instance']:
                        raise ValueError(f"{pin}: external plate net disagrees with the pad name")
                    continue
                endpoints[net].append((pin, pad['instance'] + '.' + port, PAD_ACCESS[pin]))

    blocks = []
    for block, (origin, gds, netlist) in {
        'comparator': ([132000, 253000], 'comparator.gds', 'comparator.cdl'),
        'controller': (list(CONTROLLER['origin']), CONTROLLER['gds'], CONTROLLER['netlist']),
    }.items():
        spec = design['blocks'][block]
        blocks.append(dict(instance=block, cell=spec['cell'], gds=gds, netlist=netlist,
                           origin=origin, orientation='R0'))
        for port, net in spec['nets'].items():
            if block == 'comparator':
                access = (132005, COMPARATOR_Y[port])
            elif controller_ports is not None:
                if port in ('VDD', 'VSS'):
                    preferred_x = 147760 if port == 'VDD' else 189200
                    _, x, y = min(controller_ports[port],
                                  key=lambda anchor: (abs(anchor[1] - preferred_x), anchor))
                else:
                    (_, x, y), = controller_ports[port]
                access = (x, y)
            elif port in ('VDD', 'VSS'):
                access = (147760 if port == 'VDD' else 189200, 394800)
            else:
                access = (246410, CONTROLLER_Y[port])
            endpoints[net].append((port, block + '.' + port, access))

    nets = []
    for name, members in endpoints.items():
        (pin, source, start), *targets = members
        supply = pin in ('vdd', 'vss')
        # An analog plate and its core access share a conductor. A logic
        # pad has distinct conductors on the two sides of its buffer.
        pad = design['pins'].get(pin)
        if supply:
            physical_name = name.upper()
        elif pad and pad['plate'] == 'ANA':
            physical_name = pin
        elif name in design['pins']:
            physical_name = 'core_' + name
        else:
            physical_name = name
        net = dict(name=physical_name, pins=[source], paths=[])
        if pin == 'vdd':
            net.update(width_multiple=8, via_cuts=8 if kit_version() >= (6, 0) else 6)
        elif supply:
            net.update(width_multiple=4, via_cuts=4)
        if not targets:
            raise ValueError(f'No destination for {name} at {source}')
        for port, target, end in targets:
            layers, bends = waypoints(pin, start, end, target.split('.')[0])
            if controller_ports is not None and target.startswith('controller.') and not supply:
                (metal, _, _), = controller_ports[port]
                layers, bends = compact_waypoints(pin, start, end, metal, tuple(CONTROLLER_Y).index(port))
            net['layers'] = [f'metal{i}' for i in layers]
            net['pins'].append(target)
            points = [list(p) for p in (start, *bends, end)]
            net['paths'].append({'from': source, 'to': target, 'points': points})
        nets.append(net)
    return dict(name='CONVERTER', die_dbu=list(DIE), pads=pads, blocks=blocks, nets=nets)
