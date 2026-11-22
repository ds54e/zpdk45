# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Estimate resistance from the supply plates to the actual top-wire landings."""
from dataclasses import replace

from generators.digital.stdcells.lef import box
from generators.io.cells import build
from generators.io.frame import CORE_METAL, SUPPLIES
from generators.io.resistance import supply_resistances
from generators.top.description import ROTATIONS, route_paths
from generators.top.routing import Routing


def pad_resistances(spec, record, inputs):
    import klayout.db as db

    placements = {p['instance']: p for p in record['placements']}
    metals = {layer for layer in inputs.layers if layer.startswith('metal')}
    pads = {}
    for net in spec['nets']:
        rail = net['name']
        if rail not in SUPPLIES:
            continue
        access = {pin: placements[pin.split('.')[0]]['pins'][pin.split('.')[1]]
                  for pin in net['pins']}
        routes = route_paths(net, access, int(inputs.grid), metals)
        source = net['paths'][0]['from']
        placement = placements[source.split('.')[0]]
        cell = build(placement['cell'], root=inputs.root)
        terminal, = (pin for pin in cell.terminals if pin.name == rail)
        contact, = (port for port in terminal.ports if port.layer == CORE_METAL)
        whole = supply_resistances(cell, root=inputs.root)
        contacts = {}
        transform = db.Trans(ROTATIONS.index(placement['orientation']), False, *placement['origin'])
        pin_box = db.Box(*box(contact.shape)).transformed(transform)
        for path, (points, layers, ends) in zip(net['paths'], routes, strict=True):
            assert path['from'] == source and ends[0] == CORE_METAL
            routing = Routing(inputs, spec['die_dbu'])
            routing.path(rail, points, layers, ends, net['width_multiple'], net['via_cuts'])
            start = db.Point(*points[0])
            overlaps = [pin_box & db.Box(*rect) for layer, rect in routing.geometry[rail]
                        if layer == CORE_METAL]
            landing = max((r for r in overlaps if r.contains(start)), key=lambda r: r.area())
            assert landing.area() > 0, f'{rail}: route misses the supply contact'
            local = landing.transformed(transform.inverted())
            shape = replace(contact.shape, x1=local.left, y1=local.bottom, x2=local.right, y2=local.top)
            narrowed = replace(terminal, ports=tuple(replace(p, shape=shape) if p == contact else p
                                                      for p in terminal.ports))
            probe = replace(cell, terminals=tuple(narrowed if p == terminal else p for p in cell.terminals))
            block = path['to'].split('.')[0]
            contacts[block] = supply_resistances(probe, root=inputs.root)['core']
        pads[rail] = dict(core_ohm=whole['core'], rail_ohm=whole['rail'], landing_ohm=contacts)
    assert pads.keys() == set(SUPPLIES), 'Missing supply pad estimate'
    return pads
