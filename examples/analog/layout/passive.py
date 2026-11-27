# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Place a MOM beside a spiral and join their two pairs of terminals."""
from dataclasses import replace

from examples.analog.layout.build import Layout
from generators.pcells import cap_mom, via_stack
from generators.pcells.inductor import ind_spiral
from generators.pcells.tapvia import Inputs


def moved(box, dx, dy):
    return replace(box, x1=box.x1+dx, x2=box.x2+dx, y1=box.y1+dy, y2=box.y2+dy)


def tank(coil, mom, ports, fault=None):
    inputs = Inputs()
    spiral = ind_spiral(**coil)
    capacitor = cap_mom(**mom)
    shapes = list(spiral.rectangles)
    labels = []
    # Keep all routes and the capacitor to the left of the two pin planes.
    # One project placement pitch separates the MOM, via stacks and spiral.
    pitch = int(10000 / inputs.dbu_nm)
    dx = -2*pitch - max(box.x2 for box in capacitor.rectangles)
    shapes.extend(moved(box, dx, 0) for box in capacitor.rectangles)

    def route(metal, coords):
        shapes.append(inputs.rectangle(metal, coords))

    signal, return_net = ports
    for pin, net, top in (('A', signal, 10), ('B', return_net, 9)):
        metal = f'metal{top}'
        bus = moved(capacitor.terminals[pin][0], dx, 0)
        access = spiral.terminals[pin][0]
        stack = via_stack(bottom=mom['bottom'], top=top, rows=1, columns=1)
        # Anchor the bottom landing at the bus height and extend the bus to it.
        bottom = next(box for box in stack if box.layer == bus.layer)
        tx, ty = -pitch-bottom.x1, bus.y1-bottom.y1
        shapes.extend(moved(box, tx, ty) for box in stack)
        route(mom['bottom'], (bus.x2, bus.y1, -pitch+bottom.x2-bottom.x1, bus.y2))
        upper = moved(next(box for box in stack if box.layer == access.layer), tx, ty)
        route(metal, (upper.x1, min(upper.y1, access.y1),
                      upper.x2, max(upper.y2, access.y2)))
        route(metal, (upper.x1, access.y1, 0, access.y2))
        labels.append((access.layer, inputs.layers[metal]['purposes']['label'], net,
                       -pitch//2, (access.y1+access.y2)//2))

    b = spiral.terminals['B'][0]
    width = b.y2-b.y1
    if fault == 'open':
        # Remove a full-width slice of the underpass inside the coil marker.
        run, = [r for r in spiral.rectangles if r.layer == b.layer and
                r.datatype == inputs.layers['metal9']['purposes']['drawing']]
        shapes.remove(run)
        shapes.extend((replace(run, x2=width), replace(run, x1=2*width)))
    elif fault == 'bridge':
        x = int(coil['DOUT'] / inputs.dbu_nm) // 2
        gap = int(coil['S'] / inputs.dbu_nm)
        route('metal10', (x, 0, x+width, 2*width+gap))
    elif fault is not None:
        raise ValueError('Unknown tank fault')
    return Layout('TANK', tuple(shapes), tuple(labels), (), (), ())
