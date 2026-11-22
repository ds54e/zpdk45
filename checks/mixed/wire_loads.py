# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Estimate top wire loads and DC rail drops from pad core contacts to block pins."""
from collections import Counter
from itertools import pairwise
import re

from checks.mixed import converter
from examples.mixed.converter.supply_budget import current_bounds, supply_drops
from generators.top.description import route_paths
from generators.top.routing import Routing

# Lower bound for the two simulated IO_ANA junctions at 27 °C and 0–1 V.
CLAMP_FF = 4.016


def driven_nets(design):
    """Map the comparator and controller output pins to their SPICE nodes."""
    controller = design['blocks']['controller']['nets']
    outputs = {design['pins'][pin]['nets']['A'] for pin in converter.OUTPUTS}
    drivers = {'controller.'+pin: net for pin, net in controller.items() if net in outputs}
    assert len(drivers) == len(outputs) == len(converter.OUTPUTS), 'Incomplete controller output bindings'
    drivers['comparator.CMP'] = design['blocks']['comparator']['nets']['CMP']
    return drivers


def wire_paths(spec, record, inputs, rc_table, design):
    resistance = {name: float(value) for name, value in re.findall(
        r'^set_layer_rc -(?:layer|via) (\w+) -resistance (\S+)', rc_table, re.M)}
    capacitance = {name: 1000 * float(value) for name, value in re.findall(
        r'^set_layer_rc -layer (\w+) -resistance \S+ -capacitance (\S+)', rc_table, re.M)}
    access = {p['instance'] + '.' + port: labels for p in record['placements']
              for port, labels in p['pins'].items()}
    drivers = driven_nets(design)
    supplies, analog, outputs = {}, {}, {}
    for net in spec['nets']:
        name = net['name']
        driven = drivers.keys() & set(net['pins'])
        if not driven and name not in ('VDD', 'VSS', 'vin', 'vramp'):
            continue
        routes = route_paths(net, access, int(inputs.grid), capacitance.keys())
        for path, (points, layers, ends) in zip(net['paths'], routes, strict=True):
            lengths = Counter()
            for (a, b), layer in zip(pairwise(points), layers, strict=True):
                lengths[layer] += (abs(a[0]-b[0]) + abs(a[1]-b[1])) * record['dbu_um']
            if name not in ('VDD', 'VSS'):
                assert len(routes) == 1 and net.get('width_multiple', 1) == 1, (
                    f'{name}: expected one minimum-width wire for the capacitance estimate')
                wire_ff = sum(length * capacitance[m] for m, length in lengths.items())
                wire = dict(length_um=dict(lengths), wire_ff=wire_ff)
                if driven:
                    driver, = driven
                    node = drivers[driver]
                    assert node not in outputs and wire_ff > 0, f'Invalid output wire for {node}'
                    outputs[node] = wire
                else:
                    assert wire_ff < CLAMP_FF, f'{name} wire exceeds the simulated clamp load'
                    analog[name] = dict(**wire, margin_ff=CLAMP_FF-wire_ff)
                continue
            width, cuts = net['width_multiple'], net['via_cuts']
            wire_r = sum(length * resistance[m] / width for m, length in lengths.items())
            via_r = 0.0
            for a, b in pairwise([ends[0], *layers, ends[1]]):
                low, high = sorted((int(a[5:]), int(b[5:])))
                via_r += sum(resistance[f'via{i}'] for i in range(low, high)) / cuts
            target = path['to']
            supplies[target] = dict(length_um=dict(lengths), width_multiple=width, via_cuts=cuts,
                                    wire_ohm=wire_r, via_ohm=via_r)
        if name in ('VDD', 'VSS'):
            independent_branches(net, routes, inputs, spec['die_dbu'])
    assert analog.keys() == {'vin', 'vramp'}
    assert outputs.keys() == set(drivers.values()), 'Missing block output wire load'
    return supplies, analog, outputs


def route_estimates(paths, analog, outputs, pads, measured):
    assert paths == measured['top_paths'] and pads == measured['pad_paths'], 'Supply geometry changed'
    assert outputs == measured['output_wires'], 'Block output wire loads changed'
    supplies = supply_drops(current_bounds(measured), paths, pads)
    return dict(supplies=supplies, analog=analog, output_wires=outputs)


def independent_branches(net, routes, inputs, die):
    """Different supply branches may touch only at the pad contact."""
    first, second = net['paths']
    assert first['from'] == second['from'] and first['points'][0] == second['points'][0]
    x, y = first['points'][0]
    launch = []
    branches = []
    for points, layers, ends in routes:
        dx, dy = points[1][0]-x, points[1][1]-y
        launch.append((layers[0], (dx > 0)-(dx < 0), (dy > 0)-(dy < 0)))
        geometry = Routing(inputs, die)
        geometry.path(net['name'], points, layers, ends, net['width_multiple'], net['via_cuts'])
        branches.append(geometry.occupied)
    assert launch[0] != launch[1], f"{net['name']} branches share a trunk leaving the pad"
    pad_layer = routes[0][2][0]
    for layer in branches[0].keys() & branches[1].keys():
        for _, (l1, b1, r1, t1) in branches[0][layer]:
            for _, (l2, b2, r2, t2) in branches[1][layer]:
                left, right = max(l1, l2), min(r1, r2)
                bottom, top = max(b1, b2), min(t1, t2)
                if left <= right and bottom <= top:
                    assert layer == pad_layer and left <= x <= right and bottom <= y <= top, (
                        f"{net['name']} branches touch on {layer} away from the pad contact")
