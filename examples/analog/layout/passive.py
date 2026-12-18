# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Place a MOM beside a spiral and join their two pairs of terminals."""
from dataclasses import replace

from examples.analog.layout.build import Layout
from generators.klayout.release import kit_version
from generators.pcells import cap_mom, via_stack
from generators.pcells.inductor import ind_spiral
from generators.pcells.tapvia import Inputs, _array


def moved(box, dx, dy):
    return replace(box, x1=box.x1+dx, x2=box.x2+dx, y1=box.y1+dy, y2=box.y2+dy)


def _tank_stack(inputs, bottom, top):
    """Build the tank's centered 4 × 4 arrays from the metal stack and cut rules."""
    landings = {}
    cuts = []
    stack = inputs.stack
    start = next(i for i, row in enumerate(stack) if row.get('layer') == bottom)
    end = next(i for i, row in enumerate(stack) if row.get('layer') == top)
    for i in range(start+1, end, 2):
        cut = stack[i]['via_layer']
        size = inputs.value('cut_size', cut)
        pitch = size + inputs.value('space', cut)
        offset = -((size+3*pitch)//(2*inputs.grid)) * inputs.grid
        array = _array(inputs, cut, 4, 4, offset, offset)
        cuts.extend(array)
        for layer in (stack[i-1]['layer'], stack[i+1]['layer']):
            landings.setdefault(layer, []).extend(array)
    metal = [(layer, inputs.landing(layer, array)) for layer, array in landings.items()]
    return [inputs.rectangle(layer, box) for layer, box in metal+cuts]


def tank(coil, mom, ports, fault=None, *, selected=None):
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

    multicut = (kit_version() if selected is None else selected) >= (6, 0)
    bus_metal = f"metal{int(mom['top'])}" if multicut else mom['bottom']
    bus_layer = inputs.layers[bus_metal]['gds_layer']
    signal, return_net = ports
    for pin, net, top in (('A', signal, 10), ('B', return_net, 9)):
        metal = f'metal{top}'
        (terminal,) = capacitor.terminals[pin]
        # The MOM buses share their bounds across layers. The terminal is on the bottom layer.
        top_bus = replace(terminal, layer=bus_layer)
        (bus,) = (box for box in capacitor.rectangles if box == top_bus)
        bus = moved(bus, dx, 0)
        access = spiral.terminals[pin][0]
        stack = (_tank_stack(inputs, bus_metal, metal) if multicut else
                 via_stack(bottom=bus_metal, top=top, rows=1, columns=1))
        bottom = next(box for box in stack if box.layer == bus.layer)
        if multicut:
            # Widen away from the fingers and keep the strap centered on the stack.
            width = max(int(1600/inputs.dbu_nm), bottom.y2-bottom.y1)
            y1, y2 = (bus.y2-width, bus.y2) if pin == 'A' else (bus.y1, bus.y1+width)
            grid = int(inputs.grid)
            tx, ty = -pitch, y1 + width//(2*grid)*grid
        else:
            y1, y2 = bus.y1, bus.y2
            tx, ty = -pitch-bottom.x1, bus.y1-bottom.y1
        shapes.extend(moved(box, tx, ty) for box in stack)
        route(bus_metal, (bus.x2, y1, tx+bottom.x2, y2))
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
